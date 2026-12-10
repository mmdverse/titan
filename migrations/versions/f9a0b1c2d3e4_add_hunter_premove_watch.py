"""Add hunter_premove_watch (pre-move prediction watchlist episodes, shadow-only).

Revision ID: f9a0b1c2d3e4
Revises: f7e8a9b0c1d2
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "f9a0b1c2d3e4"
down_revision: str | None = "f7e8a9b0c1d2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

JSON_COL = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.create_table(
        "hunter_premove_watch",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("contract_id", sa.Integer(), sa.ForeignKey("contracts.id"), nullable=False),
        sa.Column("timeframe", sa.String(length=4), nullable=False),
        sa.Column("direction", sa.String(length=5), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="WATCHING"),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("predicted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("predicted_price", sa.Numeric(24, 8), nullable=True),
        sa.Column("start_zone_low", sa.Numeric(24, 8), nullable=True),
        sa.Column("start_zone_high", sa.Numeric(24, 8), nullable=True),
        sa.Column("readiness", sa.Numeric(5, 4), nullable=False, server_default="0"),
        sa.Column("signs", JSON_COL, nullable=False),
        sa.Column("features", JSON_COL, nullable=False),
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
