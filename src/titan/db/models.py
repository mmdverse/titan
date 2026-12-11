from datetime import datetime
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from titan.db.base import Base, BigIntId, TimestampMixin

JSONType = JSON().with_variant(JSONB, "postgresql")
Price = Numeric(38, 18)


class Exchange(Base, TimestampMixin):
    __tablename__ = "exchanges"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    code: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    rest_url: Mapped[str] = mapped_column(String(255), nullable=False)
    websocket_url: Mapped[str | None] = mapped_column(String(255))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class Contract(Base, TimestampMixin):
    __tablename__ = "contracts"
    __table_args__ = (
        UniqueConstraint("exchange_id", "symbol", name="uq_contract_exchange_symbol"),
        Index("ix_contracts_tier_score", "tier", "asset_score"),
    )
    id: Mapped[int] = mapped_column(BigIntId, primary_key=True, autoincrement=True)
    exchange_id: Mapped[int] = mapped_column(ForeignKey("exchanges.id"), nullable=False)
    symbol: Mapped[str] = mapped_column(String(80), nullable=False)
    internal_symbol: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    base_asset: Mapped[str] = mapped_column(String(40), nullable=False)
    quote_asset: Mapped[str] = mapped_column(String(20), nullable=False)
    settle_asset: Mapped[str] = mapped_column(String(20), nullable=False)
    contract_type: Mapped[str] = mapped_column(String(30), nullable=False)
    trading_status: Mapped[str] = mapped_column(String(40), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    tier: Mapped[str] = mapped_column(String(20), default="UNIVERSE", nullable=False)
    tick_size: Mapped[Decimal | None] = mapped_column(Price)
    step_size: Mapped[Decimal | None] = mapped_column(Price)
    min_quantity: Mapped[Decimal | None] = mapped_column(Price)
    max_quantity: Mapped[Decimal | None] = mapped_column(Price)
    min_notional: Mapped[Decimal | None] = mapped_column(Price)
    contract_size: Mapped[Decimal | None] = mapped_column(Price)
    max_leverage: Mapped[Decimal | None] = mapped_column(Price)
    listed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    asset_score: Mapped[Decimal | None] = mapped_column(Numeric(8, 4))
    rank: Mapped[int | None] = mapped_column(Integer)
    data_quality_score: Mapped[Decimal | None] = mapped_column(Numeric(8, 4))
    selection_reason: Mapped[str | None] = mapped_column(Text)
    exclusion_reason: Mapped[str | None] = mapped_column(Text)
    asset_class: Mapped[str] = mapped_column(String(30), default="CRYPTO", nullable=False)
    is_crypto: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, index=True)
    metadata_json: Mapped[dict] = mapped_column(JSONType, default=dict, nullable=False)
    exchange = relationship("Exchange", lazy="joined")


