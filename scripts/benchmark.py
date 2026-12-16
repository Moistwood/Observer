"""本地压测：用可控的 mock 站点服务测量一轮到期检查的耗时与吞吐。

用法（在仓库根目录执行）：
    .venv/Scripts/python.exe scripts/benchmark.py --sites 200 --workers 4

脚本会：
- 启动本地多线程 HTTP 服务，提供 N 个带 ETag 的页面；
- 使用临时 SQLite 数据库建 N 个站点（也可用 --database-url 指定已迁移的 PostgreSQL）；
- 第一轮：全部站点首次抓取（内容变化 + 写快照/变化/运行记录）；
- 第二轮：内容未变，条件请求命中 304；
- 输出每轮耗时、吞吐、Run.cost 分位数、站点/快照/变化行数与请求统计。
"""
from __future__ import annotations

import argparse
import os
import statistics
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class _ServerState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.version = 1
        self.requests = 0
        self.not_modified = 0
        self.page_size = 2048


def _make_handler(state: _ServerState):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):  # noqa: A002 - 屏蔽访问日志
            return

        def do_GET(self):  # noqa: N802
            path = self.path.split("?", 1)[0]
            if not path.startswith("/site/"):
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            key = path.rsplit("/", 1)[-1]
            with state.lock:
                version = state.version
                state.requests += 1
            etag = f'"v{version}-{key}"'
            if self.headers.get("If-None-Match") == etag:
                with state.lock:
                    state.not_modified += 1
                self.send_response(304)
                self.send_header("ETag", etag)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = (
                f"<html><head><title>site {key}</title></head><body>"
                f"<h1>site {key} v{version}</h1><p>{'x' * state.page_size}</p></body></html>"
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("ETag", etag)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return Handler


def _reset_due(session) -> None:
    from sqlalchemy import update

    from observer.models import Site

    session.execute(
        update(Site).values(next_check_at=None, leased_by=None, leased_until=None)
    )
    session.commit()


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return ordered[idx]


def _sweep(label: str, sites: int) -> dict:
    from observer.services import runner

    started = time.perf_counter()
    summary = runner.check_all(due_only=True, dispatch=False, notify=False)
    elapsed = time.perf_counter() - started
    print(f"[{label}] {sites} 站点，{elapsed:.2f}s，{sites / elapsed:.1f} sites/s，summary={summary}")
    return {"label": label, "seconds": elapsed, "sites_per_sec": sites / elapsed, **summary}


def main() -> int:
    parser = argparse.ArgumentParser(description="Observer 到期检查压测")
    parser.add_argument("--sites", type=int, default=200)
    parser.add_argument("--workers", type=int, default=4, help="FETCH_MAX_WORKERS")
    parser.add_argument("--batch-size", type=int, default=20, help="CHECK_BATCH_SIZE")
    parser.add_argument("--database-url", default="", help="默认使用临时 SQLite")
    parser.add_argument("--no-seed", action="store_true", help="复用已有数据库时不重复建站点")
    args = parser.parse_args()

    tmpdir = tempfile.mkdtemp(prefix="observer-bench-")
    url = args.database_url or f"sqlite:///{(Path(tmpdir) / 'bench.db').as_posix()}"
    os.environ["DATABASE_URL"] = url
    os.environ["ALLOW_PRIVATE_URLS"] = "true"
    os.environ["SCHEDULER_ENABLED"] = "false"
    os.environ["SECRET_KEY"] = "benchmark-secret"
    os.environ["FETCH_MAX_WORKERS"] = str(max(1, args.workers))
    os.environ["CHECK_BATCH_SIZE"] = str(max(1, args.batch_size))

    # 延迟导入，确保环境变量先生效
    from sqlalchemy import func, select

    from observer import metrics
    from observer.config import get_settings
    from observer.db import get_session_factory, reset_engine
    from observer.migrate import run_migrations
    from observer.models import Change, Run, Site, Snapshot

    get_settings.cache_clear()
    reset_engine()
    run_migrations()

    state = _ServerState()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(state))
    server.daemon_threads = True
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    session = get_session_factory()()
    try:
        if not args.no_seed:
            for i in range(args.sites):
                session.add(
                    Site(
                        name=f"bench-site-{i}",
                        url=f"http://127.0.0.1:{port}/site/{i}",
                        interval_min=30,
                        next_check_at=None,
                    )
                )
            session.commit()
        sites = session.scalar(select(func.count()).select_from(Site)) or 0
        metrics.reset()

        # 第一轮：首次抓取（全部 changed + 写快照/变化）
        r1 = _sweep("首次抓取", sites)

        # 第二轮：内容未变，带 ETag 条件请求（期望全部 304）
        _reset_due(session)
        r2 = _sweep("条件请求(304)", sites)

        # 第三轮：内容版本变化，全部 changed
        with state.lock:
            state.version = 2
        _reset_due(session)
        r3 = _sweep("内容变化", sites)

        session.expire_all()
        costs = [
            float(c)
            for c in session.scalars(select(Run.cost).where(Run.cost.is_not(None))).all()
        ]
        rows = {
            "sites": sites,
            "runs": session.scalar(select(func.count()).select_from(Run)) or 0,
            "snapshots": session.scalar(select(func.count()).select_from(Snapshot)) or 0,
            "changes": session.scalar(select(func.count()).select_from(Change)) or 0,
        }
        print()
        print("=== 汇总 ===")
        print(f"数据库: {url}")
        print(f"并发抓取线程 FETCH_MAX_WORKERS={args.workers}，认领批次 CHECK_BATCH_SIZE={args.batch_size}")
        for r in (r1, r2, r3):
            print(
                f"- {r['label']}: {r['seconds']:.2f}s / {sites} 站点 = {r['sites_per_sec']:.1f} sites/s "
                f"(ok={r['ok']}, changed={r['changed']}, failed={r['failed']}, errors={r['errors']})"
            )
        print(
            f"单站检查耗时(全部 Run.cost): n={len(costs)}, avg={statistics.mean(costs) * 1000:.1f}ms, "
            f"p50={_percentile(costs, 50) * 1000:.1f}ms, p95={_percentile(costs, 95) * 1000:.1f}ms, "
            f"p99={_percentile(costs, 99) * 1000:.1f}ms"
        )
        print(
            f"mock 服务请求: total={state.requests}, not_modified(304)={state.not_modified}"
        )
        print(f"数据行数: {rows}")
        print()
        print("=== /metrics 摘要（Prometheus 文本） ===")
        for line in metrics.render().splitlines():
            if line.startswith(
                (
                    "observer_checks_total",
                    "observer_notifications_total",
                    "observer_http_requests_total",
                )
            ):
                print(line)
    finally:
        session.close()
        server.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
