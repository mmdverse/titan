from functools import lru_cache
from typing import Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_prefix="TITAN_",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    environment: Literal["development", "test", "staging", "production"] = "development"
    log_level: str = "INFO"
    api_host: str = "0.0.0.0"
    api_port: int = Field(default=8000, ge=1, le=65535)
    api_prefix: str = "/api/v1"
    admin_api_key: str = "change-me-for-any-shared-environment"
    cors_origins: list[str] = ["http://localhost:3000", "http://127.0.0.1:3000"]

    database_url: str = "sqlite+aiosqlite:///./data/titan.db"
    database_echo: bool = False
    db_pool_size: int = Field(default=6, ge=1, le=100)
    db_max_overflow: int = Field(default=4, ge=0, le=100)
    db_pool_timeout: int = Field(default=30, ge=1, le=300)
    db_pool_recycle: int = Field(default=1800, ge=60, le=86400)
    telegram_db_pool_size: int = Field(default=2, ge=1, le=20)
    telegram_db_max_overflow: int = Field(default=1, ge=0, le=20)
    redis_url: str | None = None

    toobit_rest_url: str = "https://api.toobit.com"
    toobit_ws_url: str = "wss://stream.toobit.com/quote/ws/v1"
    toobit_timeout_seconds: float = Field(default=15.0, gt=0, le=120)
    toobit_max_concurrency: int = Field(default=12, ge=1, le=50)
    # Global weight/min shared across worker + Telegram bot via Redis (Toobit ceiling: 3000).
    toobit_requests_per_minute: int = Field(default=2400, ge=60, le=3000)
    # Sub-budget for P2 work (higher-TF klines, OI, depth) so it can never starve P0/P1.
    toobit_low_priority_per_minute: int = Field(default=900, ge=60, le=2400)
    toobit_max_retries: int = Field(default=3, ge=0, le=8)
    # Bulk OI does not exist on Toobit; rotate a slice each minute and carry forward latest OI.
    open_interest_batch_size: int = Field(default=171, ge=0, le=600)
    open_interest_stale_seconds: int = Field(default=900, ge=60, le=3600)

    universe_scan_interval_seconds: int = Field(default=21_600, ge=60)
    market_snapshot_interval_seconds: int = Field(default=60, ge=15)
    core_analysis_interval_seconds: int = Field(default=300, ge=30)
    max_core_assets: int = Field(default=50, ge=1, le=100)
    max_watchlist_assets: int = Field(default=30, ge=0, le=100)

    # Independent full-market engines; these limits never apply to floor monitoring.
    market_data_sync_interval_seconds: int = Field(default=60, ge=30)
    market_data_derive_from_1m: bool = Field(default=True)
    floor_scan_interval_seconds: int = Field(default=60, ge=30)
    floor_scan_batch_size: int = Field(default=100, ge=1, le=514)
    floor_history_bars: int = Field(default=600, ge=100, le=5000)
    market_anomaly_interval_seconds: int = Field(default=60, ge=30)
    floor_evaluation_interval_seconds: int = Field(default=21_600, ge=3600)
    short_term_scan_interval_seconds: int = Field(default=120, ge=30)
    short_term_max_contracts: int = Field(default=100, ge=1, le=514)
    short_term_history_bars: int = Field(default=400, ge=220, le=1500)
    day_hunt_scan_interval_seconds: int = Field(default=3600, ge=300)
    # Research shadow for the pre-move hunter (C-1 Crash-Liquid SHORT). Never sends Telegram.
    premove_shadow_enabled: bool = False
    # Hunter data plane (pre-move engine, docs/rebuild/02): live WS tick capture,
    # forming candles, and 1m trade-flow stats. Disabled = zero behavior change.
    hunter_data_enabled: bool = False
    # Pre-move prediction layer (docs/rebuild/04): shadow/DB watchlist episodes only —
    # never a trade signal, never Telegram. Requires hunter data for fresh features.
    hunter_premove_enabled: bool = False
    # Immediate entry trigger (docs/rebuild/05): shadow/DB signals + live monitoring.
    # NEVER Telegram, NEVER an exchange — owner approval required before real use.
    hunter_trigger_enabled: bool = False
    hunter_trigger_momentum_enabled: bool = False
    hunter_trigger_entry_style: str = "retest"
    hunter_trigger_management: str = "none"
    # comma-separated timeframes allowed to emit live signals (empty = all).
    # Deployment policy: only TFs backed by measured replay numbers.
    hunter_trigger_timeframes: str = ""
    # Signal-message decision window: no "enter/skip" choice within this many
    # minutes => the message is auto-deleted and the signal is never tracked.
    hunter_decision_timeout_minutes: int = Field(default=15, ge=1, le=240)
    # Signal-quality gates (battery-validated 2026-12-11; neutral defaults —
    # production policy is applied through the deployment .env):
    # keep only plans with at least this net RR (structural reward vs risk+cost).
    hunter_min_planned_net_rr: float = Field(default=4.0, ge=0.0, le=20.0)
    # comma-separated UTC hours / weekdays(0=Monday) where no signal is created.
    hunter_skip_hours_utc: str = ""
    hunter_skip_weekdays_utc: str = ""
    # ATL "new low" messages: first touch announces instantly; the next one only
    # when the low is at least this percent deeper (owner: 2% step, no timing).
    atl_notify_step_pct: float = Field(default=2.0, ge=0.0, le=50.0)
    hunter_telegram_enabled: bool = False
    legacy_signals_enabled: bool = True
    # 0 = all active crypto perpetuals (the mission forbids a fixed symbol cap;
    # this limit exists only as an operational ramp knob, default unlimited).
    hunter_data_symbol_limit: int = Field(default=0, ge=0, le=600)
    short_term_interactive_gate_enabled: bool = True
    short_term_decision_timeout_minutes: int = Field(default=15, ge=1, le=120)
    short_term_entry_slippage_tolerance_bps: int = Field(default=50, ge=0, le=500)
    market_overview_interval_seconds: int = Field(default=300, ge=60)

    # Risk limits are deliberately conservative and cannot enable live order routing.
    risk_per_trade: float = Field(default=0.005, gt=0, le=0.02)
    max_portfolio_risk: float = Field(default=0.03, gt=0, le=0.1)
    max_concurrent_positions: int = Field(default=5, ge=1, le=20)
    max_daily_loss: float = Field(default=0.02, gt=0, le=0.1)
    max_weekly_loss: float = Field(default=0.05, gt=0, le=0.2)
    max_drawdown: float = Field(default=0.10, gt=0, le=0.3)
    max_leverage: float = Field(default=3.0, gt=0, le=10)
    max_position_fraction: float = Field(default=0.20, gt=0, le=1)
    min_liquidation_distance: float = Field(default=0.15, gt=0, le=1)
    min_signal_score: float = Field(default=0.6, ge=0, le=1)
    min_risk_reward: float = Field(default=1.5, gt=0, le=10)
    default_taker_fee_rate: float = Field(default=0.0006, ge=0, le=0.01)
    paper_starting_balance: float = Field(default=10_000.0, gt=0)

    telegram_enabled: bool = False
    telegram_bot_token: str = ""
    telegram_chat_ids: list[int] = []
    telegram_admin_chat_ids: list[int] = []
    telegram_polling_enabled: bool = True
    telegram_poll_timeout_seconds: int = Field(default=30, ge=5, le=60)

    # Safety invariant: this build has no order-routing implementation.
    trading_enabled: bool = False

    @field_validator("telegram_chat_ids", "telegram_admin_chat_ids", mode="before")
    @classmethod
    def parse_chat_ids(cls, value: object) -> list[int]:
        if value is None or value == "":
            return []
        if isinstance(value, str):
            stripped = value.strip()
            if stripped.startswith("["):
                import json

                return [int(item) for item in json.loads(stripped)]
            return [int(item.strip()) for item in stripped.split(",") if item.strip()]
        if isinstance(value, (list, tuple)):
            return [int(item) for item in value]
        raise TypeError("Telegram chat ids must be a list or comma-separated string")

    @field_validator("log_level")
    @classmethod
    def validate_log_level(cls, value: str) -> str:
        level = value.upper()
        if level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise ValueError("invalid log level")
        return level

    @model_validator(mode="after")
    def validate_environment(self) -> "Settings":
        if self.trading_enabled:
            raise ValueError("TITAN_TRADING_ENABLED cannot be true: this build is signal-only")
        if self.environment == "production":
            if self.admin_api_key in {"", "change-me-for-any-shared-environment"}:
                raise ValueError("production requires a strong TITAN_ADMIN_API_KEY")
            if not self.database_url.startswith("postgresql+"):
                raise ValueError("production requires PostgreSQL")
        if self.telegram_enabled and (not self.telegram_bot_token or not self.telegram_chat_ids):
            raise ValueError("enabled Telegram delivery requires a bot token and at least one chat id")
        if self.telegram_polling_enabled and self.telegram_enabled and not self.telegram_bot_token:
            raise ValueError("Telegram polling requires a bot token")
        return self

    @property
    def is_sqlite(self) -> bool:
        return self.database_url.startswith("sqlite")


@lru_cache
def get_settings() -> Settings:
    return Settings()
