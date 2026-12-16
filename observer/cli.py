"""命令行工具：不启动 Web 也能增删查和手动抓取。"""
from __future__ import annotations

import argparse
import sys

from sqlalchemy import delete, select

from .config import get_settings
from .db import get_session_factory
from .migrate import run_migrations
from .models import Change, DailyStat, Notification, Run, Site, Snapshot
from .security import ensure_admin
from .services import etl, fetcher, notify
from .services.monitor import check_one
from .timeutil import to_local


def _bootstrap() -> None:
    settings = get_settings()
    run_migrations()
    session = get_session_factory()()
    try:
        ensure_admin(session, settings)
    finally:
        session.close()


def _session():
    return get_session_factory()()


def cmd_add(args) -> int:
    _bootstrap()
    session = _session()
    try:
        if session.scalar(select(Site).where(Site.name == args.name)):
            print(f"站点「{args.name}」已存在", file=sys.stderr)
            return 1
        if not args.url.startswith(("http://", "https://")):
            print("网址要以 http:// 或 https:// 开头", file=sys.stderr)
            return 1
        site = Site(
            name=args.name,
            url=args.url,
            selector=args.selector or None,
            json_keys=args.json_keys or None,
            quiet_min=args.quiet or 0,
            interval_min=args.interval or get_settings().default_interval_min,
        )
        session.add(site)
        session.commit()
        print(f"已添加站点「{site.name}」id={site.id}")
        return 0
    finally:
        session.close()


def cmd_list(_args) -> int:
    _bootstrap()
    session = _session()
    try:
        sites = session.scalars(select(Site).order_by(Site.id)).all()
        if not sites:
            print("还没有站点")
            return 0
        for s in sites:
            last = to_local(s.last_checked_at)
            print(
                f"{s.id:>4}  {s.name:<24} {s.url}  quiet={s.quiet_min} interval={s.interval_min} "
                f"fails={s.fail_streak} last={last or '-'}"
            )
        return 0
    finally:
        session.close()


def cmd_check(args) -> int:
    _bootstrap()
    session = _session()
    try:
        stmt = select(Site)
        if args.name:
            stmt = stmt.where(Site.name == args.name)
        sites = session.scalars(stmt.order_by(Site.id)).all()
        if not sites:
            print("没有匹配的站点", file=sys.stderr)
            return 1
        failed = 0
        for s in sites:
            result = check_one(session, s, notify=args.notify)
            if result.ok:
                extra = "有变化" if result.changed else ("304" if result.not_modified else "无变化")
                print(f"[成功] {s.name}: {extra}, {len(result.text or '')} 字符")
            else:
                failed += 1
                print(f"[失败] {s.name}: {result.error}")
        if args.notify:
            print("通知:", notify.send("（命令行触发的检查）", settings=get_settings()))
        return 1 if failed == sites.__len__() and failed else 0
    finally:
        session.close()


def cmd_history(args) -> int:
    _bootstrap()
    session = _session()
    try:
        site = session.scalar(select(Site).where(Site.name == args.name))
        if site is None:
            print(f"站点「{args.name}」不存在", file=sys.stderr)
            return 1
        snaps = session.scalars(
            select(Snapshot)
            .where(Snapshot.site_id == site.id)
            .order_by(Snapshot.captured_at.desc(), Snapshot.id.desc())
            .limit(args.limit)
        ).all()
        for snap in snaps:
            print(f"{to_local(snap.captured_at)}  {len(snap.content)} 字符")
        return 0
    finally:
        session.close()


def cmd_preview(args) -> int:
    text = fetcher.fetch(args.url, args.selector or None, args.json_keys or None)
    print(text[: args.chars])
    return 0


def cmd_delete(args) -> int:
    _bootstrap()
    session = _session()
    try:
        site = session.scalar(select(Site).where(Site.name == args.name))
        if site is None:
            print(f"站点「{args.name}」不存在", file=sys.stderr)
            return 1
        for model in (Notification, Change, DailyStat, Run, Snapshot):
            session.execute(delete(model).where(model.site_id == site.id))
        session.delete(site)
        session.commit()
        print(f"已删除站点「{args.name}」")
        return 0
    finally:
        session.close()


def cmd_etl(args) -> int:
    _bootstrap()
    session = _session()
    try:
        n_change, n_daily = etl.run(session, days=args.days)
        print(f"重算完成: changes={n_change} 条, daily_stats={n_daily} 行")
        return 0
    finally:
        session.close()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m observer.cli", description="Observer 命令行")
    sub = p.add_subparsers(dest="command", required=True)

    a = sub.add_parser("add", help="添加站点")
    a.add_argument("--name", required=True)
    a.add_argument("--url", required=True)
    a.add_argument("--selector", default="")
    a.add_argument("--json-keys", default="")
    a.add_argument("--quiet", type=int, default=0)
    a.add_argument("--interval", type=int, default=0)
    a.set_defaults(func=cmd_add)

    ls = sub.add_parser("list", help="列出站点")
    ls.set_defaults(func=cmd_list)

    c = sub.add_parser("check", help="立即检查（全部或指定站点）")
    c.add_argument("--name", default="")
    c.add_argument("--notify", action="store_true", help="检查后立即发送一封说明邮件")
    c.set_defaults(func=cmd_check)

    h = sub.add_parser("history", help="查看最近快照")
    h.add_argument("--name", required=True)
    h.add_argument("-n", "--limit", type=int, default=10)
    h.set_defaults(func=cmd_history)

    pr = sub.add_parser("preview", help="试抓一个网址并打印结果")
    pr.add_argument("--url", required=True)
    pr.add_argument("--selector", default="")
    pr.add_argument("--json-keys", default="")
    pr.add_argument("--chars", type=int, default=2000)
    pr.set_defaults(func=cmd_preview)

    d = sub.add_parser("delete", help="删除站点及其历史")
    d.add_argument("--name", required=True)
    d.set_defaults(func=cmd_delete)

    e = sub.add_parser("etl", help="全量重算 changes / daily_stats")
    e.add_argument("--days", type=int, default=90)
    e.set_defaults(func=cmd_etl)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
