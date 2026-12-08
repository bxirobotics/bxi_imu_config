"""Boot recovery tests never open attached IMUs; PTYs and mock transports only."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import pty
import select
import shutil
import signal
import struct
import subprocess
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock,patch

from hipnuc import ResponseTimeout,TransportError,VerificationError
from hipnuc._firmware_image import load_image
import hipnuc.update as sdk
ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('boot_helper',ROOT/'config/imu_tool_update.py')
helper=importlib.util.module_from_spec(spec);spec.loader.exec_module(helper)
PING=b'\x5a\xa7\x00\x02\x01\x50\x00\x00'
PING+=sdk.crc_hqx(PING,0).to_bytes(2,'little')

class RecoverTests(unittest.TestCase):
    def setUp(self):
        self.stack=contextlib.ExitStack();self.addCleanup(self.stack.close)
        self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.clock=0.0
        self.stack.enter_context(patch.object(helper.time,'monotonic',lambda:self.clock))
        self.sleeps=[]
        def sleep(seconds):self.sleeps.append(seconds);self.clock+=seconds
        self.stack.enter_context(patch.object(helper.time,'sleep',sleep))
        self.image=SimpleNamespace(debug=False,address=0x08004000,data=b'\0'*16,version='1.7.3')
        self.loader=self.stack.enter_context(patch('hipnuc._firmware_image.load_image',return_value=self.image))
        self.connection=Mock();self.connection.in_waiting=len(PING);self.connection.read.return_value=PING
        self.opened=self.stack.enter_context(patch.object(sdk,'_open_serial',return_value=self.connection))
        self.boot=Mock();self.stack.enter_context(patch.object(sdk,'_Kboot',return_value=self.boot))
        self.program=self.stack.enter_context(patch.object(sdk,'_program'))
        self.verify=self.stack.enter_context(patch.object(sdk,'_wait_for_application',return_value=(SimpleNamespace(firmware_version='1.7.3'),921600)))
        self.app=self.stack.enter_context(patch('hipnuc.SerialDevice',side_effect=AssertionError('app command before flash')))
        self.standard=self.stack.enter_context(patch('hipnuc.update_serial',side_effect=AssertionError('ordinary updater used')))
        self.enter=self.stack.enter_context(patch.object(sdk,'_enter_bootloader',side_effect=AssertionError('REBOOT BL used')))

    def recover(self):helper.recover(Path('renamed-image.hex'),'/dev/mock')

    def test_direct_handshake_uses_115200_and_20ms_without_identity(self):
        self.recover()
        self.opened.assert_called_once_with('/dev/mock',115200)
        self.assertEqual(self.boot.write.call_args_list[0].args[0],b'\x5a\xa6')
        self.assertEqual(self.sleeps,[.02])
        self.boot.connect.assert_called_once_with(3)
        self.program.assert_called_once();self.verify.assert_called_once()
        self.app.assert_not_called();self.standard.assert_not_called();self.enter.assert_not_called()
        self.connection.close.assert_called_once()

    def test_split_ping_and_noise_are_reassembled(self):
        self.connection.read.side_effect=[b'noise'+PING[:5],PING[5:]]
        self.recover();self.assertEqual(self.sleeps,[.02,.02]);self.program.assert_called_once()

    def test_timeout_does_not_erase_or_query_application(self):
        self.connection.read.return_value=b''
        with self.assertRaisesRegex(ResponseTimeout,'60 秒'):
            self.recover()
        self.assertGreaterEqual(self.clock,60);self.assertLess(self.clock,60.03)
        self.assertTrue(all(call.args[0]==b'\x5a\xa6' for call in self.boot.write.call_args_list))
        self.program.assert_not_called();self.verify.assert_not_called();self.connection.close.assert_called_once()

    def test_bad_ping_crc_is_not_enough_to_start_flash(self):
        self.connection.read.return_value=PING[:-1]+bytes([PING[-1]^1])
        with self.assertRaises(ResponseTimeout):self.recover()
        self.program.assert_not_called()

    def test_rejected_bootloader_connection_never_programs(self):
        self.boot.connect.side_effect=VerificationError('bad protocol')
        with self.assertRaises(VerificationError):self.recover()
        self.program.assert_not_called();self.connection.close.assert_called_once()

    def test_invalid_image_checked_before_port_open(self):
        self.loader.side_effect=ValueError('image CRC mismatch')
        with self.assertRaisesRegex(ValueError,'CRC'):self.recover()
        self.opened.assert_not_called();self.program.assert_not_called()

    def test_debug_and_unaligned_image_rejected(self):
        self.image.debug=True
        with self.assertRaises(ValueError):self.recover()
        self.image.debug=False;self.image.address+=1
        with self.assertRaises(ValueError):self.recover()
        self.opened.assert_not_called()

    def test_cancel_wait_closes_port_without_flashing(self):
        self.connection.read.side_effect=KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):self.recover()
        self.program.assert_not_called();self.connection.close.assert_called_once()

    def test_failed_program_not_retried(self):
        self.program.side_effect=TransportError('transfer disconnected')
        with self.assertRaises(TransportError):self.recover()
        self.program.assert_called_once();self.verify.assert_not_called();self.connection.close.assert_called_once()

    def test_boot_helper_dispatch_requires_no_model_or_baudrate(self):
        with patch.object(helper,'ensure_environment'),patch.object(helper,'recover') as recover,patch.object(helper,'flash') as normal,patch('sys.argv',['helper','--boot','--port','/dev/mock','--image','image.hex']):
            self.assertEqual(helper.main(),0)
            recover.assert_called_once_with(Path('image.hex'),'/dev/mock');normal.assert_not_called()

class EmulatedImu:
    def __init__(self,application=False):
        self.master,self.slave=pty.openpty();self.port=os.ttyname(self.slave)
        os.set_blocking(self.master,False)
        self.stopped=threading.Event();self.errors=[];self.pending=b''
        self.written=bytearray();self.erase=None;self.transfer=None
        self.pings=0;self.app=application;self.app_commands=[]
        self.worker=threading.Thread(target=self.serve,daemon=True);self.worker.start()

    def response(self,tag,value):
        payload=bytes([0xA7 if tag==7 else 0xA0,0,0,2])+struct.pack('<II',0,value)
        os.write(self.master,b'\x5a\xa1'+sdk._frame(0xA4,payload))

    def serve(self):
        try:
            while not self.stopped.is_set():
                if not select.select([self.master],[],[],.02)[0]:continue
                try:self.pending+=os.read(self.master,8192)
                except BlockingIOError:continue
                while self.pending:
                    if self.app:
                        if b'\n' not in self.pending:break
                        line,self.pending=self.pending.split(b'\n',1)
                        if line.strip():self.app_commands.append(line.strip())
                        if line.strip()==b'LOG VERSION':
                            os.write(self.master,b'PNAME=HI12S2-MI1-000\r\nAPP_VER=173\r\nUUID=TEST-UID\r\nBL_VER=112\r\nOK\r\n')
                        continue
                    if len(self.pending)<2:break
                    if self.pending[:2]==b'\x5a\xa6':
                        self.pending=self.pending[2:];self.pings+=1
                        # Model an initially silent old application, then power-on.
                        if self.pings>=3:os.write(self.master,PING)
                        continue
                    if self.pending[:2] not in (b'\x5a\xa4',b'\x5a\xa5'):
                        raise AssertionError('Non-bootloader bytes before flash: '+repr(self.pending[:64]))
                    if len(self.pending)<6:break
                    size=int.from_bytes(self.pending[2:4],'little')
                    if len(self.pending)<size+6:break
                    packet,self.pending=self.pending[:size+6],self.pending[size+6:]
                    payload=packet[6:]
                    assert sdk.crc_hqx(packet[:4]+payload,0)==int.from_bytes(packet[4:6],'little')
                    if packet[1]==0xA5:
                        assert self.transfer is not None
                        self.written.extend(payload)
                        if len(self.written)==self.transfer[1]:self.response(4,4)
                        else:os.write(self.master,b'\x5a\xa1')
                        continue
                    tag=payload[0];count=payload[3]
                    params=struct.unpack('<'+'I'*count,payload[4:])
                    if tag==7:
                        assert params[0] in (0x0B,0x04)
                        self.response(tag,256 if params[0]==0x0B else 1048576)
                    elif tag==2:
                        self.erase=params;self.response(tag,tag)
                    elif tag==4:
                        assert self.erase==params;self.transfer=params;self.response(tag,tag)
                    elif tag==0x0B:
                        assert self.transfer is not None and len(self.written)==self.transfer[1]
                        self.response(tag,tag);self.app=True
                    else:raise AssertionError('Unexpected command '+str(tag))
        except BaseException as error:self.errors.append(error)

    def close(self):
        self.stopped.set();self.worker.join(timeout=2)
        os.close(self.master);os.close(self.slave)

class NativeRecoveryTests(unittest.TestCase):
    def test_real_cli_recovers_through_bootloader_protocol_without_old_app(self):
        image_path=ROOT/'config/atf402_platform_v1.7.3_261125_adf1cb13-dirty.hex'
        image=load_image(image_path)
        device=EmulatedImu();process=None
        try:
            process=subprocess.Popen([str(ROOT/'dist/imu-tool'),'boot',str(image_path),'-p',device.port],cwd=ROOT,
                stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,start_new_session=True)
            output,_=process.communicate(timeout=20)
            self.assertEqual(process.returncode,0,output)
            self.assertFalse(device.errors,device.errors)
            self.assertEqual(device.erase,(image.address,len(image.data)))
            self.assertEqual(bytes(device.written),image.data)
            self.assertTrue(device.app)
            self.assertEqual(device.app_commands,[b'LOG VERSION'])
            self.assertNotIn('[扫描]',output)
            self.assertIn('已验证固件版本: 1.7.3',output)
            self.assertIn('20 ms',output)
        finally:
            if process is not None and process.poll() is None:
                os.killpg(process.pid,signal.SIGKILL);process.communicate(timeout=3)
            device.close()

class NativeInvocationTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix='imu-boot-entry-');self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);(self.root/'config').mkdir()
        self.binary=self.root/'imu-tool';shutil.copy2(ROOT/'dist/imu-tool',self.binary)
        self.image=self.root/'renamed image.hex';self.image.touch()
        (self.root/'config/imu_tool_update.py').write_text('''import fcntl,json,os,sys
from pathlib import Path
args=sys.argv[1:]
assert '--boot' in args and '--model' not in args and '--baudrate' not in args
port=args[args.index('--port')+1]
# Open only a test PTY, never physical serial ports.
if str(Path(port).resolve()).startswith('/dev/pts/'):
    fd=os.open(port,os.O_RDWR|os.O_NOCTTY|os.O_NONBLOCK)
    fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
    os.close(fd)
print('MOCK_ARGS:'+json.dumps(args),flush=True)
sys.exit(23)
''')

    def run_command(self,args=(),commands=None):
        result=subprocess.run([str(self.binary),*args],input=commands,text=True,
            stdout=subprocess.PIPE,stderr=subprocess.STDOUT,timeout=8)
        records=[json.loads(line.split('MOCK_ARGS:',1)[1]) for line in result.stdout.splitlines() if 'MOCK_ARGS:' in line]
        return result,records

    def test_default_and_explicit_ports_bypass_discovery(self):
        for args,target in [([], '/dev/ttyIMU'),(['-p','/dev/mock'],'/dev/mock')]:
            with self.subTest(target=target):
                result,records=self.run_command(['boot',str(self.image),*args])
                self.assertNotEqual(result.returncode,0,result.stdout)
                self.assertEqual(len(records),1,result.stdout)
                self.assertEqual(records[0][records[0].index('--port')+1],target)
                self.assertEqual(records[0][records[0].index('--image')+1],str(self.image))
                self.assertNotIn('[扫描]',result.stdout)

    def test_default_port_command_is_respected_without_scan(self):
        result,records=self.run_command(commands=f'port /dev/mock\nboot "{self.image}"\nquit\n')
        self.assertEqual(len(records),1,result.stdout)
        self.assertEqual(records[0][records[0].index('--port')+1],'/dev/mock')
        self.assertNotIn('[扫描]',result.stdout)

    def test_selected_alias_releases_serial_lock_and_allows_retry(self):
        device=EmulatedImu(application=True)
        try:
            alias=self.root/'ttyIMU';alias.symlink_to(device.port)
            result,records=self.run_command(commands=f'scan -p {device.port}\nboot "{self.image}" -p {alias}\nboot "{self.image}"\nquit\n')
            self.assertEqual(len(records),2,result.stdout)
            self.assertEqual(result.stdout.count('[扫描]'),1,result.stdout)
            self.assertTrue(all(args[args.index('--port')+1]==str(alias) for args in records))
            self.assertEqual(device.app_commands.count(b'LOG VERSION'),1)
            self.assertFalse(device.errors,device.errors)
        finally:device.close()

    def test_missing_image_argument_rejected_before_helper(self):
        result,records=self.run_command(['boot'])
        self.assertNotEqual(result.returncode,0);self.assertFalse(records)
        self.assertIn('用法: boot 固件路径',result.stdout)

class NativeCancellationTests(unittest.TestCase):
    def test_actual_boot_can_be_cancelled_while_imu_silent(self):
        master,slave=pty.openpty();port=os.ttyname(slave);process=None
        received=bytearray()
        try:
            image=ROOT/'config/atf402_platform_v1.7.3_261125_adf1cb13-dirty.hex'
            process=subprocess.Popen([str(ROOT/'dist/imu-tool'),'boot',str(image),'-p',port],cwd=ROOT,
                stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,start_new_session=True)
            deadline=helper.time.monotonic()+5
            while helper.time.monotonic()<deadline and len(received)<6:
                if select.select([master],[],[],.05)[0]:received.extend(os.read(master,4096))
            self.assertGreaterEqual(len(received),6)
            self.assertEqual(bytes(received),b'\x5a\xa6'*(len(received)//2))
            os.killpg(process.pid,signal.SIGINT)
            output,_=process.communicate(timeout=5)
            self.assertEqual(process.returncode,130,output)
            self.assertNotIn('写入固件',output)
        finally:
            if process is not None and process.poll() is None:
                os.killpg(process.pid,signal.SIGKILL);process.communicate(timeout=3)
            os.close(master);os.close(slave)

if __name__=='__main__':unittest.main()
