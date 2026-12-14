"""Branch gaps in ReconciliationService.sync_portfolio, its run loop and its small helpers."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

import hft_platform.execution.reconciliation as reconciliation_module
from hft_platform.contracts.constants import MANUAL_STRATEGY_ID
from hft_platform.execution.positions import PositionStore
from hft_platform.execution.reconciliation import PositionDiscrepancy, ReconciliationService


def _registry(*absent: str) -> MagicMock:
    registry = MagicMock()
    registry.cap_symbol.side_effect = lambda symbol: symbol
    for name in absent:
        delattr(registry, name)
    return registry


def _pos(symbol: str, qty: int, strategy: str = "S1", account: str = "A1") -> SimpleNamespace:
    return SimpleNamespace(symbol=symbol, net_qty=qty, strategy_id=strategy, account_id=account)


def _recovery_row(symbol: str, qty: int, strategy: str = "S1", account: str = "A1") -> dict[str, Any]:
    return {
        "account_id": account,
        "strategy_id": strategy,
        "symbol": symbol,
        "net_qty": qty,
        "avg_price_scaled": 1_000_000,
        "realized_pnl_scaled": 0,
        "fees_scaled": 0,
    }


def _service(
    monkeypatch: pytest.MonkeyPatch,
    *,
    positions: dict[str, Any] | None = None,
    recovery: dict[str, Any] | None = None,
    broker: list[dict[str, Any]] | None = None,
    order_mode: str = "live",
    registry: MagicMock | None = None,
    config: dict[str, Any] | None = None,
    storm_guard: Any = "default",
) -> ReconciliationService:
    client = MagicMock()
    client.get_positions.return_value = broker if broker is not None else []
    store = MagicMock()
    store.fill_generation = 1
    store.snapshot_positions_with_recovery.return_value = (positions or {}, recovery or {})
    guard = MagicMock() if storm_guard == "default" else storm_guard
    svc = ReconciliationService(client, store, config or {}, guard, order_mode=order_mode)
    svc.platform_degrade_controller = SimpleNamespace(
        update_reference_positions=MagicMock(),
        enter_reduce_only_async=AsyncMock(),
    )
    reg = registry if registry is not None else _registry()
    monkeypatch.setattr(ReconciliationService, "_metrics", staticmethod(lambda: reg))
    svc._test_registry = reg
    return svc


def _reference_local_map(svc: ReconciliationService) -> dict[str, int]:
    return svc.platform_degrade_controller.update_reference_positions.call_args.kwargs["local_map"]


def _sync_results(svc: ReconciliationService) -> list[str]:
    labels = svc._test_registry.reconciliation_sync_total.labels
    return [c.kwargs["result"] for c in labels.call_args_list]


@pytest.mark.asyncio
async def test_recovery_row_that_is_not_a_dict_is_ignored_in_the_local_book(monkeypatch):
    svc = _service(
        monkeypatch,
        recovery={"A1:S1:TMFK6": "corrupt", "A1:S1:TMFJ6": _recovery_row("TMFJ6", 2)},
        broker=[{"code": "TMFJ6", "quantity": 2}],
    )

    await svc.sync_portfolio()

    assert _reference_local_map(svc) == {"TMFJ6": 2}
    assert _sync_results(svc) == ["success"]
    assert svc._last_discrepancies == []
    assert svc.positions_verified_mono_ns > 0


@pytest.mark.asyncio
async def test_recovery_row_with_zero_quantity_adds_no_symbol_to_the_local_book(monkeypatch):
    svc = _service(
        monkeypatch,
        recovery={"A1:S1:TMFK6": _recovery_row("TMFK6", 0), "A1:S1:TMFJ6": _recovery_row("TMFJ6", 2)},
        broker=[{"code": "TMFJ6", "quantity": 2}],
    )

    await svc.sync_portfolio()

    assert _reference_local_map(svc) == {"TMFJ6": 2}
    assert svc._last_discrepancies == []


@pytest.mark.asyncio
async def test_recovery_lot_duplicating_a_live_position_is_not_double_counted(monkeypatch):
    live = {"A1:S1:TMFK6": _pos("TMFK6", 3)}
    svc = _service(
        monkeypatch,
        positions=live,
        recovery={"A1:S1:TMFK6": _recovery_row("TMFK6", 3)},
        broker=[{"code": "TMFK6", "quantity": 3}],
    )

    await svc.sync_portfolio()

    assert _reference_local_map(svc) == {"TMFK6": 3}
    assert svc._last_discrepancies == []
    assert svc._critical_drift_streak == 0


@pytest.mark.asyncio
async def test_recovery_lot_without_account_does_not_count_as_a_second_local_account(monkeypatch):
    svc = _service(
        monkeypatch,
        recovery={
            ":S1:TMFK6": _recovery_row("TMFK6", 1, strategy="S1", account=""),
            "A1:S2:TMFJ6": _recovery_row("TMFJ6", 1, strategy="S2", account="A1"),
        },
        broker=[{"code": "TMFK6", "quantity": 1}, {"code": "TMFJ6", "quantity": 1}],
    )

    await svc.sync_portfolio()

    assert _sync_results(svc) == ["success"]
    assert svc.positions_verified_mono_ns > 0


@pytest.mark.asyncio
async def test_recovery_lots_in_two_named_accounts_skip_the_cycle_as_untrusted(monkeypatch):
    svc = _service(
        monkeypatch,
        recovery={
            "A1:S1:TMFK6": _recovery_row("TMFK6", 1, strategy="S1", account="A1"),
            "A2:S2:TMFJ6": _recovery_row("TMFJ6", 1, strategy="S2", account="A2"),
        },
        broker=[{"code": "TMFK6", "quantity": 1}, {"code": "TMFJ6", "quantity": 1}],
    )

    await svc.sync_portfolio()

    assert _sync_results(svc) == ["skipped_untrusted"]
    assert svc.positions_verified_mono_ns == 0


@pytest.mark.asyncio
async def test_missing_position_drift_gauge_does_not_break_a_critical_drift_cycle(monkeypatch):
    svc = _service(
        monkeypatch,
        positions={"A1:S1:TMFK6": _pos("TMFK6", 1)},
        broker=[{"code": "TMFK6", "quantity": 2}],
        registry=_registry("position_drift_qty"),
    )

    await svc.sync_portfolio()

    assert _sync_results(svc) == ["success"]
    assert svc._critical_drift_streak == 1
    assert svc.drift_reduce_only_active is True
    svc.platform_degrade_controller.enter_reduce_only_async.assert_awaited_once_with(reason="reconciliation_drift")


@pytest.mark.asyncio
async def test_sim_unverifiable_lot_resets_auto_correct_state_when_other_drift_is_critical(monkeypatch):
    svc = _service(
        monkeypatch,
        positions={"A1:S1:TMFK6": _pos("TMFK6", 2)},
        broker=[{"code": "TMFJ6", "quantity": 3}],
        order_mode="sim",
    )
    svc._auto_correct_streak = 4
    svc._auto_correct_signature = (("TMFK6", 2, 0),)

    await svc.sync_portfolio()

    assert [d.symbol for d in svc._last_discrepancies] == ["TMFJ6"]
    assert svc._critical_drift_streak == 1
    assert svc._auto_correct_streak == 0
    assert svc._auto_correct_signature == ()
    assert _sync_results(svc) == ["not_comparable"]
    svc._test_registry.reconciliation_not_comparable.set.assert_called_with(1)


@pytest.mark.asyncio
async def test_critical_drift_without_sim_unverifiable_lot_tracks_the_auto_correct_signature(monkeypatch):
    svc = _service(
        monkeypatch,
        positions={"A1:S1:TMFK6": _pos("TMFK6", 1)},
        broker=[{"code": "TMFK6", "quantity": 4}],
    )

    await svc.sync_portfolio()
    await svc.sync_portfolio()

    assert svc._auto_correct_signature == (("TMFK6", 1, 4),)
    assert svc._auto_correct_streak == 2


@pytest.mark.asyncio
async def test_noncritical_drift_escalates_to_reduce_only_on_the_second_observation_without_streak_gauge(monkeypatch):
    svc = _service(
        monkeypatch,
        positions={"A1:S1:2330": _pos("2330", 100)},
        broker=[{"code": "2330", "quantity": 95}],
        registry=_registry("reconciliation_drift_streak"),
    )

    await svc.sync_portfolio()

    assert svc.drift_streak == 1
    assert svc.drift_reduce_only_active is False
    svc.platform_degrade_controller.enter_reduce_only_async.assert_not_awaited()

    await svc.sync_portfolio()

    assert svc.drift_streak == 2
    assert svc.drift_reduce_only_active is True
    svc.platform_degrade_controller.enter_reduce_only_async.assert_awaited_once_with(reason="reconciliation_drift")


@pytest.mark.asyncio
async def test_noncritical_drift_that_shrinks_does_not_escalate_to_reduce_only(monkeypatch):
    svc = _service(
        monkeypatch,
        positions={"A1:S1:2330": _pos("2330", 100)},
        broker=[{"code": "2330", "quantity": 90}],
    )

    await svc.sync_portfolio()
    svc.client.get_positions.return_value = [{"code": "2330", "quantity": 95}]
    await svc.sync_portfolio()

    assert svc.drift_streak == 1
    assert svc.drift_reduce_only_active is False
    svc.platform_degrade_controller.enter_reduce_only_async.assert_not_awaited()


@pytest.mark.asyncio
async def test_drift_resolution_zeroes_the_streak_gauge_of_every_drifted_symbol(monkeypatch):
    registry = _registry()
    children: dict[str, MagicMock] = {}
    registry.reconciliation_drift_streak.labels.side_effect = lambda **kw: children.setdefault(
        kw["symbol"], MagicMock()
    )
    svc = _service(
        monkeypatch,
        positions={"A1:S1:2330": _pos("2330", 100), "A1:S1:2317": _pos("2317", 50)},
        broker=[{"code": "2330", "quantity": 95}, {"code": "2317", "quantity": 45}],
        registry=registry,
    )

    await svc.sync_portfolio()

    assert set(children) == {"2330", "2317"}
    assert children["2330"].set.call_args_list[-1].args == (1,)

    svc.client.get_positions.return_value = [{"code": "2330", "quantity": 100}, {"code": "2317", "quantity": 50}]
    await svc.sync_portfolio()

    assert children["2330"].set.call_args_list[-1].args == (0,)
    assert children["2317"].set.call_args_list[-1].args == (0,)
    assert svc.drift_streak == 0
    assert svc.drift_reduce_only_active is False


@pytest.mark.parametrize(
    ("previous", "current", "expected"),
    [
        ({"A": 5}, {"A": 5}, True),
        ({"A": 5}, {"A": 6}, True),
        ({"A": 5}, {"A": 4}, False),
        ({"A": 5}, {"B": 3}, False),
        ({"A": 5, "B": 2}, {"A": 3, "B": 2}, True),
        ({"A": 5, "B": 2}, {"A": 3, "B": 1}, False),
        ({}, {"A": 1}, False),
        ({"A": 1}, {}, False),
    ],
)
def test_noncritical_drift_persists_or_grows_only_when_an_overlapping_symbol_did_not_shrink(
    monkeypatch, previous, current, expected
):
    svc = _service(monkeypatch)
    svc._last_noncritical_drift_signature = previous

    assert svc._noncritical_drift_persists_or_grows(current) is expected


def test_strategy_owned_symbols_ignores_unowned_ids_and_zero_quantities():
    owned = ReconciliationService._strategy_owned_symbols(
        {
            "": {"BLANK": 1},
            "*": {"STAR": 1},
            MANUAL_STRATEGY_ID: {"MAN": 1},
            "UNKNOWN": {"UNK": 1},
            "R47_MAKER_TMF": {"TMFK6": 2, "FLAT": 0, "TMFJ6": -1},
        }
    )

    assert owned == {"TMFK6", "TMFJ6"}


def test_platform_symbols_merge_subscriptions_aliases_and_config_entries(monkeypatch):
    svc = _service(
        monkeypatch,
        config={"symbols": [{"code": "TXFJ6"}, {"code": ""}, {}, "2330", 7, "2317"]},
    )
    svc._symbol_source = SimpleNamespace(
        subscribed_codes=["TMFK6"],
        alias_to_actual={"TMFR1": "TMFK6", "TXFR1": "TXFK6"},
    )

    assert svc._get_platform_symbols() == {"TMFK6", "TMFR1", "TXFR1", "TXFK6", "TXFJ6", "2330", "2317"}


def test_platform_symbols_fall_back_to_config_when_the_source_has_no_quote_attributes(monkeypatch):
    svc = _service(monkeypatch, config={"symbols": ["TMFR1", {"code": "TXFR1"}]})
    svc._symbol_source = SimpleNamespace(subscribed_codes=[], alias_to_actual={})

    assert svc._get_platform_symbols() == {"TMFR1", "TXFR1"}


def test_local_snapshot_falls_back_to_the_store_snapshot_when_the_combined_reader_is_absent(monkeypatch):
    svc = _service(monkeypatch)
    live = {"A1:S1:TMFK6": _pos("TMFK6", 1)}
    parked = {"A1:S1:TMFJ6": _recovery_row("TMFJ6", 2)}
    svc.store = SimpleNamespace(snapshot_positions=lambda: live, _recovery_positions=parked)

    snapshot, recovery = svc._local_snapshot()

    assert snapshot is live
    assert recovery == parked
    assert recovery is not parked


def test_local_snapshot_falls_back_when_the_combined_reader_returns_the_wrong_types(monkeypatch):
    svc = _service(monkeypatch)
    live = {"A1:S1:TMFK6": _pos("TMFK6", 1)}
    svc.store = SimpleNamespace(
        snapshot_positions_with_recovery=lambda: ([], {}),
        snapshot_positions=lambda: live,
        _recovery_positions=None,
    )

    snapshot, recovery = svc._local_snapshot()

    assert snapshot is live
    assert recovery == {}


def test_local_snapshot_reads_the_positions_attribute_when_the_store_has_no_snapshot_method(monkeypatch):
    svc = _service(monkeypatch)
    live = {"A1:S1:TMFK6": _pos("TMFK6", 1)}
    svc.store = SimpleNamespace(positions=live)

    snapshot, recovery = svc._local_snapshot()

    assert snapshot == live
    assert snapshot is not live
    assert recovery == {}


def _scope_for(
    monkeypatch,
    *,
    positions: dict[str, Any],
    recovery: dict[str, Any],
    symbol: str,
    expected: int,
) -> str | None:
    svc = _service(monkeypatch)
    svc.store = SimpleNamespace(snapshot_positions_with_recovery=lambda: (positions, recovery))
    return svc._resolve_clear_strategy_scope(symbol, expected)


def test_clear_scope_is_manual_when_only_manual_holds_the_symbol(monkeypatch):
    scope = _scope_for(
        monkeypatch,
        positions={"k": _pos("TMFK6", 2, strategy=MANUAL_STRATEGY_ID)},
        recovery={},
        symbol="TMFK6",
        expected=2,
    )

    assert scope == MANUAL_STRATEGY_ID


def test_clear_scope_is_symbol_wide_when_a_strategy_shares_the_symbol_and_manual_cannot_explain_the_drift(monkeypatch):
    scope = _scope_for(
        monkeypatch,
        positions={
            "m": _pos("TMFK6", 2, strategy=MANUAL_STRATEGY_ID),
            "s": _pos("TMFK6", 1, strategy="R47_MAKER_TMF"),
        },
        recovery={},
        symbol="TMFK6",
        expected=3,
    )

    assert scope is None


def test_clear_scope_stays_manual_when_manual_alone_explains_the_drift_beside_a_strategy_lot(monkeypatch):
    scope = _scope_for(
        monkeypatch,
        positions={
            "m": _pos("TMFK6", 2, strategy=MANUAL_STRATEGY_ID),
            "s": _pos("TMFK6", 1, strategy="R47_MAKER_TMF"),
        },
        recovery={},
        symbol="TMFK6",
        expected=2,
    )

    assert scope == MANUAL_STRATEGY_ID


def test_clear_scope_is_symbol_wide_when_no_manual_quantity_exists(monkeypatch):
    scope = _scope_for(
        monkeypatch,
        positions={"s": _pos("TMFK6", 1, strategy="R47_MAKER_TMF")},
        recovery={},
        symbol="TMFK6",
        expected=1,
    )

    assert scope is None


def test_clear_scope_counts_parked_recovery_lots_by_strategy(monkeypatch):
    recovery = {
        "A1:MANUAL:TMFK6": _recovery_row("TMFK6", 2, strategy=MANUAL_STRATEGY_ID),
        "A1:R47:TMFK6": _recovery_row("TMFK6", 1, strategy="R47_MAKER_TMF"),
    }

    wide = _scope_for(monkeypatch, positions={}, recovery=recovery, symbol="TMFK6", expected=3)
    manual = _scope_for(monkeypatch, positions={}, recovery=recovery, symbol="TMFK6", expected=2)

    assert wide is None
    assert manual == MANUAL_STRATEGY_ID


def test_clear_scope_ignores_other_symbols_flat_entries_and_malformed_recovery_rows(monkeypatch):
    scope = _scope_for(
        monkeypatch,
        positions={
            "m": _pos("TMFK6", 2, strategy=MANUAL_STRATEGY_ID),
            "other": _pos("TMFJ6", 4, strategy="R47_MAKER_TMF"),
            "flat": _pos("TMFK6", 0, strategy="R47_MAKER_TMF"),
        },
        recovery={
            "bad": "corrupt",
            "other": _recovery_row("TMFJ6", 3, strategy="R47_MAKER_TMF"),
            "flat": _recovery_row("TMFK6", 0, strategy="R47_MAKER_TMF"),
        },
        symbol="TMFK6",
        expected=9,
    )

    assert scope == MANUAL_STRATEGY_ID


def test_clear_scope_is_symbol_wide_when_the_symbol_has_no_entries_at_all(monkeypatch):
    scope = _scope_for(monkeypatch, positions={}, recovery={}, symbol="TMFK6", expected=0)

    assert scope is None


def _drift(symbol: str, local: int, broker: int) -> PositionDiscrepancy:
    return PositionDiscrepancy(symbol=symbol, local_qty=local, broker_qty=broker, diff=local - broker, is_futures=True)


@pytest.mark.asyncio
async def test_auto_correct_of_a_broker_cleared_manual_lot_preserves_the_strategy_lot(monkeypatch):
    svc = _service(monkeypatch)
    store = PositionStore()
    store.load_recovery("A1", "TMFK6", 2, -1, strategy_id=MANUAL_STRATEGY_ID)
    store.load_recovery("A1", "TMFK6", 1, 1_000_000, strategy_id="R47_MAKER_TMF")
    svc.store = store
    svc._critical_drift_streak = 5
    svc._auto_correct_streak = 5

    await svc._auto_correct_drift([_drift("TMFK6", 2, 0)], {"TMFK6": 0})

    assert set(store._recovery_positions) == {"A1:R47_MAKER_TMF:TMFK6"}
    assert svc._critical_drift_streak == 0
    assert svc._auto_correct_streak == 0
    assert svc._auto_correct_signature == ()


@pytest.mark.asyncio
async def test_auto_correct_of_a_broker_cleared_lot_clears_the_whole_symbol_when_manual_does_not_explain_it(
    monkeypatch,
):
    svc = _service(monkeypatch)
    store = PositionStore()
    store.load_recovery("A1", "TMFK6", 2, -1, strategy_id=MANUAL_STRATEGY_ID)
    store.load_recovery("A1", "TMFK6", 1, 1_000_000, strategy_id="R47_MAKER_TMF")
    svc.store = store

    await svc._auto_correct_drift([_drift("TMFK6", 3, 0)], {"TMFK6": 0})

    assert store._recovery_positions == {}


@pytest.mark.asyncio
async def test_auto_correct_adopts_a_broker_only_quantity_as_a_manual_lot_with_unknown_cost_basis(monkeypatch):
    svc = _service(monkeypatch)
    store = PositionStore()
    svc.store = store

    await svc._auto_correct_drift([_drift("TMFK6", 0, 2)], {"TMFK6": 2})

    row = store._recovery_positions["default:MANUAL:TMFK6"]
    assert row["net_qty"] == 2
    assert row["avg_price_scaled"] == -1
    assert row["strategy_id"] == MANUAL_STRATEGY_ID


def test_positions_error_is_read_from_the_client_when_there_is_no_account_gateway():
    client = SimpleNamespace(last_positions_error="stock: 500 Please check param.")

    assert reconciliation_module._extract_positions_error(client) == "stock: 500 Please check param."


def test_positions_error_ignores_a_non_string_value_on_the_client():
    client = SimpleNamespace(last_positions_error=MagicMock())

    assert reconciliation_module._extract_positions_error(client) is None


def test_not_comparable_gauge_is_skipped_when_the_registry_does_not_define_it(monkeypatch):
    registry = SimpleNamespace()
    svc = _service(monkeypatch, registry=registry)

    result = svc._set_not_comparable(True)

    assert result is None
    assert vars(registry) == {}


def test_not_comparable_gauge_follows_the_flag_when_the_registry_defines_it(monkeypatch):
    registry = _registry()
    svc = _service(monkeypatch, registry=registry)

    svc._set_not_comparable(True)
    svc._set_not_comparable(False)

    assert [c.args for c in registry.reconciliation_not_comparable.set.call_args_list] == [(1,), (0,)]


def test_untrusted_streak_gauge_is_skipped_when_the_registry_does_not_define_it(monkeypatch):
    registry = SimpleNamespace()
    svc = _service(monkeypatch, registry=registry)

    result = svc._set_untrusted_sample_streak(3)

    assert result is None
    assert vars(registry) == {}


def test_untrusted_streak_gauge_reports_the_streak_when_the_registry_defines_it(monkeypatch):
    registry = _registry()
    svc = _service(monkeypatch, registry=registry)

    svc._set_untrusted_sample_streak(3)

    registry.reconciliation_untrusted_sample_streak.set.assert_called_once_with(3)


def test_off_session_guard_disabled_by_env_keeps_escalation_even_when_the_calendar_is_closed(monkeypatch):
    calendar = SimpleNamespace(is_trading_hours=lambda product_type="future": False)
    monkeypatch.setattr("hft_platform.core.market_calendar.get_calendar", lambda: calendar)
    svc = _service(monkeypatch)

    monkeypatch.setenv("HFT_RECON_OFF_SESSION_GUARD", "1")
    guarded = svc._in_trading_hours()
    monkeypatch.setenv("HFT_RECON_OFF_SESSION_GUARD", "0")
    unguarded = svc._in_trading_hours()

    assert guarded is False
    assert unguarded is True


def test_auto_correction_suspension_is_announced_only_when_auto_correct_is_enabled(monkeypatch, module_log_sink):
    events = module_log_sink(reconciliation_module)

    monkeypatch.setenv("HFT_RECON_AUTO_CORRECT_ENABLED", "1")
    _service(monkeypatch)
    announced_when_enabled = [e for e in events if e["event"] == "reconciliation_auto_correction_suspended"]
    events.clear()
    monkeypatch.setenv("HFT_RECON_AUTO_CORRECT_ENABLED", "0")
    _service(monkeypatch)
    announced_when_disabled = [e for e in events if e["event"] == "reconciliation_auto_correction_suspended"]

    assert len(announced_when_enabled) == 1
    assert announced_when_disabled == []


@pytest.mark.asyncio
async def test_run_loop_without_a_storm_guard_latches_the_halt_flag_and_logs_the_missing_target(
    monkeypatch, module_log_sink
):
    events = module_log_sink(reconciliation_module)
    svc = _service(monkeypatch, storm_guard=None)
    svc.grace_failures = 2
    svc.check_interval_s = 0.0
    svc.backoff_base = 1.0
    svc.backoff_max = 0.0
    svc._in_trading_hours = lambda: True
    calls = 0

    async def failing_sync() -> None:
        nonlocal calls
        calls += 1
        if calls >= 3:
            svc.running = False
        raise RuntimeError("broker down")

    svc.sync_portfolio = failing_sync

    await svc.run()

    assert calls == 3
    assert svc._halt_triggered is True
    assert any(
        e["event"] == "No StormGuard configured - HALT not triggered (manual intervention required)" for e in events
    )
