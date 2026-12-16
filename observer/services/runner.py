"""检查执行器：单站点检查、到期站点批量检查（可并发），并触发通知发送。"""
from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import get_session_factory
from ..models import Site
from ..timeutil import ensure_utc, utcnow
from .monitor import CheckResult, check_one
from .notifications import dispatch_pending

logger = logging.getLogger("observer.runner")


def check_site(site_id: int, *, notify: bool = True) -> CheckResult:
    """在独立会话里检查一个站点（供并发/定时/手动调用）。"""
    session: Session = get_session_factory()()
    try:
        site = session.get(Site, site_id)
        if site is None:
            raise LookupError(f"站点不存在: id={site_id}")
        return check_one(session, site, notify=notify)
    finally:
        session.close()


def _due_site_ids(session: Session) -> list[int]:
    settings = get_settings()
    now = utcnow()
    sites = session.scalars(select(Site).order_by(Site.id)).all()
    due = []
    for s in sites:
        interval = max(s.interval_min or settings.default_interval_min, 1)
        last = ensure_utc(s.last_checked_at)
        if last is None or last <= now - timedelta(minutes=interval):
            due.append(s.id)
    return due


def check_all(
    *,
    due_only: bool = False,
    dispatch: bool = True,
    notify: bool = True,
) -> dict:
    """检查全部（或已到检查间隔的）站点，之后发送 pending 通知。"""
    settings = get_settings()
    session: Session = get_session_factory()()
    try:
        if due_only:
            site_ids = _due_site_ids(session)
        else:
            site_ids = list(session.scalars(select(Site.id).order_by(Site.id)).all())
    finally:
        session.close()

    summary = {
        "checked": 0,
        "ok": 0,
        "changed": 0,
        "failed": 0,
        "errors": 0,
    }

    if site_ids:
        workers = max(1, min(max(1, settings.fetch_max_workers), len(site_ids)))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="check") as pool:
            futures = {pool.submit(check_site, sid, notify=notify): sid for sid in site_ids}
            for future in as_completed(futures):
                sid = futures[future]
                try:
                    result = future.result()
                except Exception:  # noqa: BLE001
                    summary["errors"] += 1
                    logger.exception("检查站点 id=%s 时出现异常", sid)
                    continue
                summary["checked"] += 1
                if result.ok:
                    summary["ok"] += 1
                else:
                    summary["failed"] += 1
                if result.changed:
                    summary["changed"] += 1

    if dispatch:
        summary["notify"] = dispatch_pending()
    return summary
