"""2026-08-23: an unbound contract family read as a wildcard and a maker quoted an option at -20000.

A single-instrument maker declares the TMF front-month family and has no bound symbols yet. An option
book arrives. The real BaseStrategy dispatch filter decides whether the maker sees it and the real
R47 quote arithmetic prices it; the price reaching the intent factory is read.
"""

from __future__ import annotations

import sys
from pathlib import Path

import _rig

SRC = _rig.pin_tree()

from hft_platform.contracts.ref import ContractFamily, FamilyCode, Product
from hft_platform.events import LOBStatsEvent
from hft_platform.strategies.r47_maker import R47MakerStrategy
from hft_platform.strategy.base import StrategyContext


class CapturingContext(StrategyContext):
    """Records what reaches the intent factory instead of raising on it."""

    def __init__(self):
        self.quotes = []

        def factory(**kwargs):
            self.quotes.append((kwargs["symbol"], int(kwargs["side"]), int(kwargs["price"])))
            return kwargs

        super().__init__(
            positions={},
            strategy_id="R47_MAKER_TMF",
            intent_factory=lambda *args, **kwargs: factory(**kwargs),
            price_scaler=lambda _symbol, price: int(price),
        )


def main(fixture_dir):
    inputs = _rig.load_json(fixture_dir, "inputs.json")
    maker = R47MakerStrategy(strategy_id="R47_MAKER_TMF", **inputs["strategy_params"])
    declared = inputs["declared_family"]
    maker.contract_families = (
        ContractFamily(product=Product[declared["product"]], root=declared["root"], family=FamilyCode[declared["family"]]),
    )
    maker.symbols = set(inputs["bound_symbols"])
    event = inputs["event"]
    context = CapturingContext()
    maker.handle_event(
        context,
        LOBStatsEvent(
            symbol=event["symbol"],
            ts=1,
            imbalance=event["imbalance"],
            best_bid=event["best_bid"],
            best_ask=event["best_ask"],
            bid_depth=event["bid_depth"],
            ask_depth=event["ask_depth"],
        ),
    )
    quoted_symbols = sorted({symbol for symbol, _, _ in context.quotes})
    buy_prices = [price for symbol, side, price in context.quotes if side == 0]
    chain = _rig.Chain()
    chain.mark("unbound_family_passes_foreign_symbol_to_maker", event["symbol"] in quoted_symbols)
    chain.mark("non_positive_quote_reaches_intent_factory", any(price <= 0 for _, _, price in context.quotes))
    _rig.emit(
        SRC,
        chain,
        {"quoted_symbols": quoted_symbols, "buy_quote_price_scaled": buy_prices[0] if buy_prices else None},
    )


if __name__ == "__main__":
    main(Path(sys.argv[1]))
