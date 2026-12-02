from decimal import Decimal

from titan.core.config import Settings
from titan.db.models import Contract
from titan.modules.risk.manager import position_size


def test_long_position_size_uses_stop_distance_and_caps_notional() -> None:
    settings = Settings(environment="test", admin_api_key="test", risk_per_trade=0.01)
    contract = Contract(
        exchange_id=1,
        symbol="BTC-SWAP-USDT",
        internal_symbol="BTCUSDT",
        base_asset="BTC",
        quote_asset="USDT",
        settle_asset="USDT",
        contract_type="PERPETUAL",
        trading_status="TRADING",
        max_leverage=Decimal("10"),
        step_size=Decimal("0.001"),
    )
    size = position_size(
        direction="LONG",
        entry_price=100,
        stop_price=95,
        equity=10_000,
        settings=settings,
        contract=contract,
    )
    assert size is not None
    assert size.risk_amount == 100
    assert size.quantity == 20
    assert size.liquidation_price < 95
    assert size.liquidation_distance >= settings.min_liquidation_distance


def test_short_position_rejects_stop_beyond_liquidation() -> None:
    settings = Settings(environment="test", admin_api_key="test", max_leverage=2)
    size = position_size(
        direction="SHORT",
        entry_price=100,
        stop_price=205,
        equity=10_000,
        settings=settings,
    )
    assert size is None
