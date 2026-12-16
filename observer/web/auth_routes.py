"""登录 / 退出。"""
from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import get_db
from ..models import LoginAttempt, User
from ..security import verify_password
from ..timeutil import utcnow
from .deps import check_csrf, flash, render, safe_next

router = APIRouter()


@router.get("/login", response_class=HTMLResponse)
def login_form(request: Request, next: str = "/", session: Session = Depends(get_db)):
    if request.session.get("user_id"):
        return RedirectResponse(safe_next(next), status_code=303)
    return render(
        request,
        "login.html",
        {"error": None, "next": safe_next(next), "username": ""},
    )


@router.post("/login", response_class=HTMLResponse)
def login_submit(
    request: Request,
    username: str = Form(""),
    password: str = Form(""),
    next: str = Form("/"),
    csrf_token: str = Form(""),
    session: Session = Depends(get_db),
):
    check_csrf(request, csrf_token)
    username = username.strip()
    settings = get_settings()
    client_ip = request.client.host if request.client else "unknown"
    throttle_key = f"{client_ip}:{username}"[:255]
    now = utcnow()
    window = max(1, settings.login_window_seconds)
    window_start = now - timedelta(seconds=window)

    # 清理过期失败记录，并统计窗口内同一（IP + 用户名）的失败次数
    session.execute(delete(LoginAttempt).where(LoginAttempt.attempted_at < window_start))
    failures = (
        session.scalar(
            select(func.count())
            .select_from(LoginAttempt)
            .where(LoginAttempt.key == throttle_key, LoginAttempt.attempted_at >= window_start)
        )
        or 0
    )
    if failures >= max(1, settings.login_max_failures):
        session.commit()
        return render(
            request,
            "login.html",
            {
                "error": "登录失败次数过多，请稍后再试",
                "next": safe_next(next),
                "username": username,
            },
            status_code=429,
        )

    user = session.scalar(select(User).where(User.username == username))
    if user is None or not verify_password(password, user.password_hash):
        session.add(LoginAttempt(key=throttle_key, attempted_at=now))
        session.commit()
        return render(
            request,
            "login.html",
            {
                "error": "用户名或密码不正确",
                "next": safe_next(next),
                "username": username,
            },
            status_code=401,
        )
    session.execute(delete(LoginAttempt).where(LoginAttempt.key == throttle_key))
    session.commit()
    request.session.clear()
    request.session["user_id"] = user.id
    flash(request, "登录成功", "good")
    return RedirectResponse(safe_next(next), status_code=303)


@router.post("/logout")
def logout(
    request: Request,
    csrf_token: str = Form(""),
):
    check_csrf(request, csrf_token)
    request.session.clear()
    return RedirectResponse("/login", status_code=303)
