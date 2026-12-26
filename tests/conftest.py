import os
import sys

os.environ.setdefault("HFT_EVENT_MODE", "event")
os.environ.setdefault("HFT_GATEWAY_STARTUP_HOLDOFF_S", "0")

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"

for candidate in (SRC, ROOT):
    path = str(candidate)
    if path not in sys.path:
        sys.path.insert(0, path)

from tests import fast_yaml, module_isolation, named_files, numba_cache_switch, run_guards

fast_yaml.install()
numba_cache_switch.install()
pytest_configure = named_files.pytest_configure
pytest_collection_modifyitems = run_guards.shuffle_items
pytest_sessionstart = run_guards.remember_state_files
pytest_sessionfinish = run_guards.report_leaked_state_files
pytest_ignore_collect = named_files.pytest_ignore_collect

# ---------------------------------------------------------------------------
# WU-T01: Shared factory functions and fixtures
# ---------------------------------------------------------------------------
from unittest.mock import MagicMock

import numpy as np
import pytest

from hft_platform.contracts.execution import FillEvent
from hft_platform.contracts.strategy import (
    TIF,
    IntentType,
    OrderCommand,
    OrderIntent,
    Side,
    StormGuardState,
)
from hft_platform.events import BidAskEvent, MetaData, TickEvent
from hft_platform.risk.admission_journal import AdmissionJournal

# Default values (Precision Law: all prices scaled x10000)
_DEFAULT_SYMBOL = "2330"
_DEFAULT_PRICE = 5_000_000  # 500.0 * 10000
_DEFAULT_TS_NS = 1_700_000_000_000_000_000


def make_order_intent(**overrides) -> OrderIntent:
    """Create an OrderIntent with sensible defaults. Override any field via kwargs."""
    defaults = {
        "intent_id": 1,
        "strategy_id": "test_strategy",
        "symbol": _DEFAULT_SYMBOL,
        "intent_type": IntentType.NEW,
        "side": Side.BUY,
        "price": _DEFAULT_PRICE,
        "qty": 1,
        "tif": TIF.LIMIT,
        "target_order_id": None,
        "timestamp_ns": _DEFAULT_TS_NS,
        "source_ts_ns": _DEFAULT_TS_NS,
        "reason": "",
        "trace_id": "",
        "idempotency_key": "",
        "ttl_ns": 0,
    }
    defaults.update(overrides)
    return OrderIntent(**defaults)


def make_fill_event(**overrides) -> FillEvent:
    """Create a FillEvent with sensible defaults. Override any field via kwargs."""
    defaults = {
        "fill_id": "FILL-001",
        "account_id": "ACC-001",
        "order_id": "ORD-001",
        "strategy_id": "test_strategy",
        "symbol": _DEFAULT_SYMBOL,
        "side": Side.BUY,
        "qty": 1,
        "price": _DEFAULT_PRICE,
        "fee": 0,
        "tax": 0,
        "ingest_ts_ns": _DEFAULT_TS_NS,
        "match_ts_ns": _DEFAULT_TS_NS,
    }
    defaults.update(overrides)
    return FillEvent(**defaults)


def make_order_command(**overrides) -> OrderCommand:
    """Create an OrderCommand with sensible defaults. Override any field via kwargs."""
    intent_overrides = overrides.pop("intent", None)
    if intent_overrides is None:
        intent = make_order_intent()
    elif isinstance(intent_overrides, dict):
        intent = make_order_intent(**intent_overrides)
    else:
        # Already an OrderIntent instance
        intent = intent_overrides

    defaults = {
        "cmd_id": 1,
        "intent": intent,
        "deadline_ns": _DEFAULT_TS_NS + 1_000_000_000,  # 1s after default ts
        "storm_guard_state": StormGuardState.NORMAL,
        "created_ns": _DEFAULT_TS_NS,
    }
    defaults.update(overrides)
    return OrderCommand(**defaults)


