"""initial schema

Revision ID: 0001
Revises:
Create Date: 2026-12-16

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "users",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("username", sa.String(length=64), nullable=False),
        sa.Column("password_hash", sa.String(length=255), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("username", name="uq_users_username"),
    )

    op.create_table(
        "sites",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("selector", sa.Text(), nullable=True),
        sa.Column("json_keys", sa.Text(), nullable=True),
        sa.Column("quiet_min", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("interval_min", sa.Integer(), nullable=False, server_default="30"),
        sa.Column("last_content", sa.Text(), nullable=True),
        sa.Column("last_changed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_notified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("fail_streak", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("etag", sa.String(length=255), nullable=True),
        sa.Column("last_modified", sa.String(length=255), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("name", name="uq_sites_name"),
    )

    op.create_table(
        "snapshots",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "site_id",
            sa.Integer(),
            sa.ForeignKey("sites.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("captured_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_snapshots_site_captured", "snapshots", ["site_id", "captured_at"]
    )

    op.create_table(
        "runs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "site_id",
            sa.Integer(),
            sa.ForeignKey("sites.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ok", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("changed", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("status", sa.Integer(), nullable=True),
        sa.Column("chars", sa.Integer(), nullable=True),
        sa.Column("cost", sa.Float(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
    )
    op.create_index("ix_runs_site_started", "runs", ["site_id", "started_at"])

    op.create_table(
        "changes",
        sa.Column(
            "site_id",
            sa.Integer(),
            sa.ForeignKey("sites.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("seq", sa.Integer(), primary_key=True),
        sa.Column("ts", sa.DateTime(timezone=True), nullable=False),
        sa.Column("chars", sa.Integer(), nullable=True),
        sa.Column("prev_chars", sa.Integer(), nullable=True),
        sa.Column("lines", sa.Integer(), nullable=True),
        sa.Column("prev_lines", sa.Integer(), nullable=True),
        sa.Column("add_n", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("del_n", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("hash", sa.String(length=64), nullable=True),
        sa.Column("is_first", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.create_index("ix_changes_site_ts", "changes", ["site_id", "ts"])

    op.create_table(
        "daily_stats",
        sa.Column("d", sa.Date(), primary_key=True),
        sa.Column(
            "site_id",
            sa.Integer(),
            sa.ForeignKey("sites.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("runs", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("ok_runs", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("changes", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("add_n", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("del_n", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("sum_cost", sa.Float(), nullable=False, server_default="0"),
        sa.Column("max_cost", sa.Float(), nullable=True),
    )
    op.create_index("ix_daily_stats_site_id", "daily_stats", ["site_id"])

    op.create_table(
        "notifications",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "site_id",
            sa.Integer(),
            sa.ForeignKey("sites.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "run_id",
            sa.Integer(),
            sa.ForeignKey("runs.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("detail", sa.Text(), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="pending"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
    )
    op.create_index("ix_notifications_status", "notifications", ["status"])
    op.create_index("ix_notifications_site_id", "notifications", ["site_id"])


def downgrade() -> None:
    op.drop_index("ix_notifications_site_id", table_name="notifications")
    op.drop_index("ix_notifications_status", table_name="notifications")
    op.drop_table("notifications")
    op.drop_index("ix_daily_stats_site_id", table_name="daily_stats")
    op.drop_table("daily_stats")
    op.drop_index("ix_changes_site_ts", table_name="changes")
    op.drop_table("changes")
    op.drop_index("ix_runs_site_started", table_name="runs")
    op.drop_table("runs")
    op.drop_index("ix_snapshots_site_captured", table_name="snapshots")
    op.drop_table("snapshots")
    op.drop_table("sites")
    op.drop_table("users")
