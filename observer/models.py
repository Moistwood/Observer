"""SQLAlchemy 模型。"""
from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base
from .timeutil import utcnow


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class LoginAttempt(Base):
    """登录失败记录：用于按（来源 IP + 用户名）做滑动窗口限流，数据库共享、多 worker 一致。"""

    __tablename__ = "login_attempts"
    __table_args__ = (Index("ix_login_attempts_key_time", "key", "attempted_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    key: Mapped[str] = mapped_column(String(255), nullable=False)
    attempted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


class Site(Base):
    __tablename__ = "sites"
    __table_args__ = (Index("ix_sites_next_check", "next_check_at", "leased_until"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    selector: Mapped[str | None] = mapped_column(Text)
    json_keys: Mapped[str | None] = mapped_column(Text)
    quiet_min: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    interval_min: Mapped[int] = mapped_column(Integer, default=30, nullable=False)
    last_content: Mapped[str | None] = mapped_column(Text)
    last_changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    fail_streak: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    etag: Mapped[str | None] = mapped_column(String(255))
    last_modified: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )
    # 数据库租约调度：next_check_at 为空表示从未检查、立即到期
    next_check_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    leased_by: Mapped[str | None] = mapped_column(String(128))
    leased_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Snapshot(Base):
    __tablename__ = "snapshots"
    __table_args__ = (Index("ix_snapshots_site_captured", "site_id", "captured_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    site_id: Mapped[int] = mapped_column(
        ForeignKey("sites.id", ondelete="CASCADE"), nullable=False
    )
    content: Mapped[str] = mapped_column(Text, nullable=False)
    captured_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


class Run(Base):
    __tablename__ = "runs"
    __table_args__ = (Index("ix_runs_site_started", "site_id", "started_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    site_id: Mapped[int] = mapped_column(
        ForeignKey("sites.id", ondelete="CASCADE"), nullable=False
    )
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    ok: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    changed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    status: Mapped[int | None] = mapped_column(Integer)
    chars: Mapped[int | None] = mapped_column(Integer)
    cost: Mapped[float | None] = mapped_column(Float)
    error: Mapped[str | None] = mapped_column(Text)


class Change(Base):
    """DWD 明细层：每条快照相对上一条的变化，可从 snapshots 重算。"""

    __tablename__ = "changes"
    __table_args__ = (Index("ix_changes_site_ts", "site_id", "ts"),)

    site_id: Mapped[int] = mapped_column(
        ForeignKey("sites.id", ondelete="CASCADE"), primary_key=True
    )
    seq: Mapped[int] = mapped_column(Integer, primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    chars: Mapped[int | None] = mapped_column(Integer)
    prev_chars: Mapped[int | None] = mapped_column(Integer)
    lines: Mapped[int | None] = mapped_column(Integer)
    prev_lines: Mapped[int | None] = mapped_column(Integer)
    add_n: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    del_n: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    hash: Mapped[str | None] = mapped_column(String(64))
    is_first: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


class DailyStat(Base):
    """DWS 汇总层：按天按站点聚合，只存可加性度量。"""

    __tablename__ = "daily_stats"
    __table_args__ = (Index("ix_daily_stats_site_id", "site_id"),)

    d: Mapped[date] = mapped_column(Date, primary_key=True)
    site_id: Mapped[int] = mapped_column(
        ForeignKey("sites.id", ondelete="CASCADE"), primary_key=True
    )
    runs: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    ok_runs: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    changes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    add_n: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    del_n: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    sum_cost: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    max_cost: Mapped[float | None] = mapped_column(Float)


class Notification(Base):
    """通知发件箱：变化 / 连续失败 / 恢复。

    状态机：pending -> sending -> sent | pending（退避重试）| dead（超过最大重试）
    另外 quiet 静默期或站点被删时直接标记 skipped。
    """

    __tablename__ = "notifications"
    __table_args__ = (
        Index("ix_notifications_status", "status"),
        Index("ix_notifications_claim", "status", "next_attempt_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    site_id: Mapped[int] = mapped_column(
        ForeignKey("sites.id", ondelete="CASCADE"), nullable=False, index=True
    )
    run_id: Mapped[int | None] = mapped_column(
        ForeignKey("runs.id", ondelete="SET NULL")
    )
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    detail: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error: Mapped[str | None] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
