"""Parity of the compiled rate limiters with core/rate_limiter.py over random timelines.

Every timeline draws its own thresholds, window, symbol bound and a burst /
tie / idle-gap mix of timestamps, runs the real Python limiters on a patched
clock as the oracle, and runs the same operations through one compiled loop.
Every operation is compared: decision code, whether a record was refused, the
number of tracked symbols, the LRU order of the symbols and the count in the
touched window.

Timestamps sit on a lattice of 2**-9 s (1_953_125 ns) so float seconds are
exact: the Python limiters compare float seconds, the kernels integer ticks, and
the two can differ only on an exact window tie of an inexact seconds value.
"""

from __future__ import annotations

import importlib.util
import pathlib

import numba
import numpy as np
import pytest

from hft_platform.core import rate_limiter
from hft_platform.core.rate_limiter import PerSymbolRateLimiter, PerSymbolRateResult, RateLimiter
from hft_platform.hotpath import ratelimit as rl
from hft_platform.hotpath.ratelimit import (
    G_COUNT,
    RL_DENIED_SYMBOL,
    RL_HARD,
    RL_SOFT,
    S_CALLS,
    S_NSYM,
    S_OLD,
    SL_COUNT,
    SL_NEXT,
    SL_SYM,
)

pytestmark = pytest.mark.timeout(300, func_only=True)

QUANTUM_NS = 1_953_125
SYMBOLS = 10
SLOT_ROWS = 6
CARDINALITY_EVENT = "Per-symbol rate limiter cardinality limit"
CODE_OF = {PerSymbolRateResult.OK: 0, PerSymbolRateResult.SOFT: 1, PerSymbolRateResult.HARD: 2}
NAMES = [f"S{i}" for i in range(SYMBOLS)]
ID_OF = {name: i for i, name in enumerate(NAMES)}
O_CODE, O_REFUSED, O_NSYM, O_LRU, O_OWN, O_GCOUNT, O_WIDTH = range(7)


class _Log:
    __slots__ = ("events",)

    def __init__(self) -> None:
        self.events: list[str] = []

    def error(self, event: str, **fields: object) -> None:
        self.events.append(event)

    def warning(self, event: str, **fields: object) -> None:
        self.events.append(event)


@pytest.fixture
def oracle_env(monkeypatch):
    log = _Log()
    clock = [0]
    monkeypatch.setattr(rate_limiter, "logger", log)
    monkeypatch.setattr(rate_limiter.timebase, "now_s", lambda: clock[0] / 1_000_000_000)
    monkeypatch.setattr(rate_limiter.timebase, "monotonic_ns", lambda: clock[0])
    return log, clock


def _load_interpreted():
    path = pathlib.Path(rl.__file__)
    spec = importlib.util.spec_from_file_location("hft_platform.hotpath._ratelimit_interpreted", path)
    module = importlib.util.module_from_spec(spec)
    previous = numba.config.DISABLE_JIT
    numba.config.DISABLE_JIT = 1
    try:
        spec.loader.exec_module(module)
    finally:
        numba.config.DISABLE_JIT = previous
    return module


def _timeline_times(rng, n, length, window_units):
    category = rng.integers(0, 8, size=(n, length))
    w = window_units[:, None]
    small = rng.integers(1, 4, size=(n, length))
    spread = rng.integers(0, 2 * w + 2, size=(n, length))
    idle = w * rng.integers(2, 6, size=(n, length))
    delta = np.select(
        [category < 2, category == 2, category == 3, category == 4, category == 5, category == 6],
        [0, small, w, w + 1, np.maximum(w - 1, 0), spread],
        default=idle,
    )
    start = rng.integers(0, 50, size=(n, 1))
    return (start + np.cumsum(delta, axis=1)).astype(np.int64) * QUANTUM_NS


