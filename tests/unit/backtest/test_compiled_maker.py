"""The compiled maker day equals ``MakerEngine``'s Python day: fills, results and the strategy's own state."""

from __future__ import annotations

import random
from dataclasses import asdict
from typing import Any

import numpy as np
import pytest

from research.alphas.c33_txfd6_solo_passive_maker.impl import C33Params, TxfD6SoloMaker
from research.alphas.c60_tmfd6_r47_minimal_inst_rt.impl import C60Params, TmfD6SoloMakerMinimal
from research.alphas.c63_txfd6_r47_tight_spread.impl import C63Params, TxfD6R47TightSpreadMaker
from research.backtest import maker_engine
from research.backtest.compiled_maker import EventColumns, compiled_form, run_day, run_sweep
from research.backtest.cost_models import TAIFEXCost
from research.backtest.fill_models import QueueDepletionFill
from research.backtest.maker_engine import LatencyProfile, MakerEngine, SimpleMakerStrategy, TickData, maker_path

SCALE = 1_000_000
COST = TAIFEXCost(instrument="TMFD6", commission_pts_per_side=0.65, tax_pts_per_side=0.35, point_value_nwd=10)


def _events(seed: int, n: int = 3_000) -> list[TickData]:
    """A walk with wide, tight, locked, crossed and zero-priced books, and trades at, inside and through the touch."""
    rng = random.Random(seed)
    out: list[TickData] = []
    ts, bid, ask = 10**18, 100 * SCALE, 105 * SCALE
    for _ in range(n):
        ts += rng.choice([0, 1_000, 5_000_000, 40_000_000])
        if rng.random() < 0.6:
            bid += rng.choice([-1, 0, 0, 0, 1]) * SCALE
            ask = bid + rng.choice([-1, 0, 1, 2, 5, 5, 6, 7]) * SCALE
            if rng.random() < 0.01:
                out.append(TickData(ts, 0, ask, 1, 1, 0, 0, False))
                continue
            out.append(TickData(ts, bid, ask, rng.randrange(0, 30), rng.randrange(0, 30), 0, 0, False))
        else:
            price = rng.choice([bid - SCALE, bid, bid, ask, ask, ask + SCALE, bid + SCALE])
            out.append(TickData(ts, 0, 0, 0, 0, price, rng.randrange(0, 12), True))
    return out


class _Source:
    _host, _port = "test", 0

    def __init__(self, days: dict[str, Any]) -> None:
        self.days = days

    def health_check(self) -> None:
        return None

    def available_dates(self, symbol: str) -> list[str]:
        return list(self.days)

    def load_day(self, symbol: str, date: str) -> Any:
        return self.days[date]


STRATEGIES = {
    "simple": lambda: SimpleMakerStrategy(spread_threshold_pts=2, max_pos=2),
    "c60": lambda: TmfD6SoloMakerMinimal(C60Params(spread_threshold_pts=2, max_pos=3)),
    "c60_without_imbalance": lambda: TmfD6SoloMakerMinimal(C60Params(spread_threshold_pts=1, enable_qi_layer=False)),
    "c60_wide_skew": lambda: TmfD6SoloMakerMinimal(
        C60Params(inventory_skew_tenths=10, qi_skew_threshold=0.0, qi_skew_widen_ticks=2, max_pos=2)
    ),
    "c33": lambda: TxfD6SoloMaker(C33Params(spread_threshold_pts=2)),
    "c33_ignores_its_imbalance_flag": lambda: TxfD6SoloMaker(C33Params(spread_threshold_pts=2, enable_qi_layer=True)),
    "c63": lambda: TxfD6R47TightSpreadMaker(C63Params(inventory_skew_tenths=0)),
}
LATENCIES = {
    "instant": None,
    "broker": LatencyProfile(place_ns=36_000_000, cancel_ns=47_000_000),
    "slow": LatencyProfile(place_ns=2_000_000_000, cancel_ns=0),
}


def _state(strategy: Any) -> dict[str, Any]:
    return {name: getattr(strategy, name) for name in type(strategy).__slots__}


def _comparable(result: Any) -> dict[str, Any]:
    fields = {k: v.tolist() if isinstance(v, np.ndarray) else v for k, v in asdict(result).items()}
    return {k: v for k, v in fields.items() if k not in {"run_id", "created_at"}}


