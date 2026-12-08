# IMU 控制工具

用于 Linux 的元生 Yesense / 超核 HiPNUC 串口控制终端，支持并行探测、多设备选择、参数配置、数据查看与姿态设零。

C++17 实现，提供 **x86_64 / ARM64 Linux 静态单文件**。运行无需 Python、SDK、共享运行库或网络。

## 快速开始

从下载站获取当前平台版本，统一保存为当前目录的 `imu-tool`：

```bash
bash download_imu_tool.sh
./imu-tool
```

脚本默认从 `https://download.bxirobotics.cn/d/ELF3/bxi_imu_config` 下载，只需要 Bash、常见系统命令以及 `curl` / `wget` 其中一个。可用 `bash download_imu_tool.sh ~/bin` 指定保存目录；下载成功后自动赋予执行权限，不自动运行。失败、网页响应或架构不符时保留已有程序。

| `uname -m` | 下载站文件名 | 本地保存名 |
| --- | --- | --- |
| `x86_64` / `amd64` | `imu-tool` | `imu-tool` |
| `aarch64` / `arm64` | `imu-tool-arm` | `imu-tool` |

ARM 版本为 **64 位 ARMv8-A**，适用于使用 ARM64 Linux 的 RK3588、Jetson 等设备，不支持 32 位 `armv7l`。上传到下载站时保持表中的文件名；下载站目录网页与文件直链不同，直链包含 `/d/`。

也可以直接使用仓库中的预编译文件（x86_64 示例）：

```bash
chmod +x dist/imu-tool
./dist/imu-tool
```

ARM64 运行 `chmod +x dist/imu-tool-arm && ./dist/imu-tool-arm`。

首次使用建议先扫描、选中设备，再只读查看：

```text
imu> scan

imu> devices

imu> select 1
当前设备: 1) Yesense /dev/ttyACM1

imu[1:/dev/ttyACM1]> view --duration 5

imu[1:/dev/ttyACM1]> quit
```

设备编号以当次扫描结果为准。`view` 不指定时长时持续显示，按 `Ctrl+C` 返回终端。支持 Tab 补全和上下键历史；每条指令输出后与下一条提示符之间空一行。

也可以直接执行一条命令：

```bash
# 身份和参数查询，不写配置
./dist/imu-tool configure --dry-run

# 指定端口，只读查看 5 秒
./dist/imu-tool -p /dev/ttyUSB0 view --duration 5
```

主机需要串口访问权限。出现权限错误时，先检查设备节点权限和当前用户的串口用户组；不同发行版的配置不同。

## 自行构建

需要 Linux、C++17 编译器及其静态标准库。仓库默认使用 `g++`：

```bash
chmod +x build_binary.sh
./build_binary.sh
./dist/imu-tool help
```

构建默认使用本机架构：x86_64 输出 `dist/imu-tool`，ARM64 输出 `dist/imu-tool-arm`。脚本先生成临时文件，编译成功后才替换对应架构的程序；两个版本互不覆盖。已运行的进程需要 `quit` 后重新启动才能使用新版。

在 x86_64 Linux 上交叉构建 ARM64（构建机需先准备 `g++-aarch64-linux-gnu` 及 ARM64 静态库）：

```bash
./build_binary.sh arm64
```

可通过 `CXX` 指定已有编译器，例如 `CXX=/path/to/aarch64-linux-gnu-g++ ./build_binary.sh arm64`。脚本检查编译器目标架构，避免生成错误命名的程序。

## 命令

| 命令 | 功能 |
| --- | --- |
| `scan` | 重新扫描并刷新设备列表 |
| `devices` | 查看已发现设备和当前选择 |
| `select 编号` | 选择目标设备，后续动作持续使用它 |
| `view [--duration 秒]` | 查看姿态、角速度、加速度、温度 |
| `configure --dry-run` | 只读识别并显示目标配置 |
| `configure` | 配置波特率与输出频率，保存并读回 |
| `zero` | 静止检查、姿态设零、读回检查 |
| `setup` | 配置成功后执行姿态设零 |
| `verify` | 元生只读检查；超核撤销后重新校平并保存 |
| `fireware` | 查询选中的超核 IMU 固件版本 |
| `update 固件路径` | 使用指定的镜像升级超核 IMU |
| `port [路径\|auto]` | 查看或设置默认端口 |
| `help` | 查看命令和选项 |
| `quit` / `exit` | 退出并释放连接 |

