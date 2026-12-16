from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import func, select

from observer.config import get_settings
from observer.db import get_session_factory, reset_engine
from observer.models import Notification, Site
from observer.services import monitor, notifications, runner
from observer.timeutil import ensure_utc, utcnow


@pytest.fixture()
def db(tmp_path, monkeypatch):
    db_file = tmp_path / "sched.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_file.as_posix()}")
    monkeypatch.setenv("ADMIN_PASSWORD", "testpass123")
    monkeypatch.setenv("SECRET_KEY", "test-secret")
    monkeypatch.setenv("SCHEDULER_ENABLED", "false")
    monkeypatch.setenv("ALLOW_PRIVATE_URLS", "true")
    monkeypatch.setenv("FAIL_ALERT_THRESHOLD", "3")
    get_settings.cache_clear()
    reset_engine()
    from observer.migrate import run_migrations

    run_migrations()
    yield
    reset_engine()
    get_settings.cache_clear()


class FakeProbe:
    def __init__(self):
        self.results = []
        self.calls = 0

    def text(self, text):
        self.results.append(
            {
                "status": 200,
                "content_type": "text/html",
                "chars": len(text),
                "text": text,
                "keys": None,
                "matched": None,
                "etag": None,
                "last_modified": None,
                "not_modified": False,
            }
        )

    def error(self, exc):
        self.results.append(exc)

    def __call__(self, url, sel=None, keys=None, **kwargs):
        self.calls += 1
        item = self.results.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _session():
    return get_session_factory()()


def _site(session, name="S1", interval=30, **kw):
    site = Site(name=name, url="https://example.com/x", interval_min=interval, **kw)
    session.add(site)
    session.commit()
    return site


def test_claim_sites_lease_and_due_filter(db):
    session = _session()
    try:
        due = _site(session, "due")
        future = _site(session, "future")
        future.next_check_at = utcnow() + timedelta(hours=1)
        leased = _site(session, "leased")
        leased.leased_by = "other-worker"
        leased.leased_until = utcnow() + timedelta(minutes=5)
        session.commit()

        # 定时认领：只认领到期且未被占用的站点
        assert runner.claim_sites(limit=10) == [due.id]
        session.expire_all()
        claimed = session.get(Site, due.id)
        assert claimed.leased_by == runner.worker_id()
        assert claimed.leased_until is not None

        # 租约持有期间不会被重复认领
        assert runner.claim_sites(limit=10) == []

        # 手动检查忽略到期时间，但仍跳过租约中的站点
        assert runner.claim_sites(limit=10, ignore_due=True) == [future.id]

        # 租约过期后可被重新认领（模拟 worker 崩溃）
        session.expire_all()
        row = session.get(Site, due.id)
        row.leased_until = utcnow() - timedelta(seconds=1)
        session.commit()
        assert runner.claim_sites(limit=10) == [due.id]

        # 释放租约
        runner.release_site_lease(due.id)
        session.expire_all()
        row = session.get(Site, due.id)
        assert row.leased_by is None and row.leased_until is None
    finally:
        session.close()


def test_check_all_due_and_manual_once(db, monkeypatch):
    fake = FakeProbe()
    monkeypatch.setattr(monitor.fetcher, "probe", fake)
    session = _session()
    try:
        due = _site(session, "due")
        future = _site(session, "future")
        future.next_check_at = utcnow() + timedelta(hours=1)
        session.commit()
        due_id, future_id = due.id, future.id
    finally:
        session.close()

    fake.text("a")
    summary = runner.check_all(due_only=True, dispatch=False)
    assert summary["checked"] == 1 and fake.calls == 1
    session = _session()
    try:
        assert ensure_utc(session.get(Site, due_id).next_check_at) > utcnow()
        assert session.get(Site, due_id).leased_by is None
        assert session.get(Site, future_id).last_checked_at is None
    finally:
        session.close()

    # 手动检查：忽略检查间隔，所有空闲站点各检查一次
    fake.text("b")
    fake.text("c")
    summary = runner.check_all(due_only=False, dispatch=False)
    assert summary["checked"] == 2 and fake.calls == 3


