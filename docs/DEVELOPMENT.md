# 开发与上传说明

## 构建

在仓库根目录执行：

```bash
./build_binary.sh
./dist/imu-tool help
file dist/imu-tool
```

需要 Linux、C++17 编译器和静态标准库。默认 `g++`，可用 `CXX` 指定编译器；缺少静态运行库时须由构建机补齐。程序部署到同架构 Linux 时只需 `dist/imu-tool`。

## 离线测试

需要 Python 3（仅标准库）、C++17 编译器和 Linux 伪终端支持，不需要真实设备。

```bash
./build_binary.sh
mkdir -p .build
c++ -std=c++17 -O1 -g -pthread native/test_protocol.cpp -o .build/test_protocol
.build/test_protocol
python3 -m unittest test_native -v
bash -n build_binary.sh
```

集成测试共 26 项，覆盖混合流、分片、配置读回、设备选择、校零检查、异常应答、断开恢复和取消。C++ 断言检查补充持续转动、短促姿态变化、欧拉角跨界和协议边界。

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

修改源码后重新运行 `./build_binary.sh` 和离线测试，再将源码与 `dist/imu-tool` 一起提交。发布的预编译程序应明确架构；当前附带 x86_64 Linux 版本。

`.gitignore` 忽略临时构建、测试日志、Python 缓存和本地环境，只保留 `dist/imu-tool` 这个分发程序。厂商资料、SDK 安装包和旧版工具未包含在此仓库中。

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
