"""通知发件箱：把 pending 通知合并成一封摘要邮件发出。"""
from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import get_session_factory
from ..models import Notification, Site
from ..timeutil import ensure_utc, to_local, utcnow
from . import notify

logger = logging.getLogger("observer.notifications")


def _format_local(dt: datetime | None) -> str:
    local = to_local(dt)
    return local.strftime("%Y-%m-%d %H:%M:%S") if local else ""


def _in_quiet(site: Site, now: datetime) -> bool:
    """静默期内不重复发变化通知。quiet_min=0 表示不节流。"""
    q = site.quiet_min or 0
    if q <= 0:
        return False
    last = ensure_utc(site.last_notified_at)
    if last is None:
        return False
    return (now - last).total_seconds() < q * 60


def compose_digest(items: list[tuple[Notification, Site]]) -> tuple[str, str]:
    changes = [(n, s) for n, s in items if n.kind == "change"]
    failures = [(n, s) for n, s in items if n.kind == "failure"]
    recoveries = [(n, s) for n, s in items if n.kind == "recovery"]

    lines: list[str] = []
    if changes:
        lines.append(f"本次检查 {len(changes)} 个站点有变化：\n")
        for i, (n, s) in enumerate(changes, 1):
            lines.append(f"{i}. {s.name}")
            lines.append(f"   {s.url}")
            lines.append(f"   {_format_local(n.created_at)}\n")
    if failures:
        lines.append(f"另有 {len(failures)} 个站点抓取失败：\n")
        for n, s in failures:
            lines.append(f"  {s.name}  连续失败 {s.fail_streak} 次")
            lines.append(f"   {n.detail or '未知错误'}")
            lines.append(f"   {s.url}\n")
    if recoveries:
        lines.append(f"{len(recoveries)} 个站点已恢复抓取：\n")
        for n, s in recoveries:
            lines.append(f"  {s.name}")
            if n.detail:
                lines.append(f"   {n.detail}")
            lines.append(f"   {s.url}\n")

    if changes:
        subject = f"Observer: {len(changes)} 个站点有变化"
    elif failures:
        subject = "Observer: 有站点抓取失败"
    else:
        subject = "Observer: 站点已恢复"
    return "\n".join(lines).rstrip(), subject


def dispatch_pending() -> dict:
    """取最早的若干条 pending 通知，合并成一封邮件发送；失败的留待下次重试。"""
    settings = get_settings()
    session: Session = get_session_factory()()
    try:
        pending = session.scalars(
            select(Notification)
            .where(Notification.status == "pending")
            .order_by(Notification.created_at, Notification.id)
            .limit(max(1, settings.pending_notification_limit))
        ).all()
        if not pending:
            return {"sent": 0, "skipped": 0, "failed": 0}

        now = utcnow()
        sendable: list[tuple[Notification, Site]] = []
        skipped = 0
        for n in pending:
            site = session.get(Site, n.site_id)
            if site is None:
                n.status = "skipped"
                n.sent_at = now
                skipped += 1
                continue
            if n.kind == "change" and _in_quiet(site, now):
                n.status = "skipped"
                n.sent_at = now
                n.error = "静默期内跳过"
                skipped += 1
                continue
            sendable.append((n, site))

        if not sendable:
            session.commit()
            return {"sent": 0, "skipped": skipped, "failed": 0}

        message, subject = compose_digest(sendable)
        ok, err = notify.send(message, subject=subject)
        if ok:
            for n, site in sendable:
                n.status = "sent"
                n.sent_at = now
                n.error = None
                if n.kind == "change":
                    site.last_notified_at = now
            session.commit()
            logger.info("通知已发送: %s（%d 条）", subject, len(sendable))
            return {"sent": len(sendable), "skipped": skipped, "failed": 0}

        for n, _ in sendable:
            n.error = (err or "发送失败")[:300]
        session.commit()
        logger.warning("通知发送失败，保留在队列: %s", err)
        return {"sent": 0, "skipped": skipped, "failed": len(sendable)}
    finally:
        session.close()