@pytest.mark.parametrize("latency", LATENCIES)
@pytest.mark.parametrize("name", STRATEGIES)
def test_compiled_backtest_equals_the_python_engine(name: str, latency: str) -> None:
    rows = {f"2026-03-{16 + d}": _events(100 * d + len(name)) for d in range(3)}
    columns = {day: EventColumns.from_ticks(events) for day, events in rows.items()}
    results, states, fills = [], [], []
    for days, compiled in ((rows, False), (columns, False), (columns, True)):
        strategy = STRATEGIES[name]()
        engine = MakerEngine(
            QueueDepletionFill(0.5),
            COST,
            _Source(days),
            LATENCIES[latency],
            compiled=compiled,  # type: ignore[arg-type]
        )
        results.append(_comparable(engine.run(strategy, "TMFD6")))
        states.append(_state(strategy))
        fresh = STRATEGIES[name]()
        fills.append(engine._run_day(fresh, days["2026-03-16"]))

    assert results[0]["maker_scorecard"]["total_fills"] > 20
    assert results[1] == results[0] and results[2] == results[0]
    assert states[1] == states[0] and states[2] == states[0]
    assert repr(fills[1]) == repr(fills[0]) and repr(fills[2]) == repr(fills[0])


def test_event_columns_iterate_as_the_original_events() -> None:
    events = _events(3)
    assert list(EventColumns.from_ticks(events)) == events


def test_event_columns_refuse_mixed_price_scales() -> None:
    mixed = [TickData(1, 1, 2, 1, 1, 0, 0, False), TickData(2, 1, 2, 1, 1, 0, 0, False, scale=10_000)]
    with pytest.raises(ValueError, match="mix price scales"):
        EventColumns.from_ticks(mixed)


class _Overriding(SimpleMakerStrategy):
    __slots__ = ()

    def on_tick(self, tick: TickData) -> list:
        return []


class _HalvedQueue(QueueDepletionFill):
    __slots__ = ()


def _huge_prices() -> EventColumns:
    return EventColumns.from_ticks([TickData(1, 2**53, 2**53 + 1, 1, 1, 0, 0, False)])


@pytest.mark.parametrize(
    ("strategy", "events", "fill_model"),
    [
        (_Overriding(), EventColumns.from_ticks(_events(1)), QueueDepletionFill(0.5)),
        (SimpleMakerStrategy(2.5), EventColumns.from_ticks(_events(1)), QueueDepletionFill(0.5)),  # type: ignore[arg-type]
        (SimpleMakerStrategy(), EventColumns.from_ticks(_events(1)), _HalvedQueue(0.5)),
        (SimpleMakerStrategy(), EventColumns.from_ticks(_events(1)), QueueDepletionFill(0.5, q_hat_table=object())),  # type: ignore[arg-type]
        (SimpleMakerStrategy(), _huge_prices(), QueueDepletionFill(0.5)),
        (SimpleMakerStrategy(), _events(1), QueueDepletionFill(0.5)),
    ],
    ids=[
        "subclass",
        "fractional_parameter",
        "fill_model_subclass",
        "calibrated_queue",
        "inexact_float",
        "plain_events",
    ],
)
def test_a_case_the_kernel_cannot_represent_is_left_to_the_python_loop(
    strategy: Any, events: Any, fill_model: Any
) -> None:
    assert run_day(strategy, events, fill_model, place_ns=0) is None


def test_a_threaded_sweep_equals_running_each_trial_alone() -> None:
    events, fill_model = EventColumns.from_ticks(_events(5)), QueueDepletionFill(0.5)
    trials = [C60Params(spread_threshold_pts=1 + k % 5, max_pos=1 + k % 3) for k in range(30)]
    alone = [run_day(TmfD6SoloMakerMinimal(p), events, fill_model, place_ns=5_000_000) for p in trials]
    swept = run_sweep([TmfD6SoloMakerMinimal(p) for p in trials], events, fill_model, place_ns=5_000_000, threads=4)
    assert swept == alone
    assert len({len(fills) for fills, _, _ in swept}) > 3


def test_a_sweep_refuses_shared_state_and_strategies_without_a_kernel() -> None:
    events, fill_model = EventColumns.from_ticks(_events(5, 50)), QueueDepletionFill(0.5)
    shared = SimpleMakerStrategy()
    with pytest.raises(ValueError, match="one strategy object per trial"):
        run_sweep([shared, shared], events, fill_model, place_ns=0, threads=2)
    with pytest.raises(ValueError, match="_Overriding has no compiled form"):
        run_sweep([_Overriding()], events, fill_model, place_ns=0, threads=1)


def test_every_listed_strategy_has_a_kernel() -> None:
    assert all(compiled_form(build()) is not None for build in STRATEGIES.values())


def test_the_python_path_is_the_default_and_an_unknown_path_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(maker_engine.MAKER_PATH_ENV, raising=False)
    assert maker_path() == "python"
    engine = MakerEngine(QueueDepletionFill(0.5), COST)
    assert engine._compiled is False and engine._ck_source._columnar is False
    monkeypatch.setenv(maker_engine.MAKER_PATH_ENV, "compiled")
    engine = MakerEngine(QueueDepletionFill(0.5), COST)
    assert engine._compiled is True and engine._ck_source._columnar is True
    monkeypatch.setenv(maker_engine.MAKER_PATH_ENV, "fast")
    with pytest.raises(ValueError, match="HFT_RESEARCH_MAKER_PATH must be one of"):
        maker_path()
