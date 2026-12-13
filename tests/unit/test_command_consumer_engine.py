"""Kernel-published commands through the real consumer: HALT and deadline raised after the kernel publishes.

The HotPathEngine runs on a manual clock with open risk. One wide book makes R47 publish a BUY and a SELL NEW into the
real command ring; the consumer then takes them with the real take_checked. HALT is raised on the engine's own control
word and the clock is advanced past the row's CMD_DEADLINE_MONO, so the checks read exactly what the kernel stamped.
The abort feedback goes through engine.push_feedback; after the kernel drains it R47's pending counts are back to zero.
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pytest

from hft_platform.hotpath import layout as L
from hft_platform.hotpath.engine import HotPathEngine
from hft_platform.hotpath.ingest import QuotePacker
from hft_platform.hotpath.r47 import CF_TTL_NS, ST_PEND_B, ST_PEND_S
from hft_platform.hotpath.risk import K_SG_STATE, SG_HALT
from hft_platform.order.command_consumer import (
    ABORT_DEADLINE,
    ABORT_HALT,
    V_ABORT_DEADLINE,
    V_ABORT_HALT,
    V_GO,
    AbortRecord,
    AdapterOrderBuilder,
    CommandConsumer,
)
from tests.unit.hotpath._r47_lockstep import (
    MS,
    PRICE_SCALE,
    SYMBOL,
    ManualClock,
    clear_engine_env,
    install_clock,
    make_bidask,
    open_risk,
    warm_kernels,
)

pytestmark = [pytest.mark.timeout(func_only=True)]

SHAPE: dict[str, Any] = {
    "spread_threshold_pts": 5,
    "quote_cooldown_ms": 0,
    "stale_quote_max_ticks": 10,
    "qi_skew_threshold": 0.10,
    "qi_widen_ticks": 1,
    "max_pos": 8,
    "pe_danger_threshold": 0.0,
    "pe_window": 100,
    "queue_cancel_threshold": 1.0,
    "mfg_skew_z_threshold": 100.0,
    "mfg_ema_alpha": 0.01,
    "toxicity_max": 9999,
}


@pytest.fixture(scope="module", autouse=True)
def _compiled() -> None:
    warm_kernels()


class Doubles:
    def __init__(self) -> None:
        self.dispatched: list[Any] = []
        self.aborts: list[AbortRecord] = []


class KernelRig:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        clear_engine_env(monkeypatch)
        self.clock = ManualClock()
        install_clock(monkeypatch, self.clock)
        self.eng = HotPathEngine(
            [SYMBOL],
            [PRICE_SCALE],
            SHAPE,
            manual_clock=True,
            event_capacity=1 << 6,
            command_capacity=1 << 6,
            feedback_capacity=1 << 6,
        )
        open_risk(self.eng)
        self.packer = QuotePacker(self.eng.events, self.eng.symbol_ids, self.eng.scales)
        self.eng.set_clock(self.clock.wall, self.clock.mono)
        self.eng.drain()
        self.doubles = Doubles()
        self.consumer = CommandConsumer.from_engine(
            self.eng,
            builder=AdapterOrderBuilder("R47", self.eng.symbols),
            dispatch=self.doubles.dispatched.append,
            on_abort=self.doubles.aborts.append,
        )

    def book(self, mid: int, half: int = 3) -> None:
        self.clock.advance(10 * MS)
        self.eng.set_clock(self.clock.wall, self.clock.mono)
        bids = [(mid - half - k, 3) for k in range(5)]
        asks = [(mid + half + 1 + k, 2) for k in range(5)]
        assert self.packer.push_payload(make_bidask(self.clock.wall, bids, asks))
        self.eng.drain()

    def pending(self) -> tuple[int, int]:
        st = self.eng.state["st"]
        return int(st[0, ST_PEND_B]), int(st[0, ST_PEND_S])


def test_kernel_published_news_are_dispatched_with_the_kernels_own_ints(monkeypatch: pytest.MonkeyPatch) -> None:
    rig = KernelRig(monkeypatch)
    rig.book(33_000)
    assert rig.pending() == (1, 1)
    assert rig.consumer.step() == V_GO
    assert rig.consumer.step() == V_GO
    assert rig.consumer.step() < 0
    sides = sorted(cmd.intent.side.name for cmd in rig.doubles.dispatched)
    assert sides == ["BUY", "SELL"]
    for cmd in rig.doubles.dispatched:
        assert cmd.intent.symbol == SYMBOL
        assert type(cmd.intent.price) is int
        assert cmd.intent.qty == 1
        assert cmd.deadline_ns == rig.clock.mono + int(rig.eng.cf[CF_TTL_NS])
        assert cmd.cmd_id > 0
    assert rig.doubles.aborts == []
    assert rig.pending() == (1, 1)
    assert (rig.eng.cmds.head(), rig.eng.cmds.tail()) == (2, 2)


def test_halt_raised_after_the_kernel_published_aborts_both_news_and_releases_r47_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = KernelRig(monkeypatch)
    rig.book(33_000)
    assert rig.pending() == (1, 1)
    rig.eng.ctl[K_SG_STATE] = SG_HALT
    assert rig.consumer.step() == V_ABORT_HALT
    assert rig.consumer.step() == V_ABORT_HALT
    assert rig.doubles.dispatched == []
    assert [r.reason for r in rig.doubles.aborts] == [ABORT_HALT, ABORT_HALT]
    assert sorted(r.side for r in rig.doubles.aborts) == [L.SIDE_BUY, L.SIDE_SELL]
    assert rig.eng.feedback.depth() == 2
    rig.eng.drain()
    assert rig.pending() == (0, 0)
    assert rig.eng.feedback.depth() == 0


def test_deadline_passing_after_the_kernel_published_aborts_both_news_and_releases_r47_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = KernelRig(monkeypatch)
    rig.book(33_000)
    deadline = int(rig.eng.cmds.slots[0][L.CMD_DEADLINE_MONO])
    assert deadline == rig.clock.mono + int(rig.eng.cf[CF_TTL_NS])
    rig.eng.set_clock(rig.clock.wall, deadline + 1)
    assert rig.consumer.step() == V_ABORT_DEADLINE
    assert rig.consumer.step() == V_ABORT_DEADLINE
    assert rig.doubles.dispatched == []
    assert [r.reason for r in rig.doubles.aborts] == [ABORT_DEADLINE, ABORT_DEADLINE]
    rig.eng.drain()
    assert rig.pending() == (0, 0)


def test_the_take_stamp_orders_after_the_kernels_t0_and_done_stamps_in_the_private_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = KernelRig(monkeypatch)
    rig.book(33_000)
    rig.consumer.step()
    row = rig.consumer._row
    assert 0 < int(row[L.CMD_T0_TSC]) <= int(row[L.CMD_DONE_TSC]) <= int(row[L.CMD_TAKE_TSC])
    assert int(rig.eng.cmds.slots[0][L.CMD_TAKE_TSC]) == 0
    assert isinstance(row, np.ndarray)
