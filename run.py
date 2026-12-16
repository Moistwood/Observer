"""本地启动入口：python run.py

默认监听 127.0.0.1:8001（8000 常被 Docker Desktop / WSL 等程序占用）。
可在 .env 里用 HOST / PORT 覆盖。
"""
import os

import uvicorn
from dotenv import load_dotenv

load_dotenv()

if __name__ == "__main__":
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8001"))
    reload = os.environ.get("OBSERVER_RELOAD", "") == "1"
    uvicorn.run("observer.main:app", host=host, port=port, reload=reload)
