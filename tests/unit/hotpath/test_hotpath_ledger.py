"""Kernel pending-exposure ledger (hotpath/ledger.py) against PendingExposureLedger.

Every scenario runs through scripts/roadmap/kernel_ledger_diff.py run_ops/run_sequence,
which applies each operation to both ledgers and fails on any difference in the
decision or in the complete state. The roadmap script runs the same harness for
1e6 sequences; this module keeps about 1e4 operations so the suite stays fast.
"""

from __future__ import annotations

import importlib
import importlib.util
import sys
from pathlib import Path

import numba
import numpy as np
import pytest

from hft_platform.hotpath import ledger as K

pytestmark = pytest.mark.timeout(func_only=True)

ROOT = Path(__file__).resolve().parents[3]
MAX = K.MAX_QTY
BUY, SELL = K.SIDE_BUY, K.SIDE_SELL
CAPS = {"order_capacity": 8, "bucket_capacity": 12, "deal_capacity": 64, "incident_capacity": 64}


@pytest.fixture(scope="module")
def harness():
    spec = importlib.util.spec_from_file_location("kernel_ledger_diff", ROOT / "scripts/roadmap/kernel_ledger_diff.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.run_sequence(0)
    return module


def _flat(position=0):
    return [("set_spos", 0, 0, position), ("set_pos", 0, 0, position)]


def _order(lg, oid):
    return K.export_state(lg)["orders"].get(oid)


def test_random_sequences_match_python_ledger_ten_thousand_ops(harness):
    total = 0
    seed = 0
    while total < 10_000:
        total += harness.run_sequence(seed)
        seed += 1
    assert total >= 10_000


def test_capacity_exhaustion_refuses_new_and_keeps_live_orders(harness):
    ops = [*_flat(), ("admit", 0, 0, BUY, 1, 10, 10, 0), ("admit", 0, 0, BUY, 1, 10, 10, 0)]
    ops += [("mark_sent", 0, 0, BUY, 1), ("admit", 0, 0, BUY, 1, 10, 10, 0), ("admit", 0, 1, SELL, 1, 10, 10, 0)]
    codes, led, lg = harness.run_ops(ops, **{**CAPS, "order_capacity": 2})
    assert codes[-2] == K.F_ORDER_CAPACITY
    assert codes[-1] == K.L_REJ_POS_UNINIT
    assert sorted(K.export_state(lg)["orders"]) == [1, 2]
    assert K.export_state(lg)["buckets"][(0, 0, BUY)] == (2, 0)
    assert K.ledger_frozen(lg, 0)
    assert not K.ledger_frozen(lg, 1)
    assert lg[K.H_NEXT_ID] == led.next_order_id == 3


def test_capacity_reclaims_lowest_terminal_order_first(harness):
    ops = [*_flat(), ("admit", 0, 0, BUY, 1, 10, 10, 0), ("admit", 0, 0, BUY, 1, 10, 10, 0)]
    ops += [("terminal", 0, 0, BUY, 2, 1, 0), ("terminal", 0, 0, BUY, 1, 1, 0), ("admit", 0, 0, BUY, 1, 10, 10, 0)]
    codes, _, lg = harness.run_ops(ops, **{**CAPS, "order_capacity": 2})
    assert codes[-1] == K.L_OK
    assert sorted(K.export_state(lg)["orders"]) == [2, 3]
    assert K.ledger_first_eligible(lg) == 2


def test_reclaim_budget_exhausted_fails_closed_on_large_terminal_order(harness):
    ops = [*_flat(), ("admit", 0, 0, BUY, 40, 100, 100, 0), ("mark_sent", 0, 0, BUY, 1)]
    for deal in range(1, 33):
        ops += [("observe_deal", 0, 0, BUY, 1, deal, 1), ("begin_apply", 0, 0, BUY, 1, deal)]
    codes, _, lg = harness.run_ops(ops, **{**CAPS, "order_capacity": 1, "incident_capacity": 1024})
    assert set(codes[2:]) == {K.L_OK}
    applies = []
    for deal in range(1, 33):
        incident = int(lg[K.ledger_deal_row(lg, deal) + K.D_INCIDENT])
        applies.append(("finish_apply", 0, 0, BUY, 1, deal, incident))
    ops += [*applies, ("terminal", 0, 0, BUY, 1, 1, 32), ("admit", 0, 0, BUY, 1, 100, 100, 0)]
    codes, _, lg = harness.run_ops(ops, **{**CAPS, "order_capacity": 1, "incident_capacity": 1024})
    assert codes[-1] == K.F_RECLAIM_BUDGET
    assert K.F_RECLAIM_BUDGET in K.CAPACITY_CODES
    assert list(K.export_state(lg)["orders"]) == [1]
    assert K.ledger_frozen(lg, 0)


@pytest.mark.parametrize("position,side", [(3, SELL), (-3, BUY)])
def test_reduce_only_refuses_crossing_flat_position(harness, position, side):
    ops = [*_flat(position), ("admit", 0, 0, side, 3, 0, 0, 1), ("admit", 0, 0, side, 1, 0, 0, 1)]
    ops += [("admit", 0, 0, side, 1, 5, 5, 0)]
    codes, _, _ = harness.run_ops(ops, **CAPS)
    assert codes[2:] == [K.L_OK, K.L_REJ_LIMIT, K.L_OK]


def test_terminal_before_deal_keeps_unbooked_until_deals_arrive(harness):
    ops = [*_flat(), ("admit", 0, 0, BUY, 5, 10, 10, 0), ("mark_sent", 0, 0, BUY, 1), ("terminal", 0, 0, BUY, 1, 1, 3)]
    ops += [("observe_deal", 0, 0, BUY, 1, 7, 2), ("observe_deal", 0, 0, BUY, 1, 8, 1)]
    ops += [("observe_deal", 0, 0, BUY, 1, 9, 1)]
    codes, _, lg = harness.run_ops(ops, **CAPS)
    assert codes[4:] == [K.L_OK, K.L_OK, K.L_OK, K.F_DEAL_EXCEEDS]
    q, w, u = _order(lg, 1)[3:6]
    assert (q, w, u) == (5, 0, 3)


def test_duplicate_deal_is_noop_and_conflicting_deal_freezes_everything(harness):
    ops = [*_flat(), ("admit", 0, 0, BUY, 5, 10, 10, 0), ("observe_deal", 0, 0, BUY, 1, 7, 2)]
    ops += [("observe_deal", 0, 0, BUY, 1, 7, 2), ("observe_deal", 0, 0, BUY, 1, 7, 3)]
    codes, _, lg = harness.run_ops(ops, **CAPS)
    assert codes[3:] == [K.L_OK, K.L_NOOP, K.F_CONFLICT_DEAL]
    assert lg[K.H_GLOBAL_COUNT] == 1
    assert K.ledger_frozen(lg, 2)


def test_partial_fills_move_working_to_unbooked_then_position(harness):
    ops = [*_flat(), ("admit", 0, 0, SELL, 4, 10, 10, 0), ("mark_sent", 0, 0, SELL, 1), ("ack", 0, 0, SELL, 1, 0, 0)]
    ops += [("observe_deal", 0, 0, SELL, 1, 5, 1), ("begin_apply", 0, 0, SELL, 1, 5)]
    codes, _, lg = harness.run_ops(ops, **CAPS)
    assert K.ledger_frozen(lg, 0)
    incident = int(lg[K.H_SEQ])
    ops += [("finish_apply", 0, 0, SELL, 1, 5, incident + 1), ("finish_apply", 0, 0, SELL, 1, 5, incident)]
    codes, _, lg = harness.run_ops(ops, **CAPS)
    assert codes[-2:] == [K.L_ERR_STALE_INCIDENT, K.L_OK]
    state = K.export_state(lg)
    assert state["buckets"][(0, 0, SELL)] == (3, 0)
    assert state["positions"][(0, 0)] == state["strategy_positions"][(0, 0)] == -1
    assert not K.ledger_frozen(lg, 0)


def test_admission_overflow_faults_symbol_at_max_position(harness):
    ops = [*_flat(MAX), ("admit", 0, 0, BUY, 1, MAX, MAX, 0), ("admit", 0, 1, BUY, MAX, MAX, MAX, 0)]
    ops += [("set_spos", 0, 1, 0), ("set_pos", 0, 1, 0), ("admit", 0, 1, BUY, MAX, MAX, MAX, 0)]
    ops += [("admit", 0, 1, BUY, 1, MAX, MAX, 0), ("admit", 0, 1, BUY, -1, MAX, MAX, 0)]
    codes, _, lg = harness.run_ops(ops, **CAPS)
    assert codes[2] == K.F_ADMIT_OVERFLOW
    assert codes[3] == K.L_REJ_POS_UNINIT
    assert codes[6:] == [K.L_OK, K.F_ADMIT_OVERFLOW, K.F_INVALID_INT]
    assert K.export_state(lg)["buckets"][(0, 1, BUY)] == (MAX, 0)


def test_orphan_freezes_symbol_with_account_and_everything_without(harness):
    ops = [*_flat(), ("orphan", 1, 1, 9, 2), ("admit", 0, 0, BUY, 1, 10, 10, 0), ("orphan", 0, 1, 10, 2)]
    ops += [("admit", 0, 0, BUY, 1, 10, 10, 0)]
    codes, _, lg = harness.run_ops(ops, **CAPS)
    assert codes[2:] == [K.L_OK, K.L_OK, K.L_OK, K.L_REJ_FROZEN]
    assert K.export_state(lg)["symbol_counts"] == (0, 1, 0)


def test_incident_capacity_escalates_to_global_fault(harness):
    ops = [*_flat(), ("mark_sent", 0, 1, BUY, 5), ("admit", 0, 0, BUY, 1, 10, 10, 0)]
    codes, led, lg = harness.run_ops(ops, **{**CAPS, "incident_capacity": 1})
    assert codes[2:] == [K.F_UNKNOWN_ORDER, K.L_OK]
    ops += [("mark_sent", 0, 1, BUY, 6), ("admit", 0, 0, BUY, 1, 10, 10, 0)]
    codes, led, lg = harness.run_ops(ops, **{**CAPS, "incident_capacity": 1})
    assert codes[-2:] == [K.F_UNKNOWN_ORDER, K.L_REJ_FROZEN]
    assert lg[K.H_GLOBAL_FAULT] == 1
    assert led._global_fault


def _load_interpreted():
    """Import a second copy of the ledger with the JIT disabled, then restore the module table."""
    name = "hft_platform.hotpath.ledger"
    original = sys.modules.get(name)
    old = numba.config.DISABLE_JIT
    try:
        numba.config.DISABLE_JIT = 1
        sys.modules.pop(name, None)
        return importlib.import_module(name)
    finally:
        numba.config.DISABLE_JIT = old
        sys.modules[name] = original


def test_interpreted_ledger_matches_compiled_arena_bit_for_bit(harness):
    interpreted = _load_interpreted()
    assert interpreted is not K
    assert not hasattr(interpreted.ledger_admit, "py_func")
    recorded = []
    ops_seen = 0
    for seed in range(60):
        harness.run_sequence(seed, interpreted, record=recorded)
    for caps, ops in recorded:
        compiled_lg = K.new_ledger(len(harness.STRATEGIES), len(harness.SYMBOLS), **caps)
        python_lg = interpreted.new_ledger(len(harness.STRATEGIES), len(harness.SYMBOLS), **caps)
        for op in ops:
            assert harness.kernel_apply(K, compiled_lg, op) == harness.kernel_apply(interpreted, python_lg, op)
            np.testing.assert_array_equal(compiled_lg, python_lg)
            ops_seen += 1
    assert ops_seen > 500


def _fresh_compiled(cache_dir):
    """Import a second copy of the ledger whose kernels compile now, so their LLVM IR is inspectable."""
    name = "hft_platform.hotpath.ledger"
    original = sys.modules.get(name)
    old = numba.config.CACHE_DIR
    try:
        numba.config.CACHE_DIR = str(cache_dir)
        sys.modules.pop(name, None)
        return importlib.import_module(name)
    finally:
        numba.config.CACHE_DIR = old
        sys.modules[name] = original


@pytest.mark.timeout(120, func_only=True)
def test_ledger_functions_compile_without_heap_allocation(tmp_path):
    fresh = _fresh_compiled(tmp_path)
    lg = fresh.new_ledger(1, 1, 2, 4, 2, 4)
    fresh.ledger_set_strategy_position(lg, 0, 0, 0)
    fresh.ledger_set_position(lg, 0, 0, 0)
    for _ in range(3):
        fresh.ledger_admit(lg, 0, 0, BUY, 1, 5, 5, 0)
        oid = int(lg[fresh.H_LAST_ID])
        fresh.ledger_mark_sent(lg, 0, 0, BUY, oid)
        fresh.ledger_ack(lg, 0, 0, BUY, oid, 0, 0)
        fresh.ledger_observe_deal(lg, 0, 0, BUY, oid, oid, 1)
        fresh.ledger_begin_apply(lg, 0, 0, BUY, oid, oid)
        fresh.ledger_finish_apply(lg, 0, 0, BUY, oid, oid, int(lg[fresh.H_SEQ]))
        fresh.ledger_terminal(lg, 0, 0, BUY, oid, 1, 1)
    fresh.ledger_reject_unsent(lg, 0, 0, BUY, 1)
    fresh.ledger_fail_apply(lg, 0, 0, BUY, 1, 1, 0)
    fresh.ledger_orphan(lg, 1, 0, 99, 1)
    fresh.ledger_first_eligible(lg)
    fresh.ledger_order_row(lg, 3)
    fresh.ledger_deal_row(lg, 3)
    inspected = []
    for name, value in vars(fresh).items():
        if isinstance(value, numba.core.registry.CPUDispatcher) and value.signatures:
            for ir in value.inspect_llvm().values():
                assert "NRT_MemInfo_alloc" not in ir, name
                assert "NRT_Allocate" not in ir, name
            inspected.append(name)
    assert {"ledger_admit", "ledger_mark_sent", "_evict_one", "_reclaim_or_fault", "_admissible"} <= set(inspected)
    assert len(inspected) >= 30

    @numba.njit
    def allocates(n):
        return np.zeros(n, np.int64)

    allocates(1)
    assert any("NRT_MemInfo_alloc" in ir for ir in allocates.inspect_llvm().values())


def test_new_ledger_rejects_nonpositive_capacity():
    with pytest.raises(ValueError):
        K.new_ledger(1, 1, 0)
    lg = K.new_ledger(1, 1, 3, 1, 5, 1)
    assert lg[K.H_OMASK] == 7
    assert lg[K.H_DMASK] == 15
    assert lg[K.H_SIZE] == len(lg)
