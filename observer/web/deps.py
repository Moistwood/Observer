"""Web 层公共依赖：模板渲染、登录校验、CSRF、闪讯。"""
from __future__ import annotations

import hmac
import secrets
from pathlib import Path

from fastapi import HTTPException, Request
from fastapi.templating import Jinja2Templates

from ..db import get_session_factory
from ..models import User
from ..timeutil import to_local

TEMPLATE_DIR = Path(__file__).resolve().parent.parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATE_DIR))


def _fmt_local(dt, fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    local = to_local(dt)
    return local.strftime(fmt) if local else ""


templates.env.filters["dt"] = _fmt_local


class LoginRequired(Exception):
    def __init__(self, next_url: str = "/"):
        self.next_url = next_url


def safe_next(target: str | None) -> str:
    """只允许站内相对路径，防止登录后被带到外站。"""
    if not target or not target.startswith("/") or target.startswith("//") or "\\" in target:
        return "/"
    return target


def get_csrf(request: Request) -> str:
    token = request.session.get("csrf")
    if not token:
        token = secrets.token_urlsafe(32)
        request.session["csrf"] = token
    return token


def check_csrf(request: Request, token: str | None) -> None:
    expected = request.session.get("csrf")
    if not expected or not token or not hmac.compare_digest(expected, token):
        raise HTTPException(status_code=400, detail="CSRF 校验失败，请刷新页面重试")


def require_user(request: Request) -> User:
    user_id = request.session.get("user_id")
    if not user_id:
        target = request.url.path
        if request.url.query:
            target += "?" + request.url.query
        raise LoginRequired(target)
    session = get_session_factory()()
    try:
        user = session.get(User, user_id)
    finally:
        session.close()
    if user is None:
        request.session.clear()
        raise LoginRequired(request.url.path)
    return user


def flash(request: Request, message: str, kind: str = "good") -> None:
    items = list(request.session.get("flash", []))
    items.append({"kind": kind, "message": message})
    request.session["flash"] = items


def render(
    request: Request,
    name: str,
    context: dict | None = None,
    status_code: int = 200,
):
    ctx = dict(context or {})
    ctx.setdefault("csrf_token", get_csrf(request))
    ctx["flashes"] = request.session.pop("flash", [])
    ctx.setdefault("user", None)
    return templates.TemplateResponse(request, name, ctx, status_code=status_code)
