"""Add hunter_signals (shadow entry-trigger signals with entry-quality records).

Revision ID: b7c8d9e0f1a2
Revises: f9a0b1c2d3e4
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "b7c8d9e0f1a2"
down_revision: str | None = "f9a0b1c2d3e4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

JSON_COL = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.create_table(
        "hunter_signals",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("contract_id", sa.Integer(), sa.ForeignKey("contracts.id"), nullable=False),
        sa.Column("symbol", sa.String(length=80), nullable=False),
        sa.Column("episode_id", sa.Integer(), sa.ForeignKey("hunter_premove_watch.id"), nullable=True),
        sa.Column("direction", sa.String(length=5), nullable=False),
        sa.Column("timeframe", sa.String(length=4), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="SIGNALLED"),
        sa.Column("detected_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("detected_price", sa.Numeric(24, 8), nullable=False),
        sa.Column("entry_zone_low", sa.Numeric(24, 8), nullable=False),
        sa.Column("entry_zone_high", sa.Numeric(24, 8), nullable=False),
        sa.Column("sl_price", sa.Numeric(24, 8), nullable=False),
        sa.Column("tp_price", sa.Numeric(24, 8), nullable=False),
        sa.Column("target_basis", sa.String(length=24), nullable=False),
        sa.Column("gross_rr", sa.Numeric(10, 3), nullable=False),
        sa.Column("net_rr", sa.Numeric(10, 3), nullable=False),
        sa.Column("risk_pct", sa.Numeric(5, 2), nullable=False, server_default="1"),
        sa.Column("evidence", JSON_COL, nullable=False),
        sa.Column("quality", JSON_COL, nullable=False),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("close_price", sa.Numeric(24, 8), nullable=True),
    )
    op.create_index("ix_hunter_signal_status", "hunter_signals", ["status", "detected_at"])
    op.create_index("ix_hunter_signal_contract", "hunter_signals", ["contract_id", "direction"])


def downgrade() -> None:
    op.drop_index("ix_hunter_signal_contract", table_name="hunter_signals")
    op.drop_index("ix_hunter_signal_status", table_name="hunter_signals")
    op.drop_table("hunter_signals")
