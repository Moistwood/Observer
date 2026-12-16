"""通知发件箱：原子认领 pending 通知，合并成一封摘要邮件发送。

状态机：pending -> sending -> sent | pending（退避重试）| dead（超过最大重试）。
发送失败的 pending 通知在 next_attempt_at 之前不会被再次认领；
worker 崩溃后遗留的 sending 记录在 notify_claim_seconds 之后可被重新认领。
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from sqlalchemy import and_, or_, select, update
from sqlalchemy.orm import Session

from .. import metrics
from ..config import Settings, get_settings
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


def _claim_batch(session: Session, settings: Settings, now: datetime, limit: int) -> list[int]:
    """原子地把一批可发送通知标记为 sending 并返回 id。

    可认领条件：
    - pending 且 next_attempt_at 为空或已到时间；
    - sending 且 claimed_at 早于 notify_claim_seconds（上一个 worker 崩溃遗留）。
    PostgreSQL 使用 FOR UPDATE SKIP LOCKED，SQLite 由写锁串行化。
    """
    stale_before = now - timedelta(seconds=max(1, settings.notify_claim_seconds))
    eligible = or_(
        and_(
            Notification.status == "pending",
            or_(
                Notification.next_attempt_at.is_(None),
                Notification.next_attempt_at <= now,
            ),
        ),
        and_(
            Notification.status == "sending",
            Notification.claimed_at.is_not(None),
            Notification.claimed_at <= stale_before,
        ),
    )
    ids_subq = (
        select(Notification.id)
        .where(eligible)
        .order_by(Notification.created_at, Notification.id)
        .limit(max(1, limit))
    )
    if session.get_bind().dialect.name == "postgresql":
        ids_subq = ids_subq.with_for_update(skip_locked=True)
    stmt = (
        update(Notification)
        .where(Notification.id.in_(ids_subq))
        .values(
            status="sending",
            claimed_at=now,
            attempts=Notification.attempts + 1,
        )
        .returning(Notification.id)
    )
    claimed = list(session.scalars(stmt).all())
    session.commit()
    return claimed


def dispatch_pending() -> dict:
    """认领并发送一批通知；失败的按退避重试，超过上限进入 dead。"""
    settings = get_settings()
    session: Session = get_session_factory()()
    try:
        now = utcnow()
        claimed_ids = _claim_batch(
            session, settings, now, max(1, settings.pending_notification_limit)
        )
        if not claimed_ids:
            return {"sent": 0, "skipped": 0, "failed": 0, "dead": 0}

        pending = list(
            session.scalars(
                select(Notification)
                .where(Notification.id.in_(claimed_ids))
                .order_by(Notification.created_at, Notification.id)
            ).all()
        )
        sendable: list[tuple[Notification, Site]] = []
        skipped = 0
        for n in pending:
            site = session.get(Site, n.site_id)
            if site is None:
                n.status = "skipped"
                n.sent_at = now
                n.next_attempt_at = None
                n.claimed_at = None
                n.error = "站点已删除"
                skipped += 1
                continue
            if n.kind == "change" and _in_quiet(site, now):
                n.status = "skipped"
                n.sent_at = now
                n.next_attempt_at = None
                n.claimed_at = None
                n.error = "静默期内跳过"
                skipped += 1
                continue
            sendable.append((n, site))

        if not sendable:
            session.commit()
            metrics.observe_notification("skipped", skipped)
            return {"sent": 0, "skipped": skipped, "failed": 0, "dead": 0}

        message, subject = compose_digest(sendable)
        ok, err = notify.send(message, subject=subject)
        if ok:
            for n, site in sendable:
                n.status = "sent"
                n.sent_at = now
                n.error = None
                n.next_attempt_at = None
                n.claimed_at = None
                if n.kind == "change":
                    site.last_notified_at = now
            session.commit()
            logger.info("通知已发送: %s（%d 条）", subject, len(sendable))
            metrics.observe_notification("sent", len(sendable))
            metrics.observe_notification("skipped", skipped)
            return {"sent": len(sendable), "skipped": skipped, "failed": 0, "dead": 0}

        max_attempts = max(1, settings.notify_max_attempts)
        base = max(1, settings.notify_retry_base_seconds)
        cap = max(1, settings.notify_retry_max_seconds)
        dead = 0
        for n, _site in sendable:
            if n.attempts >= max_attempts:
                n.status = "dead"
                n.next_attempt_at = None
                n.error = ((err or "发送失败") + "（已达最大重试次数）")[:300]
                dead += 1
            else:
                delay = min(cap, base * (2 ** max(0, n.attempts - 1)))
                n.status = "pending"
                n.next_attempt_at = now + timedelta(seconds=delay)
                n.error = (err or "发送失败")[:300]
        session.commit()
        logger.warning(
            "通知发送失败: %s（%d 条进入退避/死信，dead=%d）", err, len(sendable), dead
        )
        metrics.observe_notification("failed", len(sendable) - dead)
        metrics.observe_notification("dead", dead)
        metrics.observe_notification("skipped", skipped)
        return {"sent": 0, "skipped": skipped, "failed": len(sendable), "dead": dead}
    finally:
        session.close()