def test_failure_backoff_and_success_interval(db, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "failure_backoff_max_min", 90)
    fake = FakeProbe()
    monkeypatch.setattr(monitor.fetcher, "probe", fake)
    session = _session()
    try:
        site = _site(session, interval=30)

        for expected in (30, 60, 90):  # 30 * 2^(streak-1)，第 3 次封顶到 90
            fake.error(TimeoutError("x"))
            r = monitor.check_one(session, site)
            assert not r.ok
            leave = ensure_utc(site.next_check_at) - utcnow()
            assert timedelta(minutes=expected - 1) < leave < timedelta(minutes=expected)

        fake.text("ok")
        r = monitor.check_one(session, site)
        assert r.ok and site.fail_streak == 0
        leave = ensure_utc(site.next_check_at) - utcnow()
        assert timedelta(minutes=29) < leave < timedelta(minutes=31)
    finally:
        session.close()


def test_check_site_respects_lease(db, monkeypatch):
    fake = FakeProbe()
    monkeypatch.setattr(monitor.fetcher, "probe", fake)
    session = _session()
    try:
        site = _site(session)
        site.leased_by = "other-worker"
        site.leased_until = utcnow() + timedelta(minutes=5)
        session.commit()
        sid = site.id
    finally:
        session.close()

    with pytest.raises(runner.SiteBusyError):
        runner.check_site(sid)
    assert fake.calls == 0

    # 租约过期后可以检查，并在结束后释放自己的租约
    session = _session()
    site = session.get(Site, sid)
    site.leased_until = utcnow() - timedelta(seconds=1)
    session.commit()
    fake.text("hello")
    result = runner.check_site(sid)
    assert result.ok and result.changed
    session.expire_all()
    site = session.get(Site, sid)
    assert site.leased_by is None and site.next_check_at is not None
    session.close()


def test_outbox_retry_backoff_dead_letter_and_stale_claim(db, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "notify_retry_base_seconds", 60)
    monkeypatch.setattr(settings, "notify_retry_max_seconds", 3600)
    monkeypatch.setattr(settings, "notify_max_attempts", 2)

    state = {"ok": False}
    sent = []

    def fake_send(message, subject=None, settings=None):
        if state["ok"]:
            sent.append(subject)
            return True, None
        return False, "smtp down"

    monkeypatch.setattr(notifications.notify, "send", fake_send)

    session = _session()
    try:
        site = _site(session)
        n1 = Notification(site_id=site.id, kind="change", status="pending")
        n2 = Notification(site_id=site.id, kind="change", status="pending")
        session.add_all([n1, n2])
        session.commit()
        ids = [n1.id, n2.id]
        site_id = site.id
    finally:
        session.close()

    # 第一次失败：pending + 退避 60 秒，attempts=1
    res = notifications.dispatch_pending()
    assert res == {"sent": 0, "skipped": 0, "failed": 2, "dead": 0}
    session = _session()
    try:
        a, b = (session.get(Notification, i) for i in ids)
        assert a.status == "pending" and b.status == "pending"
        assert a.attempts == 1 and a.error == "smtp down"
        assert ensure_utc(a.next_attempt_at) > utcnow()

        # 退避未到期：不会被再次认领
        assert notifications.dispatch_pending() == {
            "sent": 0,
            "skipped": 0,
            "failed": 0,
            "dead": 0,
        }
        session.expire_all()
        assert session.get(Notification, ids[0]).attempts == 1

        # 第二次失败达到最大重试次数：进入死信
        for i in ids:
            row = session.get(Notification, i)
            row.next_attempt_at = utcnow() - timedelta(seconds=1)
        session.commit()
        res = notifications.dispatch_pending()
        assert res["failed"] == 2 and res["dead"] == 2
        session.expire_all()
        dead = session.get(Notification, ids[0])
        assert dead.status == "dead" and dead.attempts == 2
        assert "最大重试" in dead.error

        # 死信不再被认领
        assert notifications.dispatch_pending()["failed"] == 0

        # 崩溃遗留的 sending 记录超过 notify_claim_seconds 后可被重新认领
        stale = Notification(
            site_id=site_id,
            kind="failure",
            status="sending",
            attempts=1,
            claimed_at=utcnow() - timedelta(seconds=1000),
        )
        session.add(stale)
        session.commit()
        stale_id = stale.id
    finally:
        session.close()

    state["ok"] = True
    res = notifications.dispatch_pending()
    assert res["sent"] == 1
    assert sent and "抓取失败" in sent[0]
    session = _session()
    try:
        row = session.get(Notification, stale_id)
        assert row.status == "sent" and row.attempts == 2
        assert row.sent_at is not None and row.claimed_at is None
        assert session.scalar(select(func.count()).select_from(Notification)) == 3
    finally:
        session.close()
