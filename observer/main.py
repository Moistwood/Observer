"""FastAPI 应用入口：create_app() 组装路由、会话、登录校验与调度器。"""
from __future__ import annotations

import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from . import metrics
from .config import get_settings
from .db import get_session_factory
from .migrate import run_migrations
from .security import ensure_admin
from .services.scheduler import Scheduler
from .web.auth_routes import router as auth_router
from .web.deps import LoginRequired
from .web.routes import router as web_router

BASE = Path(__file__).resolve().parent
logger = logging.getLogger("observer.main")


def _route_label(request: Request) -> str:
    """用路由模板而不是原始路径作为指标标签，避免路径参数造成标签爆炸。"""
    route = request.scope.get("route")
    path = getattr(route, "path", None)
    return str(path) if path else "unmatched"


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    if settings.auto_migrate:
        run_migrations()
    session = get_session_factory()()
    try:
        ensure_admin(session, settings)
    finally:
        session.close()

    scheduler: Scheduler | None = None
    if settings.scheduler_enabled:
        scheduler = Scheduler()
        scheduler.start()
    app.state.scheduler = scheduler
    try:
        yield
    finally:
        if scheduler is not None:
            scheduler.shutdown()


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(title=settings.app_name, lifespan=lifespan)
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.secret_key,
        session_cookie=settings.session_cookie_name,
        max_age=settings.session_max_age_seconds,
        same_site="lax",
        https_only=settings.session_https_only,
    )
    app.mount("/static", StaticFiles(directory=str(BASE / "static")), name="static")

    @app.middleware("http")
    async def metrics_middleware(request: Request, call_next):
        started = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            metrics.observe_http(
                request.method, _route_label(request), 500, time.perf_counter() - started
            )
            raise
        metrics.observe_http(
            request.method,
            _route_label(request),
            response.status_code,
            time.perf_counter() - started,
        )
        return response

    @app.exception_handler(LoginRequired)
    async def login_required_handler(request: Request, exc: LoginRequired):
        target = quote(exc.next_url or "/", safe="/?=&")
        return RedirectResponse(f"/login?next={target}", status_code=303)

    app.include_router(auth_router)
    app.include_router(web_router)
    return app


app = create_app()