def make_tick_event(**overrides) -> TickEvent:
    """Create a TickEvent with sensible defaults. Override any field via kwargs."""
    meta_overrides = overrides.pop("meta", None)
    if meta_overrides is None:
        meta = MetaData(seq=1, source_ts=_DEFAULT_TS_NS, local_ts=_DEFAULT_TS_NS)
    elif isinstance(meta_overrides, dict):
        meta_defaults = {"seq": 1, "source_ts": _DEFAULT_TS_NS, "local_ts": _DEFAULT_TS_NS, "topic": ""}
        meta_defaults.update(meta_overrides)
        meta = MetaData(**meta_defaults)
    else:
        meta = meta_overrides

    defaults = {
        "meta": meta,
        "symbol": _DEFAULT_SYMBOL,
        "price": _DEFAULT_PRICE,
        "volume": 100,
        "total_volume": 1000,
        "bid_side_total_vol": 500,
        "ask_side_total_vol": 500,
        "is_simtrade": False,
        "is_odd_lot": False,
    }
    defaults.update(overrides)
    return TickEvent(**defaults)


def make_bidask_event(**overrides) -> BidAskEvent:
    """Create a BidAskEvent with sensible defaults. Override any field via kwargs."""
    meta_overrides = overrides.pop("meta", None)
    if meta_overrides is None:
        meta = MetaData(seq=1, source_ts=_DEFAULT_TS_NS, local_ts=_DEFAULT_TS_NS)
    elif isinstance(meta_overrides, dict):
        meta_defaults = {"seq": 1, "source_ts": _DEFAULT_TS_NS, "local_ts": _DEFAULT_TS_NS, "topic": ""}
        meta_defaults.update(meta_overrides)
        meta = MetaData(**meta_defaults)
    else:
        meta = meta_overrides

    # Default 5-level book: bids descending, asks ascending from default price
    tick_size = 1_000  # 0.1 * 10000
    if "bids" not in overrides:
        bids = np.array(
            [[_DEFAULT_PRICE - i * tick_size, 100] for i in range(5)],
            dtype=np.int64,
        )
    else:
        bids = overrides.pop("bids")

    if "asks" not in overrides:
        asks = np.array(
            [[_DEFAULT_PRICE + (i + 1) * tick_size, 100] for i in range(5)],
            dtype=np.int64,
        )
    else:
        asks = overrides.pop("asks")

    defaults = {
        "meta": meta,
        "symbol": _DEFAULT_SYMBOL,
        "bids": bids,
        "asks": asks,
        "stats": None,
        "fused_stats": None,
        "is_snapshot": False,
    }
    defaults.update(overrides)
    return BidAskEvent(**defaults)


@pytest.fixture(autouse=True)
def _platform_modules_stay_the_same(request: pytest.FixtureRequest):
    """A module that a test reloads or replaces is put back, so no later test meets a second copy of it."""
    with module_isolation.platform_modules_kept(contents=module_isolation.reloads_modules(request.path)):
        yield


@pytest.fixture(autouse=True)
def _isolate_autonomy_state_paths(tmp_path, monkeypatch):
    """Keep autonomy state and evidence writes inside the test's tmp dir.

    ``manual_rearm.DEFAULT_RUNTIME_STATE_PATH`` and
    ``evidence.DEFAULT_AUTONOMY_EVIDENCE_DIR`` are CWD-relative, so any test that
    builds a real ``PlatformDegradeController``/``ManualRearmGate`` without an
    explicit ``state_path`` writes ``outputs/production_rollout/autonomy/`` under
    whatever directory pytest was launched from. On 2026-07-08 a test run on the
    production host left ``reason="test_reason"`` plus phantom ``strat1``/
    ``strat_a`` latches in ``/home/charl/subhft``, where ``hft ops
    autonomy-status`` then reported them as real operator-facing state.
    """
    from hft_platform.ops import evidence as _evidence
    from hft_platform.ops import manual_rearm as _manual_rearm
    from hft_platform.ops import platform_degrade as _platform_degrade

    base = tmp_path / "autonomy_state"
    monkeypatch.setattr(_manual_rearm, "DEFAULT_RUNTIME_STATE_PATH", base / "runtime_state.json")
    monkeypatch.setattr(_evidence, "DEFAULT_AUTONOMY_EVIDENCE_DIR", base)
    _evidence.reset_shared_autonomy_evidence_writer()
    # The degrade controller is a process-wide singleton holding the platform's
    # own REDUCE_ONLY/HALT latch, and a latch is designed to survive -- so it
    # survives the test that set it. ``tests/spec/test_resilience.py`` drives a
    # real ``HFTSystem`` to HALT and leaves the platform in REDUCE_ONLY for the
    # rest of the process: every later test that dispatches a NEW order gets it
    # DLQ'd with ``reason="platform_reduce_only"``. Alphabetical collection put
    # ``tests/e2e`` before ``tests/spec``, so a full run hid it and naming a
    # tier explicitly did not.
    _platform_degrade.reset_shared_platform_degrade_controller()
    try:
        yield
    finally:
        _evidence.reset_shared_autonomy_evidence_writer()
        _platform_degrade.reset_shared_platform_degrade_controller()


