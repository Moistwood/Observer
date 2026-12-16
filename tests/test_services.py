from __future__ import annotations

import pytest
from sqlalchemy import func, select

from observer.config import get_settings
from observer.db import get_session_factory, reset_engine
from observer.models import Notification, Site
from observer.security import hash_password, verify_password
from observer.services import etl, monitor, notifications, stats


@pytest.fixture()
def db(tmp_path, monkeypatch):
    db_file = tmp_path / "svc.db"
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
        self.calls = []

    def text(self, text, status=200, etag=None):
        self.results.append(
            {
                "status": status,
                "content_type": "text/html",
                "chars": len(text),
                "text": text,
                "keys": None,
                "matched": None,
                "etag": etag,
                "last_modified": None,
                "not_modified": False,
            }
        )

    def not_modified(self, etag=None):
        self.results.append(
            {
                "status": 304,
                "content_type": "text/html",
                "chars": 0,
                "text": None,
                "keys": None,
                "matched": None,
                "etag": etag,
                "last_modified": None,
                "not_modified": True,
            }
        )

    def error(self, exc):
        self.results.append(exc)

    def __call__(self, url, sel=None, keys=None, **kwargs):
        self.calls.append((url, kwargs))
        item = self.results.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _session():
    return get_session_factory()()


def _make_site(session, name="S1", quiet=0):
    site = Site(name=name, url="https://example.com/x", quiet_min=quiet, interval_min=30)
    session.add(site)
    session.commit()
    return site


def test_notification_queue_and_dispatch(db, monkeypatch):
    fake = FakeProbe()
    monkeypatch.setattr(monitor.fetcher, "probe", fake)
    from datetime import timedelta

    sent = []

    def fake_send(message, subject=None, settings=None):
        sent.append((subject, message))
        return True, None

    monkeypatch.setattr(notifications.notify, "send", fake_send)

    session = _session()
    try:
        site = _make_site(session)

        # 连续失败 2 次：未到阈值，不发告警；第 3 次才入队 failure
        for _ in range(2):
            fake.error(TimeoutError("t"))
            r = monitor.check_one(session, site)
            assert not r.ok
        assert session.scalar(select(func.count()).select_from(Notification)) == 0
        assert site.fail_streak == 2

        fake.error(TimeoutError("t3"))
        monitor.check_one(session, site)
        assert site.fail_streak == 3
        rows = session.scalars(select(Notification)).all()
        assert [n.kind for n in rows] == ["failure"]

        # 第 4 次仍失败：不重复告警
        fake.error(TimeoutError("t4"))
        monitor.check_one(session, site)
        assert session.scalar(select(func.count()).select_from(Notification)) == 1

        # 恢复成功且内容首次出现：recovery + change 各一条
        fake.text("new content")
        r = monitor.check_one(session, site)
        assert r.ok and r.changed
        assert site.fail_streak == 0
        kinds = [n.kind for n in session.scalars(select(Notification).order_by(Notification.id)).all()]
        assert kinds == ["failure", "recovery", "change"]

        # 静默期：change 被跳过，其余发送
        site.quiet_min = 60
        site.last_notified_at = monitor.utcnow()
        session.commit()
        res = notifications.dispatch_pending()
        assert res["sent"] == 2 and res["skipped"] == 1
        session.expire_all()
        statuses = {n.kind: n.status for n in session.scalars(select(Notification)).all()}
        assert statuses == {"failure": "sent", "recovery": "sent", "change": "skipped"}
        assert len(sent) == 1 and "抓取失败" in sent[0][1]
        assert site.last_notified_at is not None

        # 发送失败：保持 pending，错误记录；下次重试成功
        fake.text("new content 2")
        monitor.check_one(session, site)  # 静默不会作用于入队，只在发信时判断
        session.refresh(site)
        pending = session.scalars(
            select(Notification).where(Notification.status == "pending")
        ).all()
        assert [n.kind for n in pending] == ["change"]

        # 静默期已过，才轮到发送失败的重试逻辑
        site.last_notified_at = monitor.utcnow() - timedelta(minutes=61)
        session.commit()

        monkeypatch.setattr(
            notifications.notify, "send", lambda *a, **k: (False, "smtp down")
        )
        res = notifications.dispatch_pending()
        assert res["failed"] == 1
        session.expire_all()
        n = session.get(Notification, pending[0].id)
        assert n.status == "pending" and n.error == "smtp down"

        # 失败后进入退避：未到 next_attempt_at 时不会再被认领
        site = session.get(Site, site.id)
        session.commit()
        n = session.get(Notification, n.id)
        assert n.attempts == 1 and n.next_attempt_at is not None
        monkeypatch.setattr(notifications.notify, "send", fake_send)
        res = notifications.dispatch_pending()
        assert res["sent"] == 0 and res["failed"] == 0
        session.expire_all()
        assert session.get(Notification, n.id).attempts == 1

        # 退避到期后重试成功
        n = session.get(Notification, n.id)
        n.next_attempt_at = monitor.utcnow() - timedelta(seconds=1)
        session.commit()
        res = notifications.dispatch_pending()
        assert res["sent"] == 1
        session.expire_all()
        assert session.get(Notification, n.id).status == "sent"
    finally:
        session.close()


