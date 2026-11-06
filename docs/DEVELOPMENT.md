# 构建与下载

## 构建

Linux 上准备 C++17 编译器和静态标准库，在仓库根目录运行：

```bash
./build_binary.sh
```

x86_64 输出 `dist/imu-tool`，ARM64 输出 `dist/imu-tool-arm`。在 x86_64 上交叉构建 ARM64，准备 `g++-aarch64-linux-gnu` 后运行：

```bash
./build_binary.sh arm64
```

程序是静态单文件，目标设备无需安装编译器或运行库。

## 下载站

将 `dist/imu-tool`、`dist/imu-tool-arm` 和 `download_imu_tool.sh` 上传到 `ELF3/bxi_imu_config`，保留文件名。用户运行：

```bash
bash download_imu_tool.sh
./imu-tool
```

脚本按 Linux 架构选择版本，统一保存为 `imu-tool`。需要 Bash 及 `curl` 或 `wget`。
