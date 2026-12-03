"""Drop the duplicate non-unique market candle lookup index.

Revision ID: f4a2c7d91e30
Revises: e0f6a1b2c3d4
"""

from collections.abc import Sequence

from alembic import op

revision: str = "f4a2c7d91e30"
down_revision: str | None = "e0f6a1b2c3d4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # uq_candle_identity already provides the same (contract_id, timeframe, open_time)
    # B-tree lookup prefix while additionally enforcing idempotent candle identity.
    op.drop_index("ix_candles_lookup", table_name="market_candles")


def downgrade() -> None:
    op.create_index(
        "ix_candles_lookup",
        "market_candles",
        ["contract_id", "timeframe", "open_time"],
        unique=False,
    )
