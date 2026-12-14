"""SharedAdmission lifecycle hooks: every reserved quantity is released exactly once."""

import runpy
from pathlib import Path

import pytest

from hft_platform.contracts.strategy import TIF, IntentType, OrderCommand, OrderIntent, Side, StormGuardState
from hft_platform.risk import admission as adm
from hft_platform.risk.pending_exposure import ExposureError, PendingExposureLedger

PROBE = Path(__file__).resolve().parents[2] / "scripts" / "roadmap" / "unit08_exposure_probe.py"
SYMBOL = "TMFK6"
STRATEGY = "S1"


def _cmd(cmd_id, qty=1, side=Side.BUY, intent_id=None):
    intent = OrderIntent(
        cmd_id if intent_id is None else intent_id,
        STRATEGY,
        SYMBOL,
        IntentType.NEW,
        side,
        10_000,
        qty,
        TIF.LIMIT,
        idempotency_key=f"k{cmd_id}",
    )
    return OrderCommand(cmd_id=cmd_id, intent=intent, deadline_ns=0, storm_guard_state=StormGuardState.NORMAL)


def _shared(limit=5, backend=None, journal=None):
    records = []

    def sink(record):
        records.append(record)
        if journal is not None:
            journal(record)

    shared = adm.SharedAdmission(
        account_provider=lambda: "acct",
        position_provider=lambda symbol, strategy: 0,
        limit_provider=lambda strategy: limit,
        reduce_only_provider=lambda strategy: False,
        backend=backend,
        journal=sink,
    )
    return shared, records


def _ops(records, name):
    return [record["op"] for record in records].count(name)


def test_release_before_send_returns_pending_to_zero_once():
    shared, records = _shared()
    cmd = _cmd(1, qty=2)
    assert shared.admit(cmd) == (True, "OK")
    assert shared.pending_quantities(SYMBOL, STRATEGY) == (2, 0)
    assert shared.release(cmd) is True
    assert shared.release(cmd) is False
    assert shared.pending_quantities(SYMBOL, STRATEGY) == (0, 0)
    assert _ops(records, "reject_unsent") == 1
    assert len(shared) == 0


def test_release_after_mark_sent_is_refused_and_keeps_the_reservation():
    shared, records = _shared()
    cmd = _cmd(1)
    shared.admit(cmd)
    shared.mark_sent(1)
    assert shared.release(cmd) is False
    assert shared.pending_quantities(SYMBOL, STRATEGY) == (1, 0)
    assert shared.reserved(1)
    assert _ops(records, "reject_unsent") == 0
    assert _ops(records, "mark_sent") == 1


def test_release_refuses_a_command_whose_id_belongs_to_another_order():
    shared, records = _shared()
    shared.admit(_cmd(7, intent_id=7))
    assert shared.release(_cmd(7, intent_id=99)) is False
    assert shared.reserved(7)
    assert shared.pending_quantities(SYMBOL, STRATEGY) == (1, 0)
    assert _ops(records, "reject_unsent") == 0


def test_partial_then_full_fill_returns_pending_to_zero_once():
    shared, records = _shared()
    shared.admit(_cmd(1, qty=2))
    shared.mark_sent(1)
    shared.fill_applied(1, 1)
    assert shared.pending_quantities(SYMBOL, STRATEGY) == (1, 0)
    assert shared.reserved(1)
    shared.fill_applied(1, 2)
    assert shared.pending_quantities(SYMBOL, STRATEGY) == (0, 0)
    assert not shared.reserved(1)
    assert _ops(records, "terminal") == 1
    shared.terminal(1, 2)
    assert _ops(records, "terminal") == 1


def test_duplicate_fill_applied_settles_nothing_twice():
    shared, records = _shared()
    shared.admit(_cmd(1, qty=3))
    shared.mark_sent(1)
    shared.fill_applied(1, 1)
    shared.fill_applied(1, 1)
    shared.fill_applied(1, 0)
    assert shared.pending_quantities(SYMBOL, STRATEGY) == (2, 0)
    assert _ops(records, "settle_external") == 1
    assert shared.applied(1) == 1


def test_cancel_without_fill_returns_pending_to_zero_once():
    shared, records = _shared()
    shared.admit(_cmd(1, qty=2))
    shared.mark_sent(1)
    assert shared.terminal_when_applied(1, 0) is True
    assert shared.terminal_when_applied(1, 0) is False
    shared.terminal(1, 0)
    assert shared.pending_quantities(SYMBOL, STRATEGY) == (0, 0)
    assert _ops(records, "terminal") == 1
    assert len(shared) == 0


def test_reject_after_partial_fill_releases_only_the_unfilled_remainder_once():
    shared, records = _shared()
    shared.admit(_cmd(1, qty=3))
    shared.mark_sent(1)
    shared.fill_applied(1, 1)
    assert shared.terminal_when_applied(1, 1) is True
    assert shared.pending_quantities(SYMBOL, STRATEGY) == (0, 0)
    assert _ops(records, "terminal") == 1
    assert _ops(records, "settle_external") == 1


