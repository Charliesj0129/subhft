"""HotPathEngine contracts around the kernel: config refusal, command hand-off, command-ring backpressure.

The kernel implements one R47 configuration. Anything else must be refused at construction (fail closed)
rather than run and quietly diverge from the Python strategy. Commands leave the kernel through a ring that
is handed out at most once, and a nearly full ring pauses R47 instead of dropping a cancel.
"""

from __future__ import annotations

import time
from typing import Any

import numpy as np
import pytest

from hft_platform.hotpath import kernel as kernel_mod
from hft_platform.hotpath import layout as L
from hft_platform.hotpath import r47 as K
from hft_platform.hotpath import risk as R
from hft_platform.hotpath.engine import HotPathEngine, UnsupportedConfigError, r47_config
from hft_platform.hotpath.ingest import QuotePacker
from hft_platform.hotpath.ring import ring_claim, ring_publish
from hft_platform.strategies.r47_maker import R47MakerStrategy
from tests.unit.hotpath._r47_lockstep import (
    MONO0_NS,
    MS,
    PRICE_SCALE,
    SYMBOL,
    T0_NS,
    ManualClock,
    clear_engine_env,
    install_clock,
    make_bidask,
    open_risk,
)

pytestmark = [pytest.mark.usefixtures("compiled_kernels"), pytest.mark.timeout(30, func_only=True)]

T0_WALL = T0_NS
T0_MONO = MONO0_NS

LIVE_SHAPE: dict[str, Any] = {
    "spread_threshold_pts": 5,
    "quote_cooldown_ms": 0,
    "stale_quote_max_ticks": 3,
    "qi_skew_threshold": 0.10,
    "qi_widen_ticks": 1,
    "max_pos": 2,
    "pe_danger_threshold": 0.0,
    "pe_window": 100,
    "queue_cancel_threshold": 1.0,
    "mfg_skew_z_threshold": 100.0,
    "mfg_ema_alpha": 0.01,
    "toxicity_max": 9999,
}


@pytest.fixture()
def clean_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    clear_engine_env(monkeypatch)
    return monkeypatch


# ---- config: what the kernel refuses ---------------------------------------------------------


def test_r47_config_accepts_the_live_shape_and_scales_points_to_x10000(clean_env: pytest.MonkeyPatch) -> None:
    cf, cff = r47_config(LIVE_SHAPE)
    assert cf[K.CF_SPREAD_THR] == 5 * PRICE_SCALE
    assert cf[K.CF_STALE_MAX] == 3 * PRICE_SCALE
    assert cf[K.CF_COOLDOWN_NS] == 0
    assert cf[K.CF_MAX_POS] == 2
    assert cff[K.CFF_MFG_Z] == 100.0


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"queue_cancel_threshold": 0.7}, "queue suppression"),
        ({"queue_cancel_threshold": 0.0}, "queue suppression"),
        ({"pe_danger_threshold": 0.55}, "PE regime gate"),
        ({"trade_symbol": "TMFL6"}, "trade_symbol"),
        ({"spread_threshold_pts": 5.5}, "must be an int"),
        ({"spread_threshold_pts": True}, "must be an int"),
        ({"quote_cooldown_ms": 1000.0}, "must be an int"),
        ({"max_pos": "2"}, "must be an int"),
        ({"tick_size_ratio_pct": 50}, "not honoured"),
        ({"inventory_skew_divisor": 5}, "not honoured"),
        ({"stop_loss_scaled": 100}, "not honoured"),
        ({"toxicity_max": 999}, "toxicity gate"),
        ({"pe_window": 50}, "pe_window"),
    ],
)
def test_r47_config_refuses_params_the_kernel_does_not_implement(
    clean_env: pytest.MonkeyPatch, override: dict[str, Any], message: str
) -> None:
    with pytest.raises(UnsupportedConfigError, match=message):
        r47_config({**LIVE_SHAPE, **override})


