from __future__ import annotations

from datetime import timedelta

import pytest
from conftest import extract_csrf

# ---------- 指标模块 ----------


def test_metrics_render_counts_histograms_and_gauges():
    from observer import metrics

    metrics.reset()
    try:
        metrics.observe_http("GET", "/sites/{site_id}", 200, 0.02)
        metrics.observe_http("GET", "/sites/{site_id}", 200, 0.3)
        metrics.observe_http("GET", "/sites/{site_id}", 500, 2.0)
        metrics.observe_check("changed", 0.05)
        metrics.observe_check("failed", 0.5)
        metrics.observe_notification("sent", 3)
        metrics.observe_notification("dead", 1)

        text = metrics.render({"observer_notifications_pending": 4.0})

        assert 'observer_http_requests_total{method="GET",route="/sites/{site_id}",status="200"} 2' in text
        assert 'observer_http_requests_total{method="GET",route="/sites/{site_id}",status="500"} 1' in text
        # 直方图：0.02s 落在 0.025 桶内，0.3s 落在 0.5 桶内，2.0s 落在 2.5 桶内
        assert 'observer_http_request_duration_seconds_bucket{method="GET",route="/sites/{site_id}",le="0.025"} 1' in text
        assert 'observer_http_request_duration_seconds_bucket{method="GET",route="/sites/{site_id}",le="0.5"} 2' in text
        assert 'observer_http_request_duration_seconds_bucket{method="GET",route="/sites/{site_id}",le="+Inf"} 3' in text
        assert 'observer_http_request_duration_seconds_count{method="GET",route="/sites/{site_id}"} 3' in text
        assert 'observer_check_duration_seconds_count{result="changed"} 1' in text
        assert 'observer_checks_total{result="failed"} 1' in text
        assert 'observer_notifications_total{result="sent"} 3' in text
        assert 'observer_notifications_total{result="dead"} 1' in text
        assert "observer_notifications_pending 4.0" in text
        assert "observer_notifications_dead 0" in text
    finally:
        metrics.reset()


# ---------- 流式抓取 ----------


class _FakeResponse:
    def __init__(self, chunks, *, status=200, headers=None, is_redirect=False):
        self._chunks = chunks
        self.status_code = status
        self.headers = headers or {}
        self.is_redirect = is_redirect
        self.closed = False
        self.encoding = "utf-8"

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.closed = True
        return False

    def iter_content(self, chunk_size=1024):
        yield from self._chunks

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def test_fetcher_streams_and_aborts_oversized_chunked_body(monkeypatch):
    from observer.services import fetcher

    # 调小上限验证：分块读取在超过上限后立即中断，且没有读取完剩余块
    monkeypatch.setattr(fetcher, "MAX_RESPONSE_BYTES", 1500)
    read_chunks = []

    class CountingResponse(_FakeResponse):
        def iter_content(self, chunk_size=1024):
            for c in self._chunks:
                read_chunks.append(c)
                yield c

    fake = CountingResponse([b"x" * 1024, b"y" * 1024, b"z" * 1024])
    monkeypatch.setattr(fetcher.requests, "get", lambda *a, **k: fake)
    with pytest.raises(fetcher.FetchError, match="超过"):
        fetcher._get("https://example.com", {}, 1, allow_private=True)
    assert len(read_chunks) == 2
    assert fake.closed

    # 未超限时分块拼接后正常返回，响应在退出 with 后关闭
    ok = CountingResponse([b"a" * 600, b"b" * 600])
    monkeypatch.setattr(fetcher.requests, "get", lambda *a, **k: ok)
    _, content = fetcher._get("https://example.com", {}, 1, allow_private=True)
    assert content == b"a" * 600 + b"b" * 600
    assert ok.closed


def test_fetcher_rejects_declared_oversized_content_length(monkeypatch):
    from observer.services import fetcher

    fake = _FakeResponse(
        [b"x" * 10],
        headers={"Content-Length": str(fetcher.MAX_RESPONSE_BYTES + 1)},
    )
    monkeypatch.setattr(fetcher.requests, "get", lambda *a, **k: fake)
    with pytest.raises(fetcher.FetchError, match="超过"):
        fetcher._get("https://example.com", {}, 1, allow_private=True)
    assert fake.closed


def test_fetcher_returns_body_and_decodes_text_without_response_content():
    from observer.services import fetcher

    class Resp:
        headers = {"Content-Type": "text/plain"}
        status_code = 200

    content = "你好，Observer".encode()
    text, matched = fetcher._parse(Resp(), content)
    assert text == "你好，Observer"
    assert matched is None