def test_terminal_before_deal_is_held_until_the_fills_are_applied():
    shared, records = _shared()
    shared.admit(_cmd(1, qty=2))
    shared.mark_sent(1)
    assert shared.terminal_when_applied(1, 2) is False
    assert shared.pending_quantities(SYMBOL, STRATEGY) == (2, 0)
    shared.fill_applied(1, 1)
    assert shared.pending_quantities(SYMBOL, STRATEGY) == (1, 0)
    assert shared.reserved(1)
    shared.fill_applied(1, 2)
    assert shared.pending_quantities(SYMBOL, STRATEGY) == (0, 0)
    assert not shared.reserved(1)
    assert _ops(records, "terminal") == 1


def test_cancel_terminal_waiting_for_a_deal_retires_when_that_deal_lands():
    shared, records = _shared()
    shared.admit(_cmd(1, qty=3))
    shared.mark_sent(1)
    assert shared.terminal_when_applied(1, 1) is False
    assert shared.pending_quantities(SYMBOL, STRATEGY) == (3, 0)
    shared.fill_applied(1, 1)
    assert shared.pending_quantities(SYMBOL, STRATEGY) == (0, 0)
    assert _ops(records, "terminal") == 1
    shared.fill_applied(1, 1)
    assert _ops(records, "terminal") == 1


def test_terminal_below_the_applied_quantity_is_raised_to_it_without_a_fault():
    shared, records = _shared()
    shared.admit(_cmd(1, qty=3))
    shared.mark_sent(1)
    shared.fill_applied(1, 2)
    shared.terminal(1, 1)
    assert shared.pending_quantities(SYMBOL, STRATEGY) == (0, 0)
    assert _ops(records, "terminal") == 1


def test_a_failing_settlement_is_logged_and_keeps_the_reservation():
    class Refusing(PendingExposureLedger):
        def settle_external(self, key, cumulative):
            raise ExposureError("contradictory cumulative fill")

    shared, records = _shared(backend=Refusing())
    shared.admit(_cmd(1, qty=2))
    shared.mark_sent(1)
    shared.fill_applied(1, 1)
    assert shared.reserved(1)
    assert shared.applied(1) == 0
    assert shared.pending_quantities(SYMBOL, STRATEGY) == (2, 0)


def test_a_failing_journal_never_raises_from_a_hook_and_the_send_is_still_recorded():
    def failing(record):
        if record["op"] in ("mark_sent", "settle_external", "terminal"):
            raise OSError("journal full")

    shared, _ = _shared(journal=failing)
    cmd = _cmd(1)
    shared.admit(cmd)
    shared.mark_sent(1)
    shared.fill_applied(1, 1)
    shared.terminal(1, 1)
    assert shared.release(cmd) is False
    assert not shared.reserved(1)


def test_order_key_and_quantity_follow_the_reservation_until_it_is_retired():
    shared, _ = _shared()
    shared.admit(_cmd(5, qty=2, intent_id=42))
    assert shared.cmd_id_for(f"{STRATEGY}:42") == 5
    assert shared.quantity(5) == 2
    shared.terminal(5, 0)
    assert shared.cmd_id_for(f"{STRATEGY}:42") is None
    assert shared.quantity(5) == 0
    assert shared.applied(5) == 0


def test_hooks_on_a_command_that_holds_no_reservation_are_noops():
    shared, records = _shared()
    shared.mark_sent(9)
    shared.fill_applied(9, 1)
    shared.terminal(9, 0)
    assert shared.terminal_when_applied(9, 0) is False
    assert shared.release_id(9) is False
    assert records == []


def test_unit08_probe_exits_zero_under_enforce(monkeypatch, capsys):
    monkeypatch.setenv("HFT_PENDING_LEDGER", "enforce")
    runpy.run_path(str(PROBE), run_name="__main__")
    out = capsys.readouterr().out
    assert "approved=1" in out
    assert "position_after_all_fills=0" in out
    assert "pending_after_fills=(0, 0) reserved=0" in out


def test_unit08_probe_exits_zero_when_the_mode_is_unset(monkeypatch, capsys):
    monkeypatch.delenv("HFT_PENDING_LEDGER", raising=False)
    runpy.run_path(str(PROBE), run_name="__main__")
    assert "mode=enforce" in capsys.readouterr().out


def test_unit08_probe_exits_one_with_the_ledger_off_because_both_sells_are_approved(monkeypatch, capsys):
    monkeypatch.setenv("HFT_PENDING_LEDGER", "off")
    with pytest.raises(SystemExit) as raised:
        runpy.run_path(str(PROBE), run_name="__main__")
    assert raised.value.code == 1
    assert "approved=2" in capsys.readouterr().out


@pytest.mark.parametrize("fault", ["reject_all", "no_reservation", "failed_mark"])
def test_unit08_probe_rejects_incomplete_order_lifecycle(monkeypatch, fault):
    monkeypatch.setenv("HFT_PENDING_LEDGER", "enforce")
    if fault == "reject_all":
        monkeypatch.setattr(adm.SharedAdmission, "admit", lambda self, cmd: (False, "blocked"))
    elif fault == "no_reservation":
        monkeypatch.setattr(adm.SharedAdmission, "admit", lambda self, cmd: (cmd.cmd_id == 1, "missing"))
    else:
        monkeypatch.setattr(adm.SharedAdmission, "mark_sent", lambda self, cmd_id: False)
    with pytest.raises(SystemExit) as raised:
        runpy.run_path(str(PROBE), run_name="__main__")
    assert raised.value.code == 1
