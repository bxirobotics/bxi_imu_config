# 开发与上传说明

## 构建

在仓库根目录执行：

```bash
./build_binary.sh
./dist/imu-tool help
file dist/imu-tool
```

需要 Linux、C++17 编译器和静态标准库。默认按本机架构构建：x86_64 输出 `dist/imu-tool`，ARM64 输出 `dist/imu-tool-arm`。部署只复制对应文件，ARM64 部署时也可重命名为 `imu-tool`。

在 x86_64 上构建 ARM64，构建机需准备 `g++-aarch64-linux-gnu`（含静态库），然后执行：

```bash
./build_binary.sh arm64
file dist/imu-tool-arm
```

可用 `CXX` 指定编译器；脚本检查 `-dumpmachine` 与请求架构一致。两个输出文件独立，编译失败保留旧文件。无需在目标机器安装编译器或交叉运行库。

## 离线测试

需要 Python 3（仅标准库）、C++17 编译器和 Linux 伪终端支持，不需要真实设备。

```bash
./build_binary.sh
mkdir -p .build
c++ -std=c++17 -O1 -g -pthread native/test_protocol.cpp -o .build/test_protocol
.build/test_protocol
python3 -m unittest test_native -v
python3 -m unittest test_download -v
bash -n build_binary.sh download_imu_tool.sh
```

集成测试共 26 项，覆盖混合流、分片、配置读回、设备选择、校零检查、异常应答、断开恢复和取消。C++ 断言检查补充持续转动、短促姿态变化、欧拉角跨界和协议边界。

下载测试另有 9 项，需要 `dist/` 中两个版本和 `curl` / `wget`；使用本地 HTTP 服务与模拟的 `uname`，不访问下载站，不执行下载文件。覆盖 x86_64、ARM64、wget 回退、404、网页、错误架构、不支持的平台及缺少下载工具；失败保留原文件。

构建机安装 QEMU user 后，可执行 ARM64 启动和协议测试：

```bash
qemu-aarch64-static dist/imu-tool-arm help
aarch64-linux-gnu-g++ -std=c++17 -O1 -static -pthread native/test_protocol.cpp -o .build/test_protocol-arm
qemu-aarch64-static .build/test_protocol-arm
```

ARM64 已通过上述模拟器验证；将测试中的程序和测试驱动经 QEMU 启动后，同组 26 项伪终端测试也全部通过。ARM 真机串口、Flash 和校零仍需现场验收。

需要检查内存或未定义行为时，可替换 C++ 测试编译命令：

```bash
c++ -std=c++17 -O1 -g -fsanitize=address,undefined -fno-omit-frame-pointer -pthread native/test_protocol.cpp -o .build/test_protocol
.build/test_protocol
```

本地已有原始 HI91 串口记录时，可离线验证静止判据：

```bash
.build/test_protocol --replay /path/to/hipnuc-recording.bin
```

回放使用 mode 2，不连接设备、不写零点。真实采样记录不随仓库分发。

## 更新预编译程序

修改源码后重新构建两个架构并执行离线测试，再将源码与两个 `dist/` 程序一起提交。

`.gitignore` 忽略临时构建、测试日志、Python 缓存和本地环境，保留 `dist/imu-tool` 和 `dist/imu-tool-arm`。厂商资料、SDK 安装包和旧版工具未包含在此仓库中。

## 下载站分发

把 `dist/imu-tool` 和 `dist/imu-tool-arm` 分别以原文件名上传至目录：

<https://download.bxirobotics.cn/ELF3/bxi_imu_config>

建议把 `download_imu_tool.sh` 一起上传。用户可先下载脚本再执行，避免下载失败时执行不完整的脚本：

```bash
curl -fL https://download.bxirobotics.cn/d/ELF3/bxi_imu_config/download_imu_tool.sh -o download_imu_tool.sh
bash download_imu_tool.sh
./imu-tool
```

脚本自动选择架构，始终保存为 `imu-tool`，默认当前目录。使用其它镜像时可设置 `IMU_DOWNLOAD_BASE_URL` 为文件直链的公共目录。文件下载后会校验 ELF64 文件头及 CPU 架构，再赋予执行权限、原子替换目标；不自动执行程序。下载站文件尚未上传时会报错并保留原程序。

## 上传到 GitHub

项目远程仓库为 [bxirobotics/bxi_imu_config](https://github.com/bxirobotics/bxi_imu_config)，主分支为 `main`。已经配置 `origin` 的本地仓库，直接提交并推送：

```bash
git status
git add .
git commit -m "Updated: 更新IMU控制工具"
git push -u origin main
```

压缩包不含 `.git`。获取远程仓库时建议先克隆，以保留已有历史：

```bash
git clone git@github.com:bxirobotics/bxi_imu_config.git
cd bxi_imu_config
```

首次发布到自己的空仓库时，可在解压目录先执行 `git init -b main`、`git remote add origin 你的仓库URL`，再执行提交和推送。直接通过 GitHub 网页上传时，上传解压后的仓库内容，无需上传本地 `.git` 目录。
