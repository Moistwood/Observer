from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

CSRF_RE = re.compile(r'name="csrf_token" value="([^"]+)"')


def extract_csrf(html: str) -> str:
    m = CSRF_RE.search(html)
    assert m, f"页面里没有 csrf_token: {html[:300]}"
    return m.group(1)


@pytest.fixture()
def app_env(tmp_path, monkeypatch):
    db_file = tmp_path / "observer-test.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_file.as_posix()}")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "testpass123")
    monkeypatch.setenv("SECRET_KEY", "test-secret-key")
    monkeypatch.setenv("SCHEDULER_ENABLED", "false")
    monkeypatch.setenv("ALLOW_PRIVATE_URLS", "true")
    monkeypatch.setenv("FAIL_ALERT_THRESHOLD", "3")

    from observer.config import get_settings
    from observer.db import reset_engine

    get_settings.cache_clear()
    reset_engine()
    from observer.main import create_app

    return create_app()


@pytest.fixture()
def client(app_env):
    from fastapi.testclient import TestClient

    with TestClient(app_env) as c:
        yield c

    from observer.config import get_settings
    from observer.db import reset_engine

    reset_engine()
    get_settings.cache_clear()


@pytest.fixture()
def logged_in(client):
    """已登录的测试客户端（保留 session cookie），返回 (client, csrf)。"""
    page = client.get("/login")
    assert page.status_code == 200
    csrf = extract_csrf(page.text)
    resp = client.post(
        "/login",
        data={
            "username": "admin",
            "password": "testpass123",
            "next": "/",
            "csrf_token": csrf,
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text
    home = client.get("/")
    assert home.status_code == 200
    return client, extract_csrf(home.text)
