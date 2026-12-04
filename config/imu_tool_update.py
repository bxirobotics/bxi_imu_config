"""Bootstrap and run the serial firmware update requested by imu-tool."""

import argparse
import os
from pathlib import Path
import pwd
import re
import subprocess
import sys

CONFIG = Path(__file__).resolve().parent
SDK_SOURCE = CONFIG.parent / "enviroment" / "python"
CAPABILITY = (
    "from hipnuc import SerialDevice, update_serial; "
    "from hipnuc._firmware_image import load_image"
)


def works(command):
    return subprocess.run(
        command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    ).returncode == 0


def ensure_environment():
    # When imu-tool is run under sudo for serial permissions, keep the venv
    # and package installation owned by the invoking user.
    uid = int(os.environ.get("SUDO_UID", "0")) if os.geteuid() == 0 else os.getuid()
    owner = pwd.getpwuid(uid)
    user_prefix = (
        ["sudo", "-H", "-u", owner.pw_name, "--"] if uid != os.geteuid() else []
    )
    env = Path(owner.pw_dir) / "hipnuc_venv"
    python = env / "bin" / "python"

    if not (python.is_file() and works(user_prefix + [str(python), "-B", "-c", CAPABILITY])):
        if not (SDK_SOURCE / "pyproject.toml").is_file():
            raise ValueError(f"找不到超核 SDK 源码: {SDK_SOURCE}")

        base_python = sys.executable
        if not works([base_python, "-B", "-c", "import venv, ensurepip"]):
            print("正在安装 python3.10-venv…", flush=True)
            subprocess.run(["sudo", "apt", "install", "-y", "python3.10-venv"], check=True)
            base_python = "/usr/bin/python3.10"

        if not (python.is_file() and works(user_prefix + [str(python), "-m", "pip", "--version"])):
            subprocess.run(user_prefix + [base_python, "-m", "venv", str(env)], check=True)
        print(f"正在将超核 SDK 安装到 {env}…", flush=True)
        pip = user_prefix + [str(python), "-m", "pip", "install"]
        wheels = SDK_SOURCE.parent / "wheels"
        if wheels.is_dir():
            pip += ["--no-index", "--find-links", str(wheels)]
        subprocess.run(pip + [str(SDK_SOURCE)], check=True)

        if not works(user_prefix + [str(python), "-B", "-c", CAPABILITY]):
            raise ValueError(f"超核 SDK 安装后仍无法导入: {env}")

    if Path(sys.prefix).resolve() != env.resolve():
        os.execv(python, [str(python), "-B", str(Path(__file__).resolve()), *sys.argv[1:]])


def version_key(version):
    if not version or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError(f"无法识别固件版本: {version!r}")
    return tuple(map(int, version.split(".")))


def flash(image_path, port, baudrate, model, serial):
    from hipnuc import SerialDevice, update_serial
    from hipnuc._firmware_image import load_image

    image = load_image(image_path)
    if image.debug:
        raise ValueError(f"固件使用调试校验标志: {image_path}")
    target_version = image.version
    target = version_key(target_version)
    with SerialDevice(port, baudrate, timeout=2.0) as device:
        info = device.read_info()
    if info.product_name != model or (serial and info.serial_number != serial):
        raise ValueError("串口上的设备身份与此前的选择不符，请重新 scan")

    current = version_key(info.firmware_version)
    print(f"{model} {port}: {info.firmware_version} -> {target_version} ({image_path.name})")
    if current >= target:
        print("设备已是当前版本或更新版本，跳过刷写。")
        return

    shown = -1

    def progress(written, total):
        nonlocal shown
        percent = written * 100 // total
        if percent != shown:
            shown = percent
            print(f"\r写入固件 {percent:3d}%", end="", flush=True)
        if written == total:
            print("\n等待 IMU 重启并读回版本…", flush=True)

    print("升级期间请保持 IMU 静止和供电。", flush=True)
    result = update_serial(image_path, port=port, baudrate=baudrate, progress=progress)
    print(f"已验证固件版本: {result.verified_version}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True, type=Path)
    parser.add_argument("--port", required=True)
    parser.add_argument("--baudrate", required=True, type=int)
    parser.add_argument("--model", required=True)
    parser.add_argument("--serial")
    options = parser.parse_args()

    try:
        ensure_environment()
        from hipnuc import HipnucError

        try:
            flash(
                options.image, options.port, options.baudrate,
                options.model, options.serial,
            )
        except HipnucError as error:
            print(f"固件升级失败: {error}", file=sys.stderr)
            return 1
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"固件升级失败: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n固件升级操作被中断。", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
