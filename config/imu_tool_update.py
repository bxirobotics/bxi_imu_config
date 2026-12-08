"""Bootstrap and run the serial firmware update requested by imu-tool."""

import argparse
import os
import re
from pathlib import Path
import pwd
import struct
import subprocess
import sys
import time

CONFIG = Path(__file__).resolve().parent
SDK_SOURCE = CONFIG.parent / "enviroment" / "python"
CAPABILITY = (
    "from hipnuc import SerialDevice, update_serial; "
    "from hipnuc._firmware_image import load_image; "
    "from hipnuc.update import _Kboot, _open_serial, _close_quietly, "
    "_ping_reply, _frame, _program, _wait_for_application, _check_started"
)


FIRMWARE_TARGETS = {
    "HI12S2-MI1-000": ("盒装", "atf402"),
    "CH040MP": ("贴片", "atf415"),
}


def check_firmware_compatibility(image_path, product_name):
    target = FIRMWARE_TARGETS.get(product_name)
    if target is None:
        raise ValueError(f"hex版本不匹配：未识别产品型号 {product_name}，无法确认固件适用封装")
    package, family = target
    filename = Path(image_path).name
    families = set(re.findall(r"(?<![a-z0-9])atf[0-9]+(?![a-z0-9])", filename.lower()))
    if families != {family}:
        raise ValueError(
            f"hex版本不匹配：{product_name}（{package}）需要文件名含 {family} 标识的固件，"
            f"指定文件为 {filename}"
        )
    return package, family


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


def progress_reporter():
    shown = -1

    def progress(written, total):
        nonlocal shown
        percent = written * 100 // total
        if percent != shown:
            shown = percent
            print(f"\r写入固件 {percent:3d}%", end="", flush=True)
        if written == total:
            print("\n等待 IMU 重启并读回版本…", flush=True)

    return progress


def recover(image_path, port):
    """No application commands before flashing; reuse SDK framing and programming."""
    import hipnuc.update as sdk
    from hipnuc import ResponseTimeout, TransportError
    from hipnuc._firmware_image import load_image

    image = load_image(image_path)
    if image.debug:
        raise ValueError(f"固件使用调试校验标志: {image_path}")
    if image.address % 4 or len(image.data) % 4:
        raise ValueError("固件起始地址和长度必须按四字节对齐")
    connection = sdk._open_serial(port, 115200)
    try:
        boot = sdk._Kboot(connection)
        print(f"Bootloader 恢复：{image_path.name}，跳过升级前的身份和型号匹配。", flush=True)
        print(
            f"Power-cycle the device: 请在 60 秒内给 IMU 断电再上电；保持 {port} 的 USB 转串口连接。\n"
            "正在以 115200 波特率、约每 20 ms 发送 5A A6 握手。", flush=True,
        )
        deadline = time.monotonic() + 60.0
        received = b""
        while time.monotonic() < deadline:
            boot.write(b"\x5a\xa6")
            time.sleep(0.02)
            try:
                received = (received + connection.read(connection.in_waiting))[-64:]
            except OSError as error:
                raise TransportError(f"Bootloader 串口读取失败: {error}") from error
            if sdk._ping_reply(received):
                # Hold the cold bootloader with a read-only property query before
                # draining adapter buffers, exactly as the SDK recovery path does.
                boot.write(sdk._frame(0xA4, bytes((7, 0, 0, 1)) + struct.pack("<I", 0x0B)))
                boot.connect(3)
                print("已确认 Bootloader 连接，开始刷写固件。", flush=True)
                break
        else:
            raise ResponseTimeout("60 秒内未收到有效 Bootloader 回复，未开始擦写固件")
        sdk._program(boot, image, progress_reporter())
    finally:
        sdk._close_quietly(connection)

    # Identity is read only after the new firmware has been written and restarted.
    restarted, _ = sdk._wait_for_application(port, 921600)
    verified = sdk._check_started(image, restarted)
    print(f"已验证固件版本: {verified or '未知'}", flush=True)


def flash(image_path, port, baudrate, model, serial):
    from hipnuc import SerialDevice, update_serial
    from hipnuc._firmware_image import load_image

    with SerialDevice(port, baudrate, timeout=2.0) as device:
        info = device.read_info()
    if info.product_name != model or (serial and info.serial_number != serial):
        raise ValueError("串口上的设备身份与此前的选择不符，请重新 scan")

    package, family = check_firmware_compatibility(image_path, info.product_name)
    image = load_image(image_path)
    if image.debug:
        raise ValueError(f"固件使用调试校验标志: {image_path}")
    print(f"兼容性检查通过：{info.product_name}（{package}）→ {family}", flush=True)

    current_version = info.firmware_version or "未知"
    target_version = image.version or "未知"
    print(f"{model} {port}: {current_version} -> {target_version} ({image_path.name})")

    progress = progress_reporter()

    print("升级期间请保持 IMU 静止和供电。", flush=True)
    result = update_serial(image_path, port=port, baudrate=baudrate, progress=progress)
    print(f"已验证固件版本: {result.verified_version}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True, type=Path)
    parser.add_argument("--port", required=True)
    parser.add_argument("--baudrate", type=int)
    parser.add_argument("--model")
    parser.add_argument("--serial")
    parser.add_argument("--boot", action="store_true", help="直接等待 Bootloader，跳过应用身份检查")
    options = parser.parse_args()
    if not options.boot and (options.baudrate is None or not options.model):
        parser.error("普通 update 必须提供 --baudrate 和 --model")

    try:
        ensure_environment()
        from hipnuc import HipnucError

        try:
            if options.boot:
                recover(options.image, options.port)
            else:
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
