"""2026-12-17: a SIM cancel without a usable quantity stuck the hot-path kernel's pending count.

Runs the Python R47 chain beside the hot-path shadow through the real HotpathAssembly and LockstepComparator, quotes
both sides, delivers a CANCELLED status whose order quantity is zero the way ExecutionRouter does, then quotes again.
The kernel's pending count must be released with the Python one, and the lockstep comparator must agree on the next
decision. The compiled numba kernels are built on first use, which takes minutes when cold.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import _rig

SRC = _rig.pin_tree()
REPO = Path(__file__).resolve().parents[3]
if str(REPO) not in sys.path:
    sys.path.append(str(REPO))

import hft_platform.strategies.r47_maker as r47mod
from hft_platform.contracts.execution import OrderEvent, OrderStatus
from hft_platform.contracts.strategy import Side
from hft_platform.core import timebase
from hft_platform.execution.normalizer import RawExecEvent
from hft_platform.execution.router import ExecutionRouter
from hft_platform.hotpath.assembly import HotpathAssembly, HotpathConfig, HotpathStack
from hft_platform.hotpath.feedback import OrderedIngress
from hft_platform.hotpath.lockstep import LockstepComparator
from tests.unit.hotpath._r47_lockstep import LockstepRig, ManualClock, make_bidask

ENGINE_ENV_DROP = (
    "HFT_STALE_EVENT_THRESHOLD_MS",
    "HFT_LOB_LOCAL_TS",
    "HFT_TRADE_CLASSIFICATION_ENABLED",
    "HFT_DEFAULT_INTENT_TTL_MS",
    "HFT_MD_SYNTHETIC_SIDE",
    "HFT_STATS_TUPLE",
    "HFT_LOB_STATS_MODE",
)


def set_engine_env():
    for name in ENGINE_ENV_DROP:
        os.environ.pop(name, None)
    os.environ["HFT_EVENT_MODE"] = "event"
    os.environ["HFT_ORDER_MODE"] = "disabled"


def build_pipeline(clock):
    rig = LockstepRig(clock)
    rig.eng.enable_decisions()
    assembly = HotpathAssembly(
        HotpathConfig(mode="shadow", lockstep_rearm_n=2),
        strategy=rig.strat,
        r47_params=rig.params,
        family_resolver=SimpleNamespace(),
        price_scale=lambda _s: 10000,
    )
    store = SimpleNamespace(net_qty_for_symbol=lambda _s, _sid: rig.strat._local_pos.get(_s, 0))
    publisher = SimpleNamespace(publish=lambda: None, stop=lambda: None)
    comparator = LockstepComparator(assembly._mismatch, 2)
    assembly.bind_runtime(None, store)
    assembly.stack = HotpathStack(
        ("TMFL6",),
        rig.eng,
        None,
        None,
        None,
        None,
        publisher,
        OrderedIngress(rig.eng),
        comparator,
    )
    rig.runner.hotpath_assembly = assembly
    rig.assembly = assembly
    return rig


def market(rig, index):
    rig.advance(10_000_000)
    payload = make_bidask(rig.clock.wall, [(20000 + index % 2, 5 + index % 3)], [(20010 + index % 2, 7)])
    event = rig.norm.normalize_bidask(payload)
    rig._run(rig._python_market(event, False))
    rig.eng.drain()
    rig.assembly.stack.comparator.consume(rig.eng.take_decisions())


def order_event(rig, side, status):
    return OrderEvent(
        order_id=f"order-{int(side)}",
        strategy_id=rig.strat.strategy_id,
        symbol="TMFL6",
        status=status,
        submitted_qty=1,
        filled_qty=0,
        remaining_qty=1,
        price=200000000,
        side=side,
        ingest_ts_ns=rig.clock.wall,
        broker_ts_ns=rig.clock.wall,
        client_order_id=f"{rig.strat.strategy_id}:{int(side)}",
    )


def cancel_both_sides(rig, status_block):
    router = ExecutionRouter(
        SimpleNamespace(publish_nowait=lambda _e: None, publish_many_nowait=lambda _e: None),
        asyncio.Queue(),
        {},
        rig.assembly.position_store,
        lambda _sid, _oid: None,
    )
    router.hotpath_assembly = rig.assembly
    market(rig, 0)
    for side in (Side.BUY, Side.SELL):
        rig._run(rig.runner.process_event(order_event(rig, side, OrderStatus.SUBMITTED)))
    for side in (Side.BUY, Side.SELL):
        cancelled = order_event(rig, side, OrderStatus.CANCELLED)
        raw = RawExecEvent("order", {"status": status_block}, rig.clock.wall)
        router._admission_order_terminal(cancelled, raw)
        rig._run(rig.runner.process_event(cancelled))
    rig.eng.drain()


def usable_quantity(status_block):
    return int(status_block.get("order_quantity") or 0) > 0 and int(status_block.get("cancel_quantity") or 0) > 0


def main(fixture_dir):
    inputs = _rig.load_json(fixture_dir, "inputs.json")
    status_block = inputs["cancel_status"]
    set_engine_env()
    clock = ManualClock()
    chain = _rig.Chain()
    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.object(timebase, "now_ns", clock.now_ns))
        stack.enter_context(mock.patch.object(r47mod, "_now_ns", clock.now_ns))
        rig = build_pipeline(clock)
        try:
            cancel_both_sides(rig, status_block)
            kstate = rig.kstate()
            pstate = rig.pstate()
            kernel_pending = kstate["pend_b"] > 0 or kstate["pend_s"] > 0
            python_clear = pstate["pend_b"] == 0 and pstate["pend_s"] == 0
            kernel_released = not kernel_pending
            chain.mark("sim_cancel_without_usable_quantity", not usable_quantity(status_block))
            chain.mark("kernel_pending_not_released", kernel_pending and python_clear)
            quotes_before = rig.strat._quotes_sent
            rig.advance(2_000_000_000)
            market(rig, 1)
            quotes_resume = rig.strat._quotes_sent > quotes_before
            mismatches = rig.assembly.stack.comparator.mismatches
            chain.mark("lockstep_decision_mismatch", mismatches > 0)
        finally:
            rig.eng.stop()
            rig.close()
    _rig.emit(
        SRC,
        chain,
        {
            "lockstep_mismatch_after_unusable_cancel": mismatches > 0,
            "kernel_pending_released": kernel_released,
            "python_quotes_resume": quotes_resume,
        },
    )


if __name__ == "__main__":
    main(Path(sys.argv[1]))
