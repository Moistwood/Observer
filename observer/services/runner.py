"""检查执行器：数据库租约认领到期站点、并发检查，并触发通知发送。"""
from __future__ import annotations

import logging
import os
import socket
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import timedelta

from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session

from .. import metrics
from ..config import get_settings
from ..db import get_session_factory
from ..models import Site
from ..timeutil import utcnow
from .monitor import CheckResult, check_one
from .notifications import dispatch_pending

logger = logging.getLogger("observer.runner")

_auto_worker_id: str | None = None


def worker_id() -> str:
    """当前进程的 worker 标识，用于站点租约归属与排查。"""
    global _auto_worker_id
    configured = get_settings().worker_id
    if configured:
        return configured
    if _auto_worker_id is None:
        _auto_worker_id = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:6]}"
    return _auto_worker_id


def claim_sites(
    *,
    limit: int,
    ignore_due: bool = False,
    worker: str | None = None,
    exclude_ids: set[int] | None = None,
) -> list[int]:
    """原子认领一批站点。

    条件（已到期或 next_check_at 为空）与占位在同一条 UPDATE ... RETURNING 中完成：
    - PostgreSQL 在内层 SELECT 使用 FOR UPDATE SKIP LOCKED，多个 worker 不会互相阻塞，
      也不会认领到同一行；
    - SQLite 由写锁串行化 UPDATE，效果相同。
    认领后若 worker 崩溃，leased_until 过期后其他 worker 可以重新认领。
    """
    settings = get_settings()
    now = utcnow()
    lease_until = now + timedelta(seconds=max(1, settings.site_lease_seconds))
    conditions = [or_(Site.leased_until.is_(None), Site.leased_until <= now)]
    if not ignore_due:
        conditions.append(or_(Site.next_check_at.is_(None), Site.next_check_at <= now))
    if exclude_ids:
        conditions.append(Site.id.notin_(exclude_ids))

    session: Session = get_session_factory()()
    try:
        ids_subq = (
            select(Site.id)
            .where(*conditions)
            .order_by(Site.next_check_at.asc().nullsfirst(), Site.id)
            .limit(max(1, limit))
        )
        if session.get_bind().dialect.name == "postgresql":
            ids_subq = ids_subq.with_for_update(skip_locked=True)
        stmt = (
            update(Site)
            .where(Site.id.in_(ids_subq))
            .values(leased_by=worker or worker_id(), leased_until=lease_until)
            .returning(Site.id)
        )
        claimed = list(session.scalars(stmt).all())
        session.commit()
        return claimed
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


class SiteBusyError(RuntimeError):
    """站点已被其他 worker 租约占用。"""


def claim_site(site_id: int, *, worker: str | None = None) -> bool:
    """尝试占用单个站点租约，供手动单站检查使用。返回是否认领成功。"""
    settings = get_settings()
    now = utcnow()
    lease_until = now + timedelta(seconds=max(1, settings.site_lease_seconds))
    session: Session = get_session_factory()()
    try:
        stmt = (
            update(Site)
            .where(
                Site.id == site_id,
                or_(Site.leased_until.is_(None), Site.leased_until <= now),
            )
            .values(leased_by=worker or worker_id(), leased_until=lease_until)
        )
        result = session.execute(stmt)
        session.commit()
        return result.rowcount == 1
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def release_site_lease(site_id: int, *, worker: str | None = None) -> None:
    """释放当前 worker 持有的站点租约（只清自己的租约，避免误清其他 worker 的）。"""
    session: Session = get_session_factory()()
    try:
        session.execute(
            update(Site)
            .where(Site.id == site_id, Site.leased_by == (worker or worker_id()))
            .values(leased_by=None, leased_until=None)
        )
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def check_site(
    site_id: int,
    *,
    notify: bool = True,
    already_claimed: bool = False,
) -> CheckResult:
    """在独立会话里检查一个站点（供并发/定时/手动调用）。

    already_claimed=False 时先抢占站点租约，避免与后台 worker 重复检查。
    """
    if not already_claimed:
        if not claim_site(site_id):
            session = get_session_factory()()
            try:
                exists = session.get(Site, site_id) is not None
            finally:
                session.close()
            if not exists:
                raise LookupError(f"站点不存在: id={site_id}")
            raise SiteBusyError(f"站点 id={site_id} 正在被其他任务检查，请稍后再试")
    session: Session = get_session_factory()()
    started = time.perf_counter()
    label = "error"
    try:
        site = session.get(Site, site_id)
        if site is None:
            raise LookupError(f"站点不存在: id={site_id}")
        result = check_one(session, site, notify=notify)
        label = "changed" if result.changed else ("ok" if result.ok else "failed")
        return result
    finally:
        session.close()
        release_site_lease(site_id)
        metrics.observe_check(label, time.perf_counter() - started)


def _check_batch(site_ids: list[int], *, notify: bool) -> dict:
    settings = get_settings()
    summary = {
        "checked": 0,
        "ok": 0,
        "changed": 0,
        "failed": 0,
        "errors": 0,
    }
    if not site_ids:
        return summary

    workers = max(1, min(max(1, settings.fetch_max_workers), len(site_ids)))
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="check") as pool:
        futures = {
            pool.submit(check_site, sid, notify=notify, already_claimed=True): sid
            for sid in site_ids
        }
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
    return summary


def check_all(
    *,
    due_only: bool = False,
    dispatch: bool = True,
    notify: bool = True,
) -> dict:
    """检查站点，之后发送待发通知。

    due_only=True：只处理到期且未被占用的站点（定时调度使用），按批循环认领；
    due_only=False：手动检查，忽略检查间隔，但仍跳过被其他 worker 持有租约的站点。
    """
    settings = get_settings()
    summary = {
        "checked": 0,
        "ok": 0,
        "changed": 0,
        "failed": 0,
        "errors": 0,
    }
    batch_size = max(1, settings.check_batch_size)
    # 手动全量检查（ignore_due=True）时，已检查站点租约释放后会再次满足认领条件；
    # 用 seen 排除本轮已处理的站点，确保一次调用每个站点只检查一次。
    seen: set[int] = set()
    while True:
        site_ids = claim_sites(
            limit=batch_size,
            ignore_due=not due_only,
            exclude_ids=seen,
        )
        if not site_ids:
            break
        seen.update(site_ids)
        batch = _check_batch(site_ids, notify=notify)
        for key in summary:
            summary[key] += batch[key]

    if dispatch:
        summary["notify"] = dispatch_pending()
    return summary
