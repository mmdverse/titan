"""Persist short-term signal transitions for notification dispatch.

Revision ID: a62d1c34e921
Revises: f4a2c7d91e30
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a62d1c34e921"
down_revision: str | None = "f4a2c7d91e30"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "short_term_lifecycle_events",
        sa.Column("id", sa.BigInteger().with_variant(sa.Integer(), "sqlite"), primary_key=True),
        sa.Column("signal_id", sa.String(36), sa.ForeignKey("short_term_signals.id"), nullable=False),
        sa.Column("previous_status", sa.String(30), nullable=False),
        sa.Column("status", sa.String(30), nullable=False),
        sa.Column("dispatch_status", sa.String(20), server_default="PENDING", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("signal_id", "status", name="uq_short_term_event_signal_status"),
    )
    op.create_index("ix_short_term_event_dispatch", "short_term_lifecycle_events", ["dispatch_status", "id"])


def downgrade() -> None:
    op.drop_index("ix_short_term_event_dispatch", table_name="short_term_lifecycle_events")
    op.drop_table("short_term_lifecycle_events")