class MarketCandle(Base):
    __tablename__ = "market_candles"
    __table_args__ = (
        # The unique constraint creates a B-tree over the same lookup key; a second
        # identical index only increases candle insert/update I/O and disk usage.
        UniqueConstraint("contract_id", "timeframe", "open_time", name="uq_candle_identity"),
        # Cross-contract recent-window scans (anomalies, retention) prune by time via BRIN
        # without paying for a second multi-gigabyte B-tree as history grows.
        Index(
            "ix_candles_open_time_brin",
            "open_time",
            postgresql_using="brin",
            postgresql_with={"pages_per_range": 32},
        ),
    )
    id: Mapped[int] = mapped_column(BigIntId, primary_key=True, autoincrement=True)
    contract_id: Mapped[int] = mapped_column(ForeignKey("contracts.id"), nullable=False)
    timeframe: Mapped[str] = mapped_column(String(8), nullable=False)
    open_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    close_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    open: Mapped[Decimal] = mapped_column(Price, nullable=False)
    high: Mapped[Decimal] = mapped_column(Price, nullable=False)
    low: Mapped[Decimal] = mapped_column(Price, nullable=False)
    close: Mapped[Decimal] = mapped_column(Price, nullable=False)
    volume: Mapped[Decimal] = mapped_column(Price, nullable=False)
    quote_volume: Mapped[Decimal | None] = mapped_column(Price)
    trade_count: Mapped[int | None] = mapped_column(Integer)
    taker_buy_base_volume: Mapped[Decimal | None] = mapped_column(Price)
    taker_buy_quote_volume: Mapped[Decimal | None] = mapped_column(Price)
    is_closed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    quality_flags: Mapped[list] = mapped_column(JSONType, default=list, nullable=False)
    source: Mapped[str] = mapped_column(String(30), default="toobit-rest", nullable=False)
    ingested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class CandleSyncState(Base):
    """O(1) per-(contract, timeframe) ingestion summary; replaces full candle history scans."""

    __tablename__ = "candle_sync_state"
    contract_id: Mapped[int] = mapped_column(ForeignKey("contracts.id"), primary_key=True)
    timeframe: Mapped[str] = mapped_column(String(8), primary_key=True)
    last_closed_open_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_sync_observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_sync_finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_status: Mapped[str] = mapped_column(String(24), nullable=False, default="PENDING")
    consecutive_failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    quality_score: Mapped[Decimal | None] = mapped_column(Numeric(8, 4))
    quality_flags: Mapped[list] = mapped_column(JSONType, default=list, nullable=False)
    last_reported_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class TimeframeSyncState(Base):
    """Latest clean shared-sync exchange timestamp per timeframe (at most one row per TF)."""

    __tablename__ = "timeframe_sync_state"
    timeframe: Mapped[str] = mapped_column(String(8), primary_key=True)
    last_clean_observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_failed_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class MarketTicker(Base):
    __tablename__ = "market_tickers"
    __table_args__ = (
        Index("ix_tickers_contract_time", "contract_id", "observed_at"),
        Index(
            "ix_tickers_observed_at_brin",
            "observed_at",
            postgresql_using="brin",
            postgresql_with={"pages_per_range": 32},
        ),
    )
    id: Mapped[int] = mapped_column(BigIntId, primary_key=True, autoincrement=True)
    contract_id: Mapped[int] = mapped_column(ForeignKey("contracts.id"), nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    exchange_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_price: Mapped[Decimal | None] = mapped_column(Price)
    mark_price: Mapped[Decimal | None] = mapped_column(Price)
    index_price: Mapped[Decimal | None] = mapped_column(Price)
    open_24h: Mapped[Decimal | None] = mapped_column(Price)
    high_24h: Mapped[Decimal | None] = mapped_column(Price)
    low_24h: Mapped[Decimal | None] = mapped_column(Price)
    volume_24h: Mapped[Decimal | None] = mapped_column(Price)
    quote_volume_24h: Mapped[Decimal | None] = mapped_column(Price)
    price_change_percent: Mapped[Decimal | None] = mapped_column(Price)
    bid_price: Mapped[Decimal | None] = mapped_column(Price)
    ask_price: Mapped[Decimal | None] = mapped_column(Price)
    bid_quantity: Mapped[Decimal | None] = mapped_column(Price)
    ask_quantity: Mapped[Decimal | None] = mapped_column(Price)
    spread_bps: Mapped[Decimal | None] = mapped_column(Price)
    funding_rate: Mapped[Decimal | None] = mapped_column(Price)
    open_interest: Mapped[Decimal | None] = mapped_column(Price)
    quality_flags: Mapped[list] = mapped_column(JSONType, default=list, nullable=False)
    is_stale: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


class OrderBookSnapshot(Base):
    __tablename__ = "orderbook_snapshots"
    id: Mapped[int] = mapped_column(BigIntId, primary_key=True, autoincrement=True)
    contract_id: Mapped[int] = mapped_column(ForeignKey("contracts.id"), nullable=False, index=True)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    bids: Mapped[list] = mapped_column(JSONType, nullable=False)
    asks: Mapped[list] = mapped_column(JSONType, nullable=False)
    spread_bps: Mapped[Decimal | None] = mapped_column(Price)
    bid_depth_notional: Mapped[Decimal | None] = mapped_column(Price)
    ask_depth_notional: Mapped[Decimal | None] = mapped_column(Price)
    imbalance: Mapped[Decimal | None] = mapped_column(Price)


class FundingHistory(Base):
    __tablename__ = "funding_history"
    __table_args__ = (UniqueConstraint("contract_id", "funding_time", name="uq_funding_contract_time"),)
    id: Mapped[int] = mapped_column(BigIntId, primary_key=True, autoincrement=True)
    contract_id: Mapped[int] = mapped_column(ForeignKey("contracts.id"), nullable=False, index=True)
    funding_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    rate: Mapped[Decimal] = mapped_column(Price, nullable=False)
    period: Mapped[str | None] = mapped_column(String(20))


class OpenInterestHistory(Base):
    __tablename__ = "open_interest_history"
    __table_args__ = (
        UniqueConstraint("contract_id", "observed_at", name="uq_oi_contract_time"),
        Index("ix_oi_observed_at", "observed_at"),
    )
    id: Mapped[int] = mapped_column(BigIntId, primary_key=True, autoincrement=True)
    # uq_oi_contract_time already covers (contract_id, observed_at); a standalone
    # contract_id index would be a redundant left-prefix B-tree.
    contract_id: Mapped[int] = mapped_column(ForeignKey("contracts.id"), nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    open_interest: Mapped[Decimal] = mapped_column(Price, nullable=False)


class DataQualityReport(Base):
    __tablename__ = "data_quality_reports"
    __table_args__ = (
        Index("ix_dq_contract_time", "contract_id", "observed_at"),
        Index(
            "ix_dq_observed_at_brin",
            "observed_at",
            postgresql_using="brin",
            postgresql_with={"pages_per_range": 32},
        ),
    )
    id: Mapped[int] = mapped_column(BigIntId, primary_key=True, autoincrement=True)
    contract_id: Mapped[int] = mapped_column(ForeignKey("contracts.id"), nullable=False)
    timeframe: Mapped[str | None] = mapped_column(String(8))
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    score: Mapped[Decimal] = mapped_column(Numeric(8, 4), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    checks: Mapped[dict] = mapped_column(JSONType, nullable=False)


class AssetScore(Base):
    __tablename__ = "asset_scores"
    __table_args__ = (
        Index("ix_asset_scores_contract_time", "contract_id", "observed_at"),
        Index("ix_asset_scores_observed_at", "observed_at"),
    )
    id: Mapped[int] = mapped_column(BigIntId, primary_key=True, autoincrement=True)
    contract_id: Mapped[int] = mapped_column(ForeignKey("contracts.id"), nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    total_score: Mapped[Decimal] = mapped_column(Numeric(8, 4), nullable=False)
    components: Mapped[dict] = mapped_column(JSONType, nullable=False)
    eligible: Mapped[bool] = mapped_column(Boolean, nullable=False)
    hard_filter_failures: Mapped[list] = mapped_column(JSONType, default=list, nullable=False)


class AssetRanking(Base):
    __tablename__ = "asset_rankings"
    __table_args__ = (
        Index("ix_asset_rankings_contract_time", "contract_id", "observed_at"),
        Index("ix_asset_rankings_observed_at", "observed_at"),
    )
    id: Mapped[int] = mapped_column(BigIntId, primary_key=True, autoincrement=True)
    contract_id: Mapped[int] = mapped_column(ForeignKey("contracts.id"), nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    tier: Mapped[str] = mapped_column(String(20), nullable=False)
    rank: Mapped[int | None] = mapped_column(Integer)
    score: Mapped[Decimal] = mapped_column(Numeric(8, 4), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)


class AssetRotationHistory(Base):
    __tablename__ = "asset_rotation_history"
    __table_args__ = (Index("ix_rotation_core_contract_time", "to_tier", "contract_id", "observed_at"),)
    id: Mapped[int] = mapped_column(BigIntId, primary_key=True, autoincrement=True)
    contract_id: Mapped[int] = mapped_column(ForeignKey("contracts.id"), nullable=False, index=True)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    from_tier: Mapped[str | None] = mapped_column(String(20))
    to_tier: Mapped[str] = mapped_column(String(20), nullable=False)
    old_rank: Mapped[int | None] = mapped_column(Integer)
    new_rank: Mapped[int | None] = mapped_column(Integer)
    old_score: Mapped[Decimal | None] = mapped_column(Numeric(8, 4))
    new_score: Mapped[Decimal | None] = mapped_column(Numeric(8, 4))
    reason: Mapped[str] = mapped_column(Text, nullable=False)


class MarketRegime(Base):
    __tablename__ = "market_regimes"
    __table_args__ = (Index("ix_regimes_contract_tf_time", "contract_id", "timeframe", "observed_at"),)
    id: Mapped[int] = mapped_column(BigIntId, primary_key=True, autoincrement=True)
    contract_id: Mapped[int] = mapped_column(ForeignKey("contracts.id"), nullable=False)
    timeframe: Mapped[str] = mapped_column(String(8), nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    regime: Mapped[str] = mapped_column(String(40), nullable=False)
    confidence: Mapped[Decimal] = mapped_column(Numeric(8, 4), nullable=False)
    features: Mapped[dict] = mapped_column(JSONType, nullable=False)


class StrategyDefinition(Base, TimestampMixin):
    __tablename__ = "strategy_definitions"
    __table_args__ = (UniqueConstraint("name", "version", name="uq_strategy_name_version"),)
    id: Mapped[int] = mapped_column(BigIntId, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    version: Mapped[str] = mapped_column(String(30), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(30), default="RESEARCH", nullable=False)
    parameters: Mapped[dict] = mapped_column(JSONType, default=dict, nullable=False)
    compatible_regimes: Mapped[list] = mapped_column(JSONType, default=list, nullable=False)
    source_reference: Mapped[str | None] = mapped_column(String(500))


class BacktestRun(Base):
    __tablename__ = "backtest_runs"
    id: Mapped[int] = mapped_column(BigIntId, primary_key=True, autoincrement=True)
    strategy_id: Mapped[int] = mapped_column(
        ForeignKey("strategy_definitions.id"), nullable=False, index=True
    )
    contract_id: Mapped[int | None] = mapped_column(ForeignKey("contracts.id"), index=True)
    direction: Mapped[str] = mapped_column(String(10), nullable=False)
    timeframe: Mapped[str] = mapped_column(String(8), nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    data_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    data_end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    parameters: Mapped[dict] = mapped_column(JSONType, nullable=False)
    metrics: Mapped[dict] = mapped_column(JSONType, default=dict, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    data_fingerprint: Mapped[str] = mapped_column(String(128), nullable=False)
    error: Mapped[str | None] = mapped_column(Text)
    trades = relationship("BacktestTrade", back_populates="run", cascade="all, delete-orphan")


class BacktestTrade(Base):
    __tablename__ = "backtest_trades"
    id: Mapped[int] = mapped_column(BigIntId, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("backtest_runs.id"), nullable=False, index=True)
    direction: Mapped[str] = mapped_column(String(10), nullable=False)
    entry_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    exit_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    entry_price: Mapped[Decimal] = mapped_column(Price, nullable=False)
    exit_price: Mapped[Decimal] = mapped_column(Price, nullable=False)
    quantity: Mapped[Decimal] = mapped_column(Price, nullable=False)
    leverage: Mapped[Decimal] = mapped_column(Price, nullable=False)
    gross_pnl: Mapped[Decimal] = mapped_column(Price, nullable=False)
    fees: Mapped[Decimal] = mapped_column(Price, nullable=False)
    slippage_cost: Mapped[Decimal] = mapped_column(Price, nullable=False)
    funding_cost: Mapped[Decimal] = mapped_column(Price, nullable=False)
    net_pnl: Mapped[Decimal] = mapped_column(Price, nullable=False)
    exit_reason: Mapped[str] = mapped_column(String(30), nullable=False)
    details: Mapped[dict] = mapped_column(JSONType, default=dict, nullable=False)
    run = relationship("BacktestRun", back_populates="trades")


class ValidationResult(Base):
    __tablename__ = "validation_results"
    id: Mapped[int] = mapped_column(BigIntId, primary_key=True, autoincrement=True)
    strategy_id: Mapped[int] = mapped_column(
        ForeignKey("strategy_definitions.id"), nullable=False, index=True
    )
    contract_id: Mapped[int | None] = mapped_column(ForeignKey("contracts.id"), index=True)
    method: Mapped[str] = mapped_column(String(40), nullable=False)
    status: Mapped[str] = mapped_column(String(30), nullable=False)
    passed: Mapped[bool] = mapped_column(Boolean, nullable=False)
    metrics: Mapped[dict] = mapped_column(JSONType, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class StrategyAssignment(Base, TimestampMixin):
    __tablename__ = "strategy_assignments"
    __table_args__ = (
        UniqueConstraint(
            "contract_id", "strategy_id", "direction", "timeframe", name="uq_strategy_assignment_scope"
        ),
        Index("ix_strategy_assignment_status", "status", "contract_id"),
    )
    id: Mapped[int] = mapped_column(BigIntId, primary_key=True, autoincrement=True)
    contract_id: Mapped[int] = mapped_column(ForeignKey("contracts.id"), nullable=False, index=True)
    strategy_id: Mapped[int] = mapped_column(
        ForeignKey("strategy_definitions.id"), nullable=False, index=True
    )
    direction: Mapped[str] = mapped_column(String(10), nullable=False)
    timeframe: Mapped[str] = mapped_column(String(8), nullable=False)
    status: Mapped[str] = mapped_column(String(30), default="RESEARCH", nullable=False)
    score: Mapped[Decimal | None] = mapped_column(Numeric(12, 6))
    validation_metrics: Mapped[dict] = mapped_column(JSONType, default=dict, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)


class Signal(Base):
    __tablename__ = "signals"
    __table_args__ = (
        UniqueConstraint("dedupe_key", name="uq_signal_dedupe_key"),
        Index("ix_signals_status_created", "status", "created_at"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    contract_id: Mapped[int] = mapped_column(ForeignKey("contracts.id"), nullable=False, index=True)
    strategy_id: Mapped[int] = mapped_column(
        ForeignKey("strategy_definitions.id"), nullable=False, index=True
    )
    direction: Mapped[str] = mapped_column(String(10), nullable=False)
    timeframe: Mapped[str] = mapped_column(String(8), nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="PENDING", nullable=False)
    entry_low: Mapped[Decimal] = mapped_column(Price, nullable=False)
    entry_high: Mapped[Decimal] = mapped_column(Price, nullable=False)
    stop_loss: Mapped[Decimal] = mapped_column(Price, nullable=False)
    tp1: Mapped[Decimal] = mapped_column(Price, nullable=False)
    tp2: Mapped[Decimal | None] = mapped_column(Price)
    tp3: Mapped[Decimal | None] = mapped_column(Price)
    risk_reward: Mapped[Decimal] = mapped_column(Price, nullable=False)
    signal_score: Mapped[Decimal] = mapped_column(Numeric(8, 4), nullable=False)
    asset_score: Mapped[Decimal] = mapped_column(Numeric(8, 4), nullable=False)
    market_regime: Mapped[str] = mapped_column(String(40), nullable=False)
    confirmations: Mapped[dict] = mapped_column(JSONType, nullable=False)
    risk_details: Mapped[dict] = mapped_column(JSONType, nullable=False)
    invalidation_condition: Mapped[str] = mapped_column(Text, nullable=False)
    data_timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    dedupe_key: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    events = relationship("SignalEvent", back_populates="signal", cascade="all, delete-orphan")


class SignalEvent(Base):
    __tablename__ = "signal_events"
    id: Mapped[int] = mapped_column(BigIntId, primary_key=True, autoincrement=True)
    signal_id: Mapped[str] = mapped_column(ForeignKey("signals.id"), nullable=False, index=True)
    event_type: Mapped[str] = mapped_column(String(40), nullable=False)
    event_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    price: Mapped[Decimal | None] = mapped_column(Price)
    quantity_fraction: Mapped[Decimal | None] = mapped_column(Price)
    realized_pnl: Mapped[Decimal | None] = mapped_column(Price)
    details: Mapped[dict] = mapped_column(JSONType, default=dict, nullable=False)
    signal = relationship("Signal", back_populates="events")


class SignalPerformance(Base):
    __tablename__ = "signal_performance"
    signal_id: Mapped[str] = mapped_column(ForeignKey("signals.id"), primary_key=True)
    closed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    outcome: Mapped[str] = mapped_column(String(30), nullable=False)
    gross_pnl: Mapped[Decimal] = mapped_column(Price, nullable=False)
    fees: Mapped[Decimal] = mapped_column(Price, nullable=False)
    slippage_cost: Mapped[Decimal] = mapped_column(Price, nullable=False)
    funding_cost: Mapped[Decimal] = mapped_column(Price, nullable=False)
    net_pnl: Mapped[Decimal] = mapped_column(Price, nullable=False)
    r_multiple: Mapped[Decimal] = mapped_column(Price, nullable=False)
    roi_percent: Mapped[Decimal] = mapped_column(Price, nullable=False)
    holding_seconds: Mapped[int] = mapped_column(Integer, nullable=False)


class PaperAccount(Base, TimestampMixin):
    __tablename__ = "paper_accounts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    currency: Mapped[str] = mapped_column(String(20), default="USDT", nullable=False)
    starting_balance: Mapped[Decimal] = mapped_column(Price, nullable=False)
    balance: Mapped[Decimal] = mapped_column(Price, nullable=False)
    equity: Mapped[Decimal] = mapped_column(Price, nullable=False)
    realized_pnl: Mapped[Decimal] = mapped_column(Price, default=0, nullable=False)
    max_drawdown: Mapped[Decimal] = mapped_column(Price, default=0, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class PaperTrade(Base):
    __tablename__ = "paper_trades"
    id: Mapped[int] = mapped_column(BigIntId, primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("paper_accounts.id"), nullable=False, index=True)
    signal_id: Mapped[str | None] = mapped_column(ForeignKey("signals.id"), index=True)
    contract_id: Mapped[int] = mapped_column(ForeignKey("contracts.id"), nullable=False, index=True)
    direction: Mapped[str] = mapped_column(String(10), nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="OPEN", nullable=False)
    entry_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    exit_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    entry_price: Mapped[Decimal] = mapped_column(Price, nullable=False)
    exit_price: Mapped[Decimal | None] = mapped_column(Price)
    quantity: Mapped[Decimal] = mapped_column(Price, nullable=False)
    leverage: Mapped[Decimal] = mapped_column(Price, nullable=False)
    stop_loss: Mapped[Decimal] = mapped_column(Price, nullable=False)
    take_profits: Mapped[list] = mapped_column(JSONType, nullable=False)
    fees: Mapped[Decimal] = mapped_column(Price, default=0, nullable=False)
    slippage_cost: Mapped[Decimal] = mapped_column(Price, default=0, nullable=False)
    funding_cost: Mapped[Decimal] = mapped_column(Price, default=0, nullable=False)
    net_pnl: Mapped[Decimal] = mapped_column(Price, default=0, nullable=False)
    details: Mapped[dict] = mapped_column(JSONType, default=dict, nullable=False)


class PortfolioRiskSnapshot(Base):
    __tablename__ = "portfolio_risk_snapshots"
    id: Mapped[int] = mapped_column(BigIntId, primary_key=True, autoincrement=True)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    active_signals: Mapped[int] = mapped_column(Integer, nullable=False)
    gross_exposure: Mapped[Decimal] = mapped_column(Price, nullable=False)
    net_exposure: Mapped[Decimal] = mapped_column(Price, nullable=False)
    aggregate_risk: Mapped[Decimal] = mapped_column(Price, nullable=False)
    daily_pnl: Mapped[Decimal] = mapped_column(Price, nullable=False)
    weekly_pnl: Mapped[Decimal] = mapped_column(Price, nullable=False)
    max_drawdown: Mapped[Decimal] = mapped_column(Price, nullable=False)
    details: Mapped[dict] = mapped_column(JSONType, default=dict, nullable=False)


class SystemEvent(Base):
    __tablename__ = "system_events"
    id: Mapped[int] = mapped_column(BigIntId, primary_key=True, autoincrement=True)
    observed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    level: Mapped[str] = mapped_column(String(20), nullable=False)
    component: Mapped[str] = mapped_column(String(80), nullable=False)
    event_type: Mapped[str] = mapped_column(String(80), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    details: Mapped[dict] = mapped_column(JSONType, default=dict, nullable=False)


class RuntimeState(Base):
    """Single-row hot-updated cursors (Telegram offset, ATL rotation) without SystemEvent bloat."""

    __tablename__ = "runtime_state"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[dict] = mapped_column(JSONType, default=dict, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class ApiHealthLog(Base):
    __tablename__ = "api_health_logs"
    id: Mapped[int] = mapped_column(BigIntId, primary_key=True, autoincrement=True)
    service: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    observed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    healthy: Mapped[bool] = mapped_column(Boolean, nullable=False)
    latency_ms: Mapped[Decimal | None] = mapped_column(Price)
    status_code: Mapped[int | None] = mapped_column(Integer)
    error: Mapped[str | None] = mapped_column(Text)


class JobRun(Base):
    __tablename__ = "job_runs"
    id: Mapped[int] = mapped_column(BigIntId, primary_key=True, autoincrement=True)
    job_name: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    cpu_seconds: Mapped[Decimal | None] = mapped_column(Price)
    memory_mb: Mapped[Decimal | None] = mapped_column(Price)
    retry_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    error: Mapped[str | None] = mapped_column(Text)
    details: Mapped[dict] = mapped_column(JSONType, default=dict, nullable=False)


class JobLock(Base):
    __tablename__ = "job_locks"
    job_name: Mapped[str] = mapped_column(String(100), primary_key=True)
    owner_id: Mapped[str] = mapped_column(String(100), nullable=False)
    acquired_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class TelegramDelivery(Base):
    __tablename__ = "telegram_deliveries"
    __table_args__ = (
        UniqueConstraint("dedupe_key", name="uq_telegram_dedupe"),
        Index(
            "ix_telegram_retry_status",
            "status",
            "created_at",
            postgresql_where=text("status IN ('PENDING', 'FAILED', 'RETRYABLE', 'LEASED')"),
        ),
    )
    id: Mapped[int] = mapped_column(BigIntId, primary_key=True, autoincrement=True)
    dedupe_key: Mapped[str] = mapped_column(String(255), nullable=False)
    chat_id: Mapped[str] = mapped_column(String(80), nullable=False)
    message_type: Mapped[str] = mapped_column(String(50), nullable=False)
    payload: Mapped[dict] = mapped_column(JSONType, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    telegram_message_id: Mapped[str | None] = mapped_column(String(80))
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class FloorLevel(Base, TimestampMixin):
    __tablename__ = "floor_levels"
    __table_args__ = (
        UniqueConstraint("identity_key", name="uq_floor_identity"),
        Index("ix_floor_contract_tf_active", "contract_id", "timeframe", "is_active"),
        Index("ix_floor_score", "strength_score", "is_active"),
    )
    id: Mapped[int] = mapped_column(BigIntId, primary_key=True, autoincrement=True)
    identity_key: Mapped[str] = mapped_column(String(255), nullable=False)
    contract_id: Mapped[int] = mapped_column(ForeignKey("contracts.id"), nullable=False, index=True)
    timeframe: Mapped[str] = mapped_column(String(8), nullable=False)
    floor_type: Mapped[str] = mapped_column(String(30), nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="ACTIVE", nullable=False)
    price_low: Mapped[Decimal] = mapped_column(Price, nullable=False)
    price_high: Mapped[Decimal] = mapped_column(Price, nullable=False)
    reference_price: Mapped[Decimal] = mapped_column(Price, nullable=False)
    strength_score: Mapped[Decimal] = mapped_column(Numeric(8, 4), nullable=False)
    components: Mapped[dict] = mapped_column(JSONType, default=dict, nullable=False)
    touches: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    reaction_percent: Mapped[Decimal | None] = mapped_column(Price)
    origin_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    details: Mapped[dict] = mapped_column(JSONType, default=dict, nullable=False)


class FloorAlert(Base, TimestampMixin):
    __tablename__ = "floor_alerts"
    __table_args__ = (
        UniqueConstraint("dedupe_key", name="uq_floor_alert_dedupe"),
        Index("ix_floor_alert_status_stage", "status", "stage", "created_at"),
        Index("ix_floor_alert_contract_tf", "contract_id", "timeframe", "created_at"),
    )
    id: Mapped[int] = mapped_column(BigIntId, primary_key=True, autoincrement=True)
    dedupe_key: Mapped[str] = mapped_column(String(255), nullable=False)
    contract_id: Mapped[int] = mapped_column(ForeignKey("contracts.id"), nullable=False, index=True)
    floor_level_id: Mapped[int | None] = mapped_column(ForeignKey("floor_levels.id"), index=True)
    timeframe: Mapped[str] = mapped_column(String(20), nullable=False)
    floor_type: Mapped[str] = mapped_column(String(30), nullable=False)
    stage: Mapped[str] = mapped_column(String(30), nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="NEW", nullable=False)
    score: Mapped[Decimal] = mapped_column(Numeric(8, 4), nullable=False)
    price: Mapped[Decimal] = mapped_column(Price, nullable=False)
    floor_low: Mapped[Decimal] = mapped_column(Price, nullable=False)
    floor_high: Mapped[Decimal] = mapped_column(Price, nullable=False)
    distance_percent: Mapped[Decimal] = mapped_column(Price, nullable=False)
    touches: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    reaction_percent: Mapped[Decimal | None] = mapped_column(Price)
    volume_state: Mapped[str | None] = mapped_column(String(80))
    momentum_state: Mapped[str | None] = mapped_column(String(80))
    confirming_timeframes: Mapped[list] = mapped_column(JSONType, default=list, nullable=False)
    reasons: Mapped[list] = mapped_column(JSONType, default=list, nullable=False)
    details: Mapped[dict] = mapped_column(JSONType, default=dict, nullable=False)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class FloorAlertEvent(Base):
    __tablename__ = "floor_alert_events"
    id: Mapped[int] = mapped_column(BigIntId, primary_key=True, autoincrement=True)
    alert_id: Mapped[int] = mapped_column(ForeignKey("floor_alerts.id"), nullable=False, index=True)
    event_type: Mapped[str] = mapped_column(String(40), nullable=False)
    event_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    price: Mapped[Decimal | None] = mapped_column(Price)
    score: Mapped[Decimal | None] = mapped_column(Numeric(8, 4))
    details: Mapped[dict] = mapped_column(JSONType, default=dict, nullable=False)


class FloorSettings(Base, TimestampMixin):
    __tablename__ = "floor_settings"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    profile: Mapped[str] = mapped_column(String(20), default="BALANCED", nullable=False)
    min_score: Mapped[Decimal] = mapped_column(Numeric(8, 4), default=55, nullable=False)
    max_distance_percent: Mapped[Decimal] = mapped_column(Price, default=1, nullable=False)
    min_confirmations: Mapped[int] = mapped_column(Integer, default=2, nullable=False)
    timeframes: Mapped[list] = mapped_column(JSONType, default=list, nullable=False)
    floor_types: Mapped[list] = mapped_column(JSONType, default=list, nullable=False)
    stages: Mapped[list] = mapped_column(JSONType, default=list, nullable=False)
    min_alert_interval_seconds: Mapped[int] = mapped_column(Integer, default=900, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class ATLContractState(Base, TimestampMixin):
    __tablename__ = "atl_contract_states"
    __table_args__ = (UniqueConstraint("contract_id", name="uq_atl_contract_state"),)

    id: Mapped[int] = mapped_column(BigIntId, primary_key=True, autoincrement=True)
    contract_id: Mapped[int] = mapped_column(ForeignKey("contracts.id"), nullable=False, index=True)
    contract_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(24), default="BOOTSTRAPPING", nullable=False)
    history_timeframe: Mapped[str] = mapped_column(String(8), default="1d", nullable=False)
    history_cursor_before: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    history_first_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    history_exhausted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    history_has_gaps: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    history_pages: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    atl_price: Mapped[Decimal | None] = mapped_column(Price)
    atl_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    provisional_low: Mapped[Decimal | None] = mapped_column(Price)
    provisional_low_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_1m_candle_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_price: Mapped[Decimal | None] = mapped_column(Price)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    details: Mapped[dict] = mapped_column(JSONType, default=dict, nullable=False)


class ATLHistoricalCandle(Base):
    __tablename__ = "atl_historical_candles"
    __table_args__ = (
        UniqueConstraint(
            "contract_id",
            "contract_fingerprint",
            "timeframe",
            "open_time",
            name="uq_atl_history_contract_fingerprint_time",
        ),
        # ix_atl_history_lookup was removed: uq_atl_history_contract_fingerprint_time
        # already has the identical (contract_id, contract_fingerprint, ...) prefix.
    )

    id: Mapped[int] = mapped_column(BigIntId, primary_key=True, autoincrement=True)
    contract_id: Mapped[int] = mapped_column(ForeignKey("contracts.id"), nullable=False)
    contract_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    timeframe: Mapped[str] = mapped_column(String(8), nullable=False)
    open_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    low: Mapped[Decimal] = mapped_column(Price, nullable=False)
    high: Mapped[Decimal] = mapped_column(Price, nullable=False)
    close: Mapped[Decimal] = mapped_column(Price, nullable=False)
    volume: Mapped[Decimal] = mapped_column(Price, nullable=False)
    source: Mapped[str] = mapped_column(String(30), default="toobit-rest", nullable=False)


class ATLAlert(Base):
    __tablename__ = "atl_alerts"
    __table_args__ = (
        UniqueConstraint("event_key", name="uq_atl_alert_event_key"),
        Index("ix_atl_alert_contract_time", "contract_id", "created_at"),
    )
    id: Mapped[int] = mapped_column(BigIntId, primary_key=True, autoincrement=True)
    contract_id: Mapped[int] = mapped_column(ForeignKey("contracts.id"), nullable=False, index=True)
    event_key: Mapped[str] = mapped_column(String(255), nullable=False)
    event_type: Mapped[str] = mapped_column(String(30), nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    current_price: Mapped[Decimal | None] = mapped_column(Price)
    previous_atl: Mapped[Decimal | None] = mapped_column(Price)
    new_atl: Mapped[Decimal | None] = mapped_column(Price)
    history_first_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    history_is_complete: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    timeframe: Mapped[str] = mapped_column(String(8), default="1m", nullable=False)
    details: Mapped[dict] = mapped_column(JSONType, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class NotificationSetting(Base, TimestampMixin):
    __tablename__ = "notification_settings"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    category: Mapped[str] = mapped_column(String(30), unique=True, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    sensitivity: Mapped[str] = mapped_column(String(20), default="BALANCED", nullable=False)
    min_score: Mapped[Decimal] = mapped_column(Numeric(8, 4), default=55, nullable=False)
    timeframes: Mapped[list] = mapped_column(JSONType, default=list, nullable=False)
    stages: Mapped[list] = mapped_column(JSONType, default=list, nullable=False)
    chat_ids: Mapped[list] = mapped_column(JSONType, default=list, nullable=False)


class MarketAnomaly(Base):
    __tablename__ = "market_anomalies"
    __table_args__ = (
        UniqueConstraint("dedupe_key", name="uq_market_anomaly_dedupe"),
        Index("ix_anomaly_type_time", "anomaly_type", "observed_at"),
    )
    id: Mapped[int] = mapped_column(BigIntId, primary_key=True, autoincrement=True)
    dedupe_key: Mapped[str] = mapped_column(String(255), nullable=False)
    contract_id: Mapped[int] = mapped_column(ForeignKey("contracts.id"), nullable=False, index=True)
    anomaly_type: Mapped[str] = mapped_column(String(40), nullable=False)
    severity: Mapped[str] = mapped_column(String(20), nullable=False)
    score: Mapped[Decimal] = mapped_column(Numeric(8, 4), nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    details: Mapped[dict] = mapped_column(JSONType, default=dict, nullable=False)
    notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class FloorEvaluationRun(Base):
    __tablename__ = "floor_evaluation_runs"
    id: Mapped[int] = mapped_column(BigIntId, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    timeframe: Mapped[str] = mapped_column(String(8), nullable=False)
    horizon_bars: Mapped[int] = mapped_column(Integer, nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    metrics: Mapped[dict] = mapped_column(JSONType, nullable=False)
    data_fingerprint: Mapped[str] = mapped_column(String(128), nullable=False)


class ShortTermSignal(Base, TimestampMixin):
    """Independent short-horizon technical signal; not a validated strategy assignment."""

    __tablename__ = "short_term_signals"
    __table_args__ = (
        UniqueConstraint("dedupe_key", name="uq_short_term_signal_dedupe"),
        Index("ix_short_term_signal_status_time", "status", "signal_time"),
        Index("ix_short_term_signal_scope", "contract_id", "timeframe", "direction"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    contract_id: Mapped[int] = mapped_column(ForeignKey("contracts.id"), nullable=False, index=True)
    setup: Mapped[str] = mapped_column(String(40), nullable=False)
    direction: Mapped[str] = mapped_column(String(10), nullable=False)
    timeframe: Mapped[str] = mapped_column(String(8), nullable=False)
    status: Mapped[str] = mapped_column(String(30), default="NEW", nullable=False)
    score: Mapped[Decimal] = mapped_column(Numeric(8, 4), nullable=False)
    entry_low: Mapped[Decimal] = mapped_column(Price, nullable=False)
    entry_high: Mapped[Decimal] = mapped_column(Price, nullable=False)
    stop_loss: Mapped[Decimal] = mapped_column(Price, nullable=False)
    tp1: Mapped[Decimal] = mapped_column(Price, nullable=False)
    tp2: Mapped[Decimal | None] = mapped_column(Price)
    tp3: Mapped[Decimal | None] = mapped_column(Price)
    risk_reward: Mapped[Decimal] = mapped_column(Price, nullable=False)
    signal_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    data_timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    reasons: Mapped[list] = mapped_column(JSONType, default=list, nullable=False)
    indicators: Mapped[dict] = mapped_column(JSONType, default=dict, nullable=False)
    context: Mapped[dict] = mapped_column(JSONType, default=dict, nullable=False)
    dedupe_key: Mapped[str] = mapped_column(String(255), nullable=False)
    notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ShortTermLifecycleEvent(Base):
    """Durable transition awaiting notification dispatch, committed with the signal state."""

    __tablename__ = "short_term_lifecycle_events"
    __table_args__ = (
        UniqueConstraint("signal_id", "status", name="uq_short_term_event_signal_status"),
        Index("ix_short_term_event_dispatch", "dispatch_status", "id"),
    )
    id: Mapped[int] = mapped_column(BigIntId, primary_key=True, autoincrement=True)
    signal_id: Mapped[str] = mapped_column(ForeignKey("short_term_signals.id"), nullable=False)
    previous_status: Mapped[str] = mapped_column(String(30), nullable=False)
    status: Mapped[str] = mapped_column(String(30), nullable=False)
    dispatch_status: Mapped[str] = mapped_column(String(20), default="PENDING", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ShortTermSettings(Base, TimestampMixin):
    __tablename__ = "short_term_settings"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    min_score: Mapped[Decimal] = mapped_column(Numeric(8, 4), default=68, nullable=False)
    min_risk_reward: Mapped[Decimal] = mapped_column(Price, default=1.5, nullable=False)
    timeframes: Mapped[list] = mapped_column(JSONType, default=list, nullable=False)
    cooldown_minutes: Mapped[int] = mapped_column(Integer, default=30, nullable=False)
    max_signals_per_scan: Mapped[int] = mapped_column(Integer, default=25, nullable=False)
    max_spread_bps: Mapped[Decimal] = mapped_column(Price, default=30, nullable=False)
    min_quote_volume_24h: Mapped[Decimal] = mapped_column(Price, default=100_000, nullable=False)


class DayHuntSettings(Base, TimestampMixin):
    """Single-row settings for the Day Hunt engine (موتور شکار روز).

    The engine scans the same universe as the short-term engine for closed 1d
    bars showing volatility-compression release with ignition characteristics.
    It dispatches to Telegram only for families validated under the same gate
    battery; everything else is suppressed (counted, never sent).
    """

    __tablename__ = "day_hunt_settings"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    min_quote_volume_24h: Mapped[Decimal] = mapped_column(Price, default=1_000_000, nullable=False)
    cooldown_minutes: Mapped[int] = mapped_column(Integer, default=1440, nullable=False)
    max_signals_per_scan: Mapped[int] = mapped_column(Integer, default=5, nullable=False)


class MarketOverviewSnapshot(Base):
    __tablename__ = "market_overview_snapshots"
    id: Mapped[int] = mapped_column(BigIntId, primary_key=True, autoincrement=True)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    contracts_observed: Mapped[int] = mapped_column(Integer, nullable=False)
    advancers: Mapped[int] = mapped_column(Integer, nullable=False)
    decliners: Mapped[int] = mapped_column(Integer, nullable=False)
    unchanged: Mapped[int] = mapped_column(Integer, nullable=False)
    median_change_percent: Mapped[Decimal | None] = mapped_column(Price)
    average_change_percent: Mapped[Decimal | None] = mapped_column(Price)
    total_quote_volume_24h: Mapped[Decimal | None] = mapped_column(Price)
    btc_change_percent: Mapped[Decimal | None] = mapped_column(Price)
    eth_change_percent: Mapped[Decimal | None] = mapped_column(Price)
    stale_tickers: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    strongest: Mapped[list] = mapped_column(JSONType, default=list, nullable=False)
    weakest: Mapped[list] = mapped_column(JSONType, default=list, nullable=False)
    details: Mapped[dict] = mapped_column(JSONType, default=dict, nullable=False)


class MarketCondition(Base):
    __tablename__ = "market_conditions"
    __table_args__ = (
        UniqueConstraint("dedupe_key", name="uq_market_condition_dedupe"),
        Index("ix_market_condition_type_time", "condition_type", "observed_at"),
    )
    id: Mapped[int] = mapped_column(BigIntId, primary_key=True, autoincrement=True)
    dedupe_key: Mapped[str] = mapped_column(String(255), nullable=False)
    condition_type: Mapped[str] = mapped_column(String(50), nullable=False)
    severity: Mapped[str] = mapped_column(String(20), nullable=False)
    score: Mapped[Decimal] = mapped_column(Numeric(8, 4), nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    details: Mapped[dict] = mapped_column(JSONType, default=dict, nullable=False)
    notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ShortTermSelectionWindow(Base):
    """Deprecated (5-minute selection cap removed 2026-12-07); table retained for DB compatibility."""

    __tablename__ = "short_term_selection_windows"
    window_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    status: Mapped[str] = mapped_column(String(16), default="OPEN", nullable=False)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ShortTermSignalSubscription(Base):
    """Per-chat user decision and live-guard entry state for an interactive short-term signal."""

    __tablename__ = "short_term_signal_subscriptions"
    __table_args__ = (
        Index(
            "ix_st_sub_awaiting_deadline",
            "decision_deadline",
            "signal_id",
            postgresql_where=text("decision = 'AWAITING'"),
        ),
        Index("ix_st_sub_signal_state", "signal_id", "decision", "monitor_status"),
        Index("ix_st_sub_chat_active", "chat_id", "decision", "monitor_status"),
    )
    signal_id: Mapped[str] = mapped_column(
        ForeignKey("short_term_signals.id", ondelete="CASCADE"), primary_key=True
    )
    chat_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    origin_delivery_id: Mapped[int | None] = mapped_column(
        BigIntId, ForeignKey("telegram_deliveries.id", ondelete="SET NULL")
    )
    decision: Mapped[str] = mapped_column(String(20), default="AWAITING", nullable=False)
    decision_deadline: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    decision_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    entry_price: Mapped[Decimal | None] = mapped_column(Price)
    monitor_status: Mapped[str] = mapped_column(String(24), default="NONE", nullable=False)
    highest_tp: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    bars_cursor: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_price: Mapped[Decimal | None] = mapped_column(Price)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    context: Mapped[dict] = mapped_column(JSONType, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class ShortTermSubscriptionEvent(Base):
    """Durable per-chat TP/SL/timeout outbox committed atomically with subscription state."""

    __tablename__ = "short_term_subscription_events"
    __table_args__ = (
        UniqueConstraint("signal_id", "chat_id", "event_type", name="uq_st_sub_event"),
        Index("ix_st_sub_event_dispatch", "dispatch_status", "id"),
    )
    id: Mapped[int] = mapped_column(BigIntId, primary_key=True, autoincrement=True)
    signal_id: Mapped[str] = mapped_column(String(36), nullable=False)
    chat_id: Mapped[str] = mapped_column(String(80), nullable=False)
    event_type: Mapped[str] = mapped_column(String(24), nullable=False)
    previous_status: Mapped[str] = mapped_column(String(24), default="ENTERED", nullable=False)
    price: Mapped[Decimal | None] = mapped_column(Price)
    dispatch_status: Mapped[str] = mapped_column(String(16), default="PENDING", nullable=False)
    details: Mapped[dict] = mapped_column(JSONType, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class ShortTermSelectionCandidate(Base):
    """Deprecated (5-minute selection cap removed 2026-12-07); table retained for DB compatibility."""

    __tablename__ = "short_term_selection_candidates"
    __table_args__ = (Index("ix_short_term_selection_window", "window_start", "state"),)
    signal_id: Mapped[str] = mapped_column(ForeignKey("short_term_signals.id"), primary_key=True)
    window_start: Mapped[datetime] = mapped_column(
        ForeignKey("short_term_selection_windows.window_start"), nullable=False
    )
    discovered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    data_quality: Mapped[Decimal | None] = mapped_column(Numeric(8, 4))
    state: Mapped[str] = mapped_column(String(16), default="PENDING", nullable=False)
    dispatch_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PremoveShadowSignal(Base):
    """C-1 «Crash-Liquid SHORT» shadow observations — informational only, never dispatched.

    Research-shadow for the pre-move hunter battery; NOT a validated strategy.
    Every row is a hypothetical 1-day short (enter at next 1d open, exit at next 1d close).
    """

    __tablename__ = "premove_shadow_signals"
    __table_args__ = (
        UniqueConstraint("dedupe_key", name="uq_premove_shadow_dedupe"),
        Index("ix_premove_shadow_time", "signal_time"),
    )
    id: Mapped[int] = mapped_column(BigIntId, primary_key=True, autoincrement=True)
    dedupe_key: Mapped[str] = mapped_column(String(255), nullable=False)
    contract_id: Mapped[int] = mapped_column(ForeignKey("contracts.id"), nullable=False, index=True)
    signal_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    timeframe: Mapped[str] = mapped_column(String(8), nullable=False, default="1d")
    direction: Mapped[str] = mapped_column(String(10), nullable=False, default="SHORT")
    thresholds_version: Mapped[str] = mapped_column(
        String(40), nullable=False, default="battery-full-sample-v1"
    )
    features: Mapped[dict] = mapped_column(JSONType, default=dict, nullable=False)
    entry_open: Mapped[Decimal | None] = mapped_column(Price)
    exit_close: Mapped[Decimal | None] = mapped_column(Price)
    ret_1d: Mapped[Decimal | None] = mapped_column(Price)
    ret_2d: Mapped[Decimal | None] = mapped_column(Price)
    ret_3d: Mapped[Decimal | None] = mapped_column(Price)
    ret_5d: Mapped[Decimal | None] = mapped_column(Price)
    mfe_1d: Mapped[Decimal | None] = mapped_column(Price)
    mae_1d: Mapped[Decimal | None] = mapped_column(Price)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class HunterTickStat(Base):
    """Per-minute trade-flow aggregates captured from the live Hunter tick stream.

    Historical tick/trade data cannot be re-fetched from Toobit, so these rows are the
    forward-only research substrate for order-flow pre-move features (mission sections 4/9):
    buy vs sell taker pressure, speed (trade count), and VWAP at 1m granularity.
    """

    __tablename__ = "hunter_tick_stats"
    __table_args__ = (
        UniqueConstraint("contract_id", "bucket_time", name="uq_hunter_tickstat_bucket"),
        Index("ix_hunter_tickstat_bucket", "bucket_time"),
    )
    id: Mapped[int] = mapped_column(BigIntId, primary_key=True, autoincrement=True)
    contract_id: Mapped[int] = mapped_column(ForeignKey("contracts.id"), nullable=False, index=True)
    bucket_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    trade_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    buy_trades: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    sell_trades: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    base_volume: Mapped[Decimal] = mapped_column(Price, nullable=False, default=0)
    quote_volume: Mapped[Decimal] = mapped_column(Price, nullable=False, default=0)
    taker_buy_quote_volume: Mapped[Decimal] = mapped_column(Price, nullable=False, default=0)
    vwap: Mapped[Decimal | None] = mapped_column(Price)
    open: Mapped[Decimal] = mapped_column(Price, nullable=False)
    high: Mapped[Decimal] = mapped_column(Price, nullable=False)
    low: Mapped[Decimal] = mapped_column(Price, nullable=False)
    close: Mapped[Decimal] = mapped_column(Price, nullable=False)
    source: Mapped[str] = mapped_column(String(30), default="hunter-ws", nullable=False)
    ingested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class HunterPremoveWatch(Base):
    """Pre-move prediction watchlist episodes (shadow/DB only — NEVER a trade signal).

    One row per (contract, direction, timeframe, episode): an internal watchlist
    entry that evolves (WATCHING → PREDICTED when readiness qualifies) and is then
    resolved against real price action (RESOLVED_WIN / RESOLVED_LOSS / RESOLVED_EXPIRED)
    for out-of-sample validation of the P0-3 research rules. Historical rows are kept
    as research data (no retention pruning without explicit owner approval).
    """

    __tablename__ = "hunter_premove_watch"
    __table_args__ = (
        Index("ix_hunter_premove_status_pred", "status", "predicted_at"),
        Index("ix_hunter_premove_contract", "contract_id", "direction", "timeframe"),
    )
    id: Mapped[int] = mapped_column(BigIntId, primary_key=True, autoincrement=True)
    contract_id: Mapped[int] = mapped_column(ForeignKey("contracts.id"), nullable=False)
    timeframe: Mapped[str] = mapped_column(String(4), nullable=False)
    direction: Mapped[str] = mapped_column(String(5), nullable=False)  # up | down
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="WATCHING")
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    predicted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    predicted_price: Mapped[Decimal | None] = mapped_column(Price)
    start_zone_low: Mapped[Decimal | None] = mapped_column(Price)
    start_zone_high: Mapped[Decimal | None] = mapped_column(Price)
    readiness: Mapped[Decimal] = mapped_column(Numeric(5, 4), nullable=False, default=0)
    signs: Mapped[dict] = mapped_column(JSONType, default=dict, nullable=False)
    features: Mapped[dict] = mapped_column(JSONType, default=dict, nullable=False)
    horizon_hours: Mapped[Decimal | None] = mapped_column(Numeric(6, 2))
    favorable_pct: Mapped[Decimal | None] = mapped_column(Numeric(10, 3))
    adverse_pct: Mapped[Decimal | None] = mapped_column(Numeric(10, 3))


class HunterSignal(Base):
    """Shadow trade signals from the Immediate Entry Trigger (mission layer 2).

    NEVER sent to Telegram and NEVER routed to an exchange — shadow/DB only until
    the owner explicitly approves live signalling. One row per trigger firing;
    ``quality`` holds the finalized entry-quality record (milestones, MFE/MAE).
    """

    __tablename__ = "hunter_signals"
    __table_args__ = (
        Index("ix_hunter_signal_status", "status", "detected_at"),
        Index("ix_hunter_signal_contract", "contract_id", "direction"),
    )
    id: Mapped[int] = mapped_column(BigIntId, primary_key=True, autoincrement=True)
    contract_id: Mapped[int] = mapped_column(ForeignKey("contracts.id"), nullable=False)
    symbol: Mapped[str] = mapped_column(String(80), nullable=False)
    episode_id: Mapped[int | None] = mapped_column(ForeignKey("hunter_premove_watch.id"))
    direction: Mapped[str] = mapped_column(String(5), nullable=False)  # up | down
    timeframe: Mapped[str] = mapped_column(String(4), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="SIGNALLED")
    detected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    detected_price: Mapped[Decimal] = mapped_column(Price, nullable=False)
    entry_zone_low: Mapped[Decimal] = mapped_column(Price, nullable=False)
    entry_zone_high: Mapped[Decimal] = mapped_column(Price, nullable=False)
    sl_price: Mapped[Decimal] = mapped_column(Price, nullable=False)
    tp_price: Mapped[Decimal] = mapped_column(Price, nullable=False)
    target_basis: Mapped[str] = mapped_column(String(24), nullable=False)
    gross_rr: Mapped[Decimal] = mapped_column(Numeric(10, 3), nullable=False)
    net_rr: Mapped[Decimal] = mapped_column(Numeric(10, 3), nullable=False)
    risk_pct: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False, default=1)
    evidence: Mapped[dict] = mapped_column(JSONType, default=dict, nullable=False)
    quality: Mapped[dict] = mapped_column(JSONType, default=dict, nullable=False)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    close_price: Mapped[Decimal | None] = mapped_column(Price)
    # Owner decision on the Telegram signal message (P5 notification policy):
    #   NULL = awaiting (auto-dismissed after the decision timeout) |
    #   ENTERED = message kept, TP/SL tracked with replies |
    #   SKIPPED | TIMEOUT = message deleted, never tracked again.
    user_decision: Mapped[str | None] = mapped_column(String(16))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    message_deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
