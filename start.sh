#!/bin/sh
# 后勤工作台 · 团队同步服务启动脚本（Linux / macOS）
# 用法：chmod +x start.sh && ./start.sh
# 可选：./start.sh --port 8787 --token 你的口令
# 注意：仅供局域网试用，不要映射到公网。
cd "$(dirname "$0")"
if command -v python3 >/dev/null 2>&1; then
  exec python3 server.py "$@"
elif command -v python >/dev/null 2>&1; then
  exec python server.py "$@"
else
  echo "未找到 Python 3。请先安装 Python 3，然后再运行本脚本。"
  exit 1
fi
