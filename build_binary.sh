#!/usr/bin/env bash
set -euo pipefail

project_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
if [[ $(uname -s) != Linux ]]; then
    echo '仅支持 Linux 串口。' >&2
    exit 1
fi
if (( $# > 1 )); then
    echo '用法: ./build_binary.sh [x86_64|arm64]' >&2
    exit 1
fi
arch=${1:-$(uname -m)}
case "$arch" in
    x86_64|amd64) target=x86_64; name=imu-tool; compiler=${CXX:-g++} ;;
    aarch64|arm64)
        target=aarch64; name=imu-tool-arm
        if [[ $(uname -m) == aarch64 ]]; then compiler=${CXX:-g++}
        else compiler=${CXX:-aarch64-linux-gnu-g++}; fi ;;
    *) echo "不支持的架构: $arch" >&2; exit 1 ;;
esac
if ! command -v "$compiler" >/dev/null 2>&1; then
    echo "缺少构建编译器: $compiler（运行成品不需要编译器）" >&2
    exit 1
fi
machine=$("$compiler" -dumpmachine)
if [[ "$machine" != "$target"-* ]]; then
    echo "编译器目标 $machine 与请求架构 $target 不符。" >&2
    exit 1
fi
mkdir -p "$project_dir/dist"
# Build beside the destination and rename only after success, preserving a working binary.
output=$(mktemp "$project_dir/dist/.imu-tool.XXXXXX")
trap 'rm -f -- "$output"' EXIT
"$compiler" -std=c++17 -O2 -Wall -Wextra -Wpedantic -static -pthread -s \
    "$project_dir/native/imu_tool.cpp" -o "$output"
chmod 755 "$output"
mv -fT -- "$output" "$project_dir/dist/$name"
echo "已生成静态单文件: $project_dir/dist/$name"
