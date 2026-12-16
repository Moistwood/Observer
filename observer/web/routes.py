"""页面与操作路由。"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy import delete, func, or_, select, text
from sqlalchemy.orm import Session

from .. import metrics
from ..config import get_settings
from ..db import get_db
from ..models import Change, DailyStat, Notification, Run, Site, Snapshot, User
from ..security import hash_password, verify_password
from ..services import notify, runner, stats
from ..services.changes import summarize, timeline
from ..services.notifications import dispatch_pending
from ..services.runner import SiteBusyError, check_site
from ..timeutil import to_local, utcnow
from .deps import check_csrf, flash, render, require_user

logger = logging.getLogger("observer.web")
router = APIRouter()


# ---------- 内部小工具 ----------
def _last_two_snapshots(session: Session, site_id: int) -> list[Snapshot]:
    rows = session.scalars(
        select(Snapshot)
        .where(Snapshot.site_id == site_id)
        .order_by(Snapshot.captured_at.desc(), Snapshot.id.desc())
        .limit(2)
    ).all()
    return list(reversed(rows))


def _recent_runs(session: Session, site_id: int, limit: int = 10) -> list[dict]:
    rows = session.scalars(
        select(Run)
        .where(Run.site_id == site_id)
        .order_by(Run.started_at.desc(), Run.id.desc())
        .limit(limit)
    ).all()
    return [
        {
            "ts": to_local(r.started_at),
            "ok": r.ok,
            "status": r.status,
            "chars": r.chars,
            "cost": r.cost,
            "err": r.error,
        }
        for r in rows
    ]


def _get_site_or_404(session: Session, site_id: int) -> Site:
    site = session.get(Site, site_id)
    if site is None:
        raise HTTPException(status_code=404, detail="站点不存在")
    return site


# ---------- 页面 ----------
@router.get("/", response_class=HTMLResponse)
def index(
    request: Request,
    user: User = Depends(require_user),
    session: Session = Depends(get_db),
):
    sites = session.scalars(select(Site).order_by(Site.name)).all()
    cards = []
    for s in sites:
        stat = summarize(_last_two_snapshots(session, s.id))
        if stat is not None:
            stat["last_at"] = to_local(stat["last_at"])
        runs = _recent_runs(session, s.id, 1)
        cards.append(
            {
                "id": s.id,
                "name": s.name,
                "url": s.url,
                "selector": s.selector,
                "json_keys": s.json_keys,
                "quiet_min": s.quiet_min or 0,
                "stat": stat,
                "run": runs[0] if runs else None,
                "fails": s.fail_streak or 0,
            }
        )
    return render(request, "index.html", {"cards": cards, "user": user})


@router.get("/sites/{site_id}", response_class=HTMLResponse)
def site_detail(
    request: Request,
    site_id: int,
    user: User = Depends(require_user),
    session: Session = Depends(get_db),
):
    site = _get_site_or_404(session, site_id)
    snaps = stats.timeline_for_site(session, site_id)
    runs = _recent_runs(session, site_id)
    if not snaps:
        return render(
            request,
            "empty.html",
            {
                "exists": True,
                "name": site.name,
                "site_id": site.id,
                "quiet_min": site.quiet_min or 0,
                "runs": runs,
                "fails": site.fail_streak or 0,
                "user": user,
            },
        )

    items = timeline(snaps)
    items.reverse()
    for it in items:
        it["captured_at"] = to_local(it["captured_at"])
    return render(
        request,
        "site.html",
        {
            "name": site.name,
            "site_id": site.id,
            "url": site.url,
            "selector": site.selector,
            "json_keys": site.json_keys,
            "quiet_min": site.quiet_min or 0,
            "items": items,
            "runs": runs,
            "fails": site.fail_streak or 0,
            "user": user,
        },
    )


@router.get("/stats", response_class=HTMLResponse)
def stats_page(
    request: Request,
    user: User = Depends(require_user),
    session: Session = Depends(get_db),
):
    latest = [stats.local_ts(r) for r in stats.latest(session)]
    return render(
        request,
        "stats.html",
        {
            "over": stats.overview(session),
            "days": stats.daily(session),
            "fails": stats.fail_hours(session),
            "shapes": stats.change_shape(session),
            "latest": latest,
            "user": user,
        },
    )


@router.get("/add", response_class=HTMLResponse)
def add_form(
    request: Request,
    user: User = Depends(require_user),
):
    return render(request, "add.html", {"error": None, "form": {}, "user": user})


@router.post("/add", response_class=HTMLResponse)
def add_submit(
    request: Request,
    name: str = Form(""),
    url: str = Form(""),
    selector: str = Form(""),
    json_keys: str = Form(""),
    quiet_min: str = Form("0"),
    interval_min: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(require_user),
    session: Session = Depends(get_db),
):
    check_csrf(request, csrf_token)
    settings = get_settings()

    name = name.strip()
    url = url.strip()
    selector = selector.strip() or None
    json_keys = json_keys.strip() or None
    quiet = int(quiet_min) if quiet_min.isdigit() else 0
    interval = (
        int(interval_min)
        if interval_min.isdigit() and int(interval_min) > 0
        else settings.default_interval_min
    )

    form = {
        "name": name,
        "url": url,
        "selector": selector or "",
        "json_keys": json_keys or "",
        "quiet_min": quiet,
        "interval_min": interval,
    }

    def back(msg: str):
        return render(request, "add.html", {"error": msg, "form": form, "user": user})

    if not name:
        return back("名字不能为空")
    if len(name) > 128:
        return back("名字太长了（最多 128 个字符）")
    if not url:
        return back("网址不能为空")
    if not url.startswith(("http://", "https://")):
        return back("网址要以 http:// 或 https:// 开头")
    if session.scalar(select(Site).where(Site.name == name)) is not None:
        return back(f"已经有一个叫「{name}」的监控项了，换个名字")

    site = Site(
        name=name,
        url=url,
        selector=selector,
        json_keys=json_keys,
        quiet_min=quiet,
        interval_min=interval,
    )
    session.add(site)
    session.commit()
    flash(request, f"已添加「{name}」", "good")
    return RedirectResponse(f"/sites/{site.id}", status_code=303)


# ---------- 操作 ----------
@router.post("/sites/{site_id}/quiet")
def site_quiet(
    request: Request,
    site_id: int,
    minutes: str = Form("0"),
    csrf_token: str = Form(""),
    user: User = Depends(require_user),
    session: Session = Depends(get_db),
):
    check_csrf(request, csrf_token)
    site = _get_site_or_404(session, site_id)
    site.quiet_min = int(minutes) if minutes.isdigit() else 0
    session.commit()
    flash(request, f"「{site.name}」的通知频率已更新", "good")
    return RedirectResponse(f"/sites/{site_id}", status_code=303)


@router.post("/sites/{site_id}/delete")
def site_delete(
    request: Request,
    site_id: int,
    csrf_token: str = Form(""),
    user: User = Depends(require_user),
    session: Session = Depends(get_db),
):
    check_csrf(request, csrf_token)
    site = _get_site_or_404(session, site_id)
    name = site.name
    session.execute(delete(Notification).where(Notification.site_id == site_id))
    session.execute(delete(Change).where(Change.site_id == site_id))
    session.execute(delete(DailyStat).where(DailyStat.site_id == site_id))
    session.execute(delete(Run).where(Run.site_id == site_id))
    session.execute(delete(Snapshot).where(Snapshot.site_id == site_id))
    session.delete(site)
    session.commit()
    flash(request, f"已删除「{name}」及其全部历史记录", "good")
    return RedirectResponse("/", status_code=303)


@router.post("/sites/{site_id}/check")
def site_check(
    request: Request,
    site_id: int,
    csrf_token: str = Form(""),
    user: User = Depends(require_user),
    session: Session = Depends(get_db),
):
    check_csrf(request, csrf_token)
    site = _get_site_or_404(session, site_id)
    name = site.name
    session.close()  # 抓取可能耗时较长，先释放连接
    try:
        result = check_site(site_id, notify=False)
    except (LookupError, SiteBusyError) as exc:
        flash(request, f"「{name}」未能检查：{exc}", "err")
        return RedirectResponse(f"/sites/{site_id}", status_code=303)
    if result.ok:
        if result.changed:
            msg = "内容有变化，已保存新快照"
        elif result.not_modified:
            msg = "未变化（服务器返回 304）"
        else:
            msg = "内容未变化"
        flash(request, f"「{name}」抓取完成：{msg}", "good")
    else:
        flash(request, f"「{name}」抓取失败：{result.error}", "err")
    return RedirectResponse(f"/sites/{site_id}", status_code=303)


@router.post("/check")
def check_all_now(
    request: Request,
    csrf_token: str = Form(""),
    user: User = Depends(require_user),
):
    check_csrf(request, csrf_token)
    summary = runner.check_all(due_only=False, dispatch=False, notify=False)
    good = summary["failed"] == 0 and summary["errors"] == 0
    flash(
        request,
        "全部检查完成：成功 {ok} 个，失败 {failed} 个，内容变化 {changed} 个".format(**summary),
        "good" if good else "err",
    )
    return RedirectResponse("/", status_code=303)


# ---------- 设置 ----------
@router.get("/settings", response_class=HTMLResponse)
def settings_page(
    request: Request,
    user: User = Depends(require_user),
):
    s = get_settings()
    conf = {
        "sender": s.smtp_sender,
        "receiver": s.smtp_receiver,
        "smtp_host": s.smtp_host,
        "smtp_port": s.smtp_port,
        "security": s.smtp_security,
        "auth_code_set": bool(s.smtp_auth_code),
        "configured": notify.is_configured(s),
        "scheduler_enabled": s.scheduler_enabled,
        "default_interval_min": s.default_interval_min,
        "fail_alert_threshold": s.fail_alert_threshold,
        "display_tz": s.display_tz,
        "allow_private_urls": s.allow_private_urls,
        "database": _mask_db(s.database_url),
    }
    return render(request, "settings.html", {"conf": conf, "user": user})


def _mask_db(url: str) -> str:
    # 只展示后端类型与库名，避免把密码带到页面
    try:
        from sqlalchemy.engine import make_url

        u = make_url(url)
        if u.get_backend_name() == "sqlite":
            return f"sqlite {u.database}"
        return f"{u.get_backend_name()} {u.host or ''}/{u.database or ''}".strip()
    except Exception:  # noqa: BLE001
        return "已配置"


@router.post("/settings/test")
def settings_test(
    request: Request,
    csrf_token: str = Form(""),
    user: User = Depends(require_user),
):
    check_csrf(request, csrf_token)
    ok, err = notify.send_test()
    if ok:
        flash(request, "测试邮件已发出，去收件箱看看。", "good")
    else:
        flash(request, f"发送失败：{err or '未知错误'}", "err")
    return RedirectResponse("/settings", status_code=303)


@router.post("/settings/password")
def password_change(
    request: Request,
    current_password: str = Form(""),
    new_password: str = Form(""),
    confirm_password: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(require_user),
    session: Session = Depends(get_db),
):
    check_csrf(request, csrf_token)
    db_user = session.get(User, user.id)
    if db_user is None:
        raise HTTPException(status_code=404, detail="用户不存在")
    if not verify_password(current_password, db_user.password_hash):
        flash(request, "当前密码不正确", "err")
    elif len(new_password) < 8:
        flash(request, "新密码至少 8 位", "err")
    elif new_password != confirm_password:
        flash(request, "两次输入的新密码不一致", "err")
    else:
        db_user.password_hash = hash_password(new_password)
        session.commit()
        flash(request, "密码已修改，下次登录请用新密码", "good")
    return RedirectResponse("/settings", status_code=303)


@router.get("/healthz")
def healthz(session: Session = Depends(get_db)):
    session.execute(text("SELECT 1"))
    return {"status": "ok", "app": get_settings().app_name}


@router.get("/readyz")
def readyz(session: Session = Depends(get_db)):
    """就绪探针：数据库不可用时返回 503，便于编排系统摘除流量。"""
    try:
        session.execute(text("SELECT 1"))
    except Exception:  # noqa: BLE001 - 探针失败只需要返回不可用
        return JSONResponse({"status": "unavailable", "app": get_settings().app_name}, status_code=503)
    return {"status": "ready", "app": get_settings().app_name}


@router.get("/metrics", include_in_schema=False)
def prometheus_metrics(session: Session = Depends(get_db)):
    """Prometheus 文本格式指标；系统指标 + 抓取时的队列堆积快照。"""
    now = utcnow()
    pending = (
        session.scalar(
            select(func.count())
            .select_from(Notification)
            .where(Notification.status == "pending")
        )
        or 0
    )
    dead = (
        session.scalar(
            select(func.count())
            .select_from(Notification)
            .where(Notification.status == "dead")
        )
        or 0
    )
    due = (
        session.scalar(
            select(func.count())
            .select_from(Site)
            .where(or_(Site.next_check_at.is_(None), Site.next_check_at <= now))
        )
        or 0
    )
    body = metrics.render(
        {
            "observer_notifications_pending": pending,
            "observer_notifications_dead": dead,
            "observer_sites_due": due,
        }
    )
    return Response(
        body,
        media_type="text/plain; version=0.0.4; charset=utf-8",
        headers={"cache-control": "no-store"},
    )


# 备用：需要时手动触发通知发送（当前调度器每分钟自动发送）
@router.post("/notifications/dispatch")
def dispatch_now(
    request: Request,
    csrf_token: str = Form(""),
    user: User = Depends(require_user),
):
    check_csrf(request, csrf_token)
    result = dispatch_pending()
    flash(
        request,
        f"通知发送：成功 {result['sent']} 条，跳过 {result['skipped']} 条，失败 {result['failed']} 条",
        "good" if result["failed"] == 0 else "err",
    )
    return RedirectResponse("/settings", status_code=303)
