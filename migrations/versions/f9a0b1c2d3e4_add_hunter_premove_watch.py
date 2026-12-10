"""Add hunter_premove_watch (pre-move prediction watchlist episodes, shadow-only)."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from titan.db.models import JSONType, Price

revision = "f9a0b1c2d3e4"
down_revision = "f7e8a9b0c1d2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "hunter_premove_watch",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column("contract_id", sa.BigInteger(), sa.ForeignKey("contracts.id"), nullable=False),
        sa.Column("timeframe", sa.String(length=4), nullable=False),
        sa.Column("direction", sa.String(length=5), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="WATCHING"),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("predicted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("predicted_price", Price(), nullable=True),
        sa.Column("start_zone_low", Price(), nullable=True),
        sa.Column("start_zone_high", Price(), nullable=True),
        sa.Column("readiness", sa.Numeric(5, 4), nullable=False, server_default="0"),
        sa.Column("signs", JSONType(), nullable=False),
        sa.Column("features", JSONType(), nullable=False),
        sa.Column("horizon_hours", sa.Numeric(6, 2), nullable=True),
        sa.Column("favorable_pct", sa.Numeric(10, 3), nullable=True),
        sa.Column("adverse_pct", sa.Numeric(10, 3), nullable=True),
    )
    op.create_index(
        "ix_hunter_premove_status_pred", "hunter_premove_watch", ["status", "predicted_at"]
    )
    op.create_index(
        "ix_hunter_premove_contract", "hunter_premove_watch",
        ["contract_id", "direction", "timeframe"],
    )


def downgrade() -> None:
    op.drop_index("ix_hunter_premove_contract", table_name="hunter_premove_watch")
    op.drop_index("ix_hunter_premove_status_pred", table_name="hunter_premove_watch")
    op.drop_table("hunter_premove_watch")
