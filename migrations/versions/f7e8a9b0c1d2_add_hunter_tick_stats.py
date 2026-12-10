"""Add hunter_tick_stats (forward-only 1m trade-flow aggregates for the Hunter engine).

Revision ID: f7e8a9b0c1d2
Revises: a5b6c7d8e9f0
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f7e8a9b0c1d2"
down_revision: str | None = "a5b6c7d8e9f0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "hunter_tick_stats",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("contract_id", sa.Integer(), sa.ForeignKey("contracts.id"), nullable=False),
        sa.Column("bucket_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("trade_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("buy_trades", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("sell_trades", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("base_volume", sa.Numeric(24, 8), nullable=False, server_default="0"),
        sa.Column("quote_volume", sa.Numeric(24, 8), nullable=False, server_default="0"),
        sa.Column("taker_buy_quote_volume", sa.Numeric(24, 8), nullable=False, server_default="0"),
        sa.Column("vwap", sa.Numeric(24, 8), nullable=True),
        sa.Column("open", sa.Numeric(24, 8), nullable=False),
        sa.Column("high", sa.Numeric(24, 8), nullable=False),
        sa.Column("low", sa.Numeric(24, 8), nullable=False),
        sa.Column("close", sa.Numeric(24, 8), nullable=False),
        sa.Column("source", sa.String(length=30), nullable=False, server_default="hunter-ws"),
        sa.Column("ingested_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_unique_constraint(
        "uq_hunter_tickstat_bucket", "hunter_tick_stats", ["contract_id", "bucket_time"]
    )
    op.create_index("ix_hunter_tickstat_bucket", "hunter_tick_stats", ["bucket_time"])
    op.create_index("ix_hunter_tickstat_contract", "hunter_tick_stats", ["contract_id"])


def downgrade() -> None:
    op.drop_index("ix_hunter_tickstat_contract", table_name="hunter_tick_stats")
    op.drop_index("ix_hunter_tickstat_bucket", table_name="hunter_tick_stats")
    op.drop_constraint("uq_hunter_tickstat_bucket", "hunter_tick_stats", type_="unique")
    op.drop_table("hunter_tick_stats")