def test_304_and_conditional_headers(db, monkeypatch):
    fake = FakeProbe()
    monkeypatch.setattr(monitor.fetcher, "probe", fake)
    session = _session()
    try:
        site = _make_site(session)
        fake.text("abc", etag='"v1"')
        r1 = monitor.check_one(session, site)
        assert r1.ok and r1.changed
        assert site.etag == '"v1"'

        fake.not_modified(etag='"v1"')
        r2 = monitor.check_one(session, site)
        assert r2.ok and r2.not_modified and not r2.changed
        assert fake.calls[-1][1]["etag"] == '"v1"'
        # 304 不应新增快照/变化，但应计入 run
        assert session.scalar(select(func.count()).select_from(changes_model())) == 1
        assert session.scalar(select(func.count()).select_from(monitor.Snapshot)) == 1
    finally:
        session.close()


def changes_model():
    from observer.models import Change

    return Change


def test_etl_rebuild_is_idempotent(db, monkeypatch):
    fake = FakeProbe()
    monkeypatch.setattr(monitor.fetcher, "probe", fake)
    session = _session()
    try:
        site = _make_site(session)
        for text in ["a\nb", "a\nb\nc", "a\nb\nc\nd"]:
            fake.text(text)
            monitor.check_one(session, site)
        before = session.scalar(select(func.count()).select_from(changes_model()))
        assert before == 3
        n_change, n_daily = etl.run(session, days=90)
        assert n_change == 3
        after = session.scalar(select(func.count()).select_from(changes_model()))
        assert after == 3
        # 再跑一遍结果一致
        etl.run(session, days=90)
        assert session.scalar(select(func.count()).select_from(changes_model())) == 3
        rows = stats.overview(session)
        assert rows[0]["sn"] == "S1" and rows[0]["n"] == 3 and rows[0]["changes"] == 2
        shape = stats.change_shape(session)
        assert shape[0]["n"] == 2 and shape[0]["max_moved"] == 1
        daily_rows = stats.daily(session)
        assert daily_rows[0]["n"] == 3 and daily_rows[0]["fail"] == 0
    finally:
        session.close()


def test_password_hash_roundtrip():
    stored = hash_password("secret123")
    assert verify_password("secret123", stored)
    assert not verify_password("wrong", stored)
    assert not verify_password("secret123", "garbage")


def test_import_sqlite_legacy(tmp_path, db, monkeypatch):
    # 建一个旧结构库并导入
    import sqlite3

    from scripts.import_sqlite import import_sqlite

    old = tmp_path / "old.db"
    conn = sqlite3.connect(old)
    conn.executescript(
        """
        CREATE TABLE sites(name TEXT PRIMARY KEY, url TEXT, selector TEXT, json_keys TEXT,
                           lc TEXT, ua TEXT, quiet_min INTEGER);
        CREATE TABLE snapshots(sn INTEGER, c TEXT, cap TEXT);
        CREATE TABLE runs(sn INTEGER, ts TEXT, ok INTEGER, status INTEGER, chars INTEGER,
                          cost REAL, err TEXT, notified INTEGER);
        CREATE TABLE changes(sn INTEGER, ts TEXT, seq INTEGER, chars INTEGER, prev_chars INTEGER,
                             lines INTEGER, prev_lines INTEGER, add_n INTEGER, del_n INTEGER,
                             hash TEXT, is_first INTEGER);
        CREATE TABLE daily_stats(d TEXT, sn INTEGER, runs INTEGER, ok_runs INTEGER, changes INTEGER,
                                 add_n INTEGER, del_n INTEGER, sum_cost REAL, max_cost REAL);
        """
    )
    conn.execute(
        "INSERT INTO sites VALUES (?,?,?,?,?,?,?)",
        ("old-site", "https://example.com", None, None, "hello", "2026-01-01 10:00:00", 30),
    )
    conn.execute("INSERT INTO snapshots VALUES ('old-site', 'hello', '2026-01-01 10:00:00')")
    conn.execute("INSERT INTO snapshots VALUES ('old-site', 'hello2', '2026-01-01 11:00:00')")
    conn.execute(
        "INSERT INTO runs VALUES ('old-site', '2026-01-01 10:00:00', 1, 200, 5, 0.1, NULL, 1)"
    )
    conn.execute(
        "INSERT INTO runs VALUES ('old-site', '2026-01-01 11:00:00', 1, 200, 6, 0.2, NULL, 0)"
    )
    conn.execute(
        "INSERT INTO runs VALUES ('old-site', '2026-01-01 12:00:00', 0, NULL, NULL, 1.0, 'err', NULL)"
    )
    conn.execute(
        "INSERT INTO daily_stats VALUES ('2026-01-01', 'old-site', 3, 2, 1, 1, 0, 0.3, 0.2)"
    )
    conn.commit()
    conn.close()

    monkeypatch.setenv("DISPLAY_TZ", "Asia/Shanghai")
    get_settings.cache_clear()
    stats_ = import_sqlite(old)
    assert stats_["sites"] == 1 and stats_["snapshots"] == 2 and stats_["runs"] == 3

    session = _session()
    try:
        site = session.scalar(select(Site).where(Site.name == "old-site"))
        assert site is not None
        assert site.last_content == "hello2"
        assert site.fail_streak == 1
        assert site.quiet_min == 30
        notifs = session.scalars(select(Notification)).all()
        assert [n.kind for n in notifs] == ["change"] and notifs[0].status == "pending"
        from observer.models import Snapshot

        snaps = session.scalars(select(Snapshot).order_by(Snapshot.id)).all()
        assert [s.content for s in snaps] == ["hello", "hello2"]
        # 本地时间 2026-01-01 10:00 -> UTC 02:00
        assert snaps[0].captured_at.replace(tzinfo=None).hour == 2
        rows = stats.overview(session)
        assert rows[0]["sn"] == "old-site" and rows[0]["n"] == 3
    finally:
        session.close()
