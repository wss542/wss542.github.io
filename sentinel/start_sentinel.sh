#!/bin/bash
# 哨兵启动器：nohup 后台常驻，日志写 sentinel.log，崩溃自动重启
cd "$(dirname "$0")"

if pgrep -f "sentinel_bot.py" >/dev/null 2>&1; then
  echo "哨兵已在运行，跳过启动。"
  exit 0
fi

nohup bash -c '
  while true; do
    python3 sentinel_bot.py >> sentinel.log 2>&1
    echo "$(date) 哨兵异常退出，5秒后重启..." >> sentinel.log
    sleep 5
  done
' >/dev/null 2>&1 &

echo "哨兵已启动（nohup 常驻）。查看日志：tail -f $(pwd)/sentinel.log"