@pytest.mark.parametrize(
    ("name", "value", "message"),
    [
        ("HFT_EVENT_MODE", "tuple", "tuple/none mode"),
        ("HFT_EVENT_MODE", "raw", "tuple/none mode"),
        ("HFT_LOB_STATS_MODE", "none", "tuple/none mode"),
        ("HFT_LOB_STATS_MODE", "tuple", "tuple/none mode"),
        ("HFT_STATS_TUPLE", "1", "HFT_STATS_TUPLE"),
        ("HFT_MD_SYNTHETIC_SIDE", "1", "synthetic book sides"),
        ("HFT_MD_SYNTHETIC_SIDE", "true", "synthetic book sides"),
        ("HFT_LOB_LOCAL_TS", "1", "HFT_LOB_LOCAL_TS"),
        ("HFT_LOB_LOCAL_TS", "true", "HFT_LOB_LOCAL_TS"),
        ("HFT_LOB_LOCAL_TS", "yes", "HFT_LOB_LOCAL_TS"),
    ],
)
def test_r47_config_refuses_environment_that_changes_python_routing(
    clean_env: pytest.MonkeyPatch, name: str, value: str, message: str
) -> None:
    clean_env.setenv(name, value)
    with pytest.raises(UnsupportedConfigError, match=message):
        r47_config(LIVE_SHAPE)


@pytest.mark.parametrize("value", ["0", "false", "no", "off", "FALSE"])
def test_r47_config_accepts_the_explicitly_off_spellings_of_lob_local_ts(
    clean_env: pytest.MonkeyPatch, value: str
) -> None:
    clean_env.setenv("HFT_LOB_LOCAL_TS", value)
    cf, _cff = r47_config(LIVE_SHAPE)
    assert cf[K.CF_MAX_POS] == 2


def test_r47_config_fills_missing_keys_from_the_python_strategy_defaults(clean_env: pytest.MonkeyPatch) -> None:
    """Only the three keys the kernel refuses at their Python defaults are given; the rest must match the strategy."""
    given = {"max_pos": 1, "queue_cancel_threshold": 1.0, "pe_danger_threshold": 0.0, "toxicity_max": 9999}
    cf, cff = r47_config(given)
    strat = R47MakerStrategy(strategy_id="defaults", **given)
    assert cf[K.CF_COOLDOWN_NS] == strat._QUOTE_COOLDOWN_NS
    assert cf[K.CF_SPREAD_THR] == strat._spread_thresh_scaled
    assert cf[K.CF_STALE_MAX] == strat._stale_quote_max_scaled
    assert cf[K.CF_QI_WIDEN_TICKS] == strat._qi_widen_ticks
    assert cff[K.CFF_MFG_Z] == strat._mfg_skew_z_thresh
    assert cff[K.CFF_MFG_ALPHA] == strat._mfg_ema
    assert cff[K.CFF_QI_THR] == strat._qi_skew_thresh
    assert strat._QUOTE_COOLDOWN_NS > 0, "the default cooldown is the strategy's, not zero"


def test_r47_config_refuses_a_missing_key_that_the_python_strategy_has_no_default_for(
    clean_env: pytest.MonkeyPatch,
) -> None:
    params = {k: v for k, v in LIVE_SHAPE.items() if k != "max_pos"}
    with pytest.raises(UnsupportedConfigError, match="without a Python default"):
        r47_config(params)


def test_engine_refuses_unsupported_config_at_construction_so_nothing_is_built(clean_env: pytest.MonkeyPatch) -> None:
    with pytest.raises(UnsupportedConfigError, match="queue suppression"):
        HotPathEngine(
            [SYMBOL],
            [PRICE_SCALE],
            {**LIVE_SHAPE, "queue_cancel_threshold": 0.7},
            manual_clock=True,
            event_capacity=1 << 4,
            command_capacity=1 << 4,
            feedback_capacity=1 << 4,
        )


# ---- command hand-off -----------------------------------------------------------------------------


