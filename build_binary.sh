#!/usr/bin/env bash
set -euo pipefail

project_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
compiler=${CXX:-g++}
if [[ $(uname -s) != Linux ]]; then
    echo '仅支持 Linux 串口。' >&2
    exit 1
fi
if ! command -v "$compiler" >/dev/null 2>&1; then
    echo "缺少构建编译器: $compiler（运行成品不需要编译器）" >&2
    exit 1
fi
mkdir -p "$project_dir/dist"
# Build beside the destination and rename only after success, preserving a working binary.
output=$(mktemp "$project_dir/dist/.imu-tool.XXXXXX")
trap 'rm -f -- "$output"' EXIT
"$compiler" -std=c++17 -O2 -Wall -Wextra -Wpedantic -static -pthread -s \
    "$project_dir/native/imu_tool.cpp" -o "$output"
chmod 755 "$output"
mv -f -- "$output" "$project_dir/dist/imu-tool"
echo "已生成静态单文件: $project_dir/dist/imu-tool"