`-p` / `--port` 可显式指定端口，例如 `zero -p /dev/ttyACM1`。单台设备自动选中；多台设备需要选择编号。无效选择或动作失败不会自动切换到其它设备。

选择和连接仅保留在当前进程。设备拔插后运行 `scan`，按新列表重新选择；USB 串口编号可能变化。断开时程序释放失效连接、标记设备已断开，不自动重试配置或校零。

## 超核固件升级

通过遥控器停止机器人后，用 `scan` / `select` 选中超核。指定适用于该型号的 Intel HEX 应用固件。
必须提供一个固件路径，可使用相对于当前工作目录的路径或绝对路径。路径含空格时用引号包住。

```text
imu> firmware
imu> update config/atf402_platform_v1.7.3_261125_adf1cb13-dirty.hex
```

上例适用于盒装型号。升级前会重新发送 `LOG VERSION`，校验返回的产品型号与指定文件名的对应关系：

| 产品型号 `PNAME` | 封装 | 文件名标识 |
| --- | --- | --- |
| `HI12S2-MI1-000` | 盒装 | `atf402` |
| `CH040MP` | 贴片 | `atf415` |

文件名标识不区分大小写，只检查文件名，不使用目录名判断；支持不同版本文件。
型号未知、文件名缺少标识、标识不匹配或含有多个不同的 ATF 标识时，提示 `hex版本不匹配` 并拒绝升级。
这项检查按文件名约定工作，不能验证镜像内容的硬件适用型号；请保留厂家固件命名。

工具使用超核 SDK 校验镜像格式和 CRC。校验通过并确认目标设备后会写入指定镜像，支持重刷同版本和降级。
升级期间保持 IMU 静止和供电，工具会在重启后读回版本。

应用无应答、无法通过扫描或 `LOG VERSION` 时，可使用恢复命令：

```text
imu> boot config/atf402_platform_v1.7.3_261125_adf1cb13-dirty.hex
```

也可以从命令行直接运行，并用 `-p` 指定串口：

```bash
sudo ./dist/imu-tool boot config/atf415_1.7.1_build_Dec_29_2025.hex -p /dev/ttyIMU
```

`boot` 使用指定串口；未指定时使用本终端当前端口，否则默认 `/dev/ttyIMU`。无需先 `scan` 或 `select`。
恢复前不读取 `LOG VERSION`，不发送 `REBOOT` / `REBOOT BL`，也不做产品型号与文件名匹配；HEX 格式、CRC 和对齐检查仍保留。
USB 转串口应保持连接、串口已经存在。出现 `Power-cycle the device` 提示后，在 60 秒内让 IMU 本体断电再上电。
第一组 `5A A6` 立即发送，此后约每 20 ms 发送一次，波特率 115200。收到 CRC 正确的回复并确认 Bootloader 连接后才开始擦写。
超时或按 `Ctrl+C` 会停止等待；尚未确认连接时不会擦写。开始擦写后不自动重试失败的操作。
写入完成后重启，读取新应用的版本进行验证。恢复使用的固件需自行确认适用于目标模块。
握手与擦写复用 SDK 的协议实现；固定 20 ms 的等待循环在辅助脚本内，不修改 SDK 的 `update.py`。

升级使用启动用户的 `~/hipnuc_venv`。环境缺少 SDK 时，从 `enviroment/python/` 安装。
缺少 venv 组件时会调用 `sudo apt install -y python3.10-venv`。
可将 `setuptools`、`pyserial`、`click` 等安装依赖的 wheel 放到 `enviroment/wheels/` 供离线安装。
分发时需让二进制能在同级目录或上一级目录找到 `config/`，并将 `enviroment/` 放在 `config/` 旁边。

## 探测和配置

