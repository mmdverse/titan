"""add independent floor engine, market monitoring and asset classification

Revision ID: d7e8f9a0b1c2
Revises: c5990975b931
Create Date: 2026-12-02 08:00:00.000000
"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "d7e8f9a0b1c2"
down_revision: str | None = "c5990975b931"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

JSONType = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")
Price = sa.Numeric(precision=38, scale=18)
BigIntId = sa.BigInteger().with_variant(sa.Integer(), "sqlite")


def upgrade() -> None:
    with op.batch_alter_table("contracts", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("asset_class", sa.String(length=30), nullable=False, server_default="CRYPTO")
        )
        batch_op.add_column(
            sa.Column("is_crypto", sa.Boolean(), nullable=False, server_default=sa.true())
        )
        batch_op.create_index("ix_contracts_is_crypto", ["is_crypto"], unique=False)

    op.create_table(
        "floor_levels",
        sa.Column("id", BigIntId, autoincrement=True, nullable=False),
        sa.Column("identity_key", sa.String(length=255), nullable=False),
        sa.Column("contract_id", BigIntId, nullable=False),
        sa.Column("timeframe", sa.String(length=8), nullable=False),
        sa.Column("floor_type", sa.String(length=30), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("price_low", Price, nullable=False),
        sa.Column("price_high", Price, nullable=False),
        sa.Column("reference_price", Price, nullable=False),
        sa.Column("strength_score", sa.Numeric(precision=8, scale=4), nullable=False),
        sa.Column("components", JSONType, nullable=False),
        sa.Column("touches", sa.Integer(), nullable=False),
        sa.Column("reaction_percent", Price, nullable=True),
        sa.Column("origin_time", sa.DateTime(timezone=True), nullable=True),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("details", JSONType, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["contract_id"], ["contracts.id"], name=op.f("fk_floor_levels_contract_id_contracts")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_floor_levels")),
        sa.UniqueConstraint("identity_key", name="uq_floor_identity"),
    )
    with op.batch_alter_table("floor_levels", schema=None) as batch_op:
        batch_op.create_index("ix_floor_contract_tf_active", ["contract_id", "timeframe", "is_active"], unique=False)
        batch_op.create_index("ix_floor_score", ["strength_score", "is_active"], unique=False)
        batch_op.create_index(batch_op.f("ix_floor_levels_contract_id"), ["contract_id"], unique=False)

    op.create_table(
        "floor_alerts",
        sa.Column("id", BigIntId, autoincrement=True, nullable=False),
        sa.Column("dedupe_key", sa.String(length=255), nullable=False),
        sa.Column("contract_id", BigIntId, nullable=False),
        sa.Column("floor_level_id", BigIntId, nullable=True),
        sa.Column("timeframe", sa.String(length=20), nullable=False),
        sa.Column("floor_type", sa.String(length=30), nullable=False),
        sa.Column("stage", sa.String(length=30), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("score", sa.Numeric(precision=8, scale=4), nullable=False),
        sa.Column("price", Price, nullable=False),
        sa.Column("floor_low", Price, nullable=False),
        sa.Column("floor_high", Price, nullable=False),
        sa.Column("distance_percent", Price, nullable=False),
        sa.Column("touches", sa.Integer(), nullable=False),
        sa.Column("reaction_percent", Price, nullable=True),
        sa.Column("volume_state", sa.String(length=80), nullable=True),
        sa.Column("momentum_state", sa.String(length=80), nullable=True),
        sa.Column("confirming_timeframes", JSONType, nullable=False),
        sa.Column("reasons", JSONType, nullable=False),
        sa.Column("details", JSONType, nullable=False),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("notified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["contract_id"], ["contracts.id"], name=op.f("fk_floor_alerts_contract_id_contracts")),
        sa.ForeignKeyConstraint(["floor_level_id"], ["floor_levels.id"], name=op.f("fk_floor_alerts_floor_level_id_floor_levels")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_floor_alerts")),
        sa.UniqueConstraint("dedupe_key", name="uq_floor_alert_dedupe"),
    )
    with op.batch_alter_table("floor_alerts", schema=None) as batch_op:
        batch_op.create_index("ix_floor_alert_status_stage", ["status", "stage", "created_at"], unique=False)
        batch_op.create_index("ix_floor_alert_contract_tf", ["contract_id", "timeframe", "created_at"], unique=False)
        batch_op.create_index(batch_op.f("ix_floor_alerts_contract_id"), ["contract_id"], unique=False)
        batch_op.create_index(batch_op.f("ix_floor_alerts_floor_level_id"), ["floor_level_id"], unique=False)

    op.create_table(
        "floor_alert_events",
        sa.Column("id", BigIntId, autoincrement=True, nullable=False),
        sa.Column("alert_id", BigIntId, nullable=False),
        sa.Column("event_type", sa.String(length=40), nullable=False),
        sa.Column("event_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("price", Price, nullable=True),
        sa.Column("score", sa.Numeric(precision=8, scale=4), nullable=True),
        sa.Column("details", JSONType, nullable=False),
        sa.ForeignKeyConstraint(["alert_id"], ["floor_alerts.id"], name=op.f("fk_floor_alert_events_alert_id_floor_alerts")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_floor_alert_events")),
    )
    with op.batch_alter_table("floor_alert_events", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_floor_alert_events_alert_id"), ["alert_id"], unique=False)

    op.create_table(
        "floor_settings",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("profile", sa.String(length=20), nullable=False),
        sa.Column("min_score", sa.Numeric(precision=8, scale=4), nullable=False),
        sa.Column("max_distance_percent", Price, nullable=False),
        sa.Column("min_confirmations", sa.Integer(), nullable=False),
        sa.Column("timeframes", JSONType, nullable=False),
        sa.Column("floor_types", JSONType, nullable=False),
        sa.Column("stages", JSONType, nullable=False),
        sa.Column("min_alert_interval_seconds", sa.Integer(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_floor_settings")),
    )

    op.create_table(
        "notification_settings",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("category", sa.String(length=30), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("sensitivity", sa.String(length=20), nullable=False),
        sa.Column("min_score", sa.Numeric(precision=8, scale=4), nullable=False),
        sa.Column("timeframes", JSONType, nullable=False),
        sa.Column("stages", JSONType, nullable=False),
        sa.Column("chat_ids", JSONType, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_notification_settings")),
        sa.UniqueConstraint("category", name=op.f("uq_notification_settings_category")),
    )

    op.create_table(
        "market_anomalies",
        sa.Column("id", BigIntId, autoincrement=True, nullable=False),
        sa.Column("dedupe_key", sa.String(length=255), nullable=False),
        sa.Column("contract_id", BigIntId, nullable=False),
        sa.Column("anomaly_type", sa.String(length=40), nullable=False),
        sa.Column("severity", sa.String(length=20), nullable=False),
        sa.Column("score", sa.Numeric(precision=8, scale=4), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("details", JSONType, nullable=False),
        sa.Column("notified_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["contract_id"], ["contracts.id"], name=op.f("fk_market_anomalies_contract_id_contracts")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_market_anomalies")),
        sa.UniqueConstraint("dedupe_key", name="uq_market_anomaly_dedupe"),
    )
    with op.batch_alter_table("market_anomalies", schema=None) as batch_op:
        batch_op.create_index("ix_anomaly_type_time", ["anomaly_type", "observed_at"], unique=False)
        batch_op.create_index(batch_op.f("ix_market_anomalies_contract_id"), ["contract_id"], unique=False)

    op.create_table(
        "floor_evaluation_runs",
        sa.Column("id", BigIntId, autoincrement=True, nullable=False),
        sa.Column("symbol", sa.String(length=80), nullable=False),
        sa.Column("timeframe", sa.String(length=8), nullable=False),
        sa.Column("horizon_bars", sa.Integer(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("metrics", JSONType, nullable=False),
        sa.Column("data_fingerprint", sa.String(length=128), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_floor_evaluation_runs")),
    )
    with op.batch_alter_table("floor_evaluation_runs", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_floor_evaluation_runs_symbol"), ["symbol"], unique=False)


def downgrade() -> None:
    with op.batch_alter_table("floor_evaluation_runs", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_floor_evaluation_runs_symbol"))
    op.drop_table("floor_evaluation_runs")
    with op.batch_alter_table("market_anomalies", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_market_anomalies_contract_id"))
        batch_op.drop_index("ix_anomaly_type_time")
    op.drop_table("market_anomalies")
    op.drop_table("notification_settings")
    op.drop_table("floor_settings")
    with op.batch_alter_table("floor_alert_events", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_floor_alert_events_alert_id"))
    op.drop_table("floor_alert_events")
    with op.batch_alter_table("floor_alerts", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_floor_alerts_floor_level_id"))
        batch_op.drop_index(batch_op.f("ix_floor_alerts_contract_id"))
        batch_op.drop_index("ix_floor_alert_contract_tf")
        batch_op.drop_index("ix_floor_alert_status_stage")
    op.drop_table("floor_alerts")
    with op.batch_alter_table("floor_levels", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_floor_levels_contract_id"))
        batch_op.drop_index("ix_floor_score")
        batch_op.drop_index("ix_floor_contract_tf_active")
    op.drop_table("floor_levels")
    with op.batch_alter_table("contracts", schema=None) as batch_op:
        batch_op.drop_index("ix_contracts_is_crypto")
        batch_op.drop_column("is_crypto")
        batch_op.drop_column("asset_class")