def _make_global_driver(mod):
    configure = mod.global_configure
    reset = mod.global_reset
    check = mod.global_check
    record = mod.global_record

    def drive(g, cfg, ops, times, out):
        for t in range(ops.shape[0]):
            reset(g)
            configure(g, cfg[t, 0], cfg[t, 1], cfg[t, 2])
            for i in range(ops.shape[1]):
                kind = ops[t, i]
                now = times[t, i]
                if kind == 0:
                    out[t, i, 0] = check(g, now)
                    out[t, i, 2] = g[G_COUNT]
                elif kind == 1:
                    code = check(g, now)
                    if code != RL_HARD:
                        if not record(g, now):
                            out[t, i, 1] = 1
                    out[t, i, 0] = code
                    out[t, i, 2] = g[G_COUNT]
                else:
                    if not record(g, now):
                        out[t, i, 1] = 1
                    out[t, i, 0] = -1
                    out[t, i, 2] = -1

    return drive


def _oracle_global(cfg, ops, times, log, clock):
    n = len(ops)
    out = np.zeros((n, len(ops[0]), 3), dtype=np.int64)
    for t in range(n):
        soft, hard, window = cfg[t]
        limiter = RateLimiter(soft, hard, window / 1_000_000_000)
        row = out[t]
        for i, kind in enumerate(ops[t]):
            clock[0] = times[t][i]
            log.events.clear()
            if kind == 2:
                limiter.record()
                row[i, 0] = -1
                row[i, 2] = -1
                continue
            allowed = limiter.check()
            row[i, 0] = RL_HARD if not allowed else (RL_SOFT if log.events else 0)
            if kind == 1 and allowed:
                limiter.record()
            row[i, 2] = len(limiter.rate_window)
    return out


def _global_inputs(rng, n, length, hard_choices, kind_weights):
    window_units = rng.integers(1, 41, size=n)
    hard = rng.choice(hard_choices, size=n)
    soft = rng.integers(1, 13, size=n)
    cfg = np.stack([soft, hard, window_units * QUANTUM_NS], axis=1).astype(np.int64)
    ops = rng.choice(len(kind_weights), size=(n, length), p=kind_weights).astype(np.int64)
    return cfg, ops, _timeline_times(rng, n, length, window_units)


def _first_difference(kernel, oracle, cfg, ops):
    bad = np.argwhere(kernel != oracle)
    if not len(bad):
        return None
    t, i = int(bad[0][0]), int(bad[0][1])
    return (
        f"timeline {t} op {i}: kernel={kernel[t, i].tolist()} python={oracle[t, i].tolist()} "
        f"cfg={cfg[t].tolist()} ops={ops[t, : i + 1].tolist()}"
    )


def _run_global(oracle_env, seed, n, length, ring_size, hard_choices, kind_weights, chunk=10_000):
    log, clock = oracle_env
    drive = numba.njit(_make_global_driver(rl))
    g = np.zeros(rl.G_HEADER + ring_size, dtype=np.int64)
    stats = {"timelines": n, "codes": set(), "max_count": 0}
    for start in range(0, n, chunk):
        rng = np.random.default_rng([seed, start])
        count = min(chunk, n - start)
        cfg, ops, times = _global_inputs(rng, count, length, hard_choices, kind_weights)
        kernel = np.zeros((count, length, 3), dtype=np.int64)
        drive(g, cfg, ops, times, kernel)
        oracle = _oracle_global(cfg.tolist(), ops.tolist(), times.tolist(), log, clock)
        message = _first_difference(kernel, oracle, cfg, ops)
        assert message is None, message
        assert not kernel[:, :, 1].any()
        stats["codes"].update(np.unique(kernel[:, :, 0]).tolist())
        stats["max_count"] = max(stats["max_count"], int(kernel[:, :, 2].max()))
    return stats


def test_global_limiter_matches_python_over_random_timelines(oracle_env):
    stats = _run_global(oracle_env, 11, 100_000, 24, 64, np.arange(1, 11), [0.3, 0.5, 0.2])
    assert stats["timelines"] == 100_000
    assert stats["codes"] == {-1, 0, 1, 2}
    assert stats["max_count"] >= 10


