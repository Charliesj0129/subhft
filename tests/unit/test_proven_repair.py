"""Boot recovery applies the fills a crash lost when, and only when, the broker's deals prove them.

``World`` is a broker (deals, positions) and the platform's state directory. Every process in
it is the real store, checkpoint writer, startup verifier, execution router and recovery
coordinator; a crash drops the process and keeps the files. The clock is fixed.
"""

from __future__ import annotations

import asyncio
import json
import random
import re
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from hft_platform.core import timebase
from hft_platform.execution import fill_dlq, proven_repair
from hft_platform.execution.auto_recovery import RESULT_POSITION_CONFLICT, VERDICT_FAILURES, AttemptResult
from hft_platform.execution.checkpoint import (
    PositionCheckpointWriter,
    checkpoint_applied_fills,
    checkpoint_identity,
)
from hft_platform.execution.fill_identity import AppliedFills
from hft_platform.execution.positions import PositionStore
from hft_platform.execution.proven_repair import ProvenRepair, Unproven, owner_of, prove, read_deal
from hft_platform.execution.router import ExecutionRouter
from hft_platform.execution.startup_recon import StartupPositionVerifier
from hft_platform.risk import manual_latches
from hft_platform.risk.engine import RiskEngine
from hft_platform.risk.storm_guard import StormGuard
from hft_platform.risk.validators import DailyLossLimitValidator
from tests.unit.test_auto_recovery import FakeBroker, FakeTime, _coordinator, approve_broker_book

SEC = 1_000_000_000
START = int(datetime(2026, 12, 10, 2, 0, tzinfo=timezone.utc).timestamp())
TMF, TXF = "TMFL6", "TXFL6"
ACC = "ACC"


def audit_path() -> Path:
    return manual_latches.latch_dir() / manual_latches.AUDIT_FILE


class DealBroker(FakeBroker):
    """A broker that also lists its deals."""

    def __init__(self) -> None:
        super().__init__()
        self.deals: list[Any] = []
        self.deals_error: Exception | None = None

    def list_fill_records(self) -> list[Any]:
        if self.deals_error is not None:
            raise self.deals_error
        return list(self.deals)


class DailyLoss:
    """The accumulator the router feeds, saved together with the fills it counted."""

    def __init__(self, total: int = 0) -> None:
        self.total = total

    def notify_fill_pnl(self, _strategy_id: str, delta: int) -> None:
        self.total += delta


