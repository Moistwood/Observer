"""ODS(snapshots) -> DWD(changes) -> DWS(daily_stats)。

原则：snapshots 是唯一真相源，下面两层随时可以从它重算出来，所以重算必须幂等。
"""
from __future__ import annotations

import logging
from datetime import UTC, date, datetime, time, timedelta

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from ..models import Change, DailyStat, Run, Snapshot
from ..timeutil import get_display_tz, local_day, utcnow
from .changes import content_hash, diff_lines

logger = logging.getLogger("observer.etl")


def rebuild_changes(session: Session, site_id: int | None = None) -> int:
    """全量重建 DWD：每个站点的快照按时间排好，相邻两条比一次。"""
    stmt = select(Snapshot).order_by(
        Snapshot.site_id, Snapshot.captured_at, Snapshot.id
    )
    if site_id is not None:
        stmt = stmt.where(Snapshot.site_id == site_id)
    rows = session.scalars(stmt).all()

    if site_id is not None:
        session.execute(delete(Change).where(Change.site_id == site_id))
    else:
        session.execute(delete(Change))

    out: list[Change] = []
    prev_site = None
    prev_text: str | None = None
    seq = 0

    for snap in rows:
        if snap.site_id != prev_site:  # 换站点了，重新起头
            prev_site = snap.site_id
            prev_text = None
            seq = 0
        seq += 1
        text = snap.content or ""
        cur_lines = len(text.splitlines())
        if prev_text is None:
            # 第一次抓到的内容不算"变化"，只是个基准
            out.append(
                Change(
                    site_id=snap.site_id,
                    seq=seq,
                    ts=snap.captured_at,
                    chars=len(text),
                    prev_chars=None,
                    lines=cur_lines,
                    prev_lines=None,
                    add_n=0,
                    del_n=0,
                    hash=content_hash(text),
                    is_first=True,
                )
            )
        else:
            d = diff_lines(prev_text, text)
            out.append(
                Change(
                    site_id=snap.site_id,
                    seq=seq,
                    ts=snap.captured_at,
                    chars=len(text),
                    prev_chars=len(prev_text),
                    lines=cur_lines,
                    prev_lines=len(prev_text.splitlines()),
                    add_n=len(d["added"]),
                    del_n=len(d["removed"]),
                    hash=content_hash(text),
                    is_first=False,
                )
            )
        prev_text = text

    session.add_all(out)
    session.commit()
    logger.info("rebuild_changes 完成: %d 条", len(out))
    return len(out)


def rebuild_daily(session: Session, days: int = 90) -> int:
    """重算最近 N 天（含今天）的 DWS。来源表各聚合一次，再按 (日期, 站点) 合并。"""
    tz = get_display_tz()
    today = local_day(utcnow())
    since_day: date = today - timedelta(days=days)
    since_utc = datetime.combine(since_day, time.min, tzinfo=tz).astimezone(UTC)

    bucket: dict[tuple[date, int], dict] = {}

    def get_bucket(d, sid):
        return bucket.setdefault(
            (d, sid),
            {
                "runs": 0,
                "ok_runs": 0,
                "changes": 0,
                "add_n": 0,
                "del_n": 0,
                "sum_cost": 0.0,
                "max_cost": None,
            },
        )

    run_rows = session.execute(
        select(Run.site_id, Run.started_at, Run.ok, Run.cost).where(
            Run.started_at >= since_utc
        )
    )
    for site_id, started_at, ok, cost in run_rows:
        b = get_bucket(local_day(started_at), site_id)
        b["runs"] += 1
        if ok:
            b["ok_runs"] += 1
            c = cost or 0.0
            b["sum_cost"] += c
            b["max_cost"] = c if b["max_cost"] is None else max(b["max_cost"], c)

    change_rows = session.execute(
        select(Change.site_id, Change.ts, Change.add_n, Change.del_n).where(
            Change.ts >= since_utc, Change.is_first.is_(False)
        )
    )
    for site_id, ts, add_n, del_n in change_rows:
        b = get_bucket(local_day(ts), site_id)
        b["changes"] += 1
        b["add_n"] += add_n or 0
        b["del_n"] += del_n or 0

    session.execute(delete(DailyStat).where(DailyStat.d >= since_day))
    for (d, sid), v in bucket.items():
        session.add(
            DailyStat(
                d=d,
                site_id=sid,
                runs=v["runs"],
                ok_runs=v["ok_runs"],
                changes=v["changes"],
                add_n=v["add_n"],
                del_n=v["del_n"],
                sum_cost=round(v["sum_cost"], 6),
                max_cost=v["max_cost"],
            )
        )
    session.commit()
    logger.info("rebuild_daily 完成: %d 行", len(bucket))
    return len(bucket)


def run(session: Session, days: int = 90) -> tuple[int, int]:
    """全量刷新两层。"""
    n_change = rebuild_changes(session)
    n_daily = rebuild_daily(session, days)
    return n_change, n_daily
