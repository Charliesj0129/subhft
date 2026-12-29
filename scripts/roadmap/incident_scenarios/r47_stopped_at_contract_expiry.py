"""2026-09-19: R47 stopped trading for three days at the September TMF expiry.

The contract-family binding was decided once, at connect. Replays a connect on the afternoon of 2026-09-15, when
TMFI6 was the front month, then the clock passing the TMFI6 final close on 2026-09-16 at 13:30 Taipei. On a tree
with a clock-driven re-evaluation, that clock is what the scenario delivers to it; on a tree without one, nothing is
called after connect, which is the platform's behaviour as observed. R47 is bound through the real runner hook.
"""

from __future__ import annotations

import sys
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import _rig

SRC = _rig.pin_tree()

from hft_platform.contracts.family_resolver import ContractFamilyResolver
from hft_platform.contracts.ref import ContractFamily, FamilyCode, Product
from hft_platform.feed_adapter.shioaji import family_populator

TAIPEI = ZoneInfo("Asia/Taipei")
TMF_R1 = ContractFamily(Product.FUTURE, "TMF", FamilyCode.R1)
TMF_R2 = ContractFamily(Product.FUTURE, "TMF", FamilyCode.R2)
FINAL_CLOSE_HOUR, FINAL_CLOSE_MINUTE = 13, 30


class Futures:
    """Stands in for api.Contracts.Futures: iterable roots, indexable by root."""

    def __init__(self, roots):
        self._roots = roots

    def keys(self):
        return self._roots.keys()

    def __getitem__(self, root):
        return self._roots[root]


def build_api(inputs):
    contracts = [
        SimpleNamespace(code=code, delivery_date=delivery, delivery_month=None)
        for code, delivery in inputs["listed_contracts"]
    ]
    return SimpleNamespace(Contracts=SimpleNamespace(Futures=Futures({"TMF": contracts})))


def taipei_ns(text):
    """Nanoseconds for a 'YYYY-MM-DD HH:MM' wall time on the exchange clock."""
    local = datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=TAIPEI)
    return int(local.timestamp()) * 1_000_000_000


def runner_with_r47(resolver):
    from hft_platform.strategy.runner import StrategyRunner

    strategy = SimpleNamespace(strategy_id="R47_MAKER_TMF", symbols=set(), contract_families=(TMF_R1,))
    runner = StrategyRunner.__new__(StrategyRunner)
    runner.strategies = [strategy]
    runner._family_resolver = None
    runner.set_family_resolver(resolver)
    return strategy


def settled_by(inputs, now_ns):
    """True once the front contract's final session has closed, by the exchange clock."""
    delivery = date.fromisoformat(inputs["front_delivery_date"])
    close = datetime(delivery.year, delivery.month, delivery.day, FINAL_CLOSE_HOUR, FINAL_CLOSE_MINUTE, tzinfo=TAIPEI)
    return now_ns >= int(close.timestamp()) * 1_000_000_000


def main(fixture_dir):
    inputs = _rig.load_json(fixture_dir, "inputs.json")
    api = build_api(inputs)
    connect_ns = taipei_ns(inputs["connect_taipei"])
    settle_ns = taipei_ns(inputs["settle_check_taipei"])
    resolver = ContractFamilyResolver()
    strategy = runner_with_r47(resolver)
    original_now = family_populator.timebase.now_ns
    family_populator.timebase.now_ns = lambda: connect_ns
    try:
        if hasattr(family_populator, "ShioajiFamilyPopulator"):
            populator = family_populator.ShioajiFamilyPopulator(resolver)
            populator.populate(api, now_ns=connect_ns)
            populator.roll_if_due(now_ns=settle_ns)
        else:
            family_populator.populate_resolver_from_shioaji(resolver, api)
    finally:
        family_populator.timebase.now_ns = original_now
    symbols = sorted(strategy.symbols)
    chain = _rig.Chain()
    chain.mark("contract_settled_at_final_close", settled_by(inputs, settle_ns))
    chain.mark("strategy_symbols_still_expired_month", symbols == [inputs["front_symbol"]])
    _rig.emit(SRC, chain, {"r47_symbols": symbols})


if __name__ == "__main__":
    main(Path(sys.argv[1]))