class World:
    """One account across process lifetimes."""

    def __init__(self, tmp: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp = tmp
        self.now_ns = START * SEC
        monkeypatch.setattr(timebase, "now_ns", lambda: self.now_ns)
        monkeypatch.setattr(timebase, "now_s", lambda: self.now_ns / SEC)
        self.broker = DealBroker()
        self.orders: dict[str, str] = {}
        self.serial = 0
        self.saved_loss: tuple[int, list[str] | None] = (0, [])
        self.identity = checkpoint_identity(broker_id="shioaji", account_id=ACC, order_mode="live")
        self.boot_process()

    def boot_process(self) -> None:
        fill_dlq._dlq = None
        self.store = PositionStore()
        self.queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=64)
        self.loss = DailyLoss(self.saved_loss[0])
        self.router = ExecutionRouter(
            bus=MagicMock(spec=["publish_many_nowait"]),
            raw_queue=self.queue,
            order_id_map=dict(self.orders),
            position_store=self.store,
            terminal_handler=lambda *_: None,
            risk_engine=self.loss,
        )
        self.router.restore_counted_fills(self.saved_loss[1])
        self.guard = StormGuard()
        self.writer = PositionCheckpointWriter(self.store, path=str(self.tmp / "ckpt.json"))
        self.writer.identity = self.identity

    def deal(self, symbol: str, side: str, qty: int, price: int, strategy: str = "r47", **over: Any) -> dict[str, Any]:
        """Trade at the broker, five seconds after the last thing that happened."""
        self.now_ns += 5 * SEC
        self.serial += 1
        n = self.serial
        self.orders[f"v{n:04d}"] = f"{strategy}:{n}"
        self.orders[f"id{n}"] = f"{strategy}:{n}"
        record = {
            "trade_id": f"id{n}",
            "seqno": f"s{n}",
            "ordno": f"v{n:04d}1S",
            "exchange_seq": f"x{n}",
            "account_id": ACC,
            "action": side,
            "code": symbol[:3],
            "full_code": symbol,
            "price": price,
            "quantity": qty,
            "combo": False,
            "ts": self.now_ns // SEC,
        } | over
        self.broker.deals.append(record)
        signed = qty if side == "Buy" else -qty
        self.broker.positions[symbol] = self.broker.positions.get(symbol, 0) + signed
        return record

    async def deliver(self, *records: dict[str, Any]) -> None:
        """The live callback reaches the router."""
        self.router._order_id_map.update(self.orders)
        task = asyncio.create_task(self.router.run())
        for record in records:
            fill = self.router.normalize_deal(record)
            assert fill is not None
            owner = self.orders[record["ordno"][:5]].split(":")[0]
            payload = {"payload": record, "_resolved_strategy_id": owner}
            self.queue.put_nowait(SimpleNamespace(topic="deal", data=payload, ingest_ts_ns=self.now_ns))
        await self.queue.join()
        await self._end(task)

    async def _end(self, task: asyncio.Task[None]) -> None:
        self.router.running = False
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await self.router.flush_fill_dedup()

    def save_loss(self) -> None:
        self.saved_loss = (self.loss.total, self.router.counted_fills())

    def coordinator(self, **kwargs: Any) -> Any:
        repair = ProvenRepair(
            self.broker,
            self.store,
            account_id=lambda: ACC,
            order_records=lambda: dict(self.orders),
            router=self.router,
            audit_path=audit_path,
        )
        kwargs.setdefault("repair", repair)
        return _coordinator(self.broker, self.store, self.guard, FakeTime(), **kwargs)

    async def recover(self, coordinator: Any = None) -> AttemptResult:
        """What a boot does: restore the checkpoint, then one recovery attempt beside the router."""
        verifier = StartupPositionVerifier(
            self.broker, self.store, checkpoint_path=str(self.tmp / "ckpt.json"), order_mode="live"
        )
        verifier.identity = self.identity
        verifier.keep_local_on_mismatch = True
        await verifier.recover(account_id=ACC)
        return await self.attempt(coordinator or self.coordinator())

    async def attempt(self, coordinator: Any) -> AttemptResult:
        task = asyncio.create_task(self.router.run())
        try:
            return await coordinator.run_attempt()
        finally:
            await self._end(task)

    async def restart(self) -> AttemptResult:
        self.now_ns += 5 * SEC
        self.boot_process()
        return await self.recover()

    def book(self) -> dict[tuple[str, str], tuple[int, int, int]]:
        """Net quantity, cost and realized PnL per strategy and symbol, restored lots included."""
        live, restored = self.store.snapshot_positions_with_recovery()
        out = {(p.strategy_id, p.symbol): (p.net_qty, p.avg_price_scaled, p.realized_pnl_scaled) for p in live.values()}
        for lot in restored.values():
            out[(lot["strategy_id"], lot["symbol"])] = (
                lot["net_qty"],
                lot["avg_price_scaled"],
                lot["realized_pnl_scaled"],
            )
        return out

    def quantities(self) -> dict[tuple[str, str], int]:
        return {key: row[0] for key, row in self.book().items() if row[0]}

    def audits(self) -> list[dict[str, Any]]:
        path = audit_path()
        rows = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
        return [row for row in rows if row["event"] == "proven_repair"]


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    monkeypatch.setenv("HFT_MANUAL_LATCH_DIR", str(tmp_path / "latches"))
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "dedup.jsonl"))
    monkeypatch.setenv("HFT_FILL_DLQ_PERSIST_PATH", str(tmp_path / "dlq.jsonl"))
    monkeypatch.setenv("HFT_STORMGUARD_HALT_COOLDOWN_S", "0")
    monkeypatch.setenv("HFT_STORMGUARD_DE_ESCALATE_N", "1")
    monkeypatch.setattr(fill_dlq, "_dlq", None)
    return World(tmp_path, monkeypatch)


async def _trading(world: World) -> None:
    """Armed on a flat book, one long lot applied and in the checkpoint."""
    assert (await world.recover()).armed
    await world.deliver(world.deal(TMF, "Buy", 1, 20_000))
    world.writer.write_checkpoint()
    world.save_loss()