@pytest.fixture(autouse=True)
def _isolate_execution_state_paths(tmp_path, monkeypatch):
    """Keep the ``.state/`` durability files inside the test's tmp dir.

    Sibling of ``_isolate_autonomy_state_paths``, for the same reason one level
    over: the fill-dedup window, position checkpoint, order-id map, gateway
    dedup window and leader lease all default to CWD-relative ``.state/``
    paths, so every test that builds a real execution path writes into the
    checkout pytest was launched from.

    These files are *durability* state, and durability is the point: they
    survive the process. So they also survive the pytest run. A fill id a test
    replays -- ``SEQ001`` in ``tests/e2e/test_04_execution_plane.py`` -- lands
    in ``.state/fill_dedup_window.jsonl`` and is deduplicated on the next run,
    so the test passes exactly once on a clean tree and fails on every run
    after that. The failure looks like a flake and is not: it is the previous
    run's evidence doing its job.
    """
    # Deliberately NOT created: several tests assert their ``tmp_path`` is
    # empty, and a directory this fixture made would be a file they never
    # wrote. Every writer below does ``mkdir(parents=True)`` on first use, so
    # the directory appears only when a test actually persists something.
    base = tmp_path / "exec_state"
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(base / "fill_dedup_window.jsonl"))
    monkeypatch.setenv("HFT_DEDUP_PERSIST_PATH", str(base / "dedup_window.jsonl"))
    monkeypatch.setenv("HFT_POSITION_CHECKPOINT_PATH", str(base / "position_checkpoint.json"))
    monkeypatch.setenv("HFT_ORDER_ID_MAP_PERSIST_PATH", str(base / "order_id_map.jsonl"))
    monkeypatch.setenv("HFT_GATEWAY_LEADER_LEASE_PATH", str(base / "gateway_leader.lock"))
    # The durable stops: a latch left in the checkout would halt every later
    # test that runs a supervise tick or a boot.
    monkeypatch.setenv("HFT_KILL_SWITCH_PATH", str(base / "kill_switch"))
    monkeypatch.setenv("HFT_FILL_DLQ_PERSIST_PATH", str(base / "fill_dlq.jsonl"))
    monkeypatch.setenv("HFT_MANUAL_LATCH_DIR", str(base / "manual_latches"))
    monkeypatch.setenv("HFT_HALT_CAUSE_DIR", str(base / "halt_causes"))
    monkeypatch.setenv("HFT_DAILY_LOSS_STATE_PATH", str(base / "daily_loss_state.json"))
    monkeypatch.setattr(AdmissionJournal.__init__, "__defaults__", (base,))


@pytest.fixture(autouse=True)
def _isolate_alpha_audit_sinks(tmp_path, monkeypatch):
    """Keep alpha governance ledgers out of the checkout.

    Three append-only research ledgers default to CWD-relative paths:
    ``audit._FALLBACK_DIR`` (``research/experiments/.audit_fallback``, written
    whenever audit is enabled and ClickHouse is unreachable),
    ``kill_ledger`` (``research/alphas/_kill_ledger.jsonl``) and
    ``sub_gate_audit`` (``research/audit/sub_gate_runs.jsonl``). One run of the
    alpha unit tests on a clean checkout wrote 28 rows into them, including a
    Gate D KILL for ``ofi_mc`` in the kill ledger -- a fixture verdict that the
    gate history then reads as real evidence.

    ``audit._FALLBACK_DIR`` is resolved at import time, so the env var alone is
    not enough; the module attribute is patched too. ``audit._ENABLED`` and the
    two dedupe caches are module state that would otherwise carry one test's
    opt-in or seen-ids into the next. A test that needs a specific path still
    sets its own, which wins over this fixture.

    The research evidence and data roots point under ``tmp_path`` as well: the
    status readers (``hft alpha list``, ``factory index``) read the verdict
    ledger under the default ``~/hft_research_evidence`` otherwise, i.e. the
    operator's real ledger. A test of the unset case deletes the variable.
    """
    from hft_platform.alpha import audit as _audit
    from hft_platform.alpha import kill_ledger as _kill_ledger
    from hft_platform.alpha import sub_gate_audit as _sub_gate_audit

    base = tmp_path / "alpha_audit"
    monkeypatch.setenv("HFT_ALPHA_AUDIT_FALLBACK_DIR", str(base / "audit_fallback"))
    monkeypatch.setattr(_audit, "_FALLBACK_DIR", base / "audit_fallback")
    monkeypatch.setattr(_audit, "_ENABLED", None)
    monkeypatch.setenv("HFT_ALPHA_KILL_LEDGER_PATH", str(base / "kill_ledger.jsonl"))
    monkeypatch.setenv("HFT_SUB_GATE_AUDIT_PATH", str(base / "sub_gate_runs.jsonl"))
    monkeypatch.setenv("HFT_RESEARCH_EVIDENCE_ROOT", str(tmp_path / "research_evidence"))
    monkeypatch.setenv("HFT_RESEARCH_DATA_ROOT", str(tmp_path / "research_data"))
    _kill_ledger._reset_cache_for_tests()
    _sub_gate_audit._reset_cache_for_tests()
    try:
        yield
    finally:
        _kill_ledger._reset_cache_for_tests()
        _sub_gate_audit._reset_cache_for_tests()