class _Bench:
    """A kernel with a manual clock, open risk, and a packer; the caller feeds books and reads commands."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, command_capacity: int) -> None:
        clear_engine_env(monkeypatch)
        self.clock = ManualClock()
        install_clock(monkeypatch, self.clock)
        self.eng = HotPathEngine(
            [SYMBOL],
            [PRICE_SCALE],
            LIVE_SHAPE,
            manual_clock=True,
            event_capacity=1 << 6,
            command_capacity=command_capacity,
            feedback_capacity=1 << 6,
        )
        open_risk(self.eng)
        self.packer = QuotePacker(self.eng.events, self.eng.symbol_ids, self.eng.scales)
        self.eng.set_clock(self.clock.wall, self.clock.mono)
        self.eng.drain()

    def book(self, mid: int, half: int = 3) -> None:
        """A wide two-sided book (spread 2*half+1 points) at the current clock; applied by the kernel."""
        self.clock.advance(10 * MS)
        self.eng.set_clock(self.clock.wall, self.clock.mono)
        bids = [(mid - half - k, 3) for k in range(5)]
        asks = [(mid + half + 1 + k, 2) for k in range(5)]
        assert self.packer.push_payload(make_bidask(self.clock.wall, bids, asks))
        self.eng.drain()

    def g(self, index: int) -> int:
        return int(self.eng.state["g"][index])

    def st(self, index: int) -> int:
        return int(self.eng.state["st"][0][index])

    def occupy_command_ring(self, free_slots: int) -> int:
        """Fill the command ring with marker rows (kind 99) until exactly free_slots remain. Returns the count."""
        ring = self.eng.cmds
        taken = 0
        while ring.capacity - ring.depth() > free_slots:
            head = ring_claim(ring.cursors, ring.mask)
            assert head >= 0
            ring.slots[head & ring.mask][L.CMD_KIND] = 99
            ring_publish(ring.cursors, head)
            taken += 1
        assert ring.capacity - ring.depth() == free_slots
        return taken


def test_take_commands_returns_a_list_and_has_released_every_slot_when_it_returns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bench = _Bench(monkeypatch, command_capacity=1 << 6)
    bench.book(23000)
    assert bench.eng.cmds.depth() == 2
    cmds = bench.eng.take_commands()
    assert type(cmds) is list
    assert [(c.kind, c.side) for c in cmds] == [(L.OP_NEW, 0), (L.OP_NEW, 1)]
    assert bench.eng.cmds.depth() == 0, "slots must be released before the caller sees the list"
    assert bench.eng.take_commands() == []


def test_take_commands_never_hands_out_a_command_twice_when_the_dispatcher_fails_midway(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bench = _Bench(monkeypatch, command_capacity=1 << 6)
    bench.book(23000)
    seen = []
    with pytest.raises(RuntimeError, match="dispatcher down"):
        for cmd in bench.eng.take_commands():
            seen.append(cmd)
            raise RuntimeError("dispatcher down")
    assert len(seen) == 1
    assert bench.eng.cmds.depth() == 0
    assert bench.eng.take_commands() == [], "a retry must not resend an order that was already handed out"


def test_take_commands_on_an_empty_ring_returns_an_empty_list(monkeypatch: pytest.MonkeyPatch) -> None:
    bench = _Bench(monkeypatch, command_capacity=1 << 6)
    out = bench.eng.take_commands()
    assert type(out) is list and out == []


# ---- command ring backpressure --------------------------------------------------------------------------


def _cancel_sides(cmds: list[Any]) -> list[int]:
    """Sides cancelled by a batch: a moved quote is OP_CANCEL_SIDE, a quote far from the mid is the stale kind."""
    return sorted(c.side for c in cmds if c.kind in (L.OP_CANCEL_SIDE, L.OP_CANCEL_SIDE_STALE))


def _tracked_quotes(bench: _Bench) -> None:
    """Quote both sides, hand the NEWs out, then tell the kernel both sides have a live order."""
    bench.book(23000)
    assert [c.kind for c in bench.eng.take_commands()] == [L.OP_NEW, L.OP_NEW]
    bench.eng.push_feedback(L.FBK_TRACKED, 0, v0=1, v1=1)
    bench.eng.drain()
    assert (bench.st(K.ST_TRK_B), bench.st(K.ST_TRK_S)) == (1, 1)
    assert (bench.st(K.ST_PEND_B), bench.st(K.ST_PEND_S)) == (1, 1)


def test_nearly_full_command_ring_pauses_r47_and_keeps_the_cancel_pending(monkeypatch: pytest.MonkeyPatch) -> None:
    bench = _Bench(monkeypatch, command_capacity=16)
    _tracked_quotes(bench)
    last_bid, last_ask = bench.st(K.ST_LAST_BID), bench.st(K.ST_LAST_ASK)
    quotes = bench.g(K.G_QUOTES)
    held = bench.occupy_command_ring(kernel_mod.CMD_RESERVE - 1)
    bench.book(23002)
    assert bench.g(K.G_CMD_FULL) == 1
    assert bench.g(K.G_QUOTES) == quotes, "no quote may be generated while the ring is short of its reserve"
    assert (bench.st(K.ST_TRK_B), bench.st(K.ST_TRK_S)) == (1, 1), "a cancel that was not sent must stay owed"
    assert (bench.st(K.ST_LAST_BID), bench.st(K.ST_LAST_ASK)) == (last_bid, last_ask)
    assert (bench.st(K.ST_PEND_B), bench.st(K.ST_PEND_S)) == (1, 1)
    handed = bench.eng.take_commands()
    assert [c.kind for c in handed] == [99] * held, "the paused update must not have written anything"
    # Room again: the very next update sends the cancels that were owed.
    bench.book(23002)
    assert bench.g(K.G_CMD_FULL) == 1
    cmds = bench.eng.take_commands()
    assert _cancel_sides(cmds) == [0, 1], cmds
    assert (bench.st(K.ST_TRK_B), bench.st(K.ST_TRK_S)) == (0, 0)


def test_command_ring_with_exactly_the_reserve_free_still_sends_every_cancel_and_quote(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bench = _Bench(monkeypatch, command_capacity=16)
    _tracked_quotes(bench)
    held = bench.occupy_command_ring(kernel_mod.CMD_RESERVE)
    bench.book(23002)
    assert bench.g(K.G_CMD_FULL) == 0
    cmds = bench.eng.take_commands()
    assert [c.kind for c in cmds[:held]] == [99] * held
    sent = cmds[held:]
    assert _cancel_sides(sent) == [0, 1], "a cancel was dropped"
    assert sorted(c.side for c in sent if c.kind == L.OP_NEW) == [0, 1]
    assert (bench.st(K.ST_TRK_B), bench.st(K.ST_TRK_S)) == (0, 0)


def test_full_command_ring_does_not_stop_the_book_from_updating(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pausing R47 must not freeze the LOB: stats, mid and spread keep following the market."""
    bench = _Bench(monkeypatch, command_capacity=16)
    _tracked_quotes(bench)
    bench.occupy_command_ring(0)
    bench.book(23010)
    assert bench.g(K.G_CMD_FULL) == 1
    books = np.asarray(bench.eng.books)[0]
    assert int(books[L.BOOK_BEST_BID]) == (23010 - 3) * PRICE_SCALE
    assert int(books[L.BOOK_BEST_ASK]) == (23010 + 4) * PRICE_SCALE
    assert int(books[L.BOOK_MID_X2]) == (23010 - 3 + 23010 + 4) * PRICE_SCALE