@pytest.mark.asyncio
async def test_a_fill_just_before_a_crash_is_repaired_without_a_person(world: World) -> None:
    await _trading(world)
    await world.deliver(world.deal(TMF, "Buy", 1, 20_010))
    expected = world.book()
    world.save_loss()

    result = await world.restart()

    assert result.armed, result.detail
    assert world.book() == expected
    assert manual_latches.active() == {}
    assert world.guard.boot_recovery_hold is False and world.guard.position_conflict is False
    (audit,) = world.audits()
    assert audit["local"] == {TMF: 1} and audit["broker"] == {TMF: 2}
    assert [(d["exchange_seq"], d["strategy_id"], d["price_scaled"]) for d in audit["deals"]] == [
        ("x2", "r47", 200_100_000)
    ]
    assert ACC not in json.dumps(audit), "the account number stays out of the audit file"


@pytest.mark.asyncio
async def test_a_deal_that_traded_while_the_engine_was_down_is_repaired(world: World) -> None:
    await _trading(world)
    world.deal(TMF, "Sell", 1, 20_050)
    result = await world.restart()
    assert result.armed, result.detail
    assert world.quantities() == {}
    multiplier = world.store.metadata.contract_multiplier(TMF)
    assert world.store.total_pnl == 50 * 10_000 * multiplier
    assert world.loss.total == 50 * 10_000 * multiplier


@pytest.mark.asyncio
async def test_duplicate_rows_and_deals_already_in_the_checkpoint_are_applied_once(world: World) -> None:
    await _trading(world)
    lost = world.deal(TMF, "Buy", 2, 20_010)
    world.broker.deals += [dict(lost), dict(world.broker.deals[0])]
    assert (await world.restart()).armed
    assert world.quantities() == {("r47", TMF): 3}


@pytest.mark.asyncio
async def test_a_redelivered_callback_after_the_repair_is_not_applied_again(world: World) -> None:
    await _trading(world)
    lost = world.deal(TMF, "Buy", 1, 20_010)
    assert (await world.restart()).armed
    await world.deliver(lost)
    assert world.quantities() == {("r47", TMF): 2}


@pytest.mark.asyncio
async def test_each_strategy_gets_back_its_own_lots(world: World) -> None:
    assert (await world.recover()).armed
    await world.deliver(world.deal(TMF, "Buy", 3, 20_000), world.deal(TMF, "Sell", 1, 20_005, "other"))
    world.writer.write_checkpoint()
    world.deal(TMF, "Buy", 1, 20_010, "other")
    world.deal(TXF, "Sell", 1, 20_020)
    assert (await world.restart()).armed
    assert world.quantities() == {("r47", TMF): 3, ("r47", TXF): -1}


def _drop_one(world: World) -> None:
    world.broker.deals.pop()


def _foreign_account(world: World) -> None:
    world.broker.deals[-1]["account_id"] = "OTHER"


def _unknown_order(world: World) -> None:
    del world.orders["v0002"]


def _uncorroborated_order(world: World) -> None:
    del world.orders["id2"]


def _query_failure(world: World) -> None:
    world.broker.deals_error = TimeoutError("deal listing")


def _same_identity(world: World) -> None:
    world.broker.deals.append(world.broker.deals[-1] | {"quantity": 2})


def _indistinguishable(world: World) -> None:
    world.broker.deals.append(world.broker.deals[-1] | {"exchange_seq": "x9"})
    world.broker.positions[TMF] += 1


def _future(world: World) -> None:
    world.broker.deals[-1]["ts"] += 3600


def _time_zone_slip(world: World) -> None:
    world.broker.deals[-1]["ts"] -= 8 * 3600


def _out_of_order(world: World) -> None:
    world.broker.deals[-1]["ts"] = world.broker.deals[0]["ts"] - 1


def _at_the_cut(world: World) -> None:
    world.broker.deals[-1]["ts"] = START + 1


def _no_deals(world: World) -> None:
    world.broker.deals = []


def _not_a_list(world: World) -> None:
    world.broker.list_fill_records = lambda: None


def _legacy_checkpoint(world: World) -> None:
    world.store._applied_cut_ns = None
    world.writer.write_checkpoint()


