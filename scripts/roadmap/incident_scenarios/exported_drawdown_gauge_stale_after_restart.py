"""2026-09-08: the exported drawdown gauge read 0 after a restart while the risk path gated on about -111 bps.

Restores a checkpointed high-watermark and realised PnL into a fresh PositionStore through the public restore call,
then runs the supervisor-side drawdown read that StormGuard uses and compares the exported gauge with its result.
"""

from __future__ import annotations

import sys
from pathlib import Path

import _rig

SRC = _rig.pin_tree()

from hft_platform.execution.positions import PositionStore

BPS = 10_000


def exported_drawdown(store):
    """Value of the exported portfolio_drawdown_pct gauge as the metrics registry holds it."""
    return float(store.metrics.portfolio_drawdown_pct._value.get())


def main(fixture_dir):
    inputs = _rig.load_json(fixture_dir, "inputs.json")
    checkpoint = inputs["checkpoint"]
    store = PositionStore()
    store.restore_portfolio_aggregates(
        peak_equity_scaled=checkpoint["peak_equity_scaled"],
        total_realized_pnl_scaled=checkpoint["total_realized_pnl_scaled"],
    )
    gauge_before = exported_drawdown(store)
    drawdown = store.get_drawdown_pct()
    gauge_after = exported_drawdown(store)
    risk_bps = round(drawdown * BPS)
    exported_bps = round(gauge_after * BPS)
    chain = _rig.Chain()
    chain.mark("risk_path_drawdown_read", risk_bps > 0)
    chain.mark("exported_gauge_not_refreshed_by_read", risk_bps > 0 and gauge_before == gauge_after)
    chain.mark("alert_reads_different_number", exported_bps != risk_bps)
    _rig.emit(SRC, chain, {"gauge_bps": exported_bps, "risk_path_bps": risk_bps})


if __name__ == "__main__":
    main(Path(sys.argv[1]))
