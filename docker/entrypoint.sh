#!/bin/sh
# 容器入口：web -> 启动 FastAPI；worker -> 启动定时调度进程；其他参数原样执行
set -e

if [ "$1" = "web" ]; then
    shift
    exec uvicorn observer.main:app --host 0.0.0.0 --port "${PORT:-8000}" --proxy-headers "$@"
elif [ "$1" = "worker" ]; then
    shift
    exec python -m observer.worker "$@"
elif [ "$1" = "import" ]; then
    shift
    exec python scripts/import_sqlite.py "$@"
else
    exec "$@"
fi
