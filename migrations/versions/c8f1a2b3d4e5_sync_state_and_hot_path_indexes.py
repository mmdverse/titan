"""Add O(1) candle sync state and hot-path time indexes; drop redundant prefix indexes.

Revision ID: c8f1a2b3d4e5
Revises: 5b37d9ac8421
"""

from collections.abc import Sequence
import time

import sqlalchemy as sa
from alembic import op
from sqlalchemy.exc import OperationalError, ProgrammingError

from titan.db.base import BigIntId
from titan.db.models import JSONType

revision: str = "c8f1a2b3d4e5"
down_revision: str | None = "5b37d9ac8421"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CREATE_CONCURRENT_INDEXES: list[tuple[str, str]] = [
    (
        "ix_candles_open_time_brin",
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_candles_open_time_brin "
        "ON market_candles USING brin (open_time) WITH (pages_per_range = 32)",
    ),
    (
        "ix_tickers_observed_at_brin",
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_tickers_observed_at_brin "
        "ON market_tickers USING brin (observed_at) WITH (pages_per_range = 32)",
    ),
    (
        "ix_oi_observed_at",
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_oi_observed_at ON open_interest_history (observed_at)",
    ),
    (
        "ix_dq_contract_time",
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_dq_contract_time "
        "ON data_quality_reports (contract_id, observed_at)",
    ),
    (
        "ix_dq_observed_at_brin",
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_dq_observed_at_brin "
        "ON data_quality_reports USING brin (observed_at) WITH (pages_per_range = 32)",
    ),
    (
        "ix_telegram_retry_status",
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_telegram_retry_status "
        "ON telegram_deliveries (status, created_at) "
        "WHERE status IN ('PENDING', 'FAILED', 'RETRYABLE', 'LEASED')",
    ),
    (
        "ix_asset_scores_contract_time",
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_asset_scores_contract_time "
        "ON asset_scores (contract_id, observed_at)",
    ),
    (
        "ix_asset_rankings_contract_time",
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_asset_rankings_contract_time "
        "ON asset_rankings (contract_id, observed_at)",
    ),
    (
        "ix_regimes_contract_tf_time",
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_regimes_contract_tf_time "
        "ON market_regimes (contract_id, timeframe, observed_at)",
    ),
    (
        "ix_rotation_core_contract_time",
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_rotation_core_contract_time "
        "ON asset_rotation_history (to_tier, contract_id, observed_at)",
    ),
]

_DROP_REDUNDANT_INDEXES = [
    "ix_atl_history_lookup",
    "ix_open_interest_history_contract_id",
    "ix_data_quality_reports_contract_id",
    "ix_asset_scores_contract_id",
    "ix_asset_rankings_contract_id",
    "ix_market_regimes_contract_id",
]


def _drop_if_invalid(index_name: str) -> None:
    invalid = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT 1 FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
                "WHERE c.relname = :name AND NOT i.indisvalid"
            ),
            {"name": index_name},
        )
        .first()
    )
    if invalid:
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {index_name}")


def _is_lock_contention(exc: BaseException) -> bool:
    if isinstance(exc, OperationalError):
        return True
    orig: BaseException | None = getattr(exc, "orig", None)
    for candidate in (orig, getattr(orig, "__cause__", None)):
        code = getattr(candidate, "sqlstate", None) or getattr(candidate, "pgcode", None)
        if code in {"55P03", "40P01", "40001"}:
            return True
    return False


def _run_concurrent(sql: str, *, index_name: str | None = None, attempts: int = 3) -> None:
    """Run CONCURRENTLY DDL, cleaning up invalid leftovers and retrying brief lock contention."""
    if index_name is not None:
        _drop_if_invalid(index_name)
    for attempt in range(1, attempts + 1):
        try:
            op.execute(sql)
            return
        except (OperationalError, ProgrammingError) as exc:
            op.get_bind().rollback()
            if attempt >= attempts or not _is_lock_contention(exc):
                raise
            if index_name is not None:
                _drop_if_invalid(index_name)
            time.sleep(2)


