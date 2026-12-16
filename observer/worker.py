"""独立调度进程：只跑定时检查与每日维护，不提供 Web。"""
from __future__ import annotations

import logging
import signal
import threading

from .config import get_settings
from .db import get_session_factory
from .migrate import run_migrations
from .security import ensure_admin
from .services.scheduler import Scheduler

logger = logging.getLogger("observer.worker")


def main() -> None:
    settings = get_settings()
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    if settings.auto_migrate:
        run_migrations()
    session = get_session_factory()()
    try:
        ensure_admin(session, settings)
    finally:
        session.close()

    scheduler = Scheduler()
    scheduler.start()
    stop = threading.Event()

    def _handle(signum, _frame):
        logger.info("收到退出信号 %s，准备停止", signum)
        stop.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _handle)
        except (ValueError, OSError):  # Windows 下部分信号不可用
            pass

    logger.info("worker 已启动，按 Ctrl+C 停止")
    try:
        while not stop.wait(1.0):
            pass
    except KeyboardInterrupt:
        pass
    finally:
        scheduler.shutdown()
        logger.info("worker 已退出")


if __name__ == "__main__":
    main()
