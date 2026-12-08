"""Add premove_shadow_signals (C-1 Crash-Liquid SHORT research shadow).

Revision ID: a5b6c7d8e9f0
Revises: b3c4d5e6f7a8
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a5b6c7d8e9f0"
down_revision: str | None = "b3c4d5e6f7a8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "premove_shadow_signals",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("dedupe_key", sa.String(length=255), nullable=False),
        sa.Column(
            "contract_id",
            sa.Integer(),
            sa.ForeignKey("contracts.id", name="fk_premove_shadow_contract"),
            nullable=False,
        ),
        sa.Column("signal_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("timeframe", sa.String(length=8), nullable=False, server_default=sa.text("'1d'")),
        sa.Column("direction", sa.String(length=10), nullable=False, server_default=sa.text("'SHORT'")),
        sa.Column(
            "thresholds_version",
            sa.String(length=40),
            nullable=False,
            server_default=sa.text("'battery-full-sample-v1'"),
        ),
        sa.Column(
            "features",
            sa.JSON().with_variant(sa.dialects.postgresql.JSONB, "postgresql"),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("entry_open", sa.Numeric(), nullable=True),
        sa.Column("exit_close", sa.Numeric(), nullable=True),
        sa.Column("ret_1d", sa.Numeric(), nullable=True),
        sa.Column("ret_2d", sa.Numeric(), nullable=True),
        sa.Column("ret_3d", sa.Numeric(), nullable=True),
        sa.Column("ret_5d", sa.Numeric(), nullable=True),
        sa.Column("mfe_1d", sa.Numeric(), nullable=True),
        sa.Column("mae_1d", sa.Numeric(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("dedupe_key", name="uq_premove_shadow_dedupe"),
    )
    op.create_index("ix_premove_shadow_time", "premove_shadow_signals", ["signal_time"])
    op.create_index(
        "ix_premove_shadow_contract_time", "premove_shadow_signals", ["contract_id", "signal_time"]
    )


def downgrade() -> None:
    op.drop_index("ix_premove_shadow_contract_time", table_name="premove_shadow_signals")
    op.drop_index("ix_premove_shadow_time", table_name="premove_shadow_signals")
    op.drop_table("premove_shadow_signals")