def _create_indexes(concurrently: bool) -> None:
    if concurrently:
        op.execute("SET lock_timeout = '10s'")
        for name, sql in _CREATE_CONCURRENT_INDEXES:
            _run_concurrent(sql, index_name=name)
        for name in _DROP_REDUNDANT_INDEXES:
            _run_concurrent(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
        return

    op.create_index(
        "ix_candles_open_time_brin",
        "market_candles",
        ["open_time"],
        postgresql_using="brin",
        postgresql_with={"pages_per_range": 32},
    )
    op.create_index(
        "ix_tickers_observed_at_brin",
        "market_tickers",
        ["observed_at"],
        postgresql_using="brin",
        postgresql_with={"pages_per_range": 32},
    )
    op.create_index("ix_oi_observed_at", "open_interest_history", ["observed_at"])
    op.create_index("ix_dq_contract_time", "data_quality_reports", ["contract_id", "observed_at"])
    op.create_index(
        "ix_dq_observed_at_brin",
        "data_quality_reports",
        ["observed_at"],
        postgresql_using="brin",
        postgresql_with={"pages_per_range": 32},
    )
    op.create_index(
        "ix_telegram_retry_status",
        "telegram_deliveries",
        ["status", "created_at"],
        postgresql_where=sa.text("status IN ('PENDING', 'FAILED', 'RETRYABLE', 'LEASED')"),
    )
    op.create_index("ix_asset_scores_contract_time", "asset_scores", ["contract_id", "observed_at"])
    op.create_index("ix_asset_rankings_contract_time", "asset_rankings", ["contract_id", "observed_at"])
    op.create_index(
        "ix_regimes_contract_tf_time",
        "market_regimes",
        ["contract_id", "timeframe", "observed_at"],
    )
    op.create_index(
        "ix_rotation_core_contract_time",
        "asset_rotation_history",
        ["to_tier", "contract_id", "observed_at"],
    )
    op.drop_index("ix_atl_history_lookup", table_name="atl_historical_candles")
    op.drop_index("ix_open_interest_history_contract_id", table_name="open_interest_history")
    op.drop_index("ix_data_quality_reports_contract_id", table_name="data_quality_reports")
    op.drop_index("ix_asset_scores_contract_id", table_name="asset_scores")
    op.drop_index("ix_asset_rankings_contract_id", table_name="asset_rankings")
    op.drop_index("ix_market_regimes_contract_id", table_name="market_regimes")


def _drop_indexes(concurrently: bool) -> None:
    if concurrently:
        op.execute("SET lock_timeout = '5s'")
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_atl_history_lookup "
            "ON atl_historical_candles (contract_id, contract_fingerprint, open_time)"
        )
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_open_interest_history_contract_id "
            "ON open_interest_history (contract_id)"
        )
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_data_quality_reports_contract_id "
            "ON data_quality_reports (contract_id)"
        )
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_asset_scores_contract_id "
            "ON asset_scores (contract_id)"
        )
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_asset_rankings_contract_id "
            "ON asset_rankings (contract_id)"
        )
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_market_regimes_contract_id "
            "ON market_regimes (contract_id)"
        )
        for name in (
            "ix_telegram_retry_status",
            "ix_rotation_core_contract_time",
            "ix_regimes_contract_tf_time",
            "ix_asset_rankings_contract_time",
            "ix_asset_scores_contract_time",
            "ix_dq_observed_at_brin",
            "ix_dq_contract_time",
            "ix_oi_observed_at",
            "ix_tickers_observed_at_brin",
            "ix_candles_open_time_brin",
        ):
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
        return

    op.create_index(
        "ix_atl_history_lookup",
        "atl_historical_candles",
        ["contract_id", "contract_fingerprint", "open_time"],
    )
    op.create_index("ix_open_interest_history_contract_id", "open_interest_history", ["contract_id"])
    op.create_index("ix_data_quality_reports_contract_id", "data_quality_reports", ["contract_id"])
    op.create_index("ix_asset_scores_contract_id", "asset_scores", ["contract_id"])
    op.create_index("ix_asset_rankings_contract_id", "asset_rankings", ["contract_id"])
    op.create_index("ix_market_regimes_contract_id", "market_regimes", ["contract_id"])
    op.drop_index("ix_telegram_retry_status", table_name="telegram_deliveries")
    op.drop_index("ix_rotation_core_contract_time", table_name="asset_rotation_history")
    op.drop_index("ix_regimes_contract_tf_time", table_name="market_regimes")
    op.drop_index("ix_asset_rankings_contract_time", table_name="asset_rankings")
    op.drop_index("ix_asset_scores_contract_time", table_name="asset_scores")
    op.drop_index("ix_dq_observed_at_brin", table_name="data_quality_reports")
    op.drop_index("ix_dq_contract_time", table_name="data_quality_reports")
    op.drop_index("ix_oi_observed_at", table_name="open_interest_history")
    op.drop_index("ix_tickers_observed_at_brin", table_name="market_tickers")
    op.drop_index("ix_candles_open_time_brin", table_name="market_candles")


