from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field


class ContractSpec(BaseModel):
    model_config = ConfigDict(frozen=True)

    symbol: str
    internal_symbol: str
    base_asset: str
    quote_asset: str
    settle_asset: str
    contract_type: str
    trading_status: str
    is_active: bool
    is_usdt_perpetual: bool
    is_crypto_perpetual: bool = False
    asset_class: str = "UNKNOWN"
    is_crypto: bool = False
    classification_reason: str = ""
    metadata_valid: bool
    tick_size: Decimal | None = None
    step_size: Decimal | None = None
    min_quantity: Decimal | None = None
    max_quantity: Decimal | None = None
    min_notional: Decimal | None = None
    contract_size: Decimal | None = None
    max_leverage: Decimal | None = None
    listed_at: datetime | None = None
    raw: dict = Field(exclude=True)


class UniverseSyncResult(BaseModel):
    discovered: int
    active: int
    eligible_usdt_perpetual: int
    created: int
    updated: int
    deactivated: int
    excluded: int
    observed_at: datetime
    changes: list[dict]
    crypto_contracts: int = 0
    floor_monitorable: int = 0
    excluded_non_crypto: int = 0
