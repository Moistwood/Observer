"""lease scheduling and outbox state machine

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-16

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 站点：数据库租约调度字段。next_check_at 为空表示立即到期（旧数据也如此）。
    op.add_column(
        "sites", sa.Column("next_check_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column("sites", sa.Column("leased_by", sa.String(length=128), nullable=True))
    op.add_column(
        "sites", sa.Column("leased_until", sa.DateTime(timezone=True), nullable=True)
    )
    op.create_index("ix_sites_next_check", "sites", ["next_check_at", "leased_until"])

    # 通知发件箱：占位、重试次数、下次重试时间、占位时间
    op.add_column(
        "notifications",
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "notifications",
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "notifications",
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_notifications_claim", "notifications", ["status", "next_attempt_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_notifications_claim", table_name="notifications")
    op.drop_column("notifications", "claimed_at")
    op.drop_column("notifications", "next_attempt_at")
    op.drop_column("notifications", "attempts")
    op.drop_index("ix_sites_next_check", table_name="sites")
    op.drop_column("sites", "leased_until")
    op.drop_column("sites", "leased_by")
    op.drop_column("sites", "next_check_at")