# ---- clock anchoring --------------------------------------------------------------------------------------------


def test_reanchor_clock_repins_the_kernel_to_wall_and_monotonic_time_between_two_even_sequence_counts(
    clean_env: pytest.MonkeyPatch,
) -> None:
    eng = HotPathEngine(
        [SYMBOL],
        [PRICE_SCALE],
        LIVE_SHAPE,
        manual_clock=False,
        event_capacity=1 << 4,
        command_capacity=1 << 4,
        feedback_capacity=1 << 4,
    )
    seq0 = int(eng.ctl[R.K_CLK_SEQ])
    assert seq0 % 2 == 0 and eng.ns_per_tick > 0
    wall_before, mono_before = time.time_ns(), time.monotonic_ns()
    eng.reanchor_clock()
    wall_after, mono_after = time.time_ns(), time.monotonic_ns()
    assert wall_before <= int(eng.ctl[R.K_WALL0]) <= wall_after
    assert mono_before <= int(eng.ctl[R.K_MONO0]) <= mono_after
    assert int(eng.ctl[R.K_CLK_SEQ]) == seq0 + 2, "one writer cycle: odd while writing, even again when done"


def test_reanchor_clock_does_nothing_on_a_manual_clock(clean_env: pytest.MonkeyPatch) -> None:
    eng = HotPathEngine(
        [SYMBOL],
        [PRICE_SCALE],
        LIVE_SHAPE,
        manual_clock=True,
        event_capacity=1 << 4,
        command_capacity=1 << 4,
        feedback_capacity=1 << 4,
    )
    eng.set_clock(T0_WALL, T0_MONO)
    before = (int(eng.ctl[R.K_CLK_SEQ]), int(eng.ctl[R.K_WALL0]), int(eng.ctl[R.K_MONO0]))
    eng.reanchor_clock()
    assert (int(eng.ctl[R.K_CLK_SEQ]), int(eng.ctl[R.K_WALL0]), int(eng.ctl[R.K_MONO0])) == before
    assert (int(eng.ctl[R.K_NOW_WALL]), int(eng.ctl[R.K_NOW_MONO])) == (T0_WALL, T0_MONO)