@pytest.mark.parametrize("hard", [1, 2, 4, 8, 16])
def test_global_limiter_matches_python_when_ring_equals_hard(oracle_env, hard):
    stats = _run_global(oracle_env, 100 + hard, 8_000, 80, hard, np.array([hard]), [0.3, 0.7])
    assert stats["timelines"] == 8_000
    assert stats["max_count"] == hard if hard <= 8 else 8 < stats["max_count"] <= hard


def _make_symbol_driver(mod):
    configure = mod.symbol_configure
    reset = mod.symbol_reset
    check = mod.symbol_check
    record = mod.symbol_record
    admit_order = mod.admit_order
    global_configure = mod.global_configure
    global_reset = mod.global_reset

    def drive(g, hdr, slot_of, slots, ring, cfg, calls0, ops, syms, times, out):
        for t in range(ops.shape[0]):
            global_reset(g)
            global_configure(g, cfg[t, 4], cfg[t, 5], cfg[t, 2])
            reset(hdr, slot_of, slots)
            configure(hdr, cfg[t, 0], cfg[t, 1], cfg[t, 2], cfg[t, 3])
            hdr[S_CALLS] = calls0[t]
            for i in range(ops.shape[1]):
                kind = ops[t, i]
                sym = syms[t, i]
                now = times[t, i]
                code = -1
                refused = 0
                if kind == 0:
                    code = check(hdr, slot_of, slots, ring, sym, now)
                elif kind == 1:
                    code = check(hdr, slot_of, slots, ring, sym, now)
                    if code != RL_HARD:
                        if not record(hdr, slot_of, slots, ring, sym, now):
                            refused = 1
                elif kind == 2:
                    if not record(hdr, slot_of, slots, ring, sym, now):
                        refused = 1
                else:
                    code = admit_order(g, hdr, slot_of, slots, ring, sym, now)
                out[t, i, 0] = code
                out[t, i, 1] = refused
                out[t, i, 2] = hdr[S_NSYM]
                lru = 0
                node = hdr[S_OLD]
                while node >= 0:
                    lru = (lru * 33 + slots[node, SL_SYM] + 1) % 1000003
                    node = slots[node, SL_NEXT]
                out[t, i, 3] = lru
                own = slot_of[sym]
                out[t, i, 4] = slots[own, SL_COUNT] if (own >= 0 and kind != 2) else -1
                out[t, i, 5] = g[G_COUNT] if (kind == 3 and code != RL_DENIED_SYMBOL) else -1

    return drive


def _oracle_symbol(cfg, calls0, ops, syms, times, log, clock):
    n = len(ops)
    out = np.zeros((n, len(ops[0]), O_WIDTH), dtype=np.int64)
    for t in range(n):
        soft, hard, window, max_symbols, g_soft, g_hard = cfg[t]
        window_s = window / 1_000_000_000
        per_symbol = PerSymbolRateLimiter(soft, hard, window_s, max_symbols)
        per_symbol._call_count = calls0[t]
        global_limiter = RateLimiter(g_soft, g_hard, window_s)
        windows = per_symbol._windows
        row = out[t]
        for i, kind in enumerate(ops[t]):
            name = NAMES[syms[t][i]]
            clock[0] = times[t][i]
            log.events.clear()
            code = -1
            refused = 0
            global_count = -1
            if kind == 0:
                code = CODE_OF[per_symbol.check(name)]
            elif kind == 1:
                result = per_symbol.check(name)
                code = CODE_OF[result]
                if result is not PerSymbolRateResult.HARD:
                    log.events.clear()
                    per_symbol.record(name)
                    refused = int(CARDINALITY_EVENT in log.events)
            elif kind == 2:
                per_symbol.record(name)
                refused = int(CARDINALITY_EVENT in log.events)
            else:
                result = per_symbol.check(name)
                if result is PerSymbolRateResult.HARD:
                    code = RL_DENIED_SYMBOL
                else:
                    log.events.clear()
                    allowed = global_limiter.check()
                    global_soft = bool(log.events)
                    global_count = len(global_limiter.rate_window)
                    if not allowed:
                        code = 3
                    else:
                        log.events.clear()
                        global_limiter.record()
                        per_symbol.record(name)
                        refused = int(CARDINALITY_EVENT in log.events)
                        global_count = len(global_limiter.rate_window)
                        code = RL_SOFT if (global_soft or result is PerSymbolRateResult.SOFT) else 0
            lru = 0
            for key in windows:
                lru = (lru * 33 + ID_OF[key] + 1) % 1000003
            row[i, O_CODE] = code
            row[i, O_REFUSED] = refused
            row[i, O_NSYM] = len(windows)
            row[i, O_LRU] = lru
            row[i, O_OWN] = len(windows[name]) if (name in windows and kind != 2) else -1
            row[i, O_GCOUNT] = global_count
    return out


