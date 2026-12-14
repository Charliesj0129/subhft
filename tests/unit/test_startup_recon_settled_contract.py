"""Recovery drops settled monthly futures confirmed flat by the broker."""

from __future__ import annotations

from datetime import date
from typing import Any
from unittest.mock import Mock, patch

import pytest

from hft_platform.execution import startup_recon
from hft_platform.execution.positions import PositionStore
from hft_platform.execution.startup_recon import StartupPositionVerifier
from hft_platform.observability.metrics import MetricsRegistry


class _EmptyBroker:
    def get_positions(self) -> list[Any]:
        return []


def _ckpt(**symbol_qty: int) -> dict[str, dict[str, Any]]:
    return {
        f"ACC1:R47_MAKER_TMF:{sym}": {
            "symbol": sym,
            "net_qty": qty,
            "avg_price_scaled": 331_000_000,
            "realized_pnl_scaled": 12_000_000,
        }
        for sym, qty in symbol_qty.items()
    }


async def _recover(verifier: StartupPositionVerifier, checkpoint: dict[str, dict[str, Any]]):
    from hft_platform.execution.checkpoint import PositionCheckpointWriter

    with patch.object(
        PositionCheckpointWriter,
        "load_checkpoint",
        return_value={"trading_date": "20260919", "positions": checkpoint, "total_realized_pnl_scaled": 12_000_000},
    ):
        verifier.checkpoint_path = "/fake"
        return await verifier.recover(trading_date="20260919", account_id="ACC1")


def _pin_cutoff(monkeypatch: pytest.MonkeyPatch, cutoff: date) -> None:
    monkeypatch.setattr(startup_recon, "taifex_delivery_cutoff", lambda _now_ns: cutoff)


class TestSettledContractUnderSim:
    @pytest.mark.asyncio
    async def test_settled_position_is_dropped_when_broker_is_flat(self, monkeypatch) -> None:
        """TMFI6 +1, broker 0, sim, restart on 09-20."""
        _pin_cutoff(monkeypatch, date(2026, 9, 20))
        store = PositionStore()
        verifier = StartupPositionVerifier(_EmptyBroker(), store, checkpoint_path="/fake", order_mode="sim")

        result = await _recover(verifier, _ckpt(TMFI6=1))

        assert result.halted is False
        assert result.positions_loaded == 0
        assert store._recovery_positions == {}
        assert [m["action"] for m in result.mismatches] == ["dropped_settled"]
        assert result.auto_corrected == 1

    @pytest.mark.asyncio
    async def test_dropped_settlement_is_logged_with_symbol_and_quantity(self, monkeypatch, module_log_sink) -> None:
        _pin_cutoff(monkeypatch, date(2026, 9, 20))
        events = module_log_sink(startup_recon)
        verifier = StartupPositionVerifier(_EmptyBroker(), PositionStore(), checkpoint_path="/fake", order_mode="sim")

        await _recover(verifier, _ckpt(TMFI6=1))

        settled = [e for e in events if e["event"] == "expired_contract_position_settled"]
        assert len(settled) == 1
        assert settled[0]["log_level"] == "warning"
        assert (settled[0]["symbol"], settled[0]["qty"], settled[0]["delivery_date"]) == ("TMFI6", 1, "2026-09-16")

    @pytest.mark.asyncio
    async def test_a_settled_position_is_not_counted_as_unconfirmable(self, monkeypatch) -> None:
        _pin_cutoff(monkeypatch, date(2026, 9, 20))
        verifier = StartupPositionVerifier(_EmptyBroker(), PositionStore(), checkpoint_path="/fake", order_mode="sim")

        await _recover(verifier, _ckpt(TMFI6=1))

        assert MetricsRegistry.get().startup_recon_not_comparable._value.get() == 0

    @pytest.mark.asyncio
    async def test_its_realized_pnl_stays_in_the_portfolio_total(self, monkeypatch) -> None:
        """Dropping a settled lot preserves the checkpoint's booked realized PnL."""
        _pin_cutoff(monkeypatch, date(2026, 9, 20))
        store = PositionStore()
        verifier = StartupPositionVerifier(_EmptyBroker(), store, checkpoint_path="/fake", order_mode="sim")

        await _recover(verifier, _ckpt(TMFI6=1))

        assert store._total_realized_pnl_scaled == 12_000_000

    @pytest.mark.asyncio
    async def test_settled_position_is_dropped_while_current_position_is_restored(self, monkeypatch) -> None:
        """Only the current paper position is restored."""
        _pin_cutoff(monkeypatch, date(2026, 9, 20))
        store = PositionStore()
        verifier = StartupPositionVerifier(_EmptyBroker(), store, checkpoint_path="/fake", order_mode="sim")

        result = await _recover(verifier, _ckpt(TMFI6=1, TMFJ6=-2))

        actions = {m["symbol"]: m["action"] for m in result.mismatches}
        assert actions == {"TMFI6": "dropped_settled", "TMFJ6": "preserved_not_comparable"}
        assert not result.halted
        assert result.positions_loaded == 1
        assert store.net_qty_for_symbol("TMFI6") == 0
        assert store.net_qty_for_symbol("TMFJ6") == -2

    @pytest.mark.parametrize(
        ("cutoff", "action"),
        [
            (date(2026, 9, 16), "preserved_not_comparable"),
            (date(2026, 9, 17), "dropped_settled"),
        ],
        ids=["final-session-still-open", "final-session-closed"],
    )
    @pytest.mark.asyncio
    async def test_the_boundary_is_the_final_session_close(self, monkeypatch, cutoff: date, action: str) -> None:
        _pin_cutoff(monkeypatch, cutoff)
        verifier = StartupPositionVerifier(_EmptyBroker(), PositionStore(), checkpoint_path="/fake", order_mode="sim")

        result = await _recover(verifier, _ckpt(TMFI6=1))

        assert [m["action"] for m in result.mismatches] == [action]

    @pytest.mark.parametrize("symbol", ["2330", "TMFR1", "TXO202609C23000", "not a code"])
    @pytest.mark.asyncio
    async def test_anything_that_is_not_a_monthly_future_code_is_never_dropped(self, monkeypatch, symbol: str) -> None:
        _pin_cutoff(monkeypatch, date(2027, 1, 1))
        verifier = StartupPositionVerifier(_EmptyBroker(), PositionStore(), checkpoint_path="/fake", order_mode="sim")

        result = await _recover(verifier, _ckpt(**{symbol: 1}))

        assert [m["action"] for m in result.mismatches] == ["preserved_not_comparable"]


