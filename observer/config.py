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
    # 登录限流：同一（IP + 用户名）在窗口内失败超过次数后暂时锁定
    login_max_failures: int = 5
    login_window_seconds: int = 300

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
    # worker 标识，留空时自动生成 主机名:pid:随机串
    worker_id: str = ""
    # 站点认领租约（秒），worker 崩溃后超过该时间其他 worker 可重新认领
    site_lease_seconds: int = 300
    # 每轮 tick 一次认领的站点数上限
    check_batch_size: int = 20
    # 抓取失败后的指数退避上限（分钟），退避从 interval * 2^fail_streak 起
    failure_backoff_max_min: int = 360

    # 通知发件箱
    notify_claim_seconds: int = 300
    notify_max_attempts: int = 5
    notify_retry_base_seconds: int = 60
    notify_retry_max_seconds: int = 3600

    # 抓取
    fetch_timeout_seconds: int = 10
    fetch_max_workers: int = 4
    allow_private_urls: bool = False

    # 展示与存储整理
    display_tz: str = "Asia/Shanghai"
    run_retention_per_site: int = 500
    # 每个站点保留的快照条数；0 表示不清理（ETL 重算历史变化依赖快照）
    snapshot_retention_per_site: int = 0
    pending_notification_limit: int = 50


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