def _symbol_inputs(rng, n, length, hard_choices, kind_weights):
    window_units = rng.integers(1, 41, size=n)
    hard = rng.choice(hard_choices, size=n)
    soft = rng.integers(1, 7, size=n)
    max_symbols = rng.integers(0, SLOT_ROWS + 1, size=n)
    g_hard = hard if len(hard_choices) == 1 else rng.integers(1, 13, size=n)
    g_soft = rng.integers(1, 11, size=n)
    cfg = np.stack([soft, hard, window_units * QUANTUM_NS, max_symbols, g_soft, g_hard], axis=1).astype(np.int64)
    calls0 = rng.integers(0, 100, size=n).astype(np.int64)
    ops = rng.choice(len(kind_weights), size=(n, length), p=kind_weights).astype(np.int64)
    hot = rng.integers(0, 2, size=(n, length))
    anywhere = rng.integers(0, SYMBOLS, size=(n, length))
    syms = np.where(rng.integers(0, 2, size=(n, length)) == 0, hot, anywhere).astype(np.int64)
    return cfg, calls0, ops, syms, _timeline_times(rng, n, length, window_units)


def _symbol_arrays(ring_size, g_size):
    state = rl.new_symbol_state(1, 1, 0, SLOT_ROWS, SYMBOLS, capacity=ring_size)
    g = np.zeros(rl.G_HEADER + g_size, dtype=np.int64)
    return g, state


def _run_symbol(oracle_env, seed, n, length, ring_size, g_size, hard_choices, kind_weights, chunk=10_000):
    log, clock = oracle_env
    drive = numba.njit(_make_symbol_driver(rl))
    g, state = _symbol_arrays(ring_size, g_size)
    stats = {"timelines": n, "codes": set(), "refused": 0, "idle_evictions": 0, "bounded": 0}
    for start in range(0, n, chunk):
        rng = np.random.default_rng([seed, start])
        count = min(chunk, n - start)
        cfg, calls0, ops, syms, times = _symbol_inputs(rng, count, length, hard_choices, kind_weights)
        kernel = np.zeros((count, length, O_WIDTH), dtype=np.int64)
        drive(g, *state.arrays(), cfg, calls0, ops, syms, times, kernel)
        oracle = _oracle_symbol(cfg.tolist(), calls0.tolist(), ops.tolist(), syms.tolist(), times.tolist(), log, clock)
        message = _first_difference(kernel, oracle, cfg, ops)
        assert message is None, message
        stats["codes"].update(np.unique(kernel[:, :, O_CODE]).tolist())
        stats["refused"] += int(kernel[:, :, O_REFUSED].sum())
        shrank = (kernel[:, 1:, O_NSYM] < kernel[:, :-1, O_NSYM]) & (ops[:, 1:] == 2)
        stats["idle_evictions"] += int(shrank.sum())
        stats["bounded"] += int((cfg[:, 3] == 0).sum())
    return stats