class TestLiveModeIsUnchanged:
    @pytest.mark.asyncio
    async def test_live_mode_still_compares_a_settled_contract_as_before(self, monkeypatch) -> None:
        """Under live the broker book is authoritative already; this change is sim-only.

        A 3-lot gap on a future is over the threshold, so live still halts and a
        human books the settlement, which the platform cannot.
        """
        _pin_cutoff(monkeypatch, date(2026, 9, 20))
        verifier = StartupPositionVerifier(_EmptyBroker(), PositionStore(), checkpoint_path="/fake", order_mode="live")

        result = await _recover(verifier, _ckpt(TMFI6=3))

        assert result.halted is True
        assert [m["action"] for m in result.mismatches] == ["halt"]


@pytest.mark.parametrize("mode", ["sim", "live"])
@pytest.mark.parametrize("symbol", ["TMFI6", "TMF1I6", "not a code"])
def test_startup_recovery_halts_when_broker_still_has_a_position(mode, symbol) -> None:
    store = PositionStore()
    verifier = StartupPositionVerifier(_EmptyBroker(), store, order_mode=mode)

    result = verifier._recover_dual(_ckpt(**{symbol: 1}), {symbol: 2}, "ACC1", delivery_cutoff=date(2026, 9, 20))

    assert result.halted
    assert [m["action"] for m in result.mismatches] == ["halt"]
    assert store._recovery_positions == {}


@pytest.mark.parametrize("symbol", ["TMF1I6", "not a code"])
def test_startup_recovery_halts_for_unconfirmed_weekly_or_unknown_live_contract(symbol) -> None:
    store = PositionStore()
    verifier = StartupPositionVerifier(_EmptyBroker(), store, order_mode="live")

    result = verifier._recover_dual(_ckpt(**{symbol: 1}), {}, "ACC1", delivery_cutoff=date(2026, 9, 20))

    assert result.halted
    assert [m["action"] for m in result.mismatches] == ["halt"]
    assert store._recovery_positions == {}


@pytest.mark.asyncio
async def test_startup_recovery_halts_when_broker_snapshot_is_unavailable(monkeypatch) -> None:
    _pin_cutoff(monkeypatch, date(2026, 9, 20))
    broker = Mock()
    broker.get_positions.side_effect = RuntimeError("broker unavailable")
    store = PositionStore()
    verifier = StartupPositionVerifier(broker, store, checkpoint_path="/fake", order_mode="sim")

    result = await _recover(verifier, _ckpt(TMFI6=1))

    assert result.halted
    assert result.source == "checkpoint_only"
    assert all(m["action"] != "dropped_settled" for m in result.mismatches)
    assert store.net_qty_for_symbol("TMFI6") == 1


@pytest.mark.parametrize("failure", ["exception", "no_trading_day", "unavailable"])
def test_startup_recovery_halts_when_delivery_calendar_cannot_answer(monkeypatch, failure) -> None:
    calendar = Mock()
    if failure == "exception":
        calendar._cal.is_session.side_effect = RuntimeError("calendar unavailable")
    elif failure == "no_trading_day":
        calendar._cal.is_session.return_value = False
    else:
        calendar._cal = None
    monkeypatch.setattr(startup_recon, "get_calendar", lambda: calendar)
    store = PositionStore()
    verifier = StartupPositionVerifier(_EmptyBroker(), store, order_mode="sim")

    result = verifier._recover_dual(_ckpt(TMFI6=1), {}, "ACC1", delivery_cutoff=date(2026, 9, 20))

    assert result.halted
    assert [m["action"] for m in result.mismatches] == ["halt_settlement_unproven"]
    assert store._recovery_positions == {}


@pytest.mark.parametrize(
    ("cutoff", "action"),
    [(date(2026, 2, 19), "preserved_not_comparable"), (date(2026, 2, 24), "dropped_settled")],
)
def test_startup_recovery_uses_holiday_adjusted_delivery_date(cutoff, action) -> None:
    store = PositionStore()
    verifier = StartupPositionVerifier(_EmptyBroker(), store, order_mode="sim")

    result = verifier._recover_dual(_ckpt(TMFB6=1), {}, "ACC1", delivery_cutoff=cutoff)

    assert not result.halted
    assert [m["action"] for m in result.mismatches] == [action]
    assert store.net_qty_for_symbol("TMFB6") == (1 if action == "preserved_not_comparable" else 0)


@pytest.mark.parametrize("mode", ["sim", "live"])
def test_startup_recovery_halts_for_unknown_monthly_shaped_contract(mode) -> None:
    store = PositionStore()
    verifier = StartupPositionVerifier(_EmptyBroker(), store, order_mode=mode)

    result = verifier._recover_dual(_ckpt(ABCI6=1), {}, "ACC1", delivery_cutoff=date(2026, 9, 20))

    assert result.halted
    assert all(m["action"] != "dropped_settled" for m in result.mismatches)
    assert store._recovery_positions == {}
