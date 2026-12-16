"""统计查询，只读不写。汇总口径优先走 DWS(daily_stats)。"""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from ..models import Change, DailyStat, Run, Site
from ..timeutil import ensure_utc, get_display_tz, local_day, to_local, utcnow


def overview(session: Session) -> list[dict]:
    """每个站点的总体表现：抓了几次 / 成功几次 / 成功率 / 平均耗时 / 变了多少次。"""
    rows = session.execute(
        select(
            Site.name.label("sn"),
            func.coalesce(func.sum(DailyStat.runs), 0).label("n"),
            func.coalesce(func.sum(DailyStat.ok_runs), 0).label("ok_n"),
            case(
                (func.coalesce(func.sum(DailyStat.runs), 0) == 0, None),
                else_=func.round(
                    func.sum(DailyStat.ok_runs) * 100.0 / func.sum(DailyStat.runs), 1
                ),
            ).label("rate"),
            # 存的是耗时总和，除回成功次数才是真平均；直接平均日均值会失真
            case(
                (func.coalesce(func.sum(DailyStat.ok_runs), 0) == 0, None),
                else_=func.sum(DailyStat.sum_cost) / func.sum(DailyStat.ok_runs),
            ).label("avg_cost"),
            func.coalesce(func.sum(DailyStat.changes), 0).label("changes"),
        )
        .select_from(Site)
        .outerjoin(DailyStat, DailyStat.site_id == Site.id)
        .group_by(Site.id, Site.name)
        .order_by(Site.name)
    ).all()
    return [dict(r._mapping) for r in rows]


def daily(session: Session, days: int = 7) -> list[dict]:
    """最近 N 天：每天抓了多少次、失败几次。"""
    since = local_day(utcnow()) - timedelta(days=days - 1)
    rows = session.execute(
        select(
            DailyStat.d.label("day"),
            func.sum(DailyStat.runs).label("n"),
            func.sum(DailyStat.runs - DailyStat.ok_runs).label("fail"),
            case(
                (func.sum(DailyStat.ok_runs) == 0, None),
                else_=func.sum(DailyStat.sum_cost) / func.sum(DailyStat.ok_runs),
            ).label("avg_cost"),
        )
        .where(DailyStat.d >= since)
        .group_by(DailyStat.d)
        .order_by(DailyStat.d.desc())
    ).all()
    return [dict(r._mapping) for r in rows]


def fail_hours(session: Session) -> list[dict]:
    """失败集中在一天里的哪些时段（本地时区小时）。DWS 是天的粒度，只能回原始表。"""
    h_expr = func.extract("hour", Run.started_at)
    rows = session.execute(
        select(
            h_expr.label("h"),
            func.count().label("n"),
            func.sum(case((Run.ok.is_(False), 1), else_=0)).label("fail"),
        )
        .group_by(h_expr)
        .order_by(h_expr)
    ).all()
    offset_hours = int(
        get_display_tz().utcoffset(utcnow()).total_seconds() // 3600
    )
    merged: dict[int, dict] = {}
    for h, n, fail in rows:
        if not fail:
            continue
        local_h = (int(h) + offset_hours) % 24
        b = merged.setdefault(local_h, {"h": local_h, "n": 0, "fail": 0})
        b["n"] += int(n or 0)
        b["fail"] += int(fail or 0)
    return [merged[k] for k in sorted(merged)]


def latest(session: Session) -> list[dict]:
    """每个站点最近一次抓取，没抓过的也要列出来。"""
    last_run_id = (
        select(func.max(Run.id))
        .where(Run.site_id == Site.id)
        .correlate(Site)
        .scalar_subquery()
    )
    rows = session.execute(
        select(
            Site.name.label("sn"),
            Run.started_at.label("ts"),
            Run.ok.label("ok"),
            Run.status.label("status"),
            Run.cost.label("cost"),
            Run.chars.label("chars"),
            Run.error.label("err"),
        )
        .select_from(Site)
        .outerjoin(Run, Run.id == last_run_id)
        .order_by(Site.name)
    ).all()
    return [dict(r._mapping) for r in rows]


def change_shape(session: Session) -> list[dict]:
    """每次变化改了多少行：判断是"小修"还是"整页换血"。"""
    moved = Change.add_n + Change.del_n
    rows = session.execute(
        select(
            Site.name.label("sn"),
            func.count().label("n"),
            func.avg(moved).label("avg_moved_raw"),
            func.max(moved).label("max_moved"),
            func.avg(func.abs(Change.chars - Change.prev_chars)).label(
                "avg_char_delta_raw"
            ),
        )
        .join(Site, Site.id == Change.site_id)
        .where(Change.is_first.is_(False))
        .group_by(Site.name)
        .order_by(func.avg(moved).desc())
    ).all()
    out = []
    for r in rows:
        d = dict(r._mapping)
        d["avg_moved"] = round(d.pop("avg_moved_raw"), 1) if d.get("avg_moved_raw") is not None else None
        d["avg_char_delta"] = (
            round(d.pop("avg_char_delta_raw")) if d.get("avg_char_delta_raw") is not None else None
        )
        out.append(d)
    return out


def local_ts(row: dict) -> dict:
    """把 latest 行里的 UTC 时间转成本地时间字符串（模板过滤器之外的程序内转换）。"""
    ts = ensure_utc(row.get("ts"))
    local = to_local(ts)
    row["ts"] = local.strftime("%Y-%m-%d %H:%M:%S") if local else None
    return row


def timeline_for_site(session: Session, site_id: int) -> list:
    from ..models import Snapshot

    return list(
        session.scalars(
            select(Snapshot)
            .where(Snapshot.site_id == site_id)
            .order_by(Snapshot.captured_at, Snapshot.id)
        ).all()
    )
