"""程序内执行 Alembic 迁移（本地直接启动时用）。"""
from pathlib import Path

from alembic import command
from alembic.config import Config

from .config import get_settings

ROOT = Path(__file__).resolve().parent.parent


def run_migrations(database_url: str | None = None) -> None:
    url = database_url or get_settings().database_url
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    # 通过 attributes 传递 URL，避免 configparser 把 % 当插值
    cfg.attributes["database_url"] = url
    command.upgrade(cfg, "head")
