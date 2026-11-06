"""Download tests use a local HTTP server and mocked uname; no IMU or internet."""
import functools
import http.server
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parent


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *_args):
        pass


class DownloadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.site = tempfile.TemporaryDirectory()
        site = Path(cls.site.name)
        for name in ("imu-tool", "imu-tool-arm"):
            shutil.copyfile(ROOT / "dist" / name, site / name)
        (site / "html").mkdir()
        (site / "html" / "imu-tool").write_text("<html>not a binary</html>")
        (site / "wrong").mkdir()
        shutil.copyfile(site / "imu-tool-arm", site / "wrong" / "imu-tool")
        handler = functools.partial(QuietHandler, directory=str(site))
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.worker = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.worker.start()
        cls.base_url = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.worker.join()
        cls.site.cleanup()

    def setUp(self):
        self.workspace = tempfile.TemporaryDirectory()
        self.addCleanup(self.workspace.cleanup)
        self.work = Path(self.workspace.name)
        self.bin = self.work / "bin"
        self.bin.mkdir()
        # An isolated PATH also exercises the wget-only fallback on curl hosts.
        for name in ("mkdir", "mktemp", "rm", "od", "tr", "chmod", "mv"):
            (self.bin / name).symlink_to(shutil.which(name))
        self.destination = self.work / "output with spaces"
        self.destination.mkdir()
        self.output = self.destination / "imu-tool"
        self.output.write_bytes(b"old working program")

    def download(self, arch="x86_64", downloader="curl", suffix="", system="Linux"):
        uname = self.bin / "uname"
        uname.write_text(f'#!/bin/bash\nif [[ $1 == -s ]]; then echo {system}; else echo {arch}; fi\n')
        uname.chmod(0o755)
        if downloader:
            command = shutil.which(downloader)
            if not command:
                self.skipTest(f"{downloader} not installed")
            (self.bin / downloader).symlink_to(command)
        return subprocess.run(
            ["/bin/bash", str(ROOT / "download_imu_tool.sh"), str(self.destination)],
            env={**os.environ, "PATH": str(self.bin),
                 "IMU_DOWNLOAD_BASE_URL": self.base_url + suffix},
            capture_output=True, text=True, timeout=15)

    def assert_preserved(self, result):
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.output.read_bytes(), b"old working program")
        self.assertEqual(list(self.destination.glob(".imu-tool.*")), [])

    def test_x86_download(self):
        result = self.download()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output.read_bytes(), (ROOT / "dist/imu-tool").read_bytes())
        self.assertTrue(os.access(self.output, os.X_OK))
        self.assertEqual(list(self.destination.iterdir()), [self.output])

    def test_arm_download(self):
        result = self.download(arch="aarch64")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output.read_bytes(), (ROOT / "dist/imu-tool-arm").read_bytes())
        self.assertTrue(os.access(self.output, os.X_OK))
        self.assertEqual(list(self.destination.iterdir()), [self.output])

    def test_wget_fallback(self):
        result = self.download(arch="arm64", downloader="wget")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output.read_bytes(), (ROOT / "dist/imu-tool-arm").read_bytes())

    def test_404_preserves_previous_binary(self):
        self.assert_preserved(self.download(suffix="/missing"))

    def test_html_preserves_previous_binary(self):
        self.assert_preserved(self.download(suffix="/html"))

    def test_wrong_architecture_preserves_previous_binary(self):
        self.assert_preserved(self.download(suffix="/wrong"))

    def test_arm32_is_rejected(self):
        self.assert_preserved(self.download(arch="armv7l"))

    def test_non_linux_is_rejected(self):
        self.assert_preserved(self.download(system="Darwin"))

    def test_missing_downloader_preserves_previous_binary(self):
        self.assert_preserved(self.download(downloader=None))


if __name__ == "__main__":
    unittest.main()
