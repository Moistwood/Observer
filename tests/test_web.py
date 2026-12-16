from __future__ import annotations

from conftest import extract_csrf


class FakeProbe:
    """按顺序返回预设结果的 fetcher.probe 替身。"""

    def __init__(self):
        self.results = []
        self.calls = []

    def push_text(self, text, status=200):
        self.results.append(
            {
                "status": status,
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

    def push_error(self, exc):
        self.results.append(exc)

    def __call__(self, url, sel=None, keys=None, **kwargs):
        self.calls.append({"url": url, "sel": sel, "keys": keys, **kwargs})
        if not self.results:
            raise AssertionError("FakeProbe 没有更多预设结果")
        item = self.results.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def test_requires_login_and_login_works(client):
    resp = client.get("/", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/login?next=")

    page = client.get("/login?next=/stats")
    assert page.status_code == 200
    assert "登录" in page.text
    csrf = extract_csrf(page.text)

    bad = client.post(
        "/login",
        data={"username": "admin", "password": "wrong", "next": "/stats", "csrf_token": csrf},
        follow_redirects=False,
    )
    assert bad.status_code == 401
    assert "用户名或密码不正确" in bad.text

    ok = client.post(
        "/login",
        data={
            "username": "admin",
            "password": "testpass123",
            "next": "/stats",
            "csrf_token": csrf,
        },
        follow_redirects=False,
    )
    assert ok.status_code == 303
    assert ok.headers["location"] == "/stats"

    stats = client.get("/stats")
    assert stats.status_code == 200
    assert "统计" in stats.text

    # 退出后再访问需要重新登录
    home = client.get("/")
    logout_csrf = extract_csrf(home.text)
    out = client.post("/logout", data={"csrf_token": logout_csrf}, follow_redirects=False)
    assert out.status_code == 303
    assert out.headers["location"] == "/login"
    again = client.get("/", follow_redirects=False)
    assert again.status_code == 303


def test_login_next_cannot_redirect_offsite(client):
    page = client.get("/login?next=//evil.example")
    csrf = extract_csrf(page.text)
    resp = client.post(
        "/login",
        data={
            "username": "admin",
            "password": "testpass123",
            "next": "//evil.example",
            "csrf_token": csrf,
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/"


def test_csrf_required_the_hard_way(logged_in, app_env):
    c, csrf = logged_in
    r = c.post("/add", data={"name": "x", "url": "https://example.com"}, follow_redirects=False)
    assert r.status_code == 400
    r2 = c.post("/check", data={}, follow_redirects=False)
    assert r2.status_code == 400


def test_add_check_stats_quiet_delete(logged_in, monkeypatch):
    from sqlalchemy import func, select

    from observer.db import get_session_factory
    from observer.models import Change, DailyStat, Notification, Run, Site, Snapshot
    from observer.services import monitor

    c, csrf = logged_in
    fake = FakeProbe()
    monkeypatch.setattr(monitor.fetcher, "probe", fake)

    # 添加校验
    bad = c.post(
        "/add",
        data={"name": "站点A", "url": "ftp://x", "csrf_token": csrf},
        follow_redirects=False,
    )
    assert bad.status_code == 200
    assert "http://" in bad.text

    created = c.post(
        "/add",
        data={
            "name": "站点A",
            "url": "https://example.com/a",
            "selector": "ul li",
            "json_keys": "",
            "quiet_min": "60",
            "interval_min": "15",
            "csrf_token": csrf,
        },
        follow_redirects=False,
    )
    assert created.status_code == 303
    assert created.headers["location"] == "/sites/1"

    dup = c.post(
        "/add",
        data={"name": "站点A", "url": "https://example.com/b", "csrf_token": csrf},
        follow_redirects=False,
    )
    assert dup.status_code == 200
    assert "已经有一个" in dup.text

    # 首次抓取：产生快照、Change(is_first)、Run、DailyStat，不产生通知
    fake.push_text("hello\nworld")
    r = c.post("/sites/1/check", data={"csrf_token": csrf}, follow_redirects=False)
    assert r.status_code == 303
    detail = c.get("/sites/1")
    assert detail.status_code == 200
    assert "首次快照" in detail.text
    assert "站点A" in detail.text

    # 第二次：内容变化
    fake.push_text("hello\nworld\nagain")
    c.post("/sites/1/check", data={"csrf_token": csrf}, follow_redirects=False)
    detail = c.get("/sites/1")
    assert "again" in detail.text
    assert "+1" in detail.text
    # 请求带了上次的选择器，且首次没有 If-None-Match
    assert fake.calls[0]["sel"] == "ul li"
    assert fake.calls[0].get("etag") is None
    assert "etag" in fake.calls[1]

    # 第三次：失败
    fake.push_error(ValueError("boom"))
    r = c.post("/sites/1/check", data={"csrf_token": csrf}, follow_redirects=True)
    assert r.status_code == 200
    assert "抓取失败" in r.text

    session = get_session_factory()()
    try:
        site = session.scalar(select(Site).where(Site.name == "站点A"))
        assert site is not None
        assert site.interval_min == 15
        assert site.quiet_min == 60
        assert site.fail_streak == 1
        assert site.last_content == "hello\nworld\nagain"
        assert session.scalar(select(func.count()).select_from(Snapshot).where(Snapshot.site_id == site.id)) == 2
        assert session.scalar(select(func.count()).select_from(Change).where(Change.site_id == site.id)) == 2
        runs = session.scalars(select(Run).where(Run.site_id == site.id).order_by(Run.id)).all()
        assert [run.ok for run in runs] == [True, True, False]
        assert [run.changed for run in runs] == [True, True, False]
        assert runs[-1].error.startswith("ValueError: boom")
        ds = session.get(DailyStat, {"d": __import__("observer.timeutil", fromlist=["local_day"]).local_day(runs[0].started_at), "site_id": site.id})
        assert ds is not None and ds.runs == 3 and ds.ok_runs == 2 and ds.changes == 2
        # 手动抓取不发通知
        assert session.scalar(select(func.count()).select_from(Notification)) == 0
    finally:
        session.close()

    # 统计页
    st = c.get("/stats")
    assert st.status_code == 200
    assert "站点A" in st.text
    assert "66.7%" in st.text

    # 修改通知频率
    q = c.post("/sites/1/quiet", data={"minutes": "0", "csrf_token": csrf}, follow_redirects=False)
    assert q.status_code == 303
    session = get_session_factory()()
    try:
        assert session.get(Site, 1).quiet_min == 0
    finally:
        session.close()

    # 删除：站点及其子表全部清空
    d = c.post("/sites/1/delete", data={"csrf_token": csrf}, follow_redirects=False)
    assert d.status_code == 303
    assert d.headers["location"] == "/"
    session = get_session_factory()()
    try:
        for model in (Site, Snapshot, Run, Change, DailyStat, Notification):
            assert session.scalar(select(func.count()).select_from(model)) == 0, model
    finally:
        session.close()

    # 不存在的站点返回 404
    assert c.get("/sites/999").status_code == 404


def test_empty_detail_page(logged_in, monkeypatch):
    from observer.services import monitor

    c, csrf = logged_in
    monkeypatch.setattr(monitor.fetcher, "probe", FakeProbe())
    c.post(
        "/add",
        data={"name": "空站点", "url": "https://example.com/e", "csrf_token": csrf},
        follow_redirects=False,
    )
    page = c.get("/sites/1")
    assert page.status_code == 200
    assert "还没有成功抓到过内容" in page.text
    assert "/sites/1/check" in page.text


def test_check_all_and_settings_pages(logged_in, monkeypatch):
    from observer.services import monitor

    c, csrf = logged_in
    fake = FakeProbe()
    fake.push_text("aaa")
    fake.push_text("bbb")
    monkeypatch.setattr(monitor.fetcher, "probe", fake)

    for i, name in enumerate(["站点1", "站点2"], 1):
        c.post(
            "/add",
            data={"name": name, "url": f"https://example.com/{i}", "csrf_token": csrf},
            follow_redirects=False,
        )

    r = c.post("/check", data={"csrf_token": csrf}, follow_redirects=True)
    assert r.status_code == 200
    assert "全部检查完成" in r.text
    assert "成功 2 个" in r.text

    settings = c.get("/settings")
    assert settings.status_code == 200
    assert "当前配置" in settings.text
    assert "testpass123" not in settings.text

    # 未配置邮箱时测试邮件失败提示
    t = c.post("/settings/test", data={"csrf_token": csrf}, follow_redirects=True)
    assert t.status_code == 200
    assert "发送失败" in t.text

    # 修改密码：旧密码错误 -> 提示；正确 -> 生效
    r = c.post(
        "/settings/password",
        data={
            "current_password": "bad",
            "new_password": "newpass1234",
            "confirm_password": "newpass1234",
            "csrf_token": extract_csrf(settings.text),
        },
        follow_redirects=True,
    )
    assert "当前密码不正确" in r.text

    r = c.post(
        "/settings/password",
        data={
            "current_password": "testpass123",
            "new_password": "newpass1234",
            "confirm_password": "newpass1234",
            "csrf_token": extract_csrf(r.text),
        },
        follow_redirects=True,
    )
    assert "密码已修改" in r.text

    # 用新密码重新登录
    c.post("/logout", data={"csrf_token": extract_csrf(r.text)}, follow_redirects=False)
    page = c.get("/login")
    resp = c.post(
        "/login",
        data={
            "username": "admin",
            "password": "newpass1234",
            "next": "/",
            "csrf_token": extract_csrf(page.text),
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303


def test_healthz(client):
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"
