"""核心检测逻辑：抓取 -> 对比 -> 落快照/变化明细/每日汇总/发件箱。"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from ..config import Settings, get_settings
from ..models import Change, DailyStat, Notification, Run, Site, Snapshot
from ..timeutil import local_day, utcnow
from . import fetcher
from .changes import content_hash, diff_lines

logger = logging.getLogger("observer.monitor")


@dataclass
class CheckResult:
    site_id: int
    site_name: str
    ok: bool
    changed: bool
    not_modified: bool
    run_id: int
    started_at: datetime
    error: str | None = None
    text: str | None = None


def _bump_daily(
    session: Session,
    site_id: int,
    when: datetime,
    *,
    ok: bool,
    changed: bool,
    add_n: int,
    del_n: int,
    cost: float,
) -> None:
    d = local_day(when)
    row = session.get(DailyStat, {"d": d, "site_id": site_id})
    if row is None:
        row = DailyStat(
            d=d,
            site_id=site_id,
            runs=0,
            ok_runs=0,
            changes=0,
            add_n=0,
            del_n=0,
            sum_cost=0.0,
            max_cost=None,
        )
        session.add(row)
    row.runs += 1
    if ok:
        row.ok_runs += 1
        row.sum_cost = (row.sum_cost or 0.0) + cost
        row.max_cost = cost if row.max_cost is None else max(row.max_cost, cost)
    if changed:
        row.changes += 1
        row.add_n += add_n
        row.del_n += del_n


def prune_runs(session: Session, site_id: int, keep: int) -> None:
    """每个站点只保留最近 keep 条抓取记录。"""
    keep = max(1, keep)
    ids = session.scalars(
        select(Run.id)
        .where(Run.site_id == site_id)
        .order_by(Run.started_at.desc(), Run.id.desc())
        .offset(keep)
    ).all()
    if ids:
        session.execute(delete(Run).where(Run.id.in_(ids)))


def prune_snapshots(session: Session, site_id: int, keep: int) -> None:
    """每个站点只保留最近 keep 条快照；keep<=0 表示不清理。"""
    if keep <= 0:
        return
    ids = session.scalars(
        select(Snapshot.id)
        .where(Snapshot.site_id == site_id)
        .order_by(Snapshot.captured_at.desc(), Snapshot.id.desc())
        .offset(max(1, keep))
    ).all()
    if ids:
        session.execute(delete(Snapshot).where(Snapshot.id.in_(ids)))


def _queue(
    session: Session,
    site: Site,
    run: Run,
    kind: str,
    detail: str | None = None,
) -> None:
    session.add(
        Notification(
            site_id=site.id,
            run_id=run.id,
            kind=kind,
            detail=(detail or "")[:500] or None,
            status="pending",
        )
    )


def _finish_site_check(site: Site, settings: Settings, when: datetime, *, ok: bool) -> None:
    """安排下一次检查时间。

    成功时按站点检查间隔；失败时按 fail_streak 指数退避（受 failure_backoff_max_min 限制），
    避免故障站点每个 tick 都被反复重试。租约的释放由执行器 runner 负责。
    """
    base = max(1, site.interval_min or 60)
    if ok:
        minutes = base
    else:
        minutes = min(
            max(1, settings.failure_backoff_max_min),
            base * (2 ** max(0, (site.fail_streak or 1) - 1)),
        )
    site.next_check_at = when + timedelta(minutes=minutes)


def check_one(session: Session, site: Site, *, notify: bool = True) -> CheckResult:
    """检查一个站点并记录。notify=False 用于手动抓取：只更新数据、不发通知。"""
    settings = get_settings()
    # 锁住站点行：防止同一站点被并发检查时 Change.seq（max+1）互相覆盖。
    # SQLite 不支持 FOR UPDATE，但其写锁已让写事务串行化。
    session.execute(select(Site.id).where(Site.id == site.id).with_for_update())
    # 等待行锁期间可能已被其他检查更新，重新读取站点最新状态
    session.refresh(site)
    started = utcnow()
    t0 = time.perf_counter()
    prev_streak = site.fail_streak or 0
    prev_content = site.last_content
    threshold = max(1, settings.fail_alert_threshold)

    # 上次没有成功内容时不要带条件头，避免拿到 304 却没有基准
    etag = site.etag if prev_content is not None else None
    last_modified = site.last_modified if prev_content is not None else None

    try:
        info = fetcher.probe(
            site.url,
            site.selector,
            site.json_keys,
            etag=etag,
            last_modified=last_modified,
        )
    except Exception as exc:  # noqa: BLE001
        cost = time.perf_counter() - t0
        err = f"{type(exc).__name__}: {exc}"[:300]
        run = Run(
            site_id=site.id,
            started_at=started,
            ok=False,
            changed=False,
            cost=cost,
            error=err,
        )
        session.add(run)
        site.fail_streak = prev_streak + 1
        site.last_checked_at = started
        session.flush()  # 拿到 run.id 和更新后的 fail_streak
        if notify and site.fail_streak == threshold:
            _queue(session, site, run, "failure", err)
        _bump_daily(
            session,
            site.id,
            started,
            ok=False,
            changed=False,
            add_n=0,
            del_n=0,
            cost=cost,
        )
        prune_runs(session, site.id, settings.run_retention_per_site)
        _finish_site_check(site, settings, started, ok=False)
        session.commit()
        logger.info("[失败] %s: %s", site.name, err)
        return CheckResult(
            site_id=site.id,
            site_name=site.name,
            ok=False,
            changed=False,
            not_modified=False,
            run_id=run.id,
            started_at=started,
            error=err,
        )

    cost = time.perf_counter() - t0
    site.fail_streak = 0
    site.last_checked_at = started

    if info["not_modified"]:
        run = Run(
            site_id=site.id,
            started_at=started,
            ok=True,
            changed=False,
            status=304,
            chars=None,
            cost=cost,
        )
        session.add(run)
        session.flush()
        if notify and prev_streak >= threshold:
            _queue(session, site, run, "recovery", f"恢复前已连续失败 {prev_streak} 次")
        _bump_daily(
            session, site.id, started, ok=True, changed=False, add_n=0, del_n=0, cost=cost
        )
        prune_runs(session, site.id, settings.run_retention_per_site)
        _finish_site_check(site, settings, started, ok=True)
        session.commit()
        logger.info("[未变化/304] %s", site.name)
        return CheckResult(
            site_id=site.id,
            site_name=site.name,
            ok=True,
            changed=False,
            not_modified=True,
            run_id=run.id,
            started_at=started,
        )

    text = info["text"]
    changed = prev_content is None or prev_content != text
    run = Run(
        site_id=site.id,
        started_at=started,
        ok=True,
        changed=changed,
        status=info["status"],
        chars=info["chars"],
        cost=cost,
    )
    session.add(run)
    session.flush()

    if info.get("etag"):
        site.etag = info["etag"][:255]
    if info.get("last_modified"):
        site.last_modified = info["last_modified"][:255]

    if notify and prev_streak >= threshold:
        _queue(session, site, run, "recovery", f"恢复前已连续失败 {prev_streak} 次")

    add_n = del_n = 0
    if changed:
        session.add(Snapshot(site_id=site.id, content=text, captured_at=started))
        prune_snapshots(session, site.id, settings.snapshot_retention_per_site)
        seq = (
            session.scalar(
                select(func.coalesce(func.max(Change.seq), 0)).where(
                    Change.site_id == site.id
                )
            )
            or 0
        ) + 1
        if prev_content is None:
            d = {"added": [], "removed": []}
            prev_chars = None
            prev_lines = None
        else:
            d = diff_lines(prev_content, text)
            prev_chars = len(prev_content)
            prev_lines = len(prev_content.splitlines())
        add_n = len(d["added"])
        del_n = len(d["removed"])
        session.add(
            Change(
                site_id=site.id,
                seq=seq,
                ts=started,
                chars=len(text),
                prev_chars=prev_chars,
                lines=len(text.splitlines()),
                prev_lines=prev_lines,
                add_n=add_n,
                del_n=del_n,
                hash=content_hash(text),
                is_first=prev_content is None,
            )
        )
        site.last_content = text
        site.last_changed_at = started
        if notify:
            _queue(session, site, run, "change")

    _bump_daily(
        session,
        site.id,
        started,
        ok=True,
        changed=changed,
        add_n=add_n,
        del_n=del_n,
        cost=cost,
    )
    prune_runs(session, site.id, settings.run_retention_per_site)
    _finish_site_check(site, settings, started, ok=True)
    session.commit()
    logger.info("[成功] %s 变化=%s", site.name, changed)
    return CheckResult(
        site_id=site.id,
        site_name=site.name,
        ok=True,
        changed=changed,
        not_modified=False,
        run_id=run.id,
        started_at=started,
        text=text,
    )
