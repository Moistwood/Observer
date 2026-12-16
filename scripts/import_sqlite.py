"""把旧版单文件 SQLite（默认 ~/.sitewatch.db）导入新后端数据库。

用法：
    python scripts/import_sqlite.py --source C:\\Users\\me\\.sitewatch.db

说明：
- 旧库时间戳都是本地时间字符串（按 DISPLAY_TZ，默认 Asia/Shanghai），导入时统一转成 UTC 存储。
- sites 重建自增 id；旧库的站点名保留为 Site.name。
- runs 逐条导入；其中 ok=1 且 notified=0 的运行会生成一条 pending 的变化通知（下次发信时发出）。
- snapshots 逐条导入后由 ETL 重算 changes；daily_stats 若旧库存在则先导入，再重算最近 90 天。
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from observer.config import get_settings
from observer.db import get_session_factory, reset_engine
from observer.migrate import run_migrations
from observer.models import DailyStat, Notification, Run, Site, Snapshot
from observer.security import ensure_admin
from observer.services import etl

DEFAULT_SOURCE = Path.home() / ".sitewatch.db"


def _parse_local(value, tz: ZoneInfo) -> datetime | None:
    """旧库的本地时间字符串 -> UTC datetime。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if not text:
            return None
        text = text.replace("T", " ")
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d"):
                try:
                    dt = datetime.strptime(text, fmt)
                    break
                except ValueError:
                    continue
            else:
                raise ValueError(f"无法解析旧库时间: {value!r}") from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt.astimezone(UTC)


def _parse_day(value) -> date:
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value).strip()[:10])


def _row_get(row: sqlite3.Row, key: str, default=None):
    try:
        return row[key]
    except (IndexError, KeyError):
        return default


