"""Add persistent all-time-low backfill and alert state.

Revision ID: e0f6a1b2c3d4
Revises: 919792e09556
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "e0f6a1b2c3d4"
down_revision: str | None = "919792e09556"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

JSONType = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")
BigIntId = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
Price = sa.Numeric(precision=38, scale=18)


def upgrade() -> None:
    op.create_table(
        "atl_contract_states",
        sa.Column("id", BigIntId, autoincrement=True, nullable=False),
        sa.Column("contract_id", BigIntId, nullable=False),
        sa.Column("contract_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("history_timeframe", sa.String(length=8), nullable=False),
        sa.Column("history_cursor_before", sa.DateTime(timezone=True)),
        sa.Column("history_first_at", sa.DateTime(timezone=True)),
        sa.Column("history_exhausted_at", sa.DateTime(timezone=True)),
        sa.Column("history_has_gaps", sa.Boolean(), nullable=False),
        sa.Column("history_pages", sa.Integer(), nullable=False),
        sa.Column("atl_price", Price),
        sa.Column("atl_at", sa.DateTime(timezone=True)),
        sa.Column("provisional_low", Price),
        sa.Column("provisional_low_at", sa.DateTime(timezone=True)),
        sa.Column("last_1m_candle_at", sa.DateTime(timezone=True)),
        sa.Column("last_price", Price),
        sa.Column("last_checked_at", sa.DateTime(timezone=True)),
        sa.Column("details", JSONType, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(
            ["contract_id"], ["contracts.id"], name=op.f("fk_atl_contract_states_contract_id_contracts")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_atl_contract_states")),
        sa.UniqueConstraint("contract_id", name="uq_atl_contract_state"),
    )
    op.create_index(op.f("ix_atl_contract_states_contract_id"), "atl_contract_states", ["contract_id"])

    op.create_table(
        "atl_historical_candles",
        sa.Column("id", BigIntId, autoincrement=True, nullable=False),
        sa.Column("contract_id", BigIntId, nullable=False),
        sa.Column("contract_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("timeframe", sa.String(length=8), nullable=False),
        sa.Column("open_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("low", Price, nullable=False),
        sa.Column("high", Price, nullable=False),
        sa.Column("close", Price, nullable=False),
        sa.Column("volume", Price, nullable=False),
        sa.Column("source", sa.String(length=30), nullable=False),
        sa.ForeignKeyConstraint(
            ["contract_id"], ["contracts.id"], name=op.f("fk_atl_historical_candles_contract_id_contracts")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_atl_historical_candles")),
        sa.UniqueConstraint(
            "contract_id",
            "contract_fingerprint",
            "timeframe",
            "open_time",
            name="uq_atl_history_contract_fingerprint_time",
        ),
    )
    op.create_index(
        "ix_atl_history_lookup",
        "atl_historical_candles",
        ["contract_id", "contract_fingerprint", "open_time"],
    )

    op.create_table(
        "atl_alerts",
        sa.Column("id", BigIntId, autoincrement=True, nullable=False),
        sa.Column("contract_id", BigIntId, nullable=False),
        sa.Column("event_key", sa.String(length=255), nullable=False),
        sa.Column("event_type", sa.String(length=30), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("current_price", Price),
        sa.Column("previous_atl", Price),
        sa.Column("new_atl", Price),
        sa.Column("history_first_at", sa.DateTime(timezone=True)),
        sa.Column("history_is_complete", sa.Boolean(), nullable=False),
        sa.Column("timeframe", sa.String(length=8), nullable=False),
        sa.Column("details", JSONType, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("notified_at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(
            ["contract_id"], ["contracts.id"], name=op.f("fk_atl_alerts_contract_id_contracts")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_atl_alerts")),
        sa.UniqueConstraint("event_key", name="uq_atl_alert_event_key"),
    )
    op.create_index(op.f("ix_atl_alerts_contract_id"), "atl_alerts", ["contract_id"])
    op.create_index("ix_atl_alert_contract_time", "atl_alerts", ["contract_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_atl_alert_contract_time", table_name="atl_alerts")
    op.drop_index(op.f("ix_atl_alerts_contract_id"), table_name="atl_alerts")
    op.drop_table("atl_alerts")
    op.drop_index("ix_atl_history_lookup", table_name="atl_historical_candles")
    op.drop_table("atl_historical_candles")
    op.drop_index(op.f("ix_atl_contract_states_contract_id"), table_name="atl_contract_states")
    op.drop_table("atl_contract_states")
