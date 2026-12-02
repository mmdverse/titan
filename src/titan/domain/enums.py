from enum import StrEnum


class AssetTier(StrEnum):
    UNIVERSE = "UNIVERSE"
    WATCHLIST = "WATCHLIST"
    CORE = "CORE"
    EXCLUDED = "EXCLUDED"
    DATA_ERROR = "DATA_ERROR"


class Direction(StrEnum):
    LONG = "LONG"
    SHORT = "SHORT"


class SignalStatus(StrEnum):
    PENDING = "PENDING"
    ACTIVE = "ACTIVE"
    TP1_HIT = "TP1_HIT"
    TP2_HIT = "TP2_HIT"
    TP3_HIT = "TP3_HIT"
    SL_HIT = "SL_HIT"
    EXPIRED = "EXPIRED"
    CANCELLED = "CANCELLED"
    INVALIDATED = "INVALIDATED"


class StrategyStatus(StrEnum):
    RESEARCH = "RESEARCH"
    TESTING = "TESTING"
    CANDIDATE = "CANDIDATE"
    PAPER_TRADING = "PAPER_TRADING"
    PRODUCTION = "PRODUCTION"
    WARNING = "WARNING"
    SUSPENDED = "SUSPENDED"
    RETIRED = "RETIRED"


class JobStatus(StrEnum):
    RUNNING = "RUNNING"
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"