- 不同串口并行检测；同一串口依次尝试 `921600、115200、460800、230400、256000`。
- 每个串口命中后只结束自身探测，等待全部端口完成后显示结果。
- 每个串口只输出一张最终表格：波特率为行，品牌为列。
- 使用有效身份应答识别设备；USB 信息仅调整查询顺序。
- 分别显示设备参数波特率与主机连接波特率。USB CDC 主机端波特率不一定代表设备 UART 参数；参数读回失败显示未知。

`configure` 使用以下固定目标：

| 品牌 | 设备波特率 | 输出频率 | 保存与检查 |
| --- | ---: | ---: | --- |
| Yesense | 921600 | 200 Hz | 写 Flash，重开串口并读回 |
| HiPNUC | 921600 | 500 Hz，HI91 | 保存、重启并读回 |

## 姿态设零

`zero` 设置姿态参考，**不修改陀螺用户零偏**。先固定模块、确认安装方向和参考姿态，再执行：

```text
zero                    # 默认 mode 3，接近水平时校平
zero --mode 2           # 将当前正确参考姿态设为 roll/pitch 相对零点
zero --mode 1           # 航向复位
zero --mode 2 --no-save # 仅 RAM 操作
```

| 选项 | 默认 | 含义 |
| --- | --- | --- |
| `--mode 1\|2\|3` | `3` | 航向 / 相对零点 / 水平校平 |
| `--window 秒` | `3` | 初次采样时长 |
| `--static-limit deg/s` | `1` | 每轴角速度 RMS 门限，包含均值 |
| `--no-save` | 关闭 | 校零仅作用于 RAM |
| `--yes` | 关闭 | 跳过人工确认，仍执行检查 |

程序会在人工确认前采样、确认后再次采样，并检查设零后的实际姿态。缺少有效角速度时拒绝；窗口内每轴 gyro RMS 须不超过门限，各欧拉角最大变化范围须不超过 1°。处理 ±180° 跨界；角速度峰值仅供诊断。

超核另外检查姿态收敛和传感器饱和状态。`mode 3` 要求 roll、pitch 绝对值均小于 5°；`mode 2` 仍要求静止。元生 mode 2 / 3 发送同一条设备命令，5° 是工具端保护，不能绕过固件拒绝。

RMS 1 deg/s、姿态变化 1°、设零读回容差 0.05° 是本工具的工程阈值，**不是各厂商统一官方标准**。俯仰接近 ±90° 时欧拉角不唯一，变化范围检查可能保守拒绝。

> **设备写入：** `configure` 写配置，`setup` 执行配置和设零。`zero` 默认保存零点，但超核 mode 1 仅临时复位航向、重启失效，不写 Flash。`--no-save` 只影响校零，不阻止 setup 的配置阶段写入。超核 `verify` 会撤销校平、重新校平并写 Flash。元生默认 Flash 校零在后验检查前已执行，检查失败不能自动撤销。

## 已知限制与验证范围

- 原生超核数据解码目前支持 HI91；其它输出帧需要先配置为 HI91。
- Yesense `YIS320T-AQMI / V01.02.05` 现场对当前 Flash 姿态设零请求返回 `FF`。指令与配套旧版 ROS 示例一致，但该固件拒绝的具体原因尚未确认；工具不会自动重试。
- 真实设备已验证双品牌身份、参数查询和约 200 / 500 Hz 数据读取；Flash 写入与校零仍需真机验收。
- 构建和下载方式见[开发说明](docs/DEVELOPMENT.md)。ARM64 尚未进行真机串口验收。
- 协议帧、厂商依据及常见问题见 [协议与排错](docs/PROTOCOL.md)。

## 仓库结构

```text
.
├── README.md
├── build_binary.sh          # 静态单文件构建
├── download_imu_tool.sh     # 按当前平台下载并统一命名
├── native/imu_tool.cpp      # C++17 程序
├── dist/
│   ├── imu-tool             # x86_64 Linux 静态程序
│   └── imu-tool-arm         # ARM64 Linux 静态程序
└── docs/
    ├── DEVELOPMENT.md      # 构建与下载
    └── PROTOCOL.md         # 协议说明与已知问题
```

仓库暂未添加许可证。