def _ensure_table(name: str, *columns: sa.Column) -> None:
    if not sa.inspect(op.get_bind()).has_table(name):
        op.create_table(name, *columns)


def upgrade() -> None:
    _ensure_table(
        "candle_sync_state",
        sa.Column("contract_id", BigIntId, sa.ForeignKey("contracts.id"), primary_key=True),
        sa.Column("timeframe", sa.String(8), primary_key=True),
        sa.Column("last_closed_open_time", sa.DateTime(timezone=True)),
        sa.Column("last_sync_observed_at", sa.DateTime(timezone=True)),
        sa.Column("last_sync_finished_at", sa.DateTime(timezone=True)),
        sa.Column("last_status", sa.String(24), nullable=False, server_default="PENDING"),
        sa.Column("consecutive_failures", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("quality_score", sa.Numeric(8, 4)),
        sa.Column("quality_flags", JSONType, nullable=False, server_default="[]"),
        sa.Column("last_reported_at", sa.DateTime(timezone=True)),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    _ensure_table(
        "timeframe_sync_state",
        sa.Column("timeframe", sa.String(8), primary_key=True),
        sa.Column("last_clean_observed_at", sa.DateTime(timezone=True)),
        sa.Column("last_run_at", sa.DateTime(timezone=True)),
        sa.Column("last_failed_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    _ensure_table(
        "runtime_state",
        sa.Column("key", sa.String(64), primary_key=True),
        sa.Column("value", JSONType, nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )

    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        # DISTINCT ON over uq_candle_identity(contract_id, timeframe, open_time DESC)
        # performs an index-only scan returning one latest closed bar per (contract, TF).
        op.execute(
            """
            INSERT INTO candle_sync_state (
                contract_id, timeframe, last_closed_open_time, last_sync_observed_at,
                last_sync_finished_at, last_status, consecutive_failures, quality_flags, updated_at
            )
            SELECT DISTINCT ON (contract_id, timeframe)
                contract_id, timeframe, open_time, ingested_at, ingested_at,
                'PASS', 0, '[]'::jsonb, now()
            FROM market_candles
            WHERE is_closed IS TRUE
            ORDER BY contract_id, timeframe, open_time DESC
            ON CONFLICT DO NOTHING
            """
        )
        op.execute("CREATE EXTENSION IF NOT EXISTS pg_stat_statements")
        with op.get_context().autocommit_block():
            _create_indexes(concurrently=True)
    else:
        op.execute(
            """
            INSERT INTO candle_sync_state (
                contract_id, timeframe, last_closed_open_time, last_sync_observed_at,
                last_sync_finished_at, last_status, consecutive_failures, quality_flags, updated_at
            )
            SELECT contract_id, timeframe, MAX(open_time), CURRENT_TIMESTAMP, CURRENT_TIMESTAMP,
                   'PASS', 0, '[]', CURRENT_TIMESTAMP
            FROM market_candles
            WHERE is_closed = 1
            GROUP BY contract_id, timeframe
            ON CONFLICT DO NOTHING
            """
        )
        _create_indexes(concurrently=False)


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        with op.get_context().autocommit_block():
            _drop_indexes(concurrently=True)
    else:
        _drop_indexes(concurrently=False)
    op.drop_table("runtime_state")
    op.drop_table("timeframe_sync_state")
    op.drop_table("candle_sync_state")
