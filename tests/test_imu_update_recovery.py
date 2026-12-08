"""Recovery tests use mock transports or PTYs, never an attached IMU.

Run: PYTHONPATH=enviroment/python/src ~/hipnuc_venv/bin/python -B -m unittest discover -s tests -v
"""
import contextlib
import errno
import importlib.util
import io
import os
from pathlib import Path
import pty
import select
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from hipnuc import ResponseTimeout, TransportError, VerificationError
from hipnuc._connection import open_error
import hipnuc.update as sdk

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('imu_helper', ROOT / 'config/imu_tool_update.py')
helper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helper)
PING = b'\x5a\xa7\x00\x00\x00\x00\x00\x00'
PING += sdk.crc_hqx(PING, 0).to_bytes(2, 'little')


def connection():
    result = Mock()
    result.write.side_effect = lambda data: len(data)
    result.in_waiting = len(PING)
    result.read.return_value = PING
    return result


def missing():
    return open_error('/dev/mock', FileNotFoundError(errno.ENOENT, 'not connected'))


class HandshakeTests(unittest.TestCase):
    def setUp(self):
        self.elapsed = 0.0
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(sdk.time, 'monotonic', lambda: self.elapsed))
        self.stack.enter_context(patch.object(sdk.time, 'sleep', self.sleep))
        self.stack.enter_context(patch.object(sdk._Kboot, 'connect'))

    def sleep(self, seconds):
        self.elapsed += seconds

    def test_waits_for_missing_port_and_pings_immediately(self):
        device = connection()
        with patch.object(sdk, '_open_serial', side_effect=[missing(), missing(), device]) as opened:
            returned, _ = sdk._catch_bootloader('/dev/mock', .1, wait_for_port=True)
        self.assertIs(returned, device)
        self.assertEqual(opened.call_count, 3)
        self.assertEqual(self.elapsed, .05)
        self.assertEqual(device.write.call_args_list[0].args[0], b'\x5a\xa6')
        self.assertTrue(all(call.args == ('/dev/mock', 115200) for call in opened.call_args_list))
        device.close.assert_not_called()

    def test_disconnect_during_handshake_reopens_port(self):
        lost, good = connection(), connection()
        lost.read.side_effect = OSError(errno.EIO, 'USB disconnected')
        with patch.object(sdk, '_open_serial', side_effect=[lost, missing(), good]) as opened:
            returned, _ = sdk._catch_bootloader('/dev/mock', .2, wait_for_port=True)
        self.assertIs(returned, good)
        self.assertEqual(opened.call_count, 3)
        lost.close.assert_called_once()
        good.close.assert_not_called()

    def test_missing_port_expires_once_without_resetting_deadline(self):
        with patch.object(sdk, '_open_serial', side_effect=missing()) as opened:
            with self.assertRaises(ResponseTimeout):
                sdk._catch_bootloader('/dev/mock', .1, wait_for_port=True)
        self.assertGreaterEqual(self.elapsed, .1)
        self.assertLess(self.elapsed, .13)
        self.assertLessEqual(opened.call_count, 6)

    def test_permission_and_busy_fail_without_wait(self):
        for code in [errno.EACCES, errno.EBUSY, errno.EAGAIN]:
            with self.subTest(code=code), patch.object(sdk, '_open_serial', side_effect=open_error('/dev/mock', OSError(code, 'unavailable'))) as opened:
                with self.assertRaises(TransportError):
                    sdk._catch_bootloader('/dev/mock', .1, wait_for_port=True)
                opened.assert_called_once()
        self.assertEqual(self.elapsed, 0)

    def test_cancel_closes_the_open_port(self):
        device = connection()
        device.read.side_effect = KeyboardInterrupt
        with patch.object(sdk, '_open_serial', return_value=device):
            with self.assertRaises(KeyboardInterrupt):
                sdk._catch_bootloader('/dev/mock', .1, wait_for_port=True)
        device.close.assert_called_once()

    def test_disabled_wait_preserves_missing_port_error(self):
        with patch.object(sdk, '_open_serial', side_effect=missing()) as opened:
            with self.assertRaises(TransportError):
                sdk._catch_bootloader('/dev/mock', .1)
            opened.assert_called_once()


class UpdateTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.image = SimpleNamespace(address=0x08004000, data=b'\0' * 16, version='1.7.3', debug=False)
        self.device = connection()
        self.stack.enter_context(patch.object(sdk, 'load_image', return_value=self.image))
        self.probe = self.stack.enter_context(patch.object(sdk, '_waiting_bootloader', side_effect=missing()))
        self.catcher = self.stack.enter_context(patch.object(sdk, '_catch_bootloader', return_value=(self.device, Mock())))
        self.program = self.stack.enter_context(patch.object(sdk, '_program'))
        self.stack.enter_context(patch.object(sdk, '_wait_for_application', return_value=(SimpleNamespace(firmware_version='1.7.3'), 921600)))
        self.stack.enter_context(patch.object(sdk._postupdate, 'finish'))

    def test_initial_missing_port_enters_wait_then_updates(self):
        result = sdk.update_serial('mock.hex', port='/dev/mock', baudrate=921600, wait_for_port=True)
        self.catcher.assert_called_once_with('/dev/mock', 60.0, wait_for_port=True)
        self.program.assert_called_once()
        self.assertEqual(result.verified_version, '1.7.3')

    def test_transfer_disconnect_never_restarts_erase_or_write(self):
        self.program.side_effect = TransportError('disconnected during erase/write')
        with self.assertRaises(TransportError):
            sdk.update_serial('mock.hex', port='/dev/mock', baudrate=921600, wait_for_port=True)
        self.program.assert_called_once()
        self.catcher.assert_called_once()
        self.device.close.assert_called_once()

    def test_recovery_timeout_does_not_start_another_wait(self):
        self.probe.side_effect = None
        self.probe.return_value = None
        self.catcher.side_effect = ResponseTimeout('expired')
        with patch.object(sdk, '_running_application', return_value=(None, None)):
            with self.assertRaises(ResponseTimeout):
                sdk.update_serial('mock.hex', port='/dev/mock', baudrate=921600, wait_for_port=True)
        self.catcher.assert_called_once()
        self.program.assert_not_called()

    def test_normal_waiting_bootloader_still_updates(self):
        self.probe.side_effect = None
        self.probe.return_value = self.device, Mock()
        sdk.update_serial('mock.hex', port='/dev/mock', baudrate=921600, wait_for_port=True)
        self.catcher.assert_not_called()
        self.program.assert_called_once()

    def test_zero_wait_does_not_poll_missing_port(self):
        self.catcher.side_effect = ResponseTimeout('disabled')
        with self.assertRaises(ResponseTimeout):
            sdk.update_serial('mock.hex', port='/dev/mock', baudrate=921600, wait_for_port=True, power_cycle_wait=0)
        self.catcher.assert_called_once_with('/dev/mock', 0, wait_for_port=True)

    def test_helper_allows_missing_port_and_enables_sdk_wait(self):
        with patch('hipnuc._firmware_image.load_image', return_value=self.image), patch('hipnuc.SerialDevice') as serial_device, patch('hipnuc.update_serial') as updater, contextlib.redirect_stdout(io.StringIO()):
            serial_device.return_value.__enter__.side_effect = missing()
            updater.return_value.verified_version = '1.7.3'
            helper.flash(Path('mock.hex'), '/dev/mock', 921600, 'HI12S2')
        updater.assert_called_once()
        self.assertIs(updater.call_args.kwargs['wait_for_port'], True)
        self.assertEqual(updater.call_args.kwargs['power_cycle_wait'], 60.0)

    def test_helper_still_rejects_responding_different_model(self):
        with patch('hipnuc._firmware_image.load_image', return_value=self.image), patch('hipnuc.SerialDevice') as device, patch('hipnuc.update_serial') as updater:
            device.return_value.__enter__.return_value.read_info.return_value = SimpleNamespace(product_name='OTHER')
            with self.assertRaises(ValueError):
                helper.flash(Path('mock.hex'), '/dev/mock', 921600, 'HI12S2')
            updater.assert_not_called()


class PtyTests(unittest.TestCase):
    def test_delayed_stable_alias_resolves_new_serial_device(self):
        # PTYs exercise real pySerial open/read/write without accessing /dev/ttyUSB*.
        with tempfile.TemporaryDirectory(prefix='imu-port-test-') as folder:
            alias = Path(folder) / 'ttyIMU'
            master, slave = pty.openpty()
            stopped = threading.Event()
            errors = []
            def appear_and_reply():
                try:
                    time.sleep(.04)
                    alias.symlink_to(os.ttyname(slave))
                    while not stopped.is_set():
                        if select.select([master], [], [], .02)[0]:
                            if b'\x5a\xa6' in os.read(master, 4096):
                                os.write(master, PING)
                except BaseException as error:
                    errors.append(error)
            worker = threading.Thread(target=appear_and_reply)
            worker.start()
            try:
                with patch.object(sdk._Kboot, 'connect'):
                    device, _ = sdk._catch_bootloader(str(alias), 1.0, wait_for_port=True)
                self.assertEqual(device.port, str(alias))
                device.close()
            finally:
                stopped.set(); worker.join(timeout=2)
                os.close(master); os.close(slave)
            self.assertFalse(errors, errors)
            self.assertFalse(worker.is_alive())


if __name__ == '__main__':
    unittest.main()
