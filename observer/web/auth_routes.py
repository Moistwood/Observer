"""登录 / 退出。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import get_db
from ..models import User
from ..security import verify_password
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
    user = session.scalar(select(User).where(User.username == username))
    if user is None or not verify_password(password, user.password_hash):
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
