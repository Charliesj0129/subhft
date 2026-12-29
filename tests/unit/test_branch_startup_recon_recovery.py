"""Branch gaps in StartupPositionVerifier: verify() checkpoint merge, recover() and its merge helpers."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest

import hft_platform.execution.startup_recon as startup_recon_module
from hft_platform.contracts.constants import MANUAL_STRATEGY_ID
from hft_platform.execution.checkpoint import PositionCheckpointWriter
from hft_platform.execution.positions import Position, PositionStore
from hft_platform.execution.startup_recon import StartupPositionVerifier

TRADING_DATE = "20260105"


class _Broker:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def get_positions(self) -> list[dict[str, Any]]:
        return self._rows


def _store_with_live(entries: dict[str, int], account: str = "ACC") -> PositionStore:
    store = PositionStore()
    for symbol, qty in entries.items():
        store.positions[f"{account}:STRAT:{symbol}"] = Position(
            account_id=account, strategy_id="STRAT", symbol=symbol, net_qty=qty
        )
    return store


def _write_checkpoint(
    path: Any,
    positions: dict[str, dict[str, Any]],
    *,
    identity: dict[str, str] | None = None,
) -> str:
    snapshot = {
        key: SimpleNamespace(
            symbol=data["symbol"],
            net_qty=data["net_qty"],
            avg_price_scaled=data.get("avg_price_scaled", 1_000_000),
            realized_pnl_scaled=data.get("realized_pnl_scaled", 0),
            fees_scaled=0,
        )
        for key, data in positions.items()
    }
    store = SimpleNamespace(snapshot_checkpoint_state=lambda: (snapshot, {}, 0, 0))
    writer = PositionCheckpointWriter(store, path=str(path), trading_date_provider=lambda: TRADING_DATE)
    writer.identity = identity
    return writer.write_checkpoint()


def _verifier(store: PositionStore, rows: list[dict[str, Any]], checkpoint_path: str | None) -> StartupPositionVerifier:
    verifier = StartupPositionVerifier(_Broker(rows), store, checkpoint_path=checkpoint_path or "unused.json")
    verifier.checkpoint_path = checkpoint_path or ""
    return verifier


def _forbid_checkpoint_load(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(path: str) -> None:
        raise AssertionError(f"checkpoint read despite an empty checkpoint path: {path!r}")

    monkeypatch.setattr(PositionCheckpointWriter, "load_checkpoint", staticmethod(_boom))


@pytest.mark.asyncio
async def test_verify_without_a_checkpoint_path_compares_only_the_live_store(monkeypatch):
    _forbid_checkpoint_load(monkeypatch)
    verifier = _verifier(_store_with_live({"TMFK6": 2}), [{"code": "TMFK6", "quantity": 2}], None)

    discrepancies = await verifier.verify()

    assert discrepancies == []
    assert verifier.status == 1


@pytest.mark.asyncio
async def test_verify_drops_a_checkpoint_written_for_another_account(tmp_path):
    path = _write_checkpoint(
        tmp_path / "ckpt.json",
        {"ACC:STRAT:TMFK6": {"symbol": "TMFK6", "net_qty": 3}},
        identity={"broker": "shioaji", "account": "OTHER"},
    )
    verifier = _verifier(PositionStore(), [], path)
    verifier.identity = {"broker": "shioaji", "account": "MINE"}

    discrepancies = await verifier.verify()

    assert discrepancies == []
    assert verifier.status == 1


@pytest.mark.asyncio
async def test_verify_merges_a_checkpoint_position_the_store_does_not_hold_when_identity_matches(tmp_path):
    identity = {"broker": "shioaji", "account": "MINE"}
    path = _write_checkpoint(
        tmp_path / "ckpt.json", {"ACC:STRAT:TMFK6": {"symbol": "TMFK6", "net_qty": 3}}, identity=identity
    )
    verifier = _verifier(PositionStore(), [], path)
    verifier.identity = dict(identity)

    discrepancies = await verifier.verify()

    assert [(d.symbol, d.local_qty, d.broker_qty) for d in discrepancies] == [("TMFK6", 3, 0)]
    assert verifier.status == 2


@pytest.mark.asyncio
async def test_verify_ignores_a_flat_checkpoint_entry_when_counting_local_accounts(tmp_path):
    path = _write_checkpoint(
        tmp_path / "ckpt.json",
        {"OTHER:STRAT:2330": {"symbol": "2330", "net_qty": 0}},
    )
    verifier = _verifier(_store_with_live({"2330": 5}, account="ACC"), [{"code": "2330", "quantity": 5}], path)

    discrepancies = await verifier.verify()

    assert discrepancies == []
    assert verifier.status == 1


@pytest.mark.asyncio
async def test_verify_fails_when_open_checkpoint_positions_span_two_accounts(tmp_path):
    path = _write_checkpoint(
        tmp_path / "ckpt.json",
        {"OTHER:STRAT:2317": {"symbol": "2317", "net_qty": 4}},
    )
    verifier = _verifier(_store_with_live({"2330": 5}, account="ACC"), [{"code": "2330", "quantity": 5}], path)

    await verifier.verify()

    assert verifier.status == 3


@pytest.mark.asyncio
async def test_verify_keeps_the_live_quantity_when_the_checkpoint_also_lists_the_symbol(tmp_path):
    path = _write_checkpoint(
        tmp_path / "ckpt.json",
        {"ACC:STRAT:TMFK6": {"symbol": "TMFK6", "net_qty": 3}},
    )
    verifier = _verifier(_store_with_live({"TMFK6": 5}), [{"code": "TMFK6", "quantity": 5}], path)

    discrepancies = await verifier.verify()

    assert discrepancies == []
    assert verifier.status == 1


@pytest.mark.asyncio
async def test_verify_reports_a_loaded_checkpoint_only_when_it_holds_positions(tmp_path, module_log_sink):
    events = module_log_sink(startup_recon_module)
    empty = _write_checkpoint(tmp_path / "empty.json", {})
    held = _write_checkpoint(tmp_path / "held.json", {"ACC:STRAT:TMFK6": {"symbol": "TMFK6", "net_qty": 1}})

    await _verifier(PositionStore(), [], empty).verify()
    loaded_after_empty = [e for e in events if e["event"] == "startup_recon: loaded checkpoint"]
    await _verifier(PositionStore(), [{"code": "TMFK6", "quantity": 1}], held).verify()
    loaded_after_held = [e for e in events if e["event"] == "startup_recon: loaded checkpoint"]

    assert loaded_after_empty == []
    assert [e["symbols"] for e in loaded_after_held] == [1]


@pytest.mark.asyncio
async def test_recover_without_a_checkpoint_path_uses_the_broker_snapshot_alone(monkeypatch):
    _forbid_checkpoint_load(monkeypatch)
    store = PositionStore()
    verifier = _verifier(store, [{"code": "TMFK6", "quantity": 2}], None)

    result = await verifier.recover(trading_date=TRADING_DATE)

    assert result.source == "broker_only"
    assert result.positions_loaded == 1
    row = store._recovery_positions[f"default:{MANUAL_STRATEGY_ID}:TMFK6"]
    assert row["net_qty"] == 2
    assert row["avg_price_scaled"] == -1


@pytest.mark.parametrize("ckpt_td", [None, "", "2026010", "202601055", "2026-1-5", "abcdefgh", "2026010a"])
def test_checkpoint_date_that_is_missing_or_malformed_is_never_within_tolerance(ckpt_td):
    assert StartupPositionVerifier._ckpt_date_within_tolerance(ckpt_td, TRADING_DATE) is False


def _clock_at(monkeypatch, hour, minute):
    """Pin the wall clock: from 05:00 to 05:05 in Taipei the check also accepts the adjacent date."""
    now = datetime(2026, 1, 1, hour, minute, tzinfo=ZoneInfo("Asia/Taipei")).timestamp()
    monkeypatch.setattr(startup_recon_module.timebase, "now_s", lambda: now)


def test_checkpoint_date_that_parses_to_the_same_day_is_within_tolerance_even_if_spelled_differently(monkeypatch):
    _clock_at(monkeypatch, 12, 0)
    assert StartupPositionVerifier._ckpt_date_within_tolerance("20260101", "2026011") is True
    assert StartupPositionVerifier._ckpt_date_within_tolerance("20260101", "2026012") is False


@pytest.mark.parametrize(("hour", "minute", "accepted"), [(4, 59, False), (5, 0, True), (5, 5, True), (5, 6, False)])
def test_the_adjacent_date_is_accepted_only_around_the_handover(monkeypatch, hour, minute, accepted):
    _clock_at(monkeypatch, hour, minute)
    assert StartupPositionVerifier._ckpt_date_within_tolerance("20260101", "20260102") is accepted


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("TMFK6", ("", "", "TMFK6")),
        ("A1:TMFK6", ("A1", "", "TMFK6")),
        ("A1:S1:TMFK6", ("A1", "S1", "TMFK6")),
        ("A1:S1:TMF:K6", ("A1", "S1", "TMF:K6")),
    ],
)
def test_composite_key_parsing_handles_every_key_shape(key, expected):
    assert StartupPositionVerifier._parse_composite_key(key) == expected


def _dual(
    ckpt: dict[str, dict[str, Any]],
    broker: dict[str, int],
    store: PositionStore | None = None,
):
    store = store if store is not None else PositionStore()
    verifier = StartupPositionVerifier(MagicMock(), store, checkpoint_path="unused.json")
    return verifier, store, verifier._recover_dual(ckpt, broker, "ACC", delivery_cutoff=None)


def test_recover_dual_restores_valid_entries_when_another_entry_has_no_symbol():
    ckpt = {
        "ACC:S1:TMFK6": {"symbol": "TMFK6", "net_qty": 1, "avg_price_scaled": 200_000_000},
        "ACC:S2:": {"symbol": "", "net_qty": 5, "avg_price_scaled": 1_000_000},
    }

    _verifier_, store, result = _dual(ckpt, {"TMFK6": 1})

    assert result.source == "dual"
    assert result.positions_loaded == 1
    assert set(store._recovery_positions) == {"ACC:S1:TMFK6"}
    assert store._recovery_positions["ACC:S1:TMFK6"]["net_qty"] == 1


def test_recover_dual_does_not_create_a_lot_for_a_symbol_the_broker_reports_flat():
    _verifier_, store, result = _dual({}, {"TMFK6": 0})

    assert result.positions_loaded == 0
    assert result.mismatches == []
    assert store._recovery_positions == {}


def _distribute(entries, target_qty, symbol=""):
    verifier = StartupPositionVerifier(MagicMock(), PositionStore(), checkpoint_path="unused.json")
    merged: dict[str, dict[str, Any]] = {}
    verifier._distribute_correction(entries, target_qty, "ACC", merged, symbol=symbol)
    return merged


@pytest.mark.parametrize(
    ("target_qty", "symbol"),
    [(0, "TMFK6"), (3, "")],
    ids=["flat_target", "no_symbol"],
)
def test_distribute_correction_creates_nothing_without_entries_unless_a_symbol_has_a_quantity(target_qty, symbol):
    assert _distribute([], target_qty, symbol) == {}


def test_distribute_correction_adopts_a_broker_only_quantity_as_a_manual_lot_with_unknown_basis():
    merged = _distribute([], 3, "TMFK6")

    assert merged == {
        f"ACC:{MANUAL_STRATEGY_ID}:TMFK6": {
            "symbol": "TMFK6",
            "net_qty": 3,
            "avg_price_scaled": -1,
            "realized_pnl_scaled": 0,
            "fees_scaled": 0,
            "account_id": "ACC",
            "strategy_id": MANUAL_STRATEGY_ID,
        }
    }


def _entries(*quantities: int) -> list[tuple[str, dict[str, Any]]]:
    return [
        (f"ACC:S{i}:TMFK6", {"symbol": "TMFK6", "net_qty": qty, "avg_price_scaled": 200_000_000})
        for i, qty in enumerate(quantities, start=1)
    ]


def _split(merged: dict[str, dict[str, Any]]) -> list[int]:
    return [merged[f"ACC:S{i}:TMFK6"]["net_qty"] for i in range(1, len(merged) + 1)]


def test_distribute_correction_keeps_the_strategy_split_when_the_total_already_matches():
    assert _split(_distribute(_entries(2, 1), 3)) == [2, 1]


def test_distribute_correction_scales_the_split_proportionally_to_the_broker_quantity():
    assert _split(_distribute(_entries(2, 1), 6)) == [4, 2]


def test_distribute_correction_gives_the_rounding_remainder_to_the_first_strategy():
    split = _split(_distribute(_entries(1, 1, 1), 4))

    assert split == [2, 1, 1]
    assert sum(split) == 4


def test_distribute_correction_assigns_the_whole_quantity_to_the_first_strategy_when_the_checkpoint_nets_to_zero():
    split = _split(_distribute(_entries(2, -2), 3))

    assert split == [3, 0]


def test_distribute_correction_preserves_the_checkpoint_account_and_strategy_of_each_entry():
    merged = _distribute(_entries(2, 1), 6)

    assert merged["ACC:S1:TMFK6"]["strategy_id"] == "S1"
    assert merged["ACC:S2:TMFK6"]["strategy_id"] == "S2"
    assert merged["ACC:S1:TMFK6"]["avg_price_scaled"] == 200_000_000


def test_recover_broker_only_skips_symbols_the_broker_reports_flat(monkeypatch):
    statuses: list[int] = []
    monkeypatch.setattr(startup_recon_module, "_set_recon_status", statuses.append)
    store = PositionStore()
    verifier = StartupPositionVerifier(MagicMock(), store, checkpoint_path="unused.json")

    result = verifier._recover_broker_only({"TMFK6": 0, "TMFJ6": 2}, "ACC")

    assert result.source == "broker_only"
    assert result.positions_loaded == 1
    assert set(store._recovery_positions) == {f"ACC:{MANUAL_STRATEGY_ID}:TMFJ6"}
    assert statuses[-1:] == [1]


def test_recover_checkpoint_only_skips_flat_entries_but_keeps_realized_pnl_of_a_named_strategy():
    store = PositionStore()
    verifier = StartupPositionVerifier(MagicMock(), store, checkpoint_path="unused.json")
    ckpt = {
        "ACC:S1:TMFK6": {"symbol": "TMFK6", "net_qty": 0, "realized_pnl_scaled": 0, "fees_scaled": 0},
        "ACC:S2:TMFJ6": {"symbol": "TMFJ6", "net_qty": 0, "realized_pnl_scaled": 40_000, "fees_scaled": 0},
        "ACC:S3:TMFH6": {"symbol": "TMFH6", "net_qty": 2, "avg_price_scaled": 200_000_000},
    }

    result = verifier._recover_checkpoint_only(ckpt, "ACC")

    assert result.source == "checkpoint_only"
    assert result.halted is True
    assert result.positions_loaded == 2
    assert set(store._recovery_positions) == {"ACC:S2:TMFJ6", "ACC:S3:TMFH6"}
    assert store._recovery_positions["ACC:S2:TMFJ6"]["realized_pnl_scaled"] == 40_000
