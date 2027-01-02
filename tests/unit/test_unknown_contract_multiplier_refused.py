"""A future or option with no configured point value is refused, not valued at 1.

One TXF lot is about 9,000,000 NTD and the 1,000,000 cap refuses it; a TXF month missing from the symbols file was
valued at 45,000 and passed.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side
from hft_platform.core.pricing import SymbolMetadataPriceScaleProvider
from hft_platform.feed_adapter.normalizer import SymbolMetadata
from hft_platform.risk.validators import MaxNotionalValidator, PerSymbolNotionalValidator

REFUSED = (False, "CONTRACT_MULTIPLIER_UNAVAILABLE")
SYMBOLS = """
symbols:
  - {code: TXFA7, exchange: FUT, product_type: future, point_value: 200}
  - {code: TXFB7, exchange: FUT, product_type: future}
  - {code: TXO45000A7, exchange: OPT, product_type: option}
  - {code: "2330", exchange: TSE, product_type: stock}
"""


@pytest.fixture
def provider(tmp_path: Path) -> SymbolMetadataPriceScaleProvider:
    path = tmp_path / "symbols.yaml"
    path.write_text(SYMBOLS)
    return SymbolMetadataPriceScaleProvider(SymbolMetadata(str(path)))


def _order(symbol: str, **changes) -> OrderIntent:
    fields = {"intent_type": IntentType.NEW, "side": Side.SELL, "price": 10_000, "qty": 1, **changes}
    return OrderIntent(1, "S", symbol, fields["intent_type"], fields["side"], fields["price"], fields["qty"], TIF.LIMIT)


@pytest.mark.parametrize("check", [MaxNotionalValidator, PerSymbolNotionalValidator])
@pytest.mark.parametrize("symbol", ["TXFZ9", "TXFB7", "TXO45000A7", "TMFR1"])
def test_a_contract_without_a_point_value_cannot_be_opened(provider, check, symbol) -> None:
    assert check({}, provider).check(_order(symbol)) == REFUSED


@pytest.mark.parametrize("check", [MaxNotionalValidator, PerSymbolNotionalValidator])
@pytest.mark.parametrize("symbol", ["TXFA7", "2330", "00878"])
def test_a_known_future_and_any_stock_are_valued_as_before(provider, check, symbol) -> None:
    assert check({}, provider).check(_order(symbol)) == (True, "OK")


@pytest.mark.parametrize("check", [MaxNotionalValidator, PerSymbolNotionalValidator])
def test_a_position_in_such_a_contract_can_still_be_closed(provider, check) -> None:
    held = check({}, provider, position_provider=lambda _symbol, _strategy: 1)
    assert held.check(_order("TXFZ9")) == (True, "REDUCE_ONLY_BYPASS")
    assert held.check(_order("TXFZ9", intent_type=IntentType.FORCE_FLAT))[0] is True
    assert held.check(_order("TXFZ9", side=Side.BUY)) == REFUSED


def test_a_month_the_roll_adds_later_is_accepted_at_once(provider) -> None:
    check = MaxNotionalValidator({}, provider)
    assert check.check(_order("TXFZ9")) == REFUSED
    provider.metadata.apply_runtime_overlay([{"code": "TXFZ9", "exchange": "FUT", "point_value": 200}])
    assert check.check(_order("TXFZ9")) == (True, "OK")


def test_profit_and_loss_still_use_the_old_fallback(provider) -> None:
    """A 0 there would hide a loss from the daily limit; changing what the books show is another decision."""
    assert provider.metadata.contract_multiplier("TXFZ9") == 1