REFUSALS = [
    (_drop_one, "no deal the book does not contain"),
    (_foreign_account, "another account"),
    (_unknown_order, "0 strategies|1 strategies"),
    (_uncorroborated_order, "1 strategies"),
    (_query_failure, "deal listing"),
    (_same_identity, "share one broker identity"),
    (_indistinguishable, "told apart"),
    (_future, "in the future"),
    (_time_zone_slip, "no deal the book does not contain"),
    (_out_of_order, "before one the book"),
    (_at_the_cut, "too close to the start"),
    (_no_deals, "no deal the book does not contain"),
    (_not_a_list, "not a list"),
    (_legacy_checkpoint, "does not say which deals"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("spoil", "why"), REFUSALS, ids=lambda v: getattr(v, "__name__", None))
async def test_anything_short_of_proof_keeps_todays_conflict(world: World, spoil: Any, why: str) -> None:
    await _trading(world)
    world.deal(TMF, "Buy", 1, 20_010)
    spoil(world)
    world.now_ns += 5 * SEC
    world.boot_process()
    coordinator = world.coordinator()

    result = await world.recover(coordinator)
    assert result.result == RESULT_POSITION_CONFLICT
    assert re.search(why, result.detail), result.detail
    assert manual_latches.active() == {}
    for _ in range(2):
        assert (await world.attempt(coordinator)).result == RESULT_POSITION_CONFLICT

    assert world.quantities() == {("r47", TMF): 1}
    assert world.audits() == []
    assert world.guard.boot_recovery_hold and world.guard.position_conflict
    assert manual_latches.RECONCILIATION_MISMATCH in manual_latches.active()


@pytest.mark.asyncio
async def test_a_partly_explained_difference_changes_nothing(world: World) -> None:
    await _trading(world)
    world.deal(TMF, "Buy", 1, 20_010)
    world.broker.positions[TXF] = 1
    result = await world.restart()
    assert result.result == RESULT_POSITION_CONFLICT
    assert "1 missing deals do not explain ['TXFL6']" in result.detail
    assert world.quantities() == {("r47", TMF): 1} and world.audits() == []


@pytest.mark.asyncio
async def test_a_broker_without_a_deal_listing_keeps_the_conflict(world: World) -> None:
    await _trading(world)
    world.deal(TMF, "Buy", 1, 20_010)
    plain = FakeBroker(positions=world.broker.positions)
    world.broker = plain  # type: ignore[assignment]
    result = await world.restart()
    assert "lists no deal records" in result.detail


@pytest.mark.asyncio
async def test_without_a_known_account_nothing_is_proven(world: World) -> None:
    await _trading(world)
    world.deal(TMF, "Buy", 1, 20_010)
    world.now_ns += 5 * SEC
    world.boot_process()
    repair = ProvenRepair(
        world.broker,
        world.store,
        account_id=str,
        order_records=lambda: world.orders,
        router=world.router,
        audit_path=audit_path,
    )
    result = await world.recover(world.coordinator(repair=repair))
    assert "account is not known" in result.detail


class Crash(BaseException):
    """The process dies here."""


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["before_audit", "after_audit", "after_apply", "after_checkpoint"])
async def test_a_crash_at_any_step_neither_loses_nor_doubles_a_fill(
    world: World, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    await _trading(world)
    await world.deliver(world.deal(TMF, "Sell", 2, 20_100))
    expected, loss = world.book(), world.loss.total
    world.save_loss()

    world.now_ns += 5 * SEC
    world.boot_process()

    def die(*_: Any, **__: Any) -> None:
        raise Crash

    with monkeypatch.context() as patch:
        if step == "before_audit":
            patch.setattr(proven_repair, "record_evidence", die)
        if step == "after_audit":
            patch.setattr(world.router, "submit_proven_fills", die)
        if step in ("before_audit", "after_audit"):
            with pytest.raises(Crash):
                await world.recover()
        else:
            assert (await world.recover()).armed
    world.save_loss()
    if step == "after_checkpoint":
        world.writer.write_checkpoint()

    assert (await world.restart()).armed
    assert world.book() == expected
    assert world.loss.total == loss, "the day's loss counts the fill once"
    audits = world.audits()
    assert len(audits) == {"before_audit": 1, "after_audit": 2, "after_apply": 2, "after_checkpoint": 1}[step]
    assert len({row["repair_id"] for row in audits}) == 1


@pytest.mark.asyncio
async def test_no_audit_no_repair(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await _trading(world)
    world.deal(TMF, "Buy", 1, 20_010)
    monkeypatch.setattr(proven_repair.release_audit, "append", MagicMock(side_effect=OSError("disk full")))
    result = await world.restart()
    assert "disk full" in result.detail
    assert world.quantities() == {("r47", TMF): 1}


@pytest.mark.asyncio
async def test_an_application_that_fails_half_way_vouches_for_nothing_afterwards(world: World) -> None:
    await _trading(world)
    world.deal(TMF, "Buy", 1, 20_010)
    world.deal(TXF, "Buy", 1, 20_010)
    world.now_ns += 5 * SEC
    world.boot_process()
    apply = world.store._on_fill_python

    def broken(fill: Any, key: str) -> Any:
        if fill.symbol == TXF:
            raise RuntimeError("store failed")
        return apply(fill, key)

    world.store._on_fill_python = broken
    coordinator = world.coordinator()
    result = await world.recover(coordinator)
    assert "no longer known" in result.detail
    assert world.store.applied_fill_log() is None
    assert "does not say which deals" in (await world.attempt(coordinator)).detail
    assert world.guard.boot_recovery_hold


@pytest.mark.asyncio
async def test_a_live_fill_between_proof_and_application_stops_the_repair(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _trading(world)
    lost = world.deal(TMF, "Buy", 1, 20_010)
    world.now_ns += 5 * SEC
    world.boot_process()
    submit = world.router.submit_proven_fills

    def after_the_callback(fills: Any, generation: int) -> Any:
        payload = {"payload": lost, "_resolved_strategy_id": "r47"}
        world.queue.put_nowait(SimpleNamespace(topic="deal", data=payload, ingest_ts_ns=world.now_ns))
        return submit(fills, generation)

    monkeypatch.setattr(world.router, "submit_proven_fills", after_the_callback)
    dedup = Path(world.tmp / "dedup.jsonl")
    dedup.unlink(missing_ok=True)
    coordinator = world.coordinator()
    result = await world.recover(coordinator)
    assert "after the proof was made" in result.detail
    assert world.quantities() == {("r47", TMF): 2}, "applied once, by the callback"
    assert (await world.attempt(coordinator)).armed


@pytest.mark.asyncio
async def test_a_full_queue_and_a_held_fill_stop_the_repair(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await _trading(world)
    world.deal(TMF, "Buy", 1, 20_010)
    world.now_ns += 5 * SEC
    world.boot_process()
    coordinator = world.coordinator()
    with monkeypatch.context() as patch:
        patch.setattr(world.queue, "put_nowait", MagicMock(side_effect=asyncio.QueueFull))
        assert "queue is full" in (await world.recover(coordinator)).detail
    dlq = SimpleNamespace(pending_reconciliation_count=1, count=0)
    with monkeypatch.context() as patch:
        patch.setattr(fill_dlq, "get_orphaned_fill_dlq", lambda: dlq)
        assert "held for reconciliation" in (await world.attempt(coordinator)).detail
    assert world.quantities() == {("r47", TMF): 1}


@pytest.mark.asyncio
async def test_a_request_nobody_waits_for_any_more_is_dropped(world: World) -> None:
    fill = world.router.normalize_deal(world.deal(TMF, "Buy", 1, 20_010))
    assert fill is not None
    done = world.router.submit_proven_fills([fill], world.store.fill_generation)
    assert done is not None
    done.cancel()
    await world.deliver()
    assert world.quantities() == {}


@pytest.mark.asyncio
async def test_a_repair_does_not_lift_a_stop_a_person_must_release(world: World) -> None:
    await _trading(world)
    manual_latches.activate(manual_latches.RECONCILIATION_MISMATCH, "earlier", actor="engine")
    world.deal(TMF, "Buy", 1, 20_010)
    assert (await world.restart()).armed
    assert manual_latches.RECONCILIATION_MISMATCH in manual_latches.active()


@pytest.mark.asyncio
async def test_a_book_loaded_from_the_broker_starts_a_new_list(world: World) -> None:
    await _trading(world)
    world.broker.positions[TMF] = 5
    approve_broker_book((TMF, sum(q for (_, s), q in world.quantities().items() if s == TMF), 5))
    assert (await world.restart()).armed
    log = world.store.applied_fill_log()
    assert log is not None and log.cut_ns == world.now_ns
    world.writer.write_checkpoint()
    world.deal(TMF, "Sell", 1, 20_010)
    assert (await world.restart()).armed
    assert world.quantities() == {("r47", TMF): 4}


@pytest.mark.asyncio
async def test_a_running_system_that_reenters_recovery_does_not_repair(world: World) -> None:
    await _trading(world)
    coordinator = world.coordinator()
    assert coordinator.first_verdict_pending
    assert (await world.attempt(coordinator)).armed
    assert coordinator.first_verdict_pending is False
    world.deal(TMF, "Buy", 1, 20_010)
    assert coordinator.escalate("unsettled reservation")
    coordinator.stop()
    await asyncio.gather(coordinator._escalation_task, return_exceptions=True)
    assert "no deal evidence" in await coordinator._repair_from_deals(
        SimpleNamespace(position_map=lambda: dict(world.broker.positions))
    )


@pytest.mark.asyncio
async def test_the_applied_book_is_checked_against_the_broker_again(world: World) -> None:
    async def claims_success(*_: Any, **__: Any) -> list[Any]:
        return []

    await _trading(world)
    world.deal(TMF, "Buy", 1, 20_010)
    world.now_ns += 5 * SEC
    world.boot_process()
    result = await world.recover(world.coordinator(repair=SimpleNamespace(apply=claims_success)))
    assert "still differs after the repair" in result.detail


@pytest.mark.asyncio
@pytest.mark.parametrize(("price", "counted"), [(19_900, True), (20_100, False)])
async def test_when_the_days_loss_may_hold_the_fill_only_a_loss_is_added(
    world: World, price: int, counted: bool
) -> None:
    await _trading(world)
    world.deal(TMF, "Sell", 1, price)
    world.saved_loss = (0, None)
    assert (await world.restart()).armed
    assert (world.loss.total < 0) is counted
    assert world.router.counted_fills() is None


@pytest.mark.parametrize(
    "change",
    [
        {"ordno": ""},
        {"seqno": None},
        {"exchange_seq": " "},
        {"trade_id": 7},
        {"account_id": ""},
        {"quantity": 1.0},
        {"quantity": True},
        {"quantity": 0},
        {"price": None},
        {"price": True},
        {"price": float("nan")},
        {"price": 0},
        {"ts": None},
        {"ts": START * 1000},
        {"combo": True},
        {"action": "Hold"},
        {"full_code": None, "code": None},
        {"full_code": 5},
    ],
    ids=str,
)
def test_a_row_with_any_field_missing_is_not_a_deal(world: World, change: dict[str, Any]) -> None:
    good = world.deal(TMF, "Buy", 1, 20_000)
    assert read_deal(good, world.router.normalize_deal).fill.qty == 1
    with pytest.raises(Unproven):
        read_deal(good | change, world.router.normalize_deal)


def test_a_row_that_is_not_a_mapping_is_not_a_deal(world: World) -> None:
    with pytest.raises(Unproven, match="not a mapping"):
        read_deal(["x"], world.router.normalize_deal)


@pytest.mark.parametrize(
    ("records", "owner"),
    [
        ({"v00011S": "a:1"}, "a"),
        ({"v0001": "a:1", "id1": "a:1"}, "a"),
        ({"v0001": "a:1", "s1": "a:1"}, "a"),
        ({"v0001": "a:1"}, None),
        ({"id1": "a:1"}, None),
        ({"v0001": "a:1", "id1": "a:2"}, None),
        ({"v00011S": "a:1", "id1": "b:1"}, None),
        ({"v00011S": "a:1", "v0001": "b:1"}, None),
        ({"v00011S": "UNKNOWN:1"}, None),
        ({"v00011S": ":1"}, None),
        ({}, None),
    ],
    ids=str,
)
def test_an_owner_needs_one_order_of_one_strategy(world: World, records: dict[str, str], owner: str | None) -> None:
    deal = read_deal(world.deal(TMF, "Buy", 1, 20_000), world.router.normalize_deal)
    if owner is None:
        with pytest.raises(Unproven):
            owner_of(deal, records)
    else:
        assert owner_of(deal, records) == (owner, "a:1")


def test_the_list_of_applied_fills_is_bounded_and_the_cut_moves_with_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hft_platform.execution import positions

    monkeypatch.setattr(positions, "APPLIED_FILLS_MAX", 2)
    fills = [world.router.normalize_deal(world.deal(TMF, "Buy", 1, 20_000 + n)) for n in range(4)]
    store = PositionStore()
    store.on_fill(fills[0])
    assert store.applied_fill_log() is None
    store.begin_applied_fill_log(1)
    store.begin_applied_fill_log(2)
    assert store.applied_fill_log().cut_ns == 1
    for fill in fills[1:]:
        store.on_fill(fill)
    log = store.applied_fill_log()
    assert len(log.fills) == 2 and log.cut_ns == fills[1].match_ts_ns
    store.on_fill(fills[3])
    assert store.applied_fill_log() is None, "a deal applied twice"


@pytest.mark.parametrize("mutate", ["load_recovery", "clear", "reset"])
def test_a_change_that_is_not_a_fill_ends_the_list(mutate: str) -> None:
    store = PositionStore()
    store.load_recovery(ACC, TMF, 1, 1, strategy_id="r47")
    store.begin_applied_fill_log(1)
    if mutate == "load_recovery":
        store.load_recovery(ACC, TXF, 1, 1, strategy_id="r47")
    elif mutate == "clear":
        store.clear_symbol_positions(TXF)
        assert store.applied_fill_log() is not None, "nothing was removed"
        store.clear_symbol_positions(TMF)
    else:
        store.reset()
    assert store.applied_fill_log() is None


@pytest.mark.parametrize(
    "record",
    [None, [], {"cut_ns": True, "fills": []}, {"cut_ns": 1}, {"cut_ns": 1, "fills": [["d"]]}, {"cut_ns": 1, "fills": 3}]
    + [{"cut_ns": 1, "fills": [row]} for row in ("x", [1, 1], ["d", "1"])],
    ids=str,
)
def test_a_damaged_list_in_the_checkpoint_is_no_list(record: Any) -> None:
    assert checkpoint_applied_fills({"applied_fills": record}) is None


@pytest.mark.asyncio
async def test_a_checkpoint_of_an_unnamed_account_vouches_for_nothing(world: World) -> None:
    await _trading(world)
    world.writer.identity = None
    world.writer.write_checkpoint()
    world.deal(TMF, "Buy", 1, 20_010)
    assert "does not say which deals" in (await world.restart()).detail


def _oracle_book(deals: list[dict[str, Any]], multiplier: Any) -> dict[tuple[str, str], tuple[int, int]]:
    """Quantity and realized PnL by matching every lot against an average cost, written apart from ``Position``."""
    lots: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0, 0])
    for deal in deals:
        qty, cost, realized = lots[(deal["_owner"], deal["full_code"])]
        for _ in range(deal["quantity"]):
            step = 1 if deal["action"] == "Buy" else -1
            if qty * step < 0:
                realized += (deal["price"] - cost) * -step * 10_000 * multiplier(deal["full_code"])
            else:
                assert qty == 0 or cost == deal["price"], "the generator opens a position at one price"
                cost = deal["price"]
            qty += step
        lots[(deal["_owner"], deal["full_code"])] = [qty, cost, realized]
    return {key: (qty, realized) for key, (qty, _, realized) in lots.items() if qty or realized}


DEFECTS = ("none", "none", "duplicate", "shuffle", "missing_row", "account", "owner", "field", "query", "extra", "late")


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", range(120))
async def test_every_provable_repair_happens_and_no_other(world: World, seed: int) -> None:
    """Random trading, a crash after a random checkpoint and a random fault in the evidence.

    The oracle never reads the code's reasons: it knows which deals the checkpoint missed
    and which fault was put in, and rebuilds the book from the full trade history.
    """
    rng = random.Random(seed)
    assert (await world.recover()).armed
    price = {(s, sym): 20_000 + 10 * n for n, (s, sym) in enumerate((s, y) for s in ("a", "b") for y in (TMF, TXF))}
    net: dict[tuple[str, str], int] = defaultdict(int)
    history: list[dict[str, Any]] = []
    for _ in range(rng.randint(1, 9)):
        owner, symbol = rng.choice(list(price))
        side = rng.choice(("Buy", "Sell"))
        step = 1 if side == "Buy" else -1
        held = net[(owner, symbol)]
        closing = held * step < 0
        qty = rng.randint(1, abs(held)) if closing else rng.randint(1, 3)
        at = price[(owner, symbol)] + (rng.randint(-9, 9) if closing else 0)
        net[(owner, symbol)] += step * qty
        history.append(world.deal(symbol, side, qty, at, owner) | {"_owner": owner})
    kept = rng.randint(0, len(history))
    await world.deliver(*world.broker.deals[:kept])
    world.writer.write_checkpoint()
    world.save_loss()
    if rng.random() < 0.5:
        await world.deliver(*world.broker.deals[kept:])
        world.save_loss()
    before = {key: qty for key, (qty, _) in _oracle_book(history[:kept], lambda _s: 1).items() if qty}

    lost = world.broker.deals[kept:]
    defect = rng.choice(DEFECTS)
    truth_holds = True
    if defect == "duplicate":
        world.broker.deals += [dict(row) for row in rng.sample(world.broker.deals, rng.randint(1, len(history)))]
    elif defect == "shuffle":
        world.broker.deals = rng.sample(world.broker.deals, len(world.broker.deals))
    elif defect == "missing_row" and lost:
        world.broker.deals.remove(rng.choice(lost))
        truth_holds = False
    elif defect == "account" and lost:
        rng.choice(lost)["account_id"] = "OTHER"
        truth_holds = False
    elif defect == "owner" and lost:
        del world.orders[rng.choice(lost)["ordno"][:5]]
        truth_holds = False
    elif defect == "field":
        rng.choice(world.broker.deals)[rng.choice(("ordno", "seqno", "exchange_seq", "price", "ts", "quantity"))] = None
        truth_holds = False
    elif defect == "query":
        world.broker.deals_error = RuntimeError("down")
        truth_holds = False
    elif defect == "extra":
        world.broker.positions["MXFL6"] = rng.choice((-1, 1))
        truth_holds = False
    elif defect == "late" and lost and kept:
        rng.choice(lost)["ts"] = world.broker.deals[0]["ts"] - 1
        truth_holds = False

    by_symbol: dict[str, int] = defaultdict(int)
    for (_, symbol), qty in before.items():
        by_symbol[symbol] += qty
    differs = {s: q for s, q in by_symbol.items() if q} != {s: q for s, q in world.broker.positions.items() if q}

    result = await world.restart()

    if differs and truth_holds:
        full = _oracle_book(history, world.store.metadata.contract_multiplier)
        assert result.armed, result.detail
        got = {key: (row[0], row[2]) for key, row in world.book().items() if row[0]}
        assert got == {key: row for key, row in full.items() if row[0]}
        assert world.store.total_pnl == sum(realized for _, realized in full.values())
        assert world.loss.total == world.store.total_pnl
        assert len(world.audits()) == 1
        world.writer.write_checkpoint()
        assert (await world.restart()).armed
        assert len(world.audits()) == 1, "the checkpoint now lists the deals"
    else:
        assert world.audits() == []
        assert world.quantities() == before
        assert result.armed is not differs


def test_the_random_cases_cover_both_outcomes() -> None:
    """The cases above are worth little if the faults or the crashes stop occurring."""
    drawn = {random.Random(seed).choice(DEFECTS) for seed in range(200)}
    assert drawn == set(DEFECTS)


def test_prove_accepts_only_a_list(world: World) -> None:
    with pytest.raises(Unproven, match="not a list"):
        prove(
            (),
            normalize=world.router.normalize_deal,
            applied=AppliedFills(0, {}),
            order_records={},
            account_id=ACC,
            local={},
            broker={},
            now_ns=1,
        )


@pytest.mark.asyncio
async def test_an_unrelated_first_failure_does_not_end_the_wait_for_a_verdict(world: World) -> None:
    await _trading(world)
    world.deal(TMF, "Buy", 1, 20_010)
    world.now_ns += 5 * SEC
    world.boot_process()
    coordinator = world.coordinator()
    world.broker.list_error = RuntimeError("session not ready")
    for number in range(1, VERDICT_FAILURES + 1):
        assert coordinator.first_verdict_pending, number
        assert not (await world.recover(coordinator)).armed
    assert coordinator.first_verdict_pending is False, "a broker that never answers does not hold the latch off"


@pytest.mark.asyncio
@pytest.mark.parametrize(("side", "price", "counted"), [("Sell", 20_100, False), ("Sell", 19_900, True)])
async def test_only_a_loss_from_before_the_day_roll_counts_in_todays_limit(
    world: World, monkeypatch: pytest.MonkeyPatch, side: str, price: int, counted: bool
) -> None:
    await _trading(world)
    world.deal(TMF, side, 1, price)
    monkeypatch.setattr(DailyLoss, "daily_loss_boundary_ns", lambda _self: world.now_ns + SEC, raising=False)
    before = world.loss.total
    assert (await world.restart()).armed
    assert (world.loss.total != before) is counted


def test_the_daily_loss_boundary_does_not_wait_for_the_validators_own_reset() -> None:
    validator = object.__new__(DailyLossLimitValidator)
    validator.export_state = lambda: {"boundary_ns": 5}
    validator._current_boundary_ns = lambda: 9
    engine = object.__new__(RiskEngine)
    engine.validators = [validator]
    assert engine.daily_loss_boundary_ns() == 9
    engine.validators = []
    assert engine.daily_loss_boundary_ns() == 0
