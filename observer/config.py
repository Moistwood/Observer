"""应用配置：全部来自环境变量 / .env。"""
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_name: str = "Observer"

    # 存储
    database_url: str = "sqlite:///./data/observer.db"
    auto_migrate: bool = True

    # 会话与登录
    secret_key: str = "dev-insecure-secret-key-change-me"
    session_cookie_name: str = "observer_session"
    session_max_age_seconds: int = 7 * 24 * 3600
    session_https_only: bool = False
    admin_username: str = "admin"
    admin_password: str = ""

    # 邮件通知
    smtp_host: str = "smtp.qq.com"
    smtp_port: int = 465
    smtp_security: str = "ssl"  # ssl | starttls | none
    smtp_sender: str = ""
    smtp_auth_code: str = ""
    smtp_receiver: str = ""

    # 调度
    scheduler_enabled: bool = True
    scheduler_tick_seconds: int = 60
    default_interval_min: int = 30
    fail_alert_threshold: int = 3

    # 抓取
    fetch_timeout_seconds: int = 10
    fetch_max_workers: int = 4
    allow_private_urls: bool = False

    # 展示与存储整理
    display_tz: str = "Asia/Shanghai"
    run_retention_per_site: int = 500
    pending_notification_limit: int = 50


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
