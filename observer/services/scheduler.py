"""APScheduler 调度：每分钟检查到期站点，每天凌晨做一次全量 ETL 与清理。"""
from __future__ import annotations

import logging
from datetime import timedelta

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from sqlalchemy import select

from ..config import get_settings
from ..db import get_session_factory
from ..models import Site
from ..timeutil import utcnow
from . import etl, runner
from .monitor import prune_runs

logger = logging.getLogger("observer.scheduler")


def job_tick() -> None:
    """检查到期的站点并发送待发通知。"""
    try:
        summary = runner.check_all(due_only=True, dispatch=True)
        if summary["checked"] or summary.get("notify", {}).get("sent"):
            logger.info("定时检查完成: %s", summary)
    except Exception:  # noqa: BLE001
        logger.exception("定时检查任务失败")


def job_maintenance() -> None:
    """每天全量重算最近 90 天的 changes / daily_stats，并清理过老的 runs。"""
    settings = get_settings()
    session = get_session_factory()()
    try:
        etl.run(session, days=90)
        for site_id in session.scalars(select(Site.id)).all():
            prune_runs(session, site_id, settings.run_retention_per_site)
        session.commit()
        logger.info("每日维护完成")
    except Exception:  # noqa: BLE001
        session.rollback()
        logger.exception("每日维护任务失败")
    finally:
        session.close()


class Scheduler:
    def __init__(self) -> None:
        self._scheduler = BackgroundScheduler(timezone="UTC")

    @property
    def running(self) -> bool:
        return self._scheduler.running

    def start(self) -> None:
        settings = get_settings()
        if self._scheduler.running:
            return
        tick = max(10, settings.scheduler_tick_seconds)
        self._scheduler.add_job(
            job_tick,
            trigger=IntervalTrigger(seconds=tick, timezone="UTC"),
            id="check-due",
            max_instances=1,
            coalesce=True,
            next_run_time=utcnow() + timedelta(seconds=5),
        )
        self._scheduler.add_job(
            job_maintenance,
            trigger=CronTrigger(hour=3, minute=30, timezone="UTC"),
            id="nightly-maintenance",
            max_instances=1,
            coalesce=True,
        )
        self._scheduler.start()
        logger.info("调度器已启动: tick=%ss, 夜间维护=03:30 UTC", tick)

    def shutdown(self) -> None:
        if self._scheduler.running:
            self._scheduler.shutdown(wait=False)
            logger.info("调度器已停止")