@pytest.fixture(autouse=True)
def _isolate_wal_and_state_dirs(tmp_path, monkeypatch):
    """Keep the WAL and state *directories* out of the checkout too.

    ``_isolate_execution_state_paths`` names five individual files, but the
    two directories they live beside are read straight from the environment
    with a CWD-relative default -- ``HFT_WAL_DIR`` (``.wal``), its market-data
    sibling ``HFT_MD_WAL_DIR``, and ``HFT_STATE_DIR`` (``.state``, home of the
    execution-overflow DLQ). A full unit run wrote 350 KB of real batch files
    and a DLQ line into the working tree.

    That is not just litter. Both directories are shared mutable state keyed
    only by the working directory, so two pytest processes in one checkout
    interfere: on 2026-08-26 a unit run and a non-unit run started seconds
    apart reported 13 failures that neither produced alone.

    Tests that exercise these paths deliberately set the same variables
    themselves, which still wins -- ``monkeypatch``/``patch.dict`` applied
    inside the test overrides what this fixture set up.
    """
    wal = tmp_path / "wal"
    state = tmp_path / "state"
    monkeypatch.setenv("HFT_WAL_DIR", str(wal))
    monkeypatch.setenv("HFT_MD_WAL_DIR", str(wal))
    monkeypatch.setenv("HFT_STATE_DIR", str(state))
    monkeypatch.setenv("HFT_CONTRACT_REFRESH_STATUS_PATH", str(state / "contract_refresh_status.json"))


@pytest.fixture(autouse=True)
def _disarm_loop_stall_watchdog(monkeypatch):
    """Never let a test start a watchdog that can ``os._exit`` the test process.

    ``HFTSystem.run()`` starts a real :class:`LoopStallWatchdog` on a daemon OS
    thread (``services/system.py``, threshold ``HFT_LOOP_STALL_KILL_S``, default
    60 s). Its production ``on_stall`` is ``os._exit(70)`` — by design, so a
    starved live engine dies and the container restarts it.

    Any test that calls ``run()`` without reaching the ``stop_async()`` that
    stops the watchdog (e.g. because ``stop_async`` is mocked) leaks that thread.
    It outlives the test, and ~60 s later force-exits **pytest itself**: the run
    dies mid-collection with exit 70, no summary line, no failing test name, and
    the blame lands on whichever unrelated test happened to be executing. That
    is exactly how CI failed on 2026-07-26 with 14k passing tests and zero F/E.

    Disabling it globally is safe: ``stall_kill_s <= 0`` short-circuits
    ``check_once`` and ``start()``, and the watchdog's own tests
    (``tests/unit/test_loop_watchdog.py``) construct it directly with an explicit
    threshold and an injected ``on_stall``, so they never read this env var.
    """
    monkeypatch.setenv("HFT_LOOP_STALL_KILL_S", "0")


@pytest.fixture(autouse=True)
def _disarm_critical_fault_detector(monkeypatch):
    """A test that mocks ``stop_async`` would leave the detector thread of ``HFTSystem.run()`` polling forever."""
    monkeypatch.setenv("HFT_FAULT_DETECT_ENABLED", "0")


