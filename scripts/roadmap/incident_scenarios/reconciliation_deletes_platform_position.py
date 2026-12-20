"""2026-09-02: reconciliation auto-resolved the platform's own live position as an external phantom.

The service is built the way production builds it: from the order client, which has neither
subscribed_codes nor alias_to_actual, with the configured continuous aliases, under paper order
routing, against a broker that reports no positions. One strategy-owned position is in the store.
"""

from __future__ import annotations

import asyncio
import inspect
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import _rig

SRC = _rig.pin_tree()

from hft_platform.execution.positions import PositionStore
from hft_platform.execution.reconciliation import ReconciliationService
from hft_platform.risk.storm_guard import StormGuard


def build_service(inputs, store, guard):
    client = MagicMock()
    client.get_positions.return_value = inputs["broker_positions"]
    for name in inputs["order_client_attributes_absent"]:
        delattr(client, name)
    accepted = inspect.signature(ReconciliationService.__init__).parameters
    extras = {}
    if "order_mode" in accepted:
        extras["order_mode"] = inputs["order_mode"]
    if "symbol_source" in accepted:
        alias_map = inputs["quote_side_alias_map"]
        extras["symbol_source"] = SimpleNamespace(subscribed_codes=set(alias_map), alias_to_actual=dict(alias_map))
    config = {"symbols": [{"code": code} for code in inputs["configured_symbols"]]}
    service = ReconciliationService(client, store, config, storm_guard=guard, **extras)
    service.broker_zero_debounce_observations = inputs["broker_zero_debounce_observations"]
    return service


def symbols_in(store):
    held = {position.symbol for position in store.snapshot_positions().values()}
    recovered = {str((data or {}).get("symbol") or "") for data in (getattr(store, "_recovery_positions", {}) or {}).values()}
    return held | recovered


def main(fixture_dir):
    inputs = _rig.load_json(fixture_dir, "inputs.json")
    store = PositionStore()
    store.load_recovery(
        account_id="default",
        symbol=inputs["traded_symbol"],
        net_qty=inputs["position"]["net_qty"],
        avg_price_scaled=inputs["position"]["avg_price_scaled"],
        strategy_id=inputs["strategy_id"],
    )
    metrics = MagicMock()
    with patch("hft_platform.risk.storm_guard.MetricsRegistry.get", return_value=MagicMock()):
        guard = StormGuard()
        service = build_service(inputs, store, guard)
        with patch.object(ReconciliationService, "_metrics", staticmethod(lambda: metrics)):
            asyncio.run(service.sync_portfolio())
    results = [call.kwargs.get("result") for call in metrics.reconciliation_sync_total.labels.call_args_list]
    gauge_values = [call.args[0] for call in metrics.reconciliation_discrepancy_count.set.call_args_list]
    survived = inputs["traded_symbol"] in symbols_in(store)
    chain = _rig.Chain()
    chain.mark("own_position_auto_resolved_as_phantom", not survived)
    chain.mark("discrepancy_gauge_reported_zero_for_deleted_position", not survived and max(gauge_values or [0]) == 0)
    chain.mark("cycle_reported_success", "success" in results)
    _rig.emit(SRC, chain, {"position_survived": survived, "sync_results": sorted(set(results))})


if __name__ == "__main__":
    main(Path(sys.argv[1]))