def test_per_symbol_limiters_match_python_over_random_timelines(oracle_env):
    stats = _run_symbol(oracle_env, 21, 100_000, 24, 64, 64, np.arange(1, 9), [0.25, 0.3, 0.15, 0.3])
    assert stats["timelines"] == 100_000
    assert stats["codes"] == {-1, 0, 1, 2, 3}
    assert stats["refused"] > 1_000
    assert stats["idle_evictions"] > 1_000
    assert stats["bounded"] > 1_000


def test_per_symbol_idle_eviction_matches_python_over_long_timelines(oracle_env):
    stats = _run_symbol(oracle_env, 31, 3_000, 320, 64, 64, np.arange(1, 9), [0.2, 0.4, 0.0, 0.4])
    assert stats["timelines"] == 3_000
    assert stats["codes"] == {0, 1, 2, 3}


@pytest.mark.parametrize("hard", [1, 2, 4, 8])
def test_per_symbol_limiters_match_python_when_rings_equal_hard(oracle_env, hard):
    stats = _run_symbol(oracle_env, 40 + hard, 6_000, 60, hard, hard, np.array([hard]), [0.3, 0.4, 0.0, 0.3])
    assert stats["timelines"] == 6_000
    assert 2 in stats["codes"]


def test_interpreted_kernels_match_compiled_kernels_bit_for_bit():
    interpreted = _load_interpreted()
    assert not hasattr(interpreted.global_check, "py_func")
    rng = np.random.default_rng(77)
    cfg, calls0, ops, syms, times = _symbol_inputs(rng, 300, 60, np.arange(1, 9), [0.25, 0.3, 0.15, 0.3])
    compiled_g, compiled_state = _symbol_arrays(64, 64)
    plain_g, plain_state = _symbol_arrays(64, 64)
    compiled_out = np.zeros((300, 60, O_WIDTH), dtype=np.int64)
    plain_out = np.zeros((300, 60, O_WIDTH), dtype=np.int64)
    numba.njit(_make_symbol_driver(rl))(
        compiled_g, *compiled_state.arrays(), cfg, calls0, ops, syms, times, compiled_out
    )
    _make_symbol_driver(interpreted)(plain_g, *plain_state.arrays(), cfg, calls0, ops, syms, times, plain_out)
    np.testing.assert_array_equal(compiled_out, plain_out)
    np.testing.assert_array_equal(compiled_g, plain_g)
    for compiled_array, plain_array in zip(compiled_state.arrays(), plain_state.arrays(), strict=True):
        np.testing.assert_array_equal(compiled_array, plain_array)
    assert compiled_out[:, :, O_CODE].max() == 3
    assert (compiled_out[:, :, O_REFUSED] == 1).any()


def test_interpreted_global_kernel_matches_compiled_kernel_bit_for_bit():
    interpreted = _load_interpreted()
    rng = np.random.default_rng(78)
    cfg, ops, times = _global_inputs(rng, 400, 60, np.arange(1, 11), [0.3, 0.5, 0.2])
    compiled_g = np.zeros(rl.G_HEADER + 64, dtype=np.int64)
    plain_g = np.zeros(rl.G_HEADER + 64, dtype=np.int64)
    compiled_out = np.zeros((400, 60, 3), dtype=np.int64)
    plain_out = np.zeros((400, 60, 3), dtype=np.int64)
    numba.njit(_make_global_driver(rl))(compiled_g, cfg, ops, times, compiled_out)
    _make_global_driver(interpreted)(plain_g, cfg, ops, times, plain_out)
    np.testing.assert_array_equal(compiled_out, plain_out)
    np.testing.assert_array_equal(compiled_g, plain_g)
    assert (compiled_out[:, :, 0] == RL_HARD).any()
    assert (compiled_out[:, :, 0] == RL_SOFT).any()
