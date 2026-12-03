"""R47 decision parity: Python pipeline vs the compiled HotPathEngine.

The Python side is MarketDataNormalizer -> LOBEngine -> FeatureEngine ->
StrategyRunner (live R47_MAKER_TMF config). The kernel side is QuotePacker ->
HotPathEngine with a manual clock and the same simulated broker feedback. After
every event the NEW intents (side, price), the cancelled sides and the full
compared state (pending, position, last quotes, cooldown stamp, QI widen, PE
entropy bits, MFG z bits, stats count) must be identical.
"""

from __future__ import annotations

import collections
import heapq
import random
from typing import Any

import pytest

from hft_platform.contracts.execution import OrderStatus
from hft_platform.hotpath import r47 as K
from tests.unit.hotpath._r47_lockstep import (
    MS,
    LockstepRig,
    ManualClock,
    clear_engine_env,
    install_clock,
    make_bidask,
    make_tick,
)

pytestmark = [pytest.mark.usefixtures("compiled_kernels"), pytest.mark.timeout(30, func_only=True)]

N_EVENTS = 5000
STALE_LAG_NS = 600 * MS  # past the 500 ms staleness guard of the runner and the kernel


def _payload(rnd: random.Random, clock: ManualClock, mid: list[int], i: int) -> Any:
    """Random BidAsk or Tick; exchange time trails the clock, sometimes by 50 ms (late packet)."""
    r = rnd.random()
    if r < 0.02:
        mid[0] += rnd.choice([-4, 4])
    elif r < 0.25:
        mid[0] += rnd.choice([-1, 1])
    ts = clock.wall - rnd.choice([0] * 30 + [50 * MS])
    if rnd.random() < 0.15:
        regime = (i // 1500) % 3 - 1
        near = regime * 6 if rnd.random() < 0.8 and regime else rnd.choice([-3, -2, -1, 0, 1, 2, 3])
        return make_tick(ts, mid[0] + near, rnd.choice([0, 1, 1, 2, 5]))
    half = rnd.choice([0, 1, 2, 2, 3, 3, 4]) if rnd.random() < 0.97 else -1
    nb = rnd.choice([5, 5, 5, 5, 0, 3])
    na = rnd.choice([5, 5, 5, 5, 0, 4])
    bids = [(mid[0] - half - k, rnd.choice([0, 1, 2, 3, 5, 9, 20])) for k in range(nb)]
    asks = [(mid[0] + half + k + (1 if half >= 0 else 0), rnd.choice([0, 1, 2, 3, 5, 9, 20])) for k in range(na)]
    return make_bidask(ts, bids, asks)


def _run_lockstep(rig: LockstepRig, seed: int, n_events: int) -> dict[str, Any]:
    rnd = random.Random(seed)
    clock = rig.clock
    mid = [23000]
    heap: list[tuple[int, int, str, str]] = []
    seq = 0
    mism: collections.Counter[str] = collections.Counter()
    first: list[Any] = []
    stats: collections.Counter[str] = collections.Counter()

    def note(label: str, *detail: Any) -> None:
        mism[label] += 1
        if len(first) < 5:
            first.append((label, *detail))

    for i in range(n_events):
        rig.advance(rnd.choice([100_000, 700_000, 5_000_000, 300_000_000]))
        # Broker feedback due at this step, in (due step, schedule order).
        while heap and heap[0][0] <= i:
            _, _, kind, oid = heapq.heappop(heap)
            order = rig.orders[oid]
            if order.done:
                continue
            if kind == "submit":
                rig.submitted(order)
                stats["submitted"] += 1
            elif kind == "fill":
                rig.fill(order)
                stats["fill"] += 1
            else:
                rig.terminal(order, OrderStatus.CANCELLED, 0 if rnd.random() < 0.02 else 1)
                stats["terminal"] += 1
        late = STALE_LAG_NS if rnd.random() < 0.01 else 0
        out = rig.market(_payload(rnd, clock, mid, i), delivery_lag_ns=late)
        if out.py_dropped != out.kernel_rejected:
            note("ingest", i)
        if out.py_new != out.k_new:
            note("new", i, out.py_new, out.k_new, rig.pstate(), rig.kstate())
        if out.py_cancel_sides != out.k_cancel_sides:
            note("cancel", i, out.py_cancel_sides, out.k_cancel_sides)
        for key, (py_val, k_val) in rig.state_diff().items():
            note("state:" + key, i, py_val, k_val)
        for order in out.new_orders:
            kind = rnd.choice(["fill", "cancel", "cancel"])
            seq += 1
            heapq.heappush(heap, (i + rnd.randint(1, 10), seq, "submit", order.oid))
            seq += 1
            heapq.heappush(heap, (i + rnd.randint(11, 60), seq, kind, order.oid))
            stats["new"] += 1
        stats["cancel"] += len(out.py_cancel_sides)
    g = rig.eng.state["g"]
    return {
        "mismatch": dict(mism),
        "first": first,
        "stats": dict(stats),
        "quotes": int(g[K.G_QUOTES]),
        "mfg_skewed": int(g[K.G_MFG_SKEWED]),
        "stale_skip": int(g[K.G_STALE_SKIP]),
        "events": int(g[K.G_EVENTS]),
    }


# (seed, quote_cooldown_ms, mfg_skew_z_threshold). The live config is 1000 / 100.0;
# 0 ms and 0.05 open the cooldown gate and the MFG widening branch.
CONFIGS = [
    pytest.param(1, 1000, 100.0, id="live_seed1"),
    pytest.param(2, 1000, 100.0, id="live_seed2"),
    pytest.param(3, 0, 100.0, id="cooldown0_seed3"),
    pytest.param(4, 0, 100.0, id="cooldown0_seed4"),
    pytest.param(5, 1000, 0.05, id="mfg_low_seed5"),
    pytest.param(6, 1000, 0.05, id="mfg_low_seed6"),
    pytest.param(7, 0, 0.05, id="cooldown0_mfg_low_seed7"),
    pytest.param(8, 0, 0.05, id="cooldown0_mfg_low_seed8"),
]


@pytest.mark.parametrize(("seed", "cooldown_ms", "mfg_z"), CONFIGS)
def test_r47_decisions_match_python_pipeline_across_seeds_and_configs(
    monkeypatch: pytest.MonkeyPatch, seed: int, cooldown_ms: int, mfg_z: float
) -> None:
    clear_engine_env(monkeypatch)
    clock = ManualClock()
    install_clock(monkeypatch, clock)
    rig = LockstepRig(clock, cooldown_ms=cooldown_ms, mfg_z=mfg_z)
    try:
        result = _run_lockstep(rig, seed, N_EVENTS)
    finally:
        rig.close()
    assert result["mismatch"] == {}, result["first"]
    # The run must have exercised the decision paths, or "no mismatch" proves nothing.
    assert result["events"] > 0.9 * N_EVENTS
    assert result["quotes"] > 20
    assert result["stats"]["fill"] > 0
    assert result["stats"]["terminal"] > 0
    assert result["stats"]["cancel"] > 0
    assert result["stale_skip"] > 0
    if mfg_z < 1.0:
        assert result["mfg_skewed"] > 0
    else:
        assert result["mfg_skewed"] == 0