@pytest.fixture(autouse=True)
def _restore_order_mode_env():
    """Undo ``resolve_order_mode``'s write-back into ``os.environ``.

    ``services/bootstrap.py:resolve_order_mode`` normalizes a legacy or aliased
    value by assigning ``os.environ["HFT_ORDER_MODE"]``. A test that sets only
    ``HFT_ORDER_SIMULATION`` (``tests/unit/test_bootstrap_lifecycle.py:285``)
    never had ``HFT_ORDER_MODE`` recorded by ``monkeypatch``, so monkeypatch
    cannot restore what it did not set: the value stays ``sim`` for every later
    test in that xdist worker.

    That is not cosmetic. ``ReconciliationService`` and ``StartupRecon`` read
    the variable at construction time and treat a paper order mode as *not
    comparable*, so the leak turned
    ``tests/integration/test_recon_mismatch_drill.py`` into a test asserting
    nothing about mismatch detection -- the drill for the position-truth path.
    It passed run alone and failed at 99% of a full ``-n 8`` run, depending
    only on which files a worker happened to collect first.
    """
    sentinel = object()
    before = os.environ.get("HFT_ORDER_MODE", sentinel)
    try:
        yield
    finally:
        if os.environ.get("HFT_ORDER_MODE", sentinel) is not before:
            if before is sentinel:
                os.environ.pop("HFT_ORDER_MODE", None)
            else:
                os.environ["HFT_ORDER_MODE"] = before


@pytest.fixture(autouse=True)
def _reset_broker_login_slot(monkeypatch):
    """Clear the process-wide broker login slot between tests.

    ``_infra`` keeps the last login-release timestamp in module state so facades
    can space their re-logins. Without a reset, one test's release makes the next
    test's ``acquire_login_slot`` sleep out the remaining gap — a real multi-second
    stall that looks like flakiness rather than the shared state it is.

    The reset only covers *between* tests. The default 5 s gap
    (``HFT_SESSION_REFRESH_STAGGER_S``) still bites *within* a test that logs in
    more than once: the second and later acquisitions each ``time.sleep`` the full
    gap. ``test_reconnect_chaos_three_consecutive_login_timeouts_backoff_reaches_cap``
    reconnects three times and so burned 10 real seconds, blowing CI's
    ``--timeout=10`` even though nothing was wrong with the code under test.
    Zeroing the gap keeps the serialisation semantics (the lock still orders
    logins) while removing the wall-clock pacing, which is broker-protection
    behaviour, not logic any unit test should pay for. Tests that assert on the
    pacing set the interval explicitly — see
    ``test_session_refresh_passes_configured_stagger_settings_to_slot``.
    """
    monkeypatch.setenv("HFT_SESSION_REFRESH_STAGGER_S", "0")

    from hft_platform.feed_adapter.shioaji import _infra as _shioaji_infra

    _shioaji_infra.reset_login_slot_for_tests()
    try:
        yield
    finally:
        _shioaji_infra.reset_login_slot_for_tests()


@pytest.fixture()
def mock_metrics() -> MagicMock:
    """Return a MagicMock that can stand in for MetricsRegistry."""
    mock = MagicMock()
    mock.name = "MockMetricsRegistry"
    return mock


@pytest.fixture()
def order_rtt_single_sample(monkeypatch):
    """One order at the STORM threshold is a STORM, for one tick (the pre-2026-10-24 rule).

    For tests of the state machine itself, which use the order-RTT input as the
    simplest health signal that reaches STORM. The count-and-dwell rule has its
    own tests in ``test_order_rtt_storm_needs_repeated_slow_orders.py``.

    The rule is disarmed by default since 2026-11-02 (broker back-pressure
    replaced it), so a StormGuard built without explicit thresholds gets it
    re-armed at the threshold it had before. Through the default, not the env
    var: the env var would also override every explicit threshold and reload
    the tests pass in.
    """
    import functools

    from hft_platform.risk import storm_guard as storm_guard_module

    monkeypatch.setattr(
        storm_guard_module,
        "RiskThresholds",
        functools.partial(storm_guard_module.RiskThresholds, order_rtt_storm_us=2_500_000),
    )
    monkeypatch.setenv("HFT_STORMGUARD_ORDER_RTT_STORM_COUNT", "1")
    monkeypatch.setenv("HFT_STORMGUARD_ORDER_RTT_STORM_DWELL_S", "0")


@pytest.fixture(autouse=True)
def _isolate_monitor_shared_memory(tmp_path, monkeypatch):
    from hft_platform.ipc import shm_snapshot

    monkeypatch.setattr(shm_snapshot, "_SHM_ROOT", tmp_path)
