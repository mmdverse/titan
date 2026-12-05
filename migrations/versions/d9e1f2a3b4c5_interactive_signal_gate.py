"""Add per-chat interactive signal subscriptions and transactional outcome outbox.

Revision ID: d9e1f2a3b4c5
Revises: c8f1a2b3d4e5
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from titan.db.base import BigIntId
from titan.db.models import JSONType, Price

revision: str = "d9e1f2a3b4c5"
down_revision: str | None = "c8f1a2b3d4e5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("short_term_signal_subscriptions"):
        op.create_table(
            "short_term_signal_subscriptions",
            sa.Column(
                "signal_id",
                sa.String(36),
                sa.ForeignKey("short_term_signals.id", ondelete="CASCADE"),
                primary_key=True,
            ),
            sa.Column("chat_id", sa.String(80), primary_key=True),
            sa.Column(
                "origin_delivery_id",
                BigIntId,
                sa.ForeignKey("telegram_deliveries.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("decision", sa.String(20), nullable=False),
            sa.Column("decision_deadline", sa.DateTime(timezone=True), nullable=False),
            sa.Column("decision_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("entry_price", Price, nullable=True),
            sa.Column("monitor_status", sa.String(24), nullable=False),
            sa.Column("highest_tp", sa.Integer(), nullable=False),
            sa.Column("bars_cursor", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_price", Price, nullable=True),
            sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("context", JSONType, nullable=False),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.Index(
                "ix_st_sub_awaiting_deadline",
                "decision_deadline",
                "signal_id",
                postgresql_where=sa.text("decision = 'AWAITING'"),
            ),
            sa.Index("ix_st_sub_signal_state", "signal_id", "decision", "monitor_status"),
            sa.Index("ix_st_sub_chat_active", "chat_id", "decision", "monitor_status"),
        )

    if not inspector.has_table("short_term_subscription_events"):
        op.create_table(
            "short_term_subscription_events",
            sa.Column("id", BigIntId, primary_key=True, autoincrement=True),
            sa.Column("signal_id", sa.String(36), nullable=False),
            sa.Column("chat_id", sa.String(80), nullable=False),
            sa.Column("event_type", sa.String(24), nullable=False),
            sa.Column("previous_status", sa.String(24), nullable=False),
            sa.Column("price", Price, nullable=True),
            sa.Column("dispatch_status", sa.String(16), nullable=False),
            sa.Column("details", JSONType, nullable=False),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.UniqueConstraint("signal_id", "chat_id", "event_type", name="uq_st_sub_event"),
            sa.Index("ix_st_sub_event_dispatch", "dispatch_status", "id"),
        )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS short_term_subscription_events")
    op.execute("DROP TABLE IF EXISTS short_term_signal_subscriptions")
