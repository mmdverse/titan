from decimal import Decimal

import pytest

from titan.core.config import Settings
from titan.db.models import Contract
from titan.modules.risk.manager import _round_step, position_size


@pytest.mark.parametrize(
    ("quantity", "step", "expected"),
    [(1.37, 0.25, 1.25), (3.9, 2.5, 2.5), (1.234, 0.001, 1.234), (0.24, 0.25, 0.0)],
)
def test_round_quantity_to_multiple_of_step(quantity, step, expected):
    assert _round_step(quantity, step) == pytest.approx(expected)


def test_maximum_quantity_cap_is_also_step_aligned():
    settings = Settings(environment="test", risk_per_trade=0.01)
    contract = Contract(
        exchange_id=1,
        symbol="TEST",
        internal_symbol="TEST",
        base_asset="T",
        quote_asset="USDT",
        settle_asset="USDT",
        contract_type="PERPETUAL",
        trading_status="TRADING",
        step_size=Decimal("0.25"),
        max_quantity=Decimal("1.37"),
    )
    size = position_size(
        direction="LONG", entry_price=100, stop_price=95, equity=10000, settings=settings, contract=contract
    )
    assert size is not None
    assert size.quantity == 1.25
