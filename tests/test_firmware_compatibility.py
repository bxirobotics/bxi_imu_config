"""Run with ~/hipnuc_venv/bin/python -B -m unittest discover -s tests -v.

All updater calls are mocked; CLI checks use PTYs, never physical IMUs.
"""
import contextlib
import importlib.util
import io
import os
from pathlib import Path
import pty
import select
import signal
import subprocess
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('imu_update_helper',ROOT/'config/imu_tool_update.py')
helper=importlib.util.module_from_spec(spec)
spec.loader.exec_module(helper)
BOX='HI12S2-MI1-000'
SMD='CH040MP'

class CompatibilityTests(unittest.TestCase):
    def test_matching_family_and_case(self):
        for model,name,target in [(BOX,'atf402_platform_v1.7.3.hex',('盒装','atf402')),
                                  (BOX,'ATF402_older.HEX',('盒装','atf402')),
                                  (SMD,'atf415_1.7.1_build.hex',('贴片','atf415')),
                                  (SMD,'test-ATF415-next.hex',('贴片','atf415'))]:
            with self.subTest(model=model,name=name):
                self.assertEqual(helper.check_firmware_compatibility(Path(name),model),target)

    def test_wrong_family_rejected(self):
        for model,name in [(BOX,'atf415_old.hex'),(SMD,'atf402_new.hex')]:
            with self.subTest(model=model),self.assertRaisesRegex(ValueError,'hex版本不匹配'):
                helper.check_firmware_compatibility(Path(name),model)

    def test_missing_ambiguous_or_unknown_family_rejected(self):
        for model in (BOX,SMD):
            for name in ('firmware.hex','atf402_atf415.hex','atf999.hex','atf402_atf999.hex','atf4020.hex'):
                with self.subTest(model=model,name=name),self.assertRaisesRegex(ValueError,'hex版本不匹配'):
                    helper.check_firmware_compatibility(Path(name),model)

    def test_directory_cannot_supply_family_marker(self):
        with self.assertRaisesRegex(ValueError,'hex版本不匹配'):
            helper.check_firmware_compatibility(Path('/tmp/atf402/firmware.hex'),BOX)
        self.assertEqual(helper.check_firmware_compatibility(Path('/tmp/atf402/atf415_old.hex'),SMD),('贴片','atf415'))

    def test_unknown_product_rejected(self):
        with self.assertRaisesRegex(ValueError,'hex版本不匹配'):
            helper.check_firmware_compatibility(Path('atf402_new.hex'),'UNKNOWN')

class UpdateFlowTests(unittest.TestCase):
    def setUp(self):
        self.stack=contextlib.ExitStack();self.addCleanup(self.stack.close)
        self.device=self.stack.enter_context(patch('hipnuc.SerialDevice'))
        self.loader=self.stack.enter_context(patch('hipnuc._firmware_image.load_image',return_value=SimpleNamespace(debug=False,version='1.7.3')))
        self.updater=self.stack.enter_context(patch('hipnuc.update_serial',return_value=SimpleNamespace(verified_version='1.7.3')))
        self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.set_identity(BOX,'1.7.3')

    def set_identity(self,model,version):
        self.device.return_value.__enter__.return_value.read_info.return_value=SimpleNamespace(product_name=model,firmware_version=version,serial_number='TEST-UID')

    def flash(self,model,name):
        helper.flash(Path(name),'/dev/mock',921600,model,'TEST-UID')

    def test_same_version_upgrade_and_downgrade_allowed(self):
        for version in ('1.7.2','1.7.3','1.7.4'):
            with self.subTest(current=version):
                self.set_identity(BOX,version);self.updater.reset_mock()
                self.flash(BOX,'atf402_target.hex')
                self.updater.assert_called_once()

    def test_smd_image_without_version_metadata_allowed(self):
        self.set_identity(SMD,'1.7.1');self.loader.return_value.version=None
        self.flash(SMD,'atf415_target.hex')
        self.updater.assert_called_once()

    def test_mismatch_stops_before_image_parse_and_updater(self):
        for model,name in [(BOX,'atf415_wrong.hex'),(SMD,'atf402_wrong.hex')]:
            with self.subTest(model=model):
                self.set_identity(model,'1.7.1')
                with self.assertRaisesRegex(ValueError,'hex版本不匹配'):
                    self.flash(model,name)
                self.loader.assert_not_called();self.updater.assert_not_called()
        self.assertEqual(self.device.return_value.__enter__.return_value.read_info.call_count,2)

    def test_identity_change_still_rejected(self):
        self.set_identity(SMD,'1.7.1')
        with self.assertRaisesRegex(ValueError,'设备身份'):
            self.flash(BOX,'atf402_target.hex')
        self.updater.assert_not_called()

    def test_invalid_image_still_rejected(self):
        self.loader.side_effect=ValueError('invalid image CRC')
        with self.assertRaisesRegex(ValueError,'CRC'):
            self.flash(BOX,'atf402_target.hex')
        self.updater.assert_not_called()

class NativeCliTests(unittest.TestCase):
    def test_both_mismatches_rejected_by_actual_cli(self):
        binary=ROOT/'dist/imu-tool'
        if not binary.is_file():
            self.skipTest('Run ./build_binary.sh first')
        for model,name in [(BOX,'atf415_wrong.hex'),(SMD,'atf402_wrong.hex')]:
            with self.subTest(model=model),tempfile.TemporaryDirectory(prefix='imu-family-test-') as folder:
                image=Path(folder)/name;image.touch()
                master,slave=pty.openpty();port=os.ttyname(slave)
                os.set_blocking(master,False)
                stopped=threading.Event();wire=bytearray();errors=[]
                def serve():
                    pending=b''
                    try:
                        while not stopped.is_set():
                            if not select.select([master],[],[],.02)[0]:continue
                            try:data=os.read(master,8192)
                            except BlockingIOError:continue
                            wire.extend(data);pending+=data
                            while b'\n' in pending:
                                line,pending=pending.split(b'\n',1)
                                if line.strip()==b'LOG VERSION':
                                    reply=f'PNAME={model}\r\nAPP_VER=173\r\nUUID=TEST-UID\r\nBL_VER=112\r\nOK\r\n'
                                    os.write(master,reply.encode())
                                elif line.strip()==b'LOG COMCONFIG':
                                    os.write(master,b'BAUD=921600\r\nOK\r\n')
                    except BaseException as error:errors.append(error)
                worker=threading.Thread(target=serve,daemon=True);worker.start()
                process=None
                try:
                    process=subprocess.Popen([str(binary),'update',str(image),'-p',port],cwd=ROOT,
                        stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,
                        text=True,start_new_session=True)
                    output,_=process.communicate(timeout=15)
                    self.assertNotEqual(process.returncode,0,output)
                    self.assertIn('hex版本不匹配',output)
                    self.assertIn(model,output)
                    self.assertNotIn(b'REBOOT',wire)
                    self.assertNotIn(b'\x5a\xa6',wire)
                    self.assertGreaterEqual(wire.count(b'LOG VERSION'),3,output)
                finally:
                    if process is not None and process.poll() is None:
                        os.killpg(process.pid,signal.SIGKILL);process.communicate(timeout=3)
                    stopped.set();worker.join(timeout=2)
                    os.close(master);os.close(slave)
                self.assertFalse(errors,errors)
                self.assertFalse(worker.is_alive())

if __name__=='__main__':
    unittest.main()
