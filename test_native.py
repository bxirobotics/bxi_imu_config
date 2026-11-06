"""Native binary integration tests using only the Python standard library and PTYs."""
import os
import fcntl
from pathlib import Path
import pty
import select
import signal
import struct
import subprocess
import threading
import time
import tty
import unittest
from binascii import crc_hqx

BINARY = Path(__file__).parent / "dist/imu-tool"


def packet(cls, op, payload):
    body = bytes([cls]) + struct.pack("<H", (len(payload) << 3) | op) + payload
    return b"YS" + body + ck(body)


def ck(body):
    a = b = 0
    for byte in body:
        a = (a + byte) & 255
        b = (b + a) & 255
    return bytes([a, b])


class Fake:
    def __init__(self, brand="Yesense", gyro=True, tilted=False, fail_write=False, silent=False, desired_baud=None, bad_baud=False, zero_reply=b"\x00", noisy=False, hip_status=0, post_zero_moving=False, reset_effective=True):
        self.brand, self.gyro, self.tilted, self.fail_write = brand, gyro, tilted, fail_write
        self.silent = silent
        self.desired_baud, self.bad_baud = desired_baud, bad_baud
        self.zero_reply = zero_reply
        self.noisy, self.hip_status, self.post_zero_moving = noisy, hip_status, post_zero_moving
        self.reset_effective = reset_effective
        self.samples = 0
        self.master, self.slave = pty.openpty()
        tty.setraw(self.slave)
        os.set_blocking(self.master, False)
        self.path = os.ttyname(self.slave)
        self.commands = []
        self.baud, self.rate, self.zeroed, self.enabled = (3 if brand == "Yesense" or desired_baud == 115200 else 5), 8, False, True
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.loop)
        self.thread.start()

    def close(self):
        self.stop.set()
        self.thread.join(2)
        for attr in ("master", "slave"):
            fd = getattr(self, attr)
            if fd >= 0:
                os.close(fd)
                setattr(self, attr, -1)

    def send(self, data):
        try:
            os.write(self.master, data)
        except BlockingIOError:
            pass

    def output(self):
        self.samples += 1
        roll = 0 if self.zeroed else (10 if self.tilted else 1.3)
        pitch = 0 if self.zeroed else -0.85
        gyro = (1.66 if self.samples % 20 == 0 else (.5 if self.samples % 2 else -.5)) if self.noisy else .01
        if self.zeroed and self.post_zero_moving:
            gyro = 2.0
        if self.brand == "Yesense":
            payload = b"\x40\x0c" + struct.pack("<iii", int(pitch * 1e6), int(roll * 1e6), 0)
            if self.gyro:
                payload += b"\x20\x0c" + struct.pack("<iii", 10000, int(gyro * 1e6), 10000)
            body = b"\x34\x12" + bytes([len(payload)]) + payload
            return b"YS" + body + ck(body)
        payload = bytearray(76)
        payload[0] = 0x91
        struct.pack_into("<H", payload, 1, self.hip_status)
        struct.pack_into("<3f", payload, 24, 0.01, gyro, 0.01)
        struct.pack_into("<3f", payload, 48, roll, pitch, 0)
        # A fake ACK inside valid binary telemetry must not acknowledge a command.
        payload[36:42] = b"\nOK\r\nX"
        header = b"\x5a\xa5\x4c\x00"
        return header + struct.pack("<H", crc_hqx(payload, crc_hqx(header, 0))) + payload

    def loop(self):
        pending = bytearray(b"garbage" if self.brand == "HiPNUC" else b"")
        while not self.stop.is_set():
            ready, _, _ = select.select([self.master], [], [], .005)
            if ready:
                try:
                    pending.extend(os.read(self.master, 4096))
                except BlockingIOError:
                    pass
            host_baud = struct.unpack_from("I", fcntl.ioctl(self.slave, 0x802c542a, bytes(44)), 40)[0]
            if self.silent or (self.desired_baud is not None and host_baud != self.desired_baud):
                pending[:] = b"garbage" if self.brand == "HiPNUC" else b""
                continue
            if self.brand == "Yesense":
                while len(pending) >= 7:
                    if pending[:2] != b"YS":
                        del pending[0]
                        continue
                    word = int.from_bytes(pending[3:5], "little")
                    n = (word >> 3) + 7
                    if len(pending) < n:
                        break
                    frame = bytes(pending[:n])
                    del pending[:n]
                    cls, op, data = frame[2], word & 7, frame[5:-2]
                    if ck(frame[2:-2]) != frame[-2:]:
                        continue
                    self.commands.append((cls, op, data))
                    if cls == 0:
                        model = b"YIS-TEST"
                        reply = packet(0, 0, data[:1] + bytes([len(model)]) + model)
                        # Reproduce the exact old bug: telemetry before a fragmented reply.
                        self.send(self.output() + reply[:1])
                        time.sleep(.002)
                        self.send(reply[1:])
                    elif op and self.fail_write:
                        self.send(packet(cls, op, b"\xff"))
                    elif cls == 2 and op:
                        self.baud = data[0]
                    elif cls == 3:
                        if op:
                            self.rate = data[0]
                        self.send(packet(cls, op, b"\x00" if op else bytes([self.rate])))
                    elif cls == 2:
                        self.send(packet(cls, op, bytes([0 if self.bad_baud else self.baud])))
                    elif cls == 5:
                        self.zeroed = self.zero_reply == b"\x00" and self.reset_effective
                        self.send(packet(cls, op, self.zero_reply))
            else:
                while b"\n" in pending:
                    line, _, remaining = pending.partition(b"\n")
                    pending = bytearray(remaining)
                    command = line.strip().decode("ascii", "replace")
                    self.commands.append(command)
                    if command == "LOG VERSION":
                        self.send(self.output() + b"PNAME=HI-TEST\r\nOK\r\n")
                    elif command == "LOG COMCONFIG":
                        baud = {3: 115200, 5: 921600}[self.baud]
                        self.send(f"BAUD={baud}\r\nMSG=HI91, ONTIME=2\r\nOK\r\n".encode())
                    elif command == "SERIALCONFIG 921600":
                        self.baud = 5
                        if self.desired_baud is not None:
                            self.desired_baud = 921600
                        self.send(b"OK\r\n")
                    elif command.startswith("CONFIG ATT RST"):
                        self.zeroed = not command.endswith("5") and self.reset_effective
                        self.send(b"OK\r\n")
                    elif command == "LOG DISABLE":
                        self.enabled = False
                        self.send(b"OK\r\n")
                    elif command == "LOG ENABLE":
                        self.enabled = True
                        self.send(b"OK\r\n")
                    elif command != "NO_REPLY":
                        self.send(b"OK\r\n")
            if self.enabled:
                self.send(self.output())


class NativeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = BINARY.parent.parent
        cls.driver = root / ".build/test_scan"
        cls.driver.parent.mkdir(exist_ok=True)
        subprocess.run(["c++", "-std=c++17", "-O0", "-pthread", str(root / "native/test_protocol.cpp"), "-o", str(cls.driver)], check=True, capture_output=True)

    def run_fake(self, *args, **kw):
        fake = Fake(**kw)
        self.addCleanup(fake.close)
        result = subprocess.run([BINARY, "-p", fake.path, *args], capture_output=True, text=True, timeout=12)
        return result, fake

    def test_detect_mixed_stream_and_dry_run(self):
        result, fake = self.run_fake("configure", "--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("model=YIS-TEST", result.stdout)
        self.assertIn("设备波特率=115200 连接波特率=921600", result.stdout)
        self.assertIn("波特率", result.stdout)
        self.assertNotIn("\x1b[", result.stdout)
        self.assertTrue(all(op == 0 for _, op, _ in fake.commands))

    def test_configure_readback_after_reopen(self):
        result, fake = self.run_fake("configure")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((fake.baud, fake.rate), (5, 9))
        self.assertEqual(sum(cls == 2 and op == 0 for cls, op, _ in fake.commands), 3)

    def test_zero_no_save(self):
        result, fake = self.run_fake("zero", "--yes", "--window", ".05", "--no-save")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn((5, 1, bytes.fromhex("11 04 00 00 00 00")), fake.commands)

    def test_zero_error_reports_reply_without_retry(self):
        for reply, reason in ((b"\xff", "设备返回 0xFF"), (b"\x11\x01\x00", "应答格式异常"), (b"", "<空>")):
            with self.subTest(reply=reply):
                result, fake = self.run_fake("zero", "--yes", "--window", ".05", zero_reply=reply)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(reason, result.stderr)
                self.assertIn("class=0x05; 操作=Flash; 请求数据=11 04 00 00 00 00", result.stderr)
                self.assertIn("应答数据=" + (reply.hex(" ") if reply else "<空>"), result.stderr)
                self.assertEqual(sum(cls == 5 for cls, _, _ in fake.commands), 1)
                self.assertNotIn("校零通过", result.stdout)

    def test_missing_gyro_or_tilt_refuses_zero(self):
        for kw in ({"gyro": False}, {"tilted": True}):
            with self.subTest(**kw):
                result, fake = self.run_fake("zero", "--yes", "--window", ".05", **kw)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(any(cls == 5 for cls, _, _ in fake.commands))

    def test_confirmation_recheck_reports_changed_pose_and_refuses_write(self):
        fake = Fake()
        self.addCleanup(fake.close)
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        process = subprocess.Popen([BINARY, "-p", fake.path, "zero", "--window", ".05"],
                                   stdin=slave, stdout=slave, stderr=slave)
        self.addCleanup(lambda: process.poll() is None and process.kill())
        output = bytearray()
        answered = False
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            ready, _, _ = select.select([master], [], [], .1)
            if ready:
                output.extend(os.read(master, 4096))
                if not answered and "输入 yes 继续:".encode() in output:
                    fake.tilted = True
                    os.write(master, b"yes\n")
                    answered = True
            elif process.poll() is not None:
                break
        self.assertTrue(answered, output)
        self.assertNotEqual(process.wait(timeout=1), 0)
        text = output.decode()
        self.assertIn("当前姿态: roll=1.30", text)
        self.assertIn("写入前复查: roll=10.00", text)
        self.assertIn("mode 3 要求", text)
        self.assertFalse(any(cls == 5 for cls, _, _ in fake.commands))

    def test_setup_does_not_zero_after_config_error(self):
        result, fake = self.run_fake("setup", "--yes", "--window", ".05", fail_write=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(any(cls == 5 for cls, _, _ in fake.commands))

    def test_hipnuc_configure(self):
        result, fake = self.run_fake("configure", brand="HiPNUC")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("REBOOT", fake.commands)
        self.assertIn("LOG HI91 ONTIME 0.002", fake.commands)
        self.assertTrue(fake.enabled)

    def test_hipnuc_zero_and_verify(self):
        result, fake = self.run_fake("zero", "--yes", "--window", ".05", brand="HiPNUC")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("SAVECONFIG", fake.commands)
        result = subprocess.run([BINARY, "-p", fake.path, "verify", "--window", ".05"], capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("CONFIG ATT RST 5", fake.commands)
        self.assertIn("CONFIG ATT RST 3", fake.commands)

    def test_noisy_static_window_accepts_peaks_above_limit(self):
        for brand in ("Yesense", "HiPNUC"):
            with self.subTest(brand=brand):
                result, fake = self.run_fake("zero", "--yes", "--window", ".2", "--no-save", brand=brand, noisy=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("峰值=1.66", result.stdout)
                self.assertTrue(fake.zeroed)

    def test_hipnuc_unconverged_or_saturated_refuses_write(self):
        for status, message in ((0x80, "ATT_CONV"), (0x20, "量程饱和"), (0x40, "量程饱和")):
            with self.subTest(status=status):
                result, fake = self.run_fake("zero", "--yes", "--window", ".05", brand="HiPNUC", hip_status=status)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)
                self.assertFalse(any(c.startswith("CONFIG ATT RST") for c in fake.commands))

    def test_hipnuc_heading_reset_is_temporary(self):
        result, fake = self.run_fake("zero", "--mode", "1", "--yes", "--window", ".05", brand="HiPNUC")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("CONFIG ATT RST 1", fake.commands)
        self.assertNotIn("SAVECONFIG", fake.commands)
        self.assertIn("重启失效", result.stdout)
        self.assertNotIn("已保存 Flash", result.stdout)

    def test_movement_after_reset_prevents_flash_save(self):
        result, fake = self.run_fake("zero", "--yes", "--window", ".05", brand="HiPNUC", post_zero_moving=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("校零后校验未通过", result.stderr)
        self.assertIn("角速度 RMS", result.stderr)
        self.assertNotIn("SAVECONFIG", fake.commands)

    def test_ack_without_pose_change_is_not_success(self):
        for brand in ("Yesense", "HiPNUC"):
            with self.subTest(brand=brand):
                result, fake = self.run_fake("zero", "--yes", "--window", ".05", brand=brand, reset_effective=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("0.05° 容差", result.stderr)
                self.assertNotIn("校零通过", result.stdout)
                if brand == "HiPNUC":
                    self.assertNotIn("SAVECONFIG", fake.commands)
                else:
                    self.assertIn("设备已执行 Flash 操作", result.stderr)

    def test_view_and_invalid_options(self):
        result, _ = self.run_fake("view", "--duration", ".1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("结束:", result.stdout)
        result = subprocess.run([BINARY, "zero", "--window", "nan"], capture_output=True)
        self.assertNotEqual(result.returncode, 0)

    def test_final_table_even_on_terminal(self):
        fake = Fake()
        self.addCleanup(fake.close)
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        process = subprocess.Popen([BINARY, "-p", fake.path, "configure", "--dry-run"], stdout=slave, stderr=subprocess.PIPE)
        self.addCleanup(lambda: process.poll() is None and process.kill())
        output = bytearray()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            ready, _, _ = select.select([master], [], [], .1)
            if ready:
                output.extend(os.read(master, 8192))
            elif process.poll() is not None:
                break
        self.assertEqual(process.wait(timeout=2), 0)
        process.stderr.close()
        self.assertNotIn(b"\x1b[", output)
        self.assertIn("成功".encode(), output)
        self.assertEqual(output.count("┌────────".encode()), 1)
        self.assertNotIn("等待".encode(), output)
        self.assertNotIn("检测中".encode(), output)

    def test_scan_keeps_slower_device_and_clears_partial_command(self):
        fast = Fake()
        slow = Fake(brand="HiPNUC", desired_baud=115200)
        self.addCleanup(fast.close)
        self.addCleanup(slow.close)
        result = subprocess.run([self.driver, fast.path, slow.path], capture_output=True, text=True, timeout=8)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("共识别 2 台 IMU", result.stdout)
        self.assertIn("model=YIS-TEST", result.stdout)
        self.assertIn("model=HI-TEST", result.stdout)
        self.assertEqual(result.stdout.count("┌────────"), 2)
        self.assertEqual(slow.commands[0], "garbage")
        self.assertEqual(sum(cls == 0 for cls, _, _ in fast.commands), 1)
        self.assertEqual(slow.commands.count("LOG VERSION"), 1)

    def test_session_reuses_selected_device_after_configure(self):
        fake = Fake()
        self.addCleanup(fake.close)
        commands = f"scan -p {fake.path}\ndevices\nview --duration .05\nconfigure --dry-run\nconfigure\nconfigure --dry-run\ndevices\nquit\n"
        result = subprocess.run([BINARY], input=commands, capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(sum(cls == 0 for cls, _, _ in fake.commands), 1)
        self.assertEqual(result.stdout.count("[扫描]"), 1)
        self.assertIn(f"imu[1:{fake.path}]>", result.stdout)
        self.assertIn(f"{fake.path}  设备波特率=921600", result.stdout)

    def test_session_select_switches_all_actions_to_that_device(self):
        yes = Fake()
        hip = Fake(brand="HiPNUC")
        self.addCleanup(yes.close)
        self.addCleanup(hip.close)
        commands = "devices\nselect 2\nview --duration .05\nconfigure --dry-run\nselect 1\nzero --yes --no-save --window .05\nconfigure --dry-run\ndevices\nquit\n"
        result = subprocess.run([self.driver, "--shell", yes.path, hip.path], input=commands, capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(result.stdout.count("[扫描]"), 1)
        self.assertEqual(result.stdout.count("[设备] HiPNUC"), 2)
        self.assertEqual(result.stdout.count("[设备] Yesense"), 2)
        self.assertIn((5, 1, bytes.fromhex("11 04 00 00 00 00")), yes.commands)
        self.assertFalse(any(command.startswith(("CONFIG", "SERIALCONFIG", "SAVECONFIG")) for command in hip.commands))
        self.assertEqual(hip.commands.count("LOG VERSION"), 1)

    def test_session_invalid_selection_keeps_previous_device(self):
        yes = Fake()
        hip = Fake(brand="HiPNUC")
        self.addCleanup(yes.close)
        self.addCleanup(hip.close)
        commands = "select 1\nselect 99\nselect x\nconfigure --dry-run\nquit\n"
        result = subprocess.run([self.driver, "--shell", yes.path, hip.path], input=commands, capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stderr.count("原选择未变"), 2)
        self.assertIn("[设备] Yesense", result.stdout)
        self.assertNotIn("[设备] HiPNUC", result.stdout)

    def test_session_failed_action_does_not_switch_device(self):
        yes = Fake(fail_write=True)
        hip = Fake(brand="HiPNUC")
        self.addCleanup(yes.close)
        self.addCleanup(hip.close)
        commands = "select 1\nconfigure\nconfigure --dry-run\nquit\n"
        result = subprocess.run([self.driver, "--shell", yes.path, hip.path], input=commands, capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0)
        self.assertIn("写入失败", result.stderr)
        self.assertEqual(result.stdout.count("[设备] Yesense"), 2)
        self.assertNotIn("[设备] HiPNUC", result.stdout)
        self.assertFalse(any(command.startswith("SERIALCONFIG") for command in hip.commands))

    def test_session_explicit_rescan_refreshes_device_list(self):
        fake = Fake()
        self.addCleanup(fake.close)
        commands = f"scan -p {fake.path}\nscan -p {fake.path}\ndevices\nquit\n"
        result = subprocess.run([BINARY], input=commands, capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(sum(cls == 0 for cls, _, _ in fake.commands), 2)
        self.assertEqual(result.stdout.count("[扫描]"), 2)

    def test_disconnect_invalidates_connection_and_rescan_recovers(self):
        for during_view in (False, True):
            with self.subTest(during_view=during_view):
                fake = Fake(brand="HiPNUC")
                replacement = Fake(brand="HiPNUC")
                self.addCleanup(fake.close)
                self.addCleanup(replacement.close)
                process = subprocess.Popen([BINARY], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                self.addCleanup(lambda p=process: p.poll() is None and p.kill())

                def read_until(marker):
                    output = bytearray()
                    deadline = time.monotonic() + 5
                    while marker not in output and time.monotonic() < deadline:
                        ready, _, _ = select.select([process.stdout], [], [], .1)
                        if ready:
                            chunk = os.read(process.stdout.fileno(), 8192)
                            if not chunk:
                                break
                            output.extend(chunk)
                    self.assertIn(marker, output)
                    return output.decode()

                prompt = f"imu[1:{fake.path}]>".encode()
                process.stdin.write(f"scan -p {fake.path}\n".encode())
                process.stdin.flush()
                read_until(prompt)
                if during_view:
                    process.stdin.write(b"view\n")
                    process.stdin.flush()
                    read_until(b"0.010")
                fake.close()
                if not during_view:
                    process.stdin.write(b"view\n")
                    process.stdin.flush()
                error = read_until(prompt)
                self.assertIn("请重新 scan", error)
                if not during_view:
                    self.assertIn("清理输入失败", error)
                    self.assertIn("errno=5", error)
                commands = f"devices\nview --duration .05\nscan -p {replacement.path}\nview --duration .05\nquit\n"
                output, _ = process.communicate(commands.encode(), timeout=5)
                text = output.decode()
                self.assertEqual(process.returncode, 0, text)
                self.assertIn("[已断开，请重新 scan]", text)
                self.assertIn("设备连接已失效", text)
                self.assertIn("结束:", text)
                self.assertNotIn("清理输入失败", text)
                self.assertEqual(text.count("[扫描]"), 1)
                for device in (fake, replacement):
                    self.assertFalse(any(c.startswith(("CONFIG", "SERIALCONFIG", "SAVECONFIG")) for c in device.commands))

    def test_unknown_device_baud_is_not_inferred_from_host(self):
        result, _ = self.run_fake("configure", "--dry-run", bad_baud=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("设备波特率=未知", result.stdout)

    def test_cancel_scan(self):
        fake = Fake(silent=True)
        self.addCleanup(fake.close)
        for sig in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(signal=sig), subprocess.Popen([BINARY, "-p", fake.path, "configure", "--dry-run"], stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
                time.sleep(.1)
                process.send_signal(sig)
                out, err = process.communicate(timeout=2)
                self.assertEqual(process.returncode, 128 + sig, err)
                self.assertIn("已取消".encode(), err)
                self.assertNotIn("识别成功".encode(), out)

    def test_shell(self):
        result = subprocess.run([BINARY], input="help\nport /dev/test\nport auto\nquit\n", capture_output=True, text=True, timeout=2)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("自动扫描", result.stdout)
        self.assertIn("Tab", result.stdout)


if __name__ == "__main__":
    unittest.main()
