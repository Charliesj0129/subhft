"""2026-08-28: a restart plus one opening fill reported a 100 percent drawdown on a store that never lost money.

Runs the real PositionStore through a flat profitable round trip and an open position, writes the real position
checkpoint, restores it through the real StartupPositionVerifier with the broker unavailable, then places one
opening fill and reads the drawdown StormGuard would read.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from unittest.mock import MagicMock

import _rig

SRC = _rig.pin_tree()

from hft_platform.contracts.execution import FillEvent, Side
from hft_platform.execution.checkpoint import PositionCheckpointWriter
from hft_platform.execution.positions import PositionStore
from hft_platform.execution.startup_recon import StartupPositionVerifier


def make_store():
    store = PositionStore()
    store.metrics = None
    return store


PLACEHOLDER_HOLDER = "replay"


def make_fill(account, strategy, symbol, side, qty, price, fill_id):
    return FillEvent(
        fill_id=fill_id,
        account_id=account,
        order_id=f"O-{fill_id}",
        strategy_id=strategy,
        symbol=symbol,
        side=side,
        qty=qty,
        price=price,
        fee=0,
        tax=0,
        ingest_ts_ns=0,
        match_ts_ns=0,
    )


def main(fixture_dir):
    inputs = _rig.load_json(fixture_dir, "inputs.json")
    account, strategy = PLACEHOLDER_HOLDER, inputs["strategy_id"]
    flat = inputs["flat_round_trip"]
    store = make_store()
    store.on_fill(make_fill(account, strategy, flat["symbol"], Side.BUY, flat["qty"], flat["entry_scaled"], "rt-open"))
    store.on_fill(make_fill(account, strategy, flat["symbol"], Side.SELL, flat["qty"], flat["exit_scaled"], "rt-close"))
    store.on_fill(
        make_fill(account, strategy, inputs["open_position_symbol"], Side.BUY, 1, inputs["open_price_scaled"], "open-1")
    )
    checkpoint = Path.cwd() / "checkpoint.json"
    writer = PositionCheckpointWriter(store, path=str(checkpoint), interval_s=1)
    writer.write_checkpoint()
    trading_date = writer._trading_date_provider()

    restarted = make_store()
    client = MagicMock()
    client.get_positions.side_effect = RuntimeError("broker unavailable")
    verifier = StartupPositionVerifier(client, restarted, checkpoint_path=str(checkpoint))
    asyncio.run(verifier.recover(trading_date=trading_date, account_id=account))

    post = inputs["post_restart_open_symbol"]
    restarted.on_fill(
        make_fill(account, strategy, post, Side.BUY, 1, inputs["post_restart_open_price_scaled"], "post-1")
    )
    drawdown = round(float(restarted.get_drawdown_pct()), 4)
    chain = _rig.Chain()
    chain.mark("restart_books_drawdown_on_store_that_never_lost", drawdown > 0)
    _rig.emit(SRC, chain, {"drawdown_pct": drawdown})


if __name__ == "__main__":
    main(Path(sys.argv[1]))