# ---------- 快照保留 ----------


def test_prune_snapshots_keeps_latest(client):
    from sqlalchemy import select

    from observer.db import get_session_factory
    from observer.models import Site, Snapshot
    from observer.services.monitor import prune_snapshots
    from observer.timeutil import utcnow

    session = get_session_factory()()
    try:
        site = Site(name="retention", url="https://example.com", interval_min=30)
        session.add(site)
        session.flush()
        now = utcnow()
        for i in range(5):
            session.add(
                Snapshot(
                    site_id=site.id,
                    content=f"v{i}",
                    captured_at=now + timedelta(seconds=i),
                )
            )
        session.flush()
        prune_snapshots(session, site.id, 2)
        session.commit()
        contents = session.scalars(
            select(Snapshot.content)
            .where(Snapshot.site_id == site.id)
            .order_by(Snapshot.captured_at)
        ).all()
        assert contents == ["v3", "v4"]

        # keep<=0 表示不清理
        prune_snapshots(session, site.id, 0)
        session.commit()
        assert (
            session.scalar(
                select(Snapshot.id).where(Snapshot.site_id == site.id).limit(1)
            )
            is not None
        )
        assert len(session.scalars(select(Snapshot.id)).all()) == 2
    finally:
        session.close()


# ---------- HTTP 指标 / 就绪探针 ----------


def test_metrics_and_readyz_endpoints(client):
    from observer import metrics

    metrics.reset()
    health = client.get("/healthz")
    assert health.status_code == 200
    ready = client.get("/readyz")
    assert ready.status_code == 200
    assert ready.json()["status"] == "ready"

    page = client.get("/metrics")
    assert page.status_code == 200
    assert page.headers["content-type"].startswith("text/plain")
    text = page.text
    assert "observer_http_requests_total" in text
    assert 'route="/healthz"' in text
    assert "observer_sites_due 0" in text
    assert "observer_notifications_dead 0" in text


def test_metrics_endpoint_records_check_and_notification(logged_in, monkeypatch):
    from observer import metrics
    from observer.services import monitor

    c, csrf = logged_in
    metrics.reset()

    def fake_probe(url, sel=None, keys=None, **kwargs):
        return {
            "status": 200,
            "content_type": "text/html",
            "chars": 5,
            "text": "hello",
            "keys": None,
            "matched": None,
            "etag": "v1",
            "last_modified": None,
            "not_modified": False,
        }

    monkeypatch.setattr(monitor.fetcher, "probe", fake_probe)
    created = c.post(
        "/add",
        data={
            "name": "metrics-site",
            "url": "https://example.com/m",
            "csrf_token": csrf,
        },
        follow_redirects=False,
    )
    assert created.status_code == 303
    site_url = created.headers["location"]
    checked = c.post(f"{site_url}/check", data={"csrf_token": csrf}, follow_redirects=False)
    assert checked.status_code == 303

    text = c.get("/metrics").text
    assert 'observer_checks_total{result="changed"} 1' in text
    assert "observer_check_duration_seconds_count" in text
    assert "observer_sites_due 0" in text


# ---------- 登录限流 ----------


def test_login_throttled_after_repeated_failures(client):
    page = client.get("/login")
    csrf = extract_csrf(page.text)
    for _ in range(5):
        resp = client.post(
            "/login",
            data={"username": "admin", "password": "wrong", "csrf_token": csrf},
            follow_redirects=False,
        )
        assert resp.status_code == 401

    # 即使密码正确，窗口内超过失败次数也会被暂时拒绝
    resp = client.post(
        "/login",
        data={"username": "admin", "password": "testpass123", "csrf_token": csrf},
        follow_redirects=False,
    )
    assert resp.status_code == 429
    assert "失败次数过多" in resp.text

    # 其他用户名不受影响（限流按 IP + 用户名），仍能正常走密码校验流程
    from sqlalchemy import delete

    from observer.db import get_session_factory
    from observer.models import LoginAttempt

    session = get_session_factory()()
    try:
        session.execute(delete(LoginAttempt))
        session.commit()
    finally:
        session.close()
    ok = client.post(
        "/login",
        data={"username": "admin", "password": "testpass123", "csrf_token": csrf},
        follow_redirects=False,
    )
    assert ok.status_code == 303