def import_sqlite(source: str | Path, database_url: str | None = None) -> dict:
    """把旧 SQLite 库导入当前配置指向的新库，返回各类导入数量。"""
    if database_url:
        os.environ["DATABASE_URL"] = database_url
        get_settings.cache_clear()
        reset_engine()
    settings = get_settings()
    tz = ZoneInfo(settings.display_tz)

    source_path = Path(source).expanduser().resolve()
    if not source_path.is_file():
        raise FileNotFoundError(f"旧数据库不存在: {source_path}")

    run_migrations()
    session = get_session_factory()()
    counts = {
        "sites": 0,
        "snapshots": 0,
        "runs": 0,
        "notifications": 0,
        "daily_stats": 0,
        "changes": 0,
    }
    conn = sqlite3.connect(str(source_path))
    conn.row_factory = sqlite3.Row
    try:
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "sites" not in tables:
            raise ValueError(f"{source_path} 不是旧版 Observer 数据库（缺少 sites 表）")

        try:
            ensure_admin(session, settings)
            existing = session.scalar(select(func.count()).select_from(Site)) or 0
            if existing:
                raise RuntimeError(
                    "目标库已经有站点数据。请换一个空的 DATABASE_URL，或先清空目标库后再导入。"
                )

            name_to_id: dict[str, int] = {}
            sites_by_id: dict[int, Site] = {}
            old_sites = conn.execute("SELECT * FROM sites").fetchall()

            # 每个站点最近一次抓取时间 & 连续失败次数（按时间倒序数连续失败）
            for row in old_sites:
                name = _row_get(row, "name")
                if not name:
                    continue
                run_rows = conn.execute(
                    "SELECT ts, ok, notified FROM runs WHERE sn=? ORDER BY ts DESC, rowid DESC",
                    (name,),
                ).fetchall()
                last_checked = None
                last_notified = None
                for rr in run_rows:
                    ts = _parse_local(rr["ts"], tz)
                    if last_checked is None:
                        last_checked = ts
                    if last_notified is None and rr["ok"] and rr["notified"] == 1:
                        last_notified = ts

                fail_streak = 0
                for rr in run_rows[:20]:
                    if rr["ok"]:
                        break
                    fail_streak += 1

                site = Site(
                    name=name,
                    url=_row_get(row, "url") or "",
                    selector=_row_get(row, "selector"),
                    json_keys=_row_get(row, "json_keys"),
                    quiet_min=int(_row_get(row, "quiet_min") or 0),
                    interval_min=settings.default_interval_min,
                    last_content=_row_get(row, "lc"),
                    last_changed_at=_parse_local(_row_get(row, "ua"), tz),
                    last_checked_at=last_checked,
                    last_notified_at=last_notified,
                    fail_streak=fail_streak,
                    etag=None,
                    last_modified=None,
                )
                session.add(site)
                session.flush()
                name_to_id[name] = site.id
                sites_by_id[site.id] = site
                counts["sites"] += 1

            # snapshots
            if "snapshots" in tables:
                snap_rows = conn.execute(
                    "SELECT sn, c, cap FROM snapshots ORDER BY rowid"
                ).fetchall()
                snap_objs = []
                latest_snap: dict[int, tuple[datetime, str]] = {}
                for sr in snap_rows:
                    sid = name_to_id.get(sr["sn"])
                    if sid is None:
                        continue
                    cap = _parse_local(sr["cap"], tz)
                    if cap is None:
                        continue
                    content = sr["c"] if sr["c"] is not None else ""
                    snap_objs.append(Snapshot(site_id=sid, content=content, captured_at=cap))
                    if sid not in latest_snap or cap >= latest_snap[sid][0]:
                        latest_snap[sid] = (cap, content)
                session.add_all(snap_objs)
                counts["snapshots"] = len(snap_objs)
                # 最新正文以最后一条快照为准（旧 lc 可能落后）
                for sid, (_, content) in latest_snap.items():
                    sites_by_id[sid].last_content = content

            # runs + 待发通知
            if "runs" in tables:
                run_rows_all = conn.execute(
                    "SELECT rowid AS _rid, * FROM runs ORDER BY ts, rowid"
                ).fetchall()
                for rr in run_rows_all:
                    sid = name_to_id.get(rr["sn"])
                    if sid is None:
                        continue
                    started = _parse_local(rr["ts"], tz)
                    if started is None:
                        continue
                    ok = bool(rr["ok"])
                    notified = rr["notified"]
                    run = Run(
                        site_id=sid,
                        started_at=started,
                        ok=ok,
                        changed=(notified in (0, 1)) if ok else False,
                        status=rr["status"],
                        chars=rr["chars"],
                        cost=rr["cost"],
                        error=rr["err"],
                    )
                    session.add(run)
                    session.flush()
                    counts["runs"] += 1
                    if ok and notified == 0:
                        session.add(
                            Notification(
                                site_id=sid,
                                run_id=run.id,
                                kind="change",
                                detail="导入自旧版数据库的未读变化",
                                status="pending",
                                created_at=started,
                            )
                        )
                        counts["notifications"] += 1

            # 旧 daily_stats（保留 90 天以前的历史；最近 90 天稍后由 ETL 重算）
            if "daily_stats" in tables:
                daily_rows = conn.execute("SELECT * FROM daily_stats").fetchall()
                for dr in daily_rows:
                    sid = name_to_id.get(dr["sn"])
                    if sid is None:
                        continue
                    try:
                        d = _parse_day(dr["d"])
                    except ValueError:
                        continue
                    if session.get(DailyStat, {"d": d, "site_id": sid}) is not None:
                        continue
                    session.add(
                        DailyStat(
                            d=d,
                            site_id=sid,
                            runs=int(dr["runs"] or 0),
                            ok_runs=int(dr["ok_runs"] or 0),
                            changes=int(dr["changes"] or 0),
                            add_n=int(dr["add_n"] or 0),
                            del_n=int(dr["del_n"] or 0),
                            sum_cost=float(dr["sum_cost"] or 0.0),
                            max_cost=dr["max_cost"],
                        )
                    )
                    counts["daily_stats"] += 1

            session.commit()
        except Exception:
            session.rollback()
            raise
    finally:
        conn.close()
        session.close()

    # 从 snapshots 重算 changes，再重算最近 90 天的 daily_stats
    session = get_session_factory()()
    try:
        counts["changes"] = etl.rebuild_changes(session)
        etl.rebuild_daily(session, days=90)
    finally:
        session.close()
    return counts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="导入旧版 Observer SQLite 数据库")
    parser.add_argument(
        "--source",
        default=str(DEFAULT_SOURCE),
        help=f"旧数据库文件路径（默认 {DEFAULT_SOURCE}）",
    )
    parser.add_argument(
        "--database-url",
        default=None,
        help="目标数据库 URL（默认用环境变量 DATABASE_URL / .env）",
    )
    args = parser.parse_args(argv)
    try:
        counts = import_sqlite(args.source, args.database_url)
    except Exception as exc:  # noqa: BLE001
        print(f"导入失败: {exc}", file=sys.stderr)
        return 1
    print(
        "导入完成：站点 {sites} 个，快照 {snapshots} 条，抓取记录 {runs} 条，"
        "待发通知 {notifications} 条，重算 changes {changes} 条，"
        "导入旧每日汇总 {daily_stats} 行".format(**counts)
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
