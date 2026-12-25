"""Repair of a boot-time position difference that the broker's own deal records prove.

A crash loses the fills applied after the last checkpoint. The broker still lists them.
``prove`` accepts them as the whole explanation of the difference only when each one

* has a complete identity (order number, sequence, exchange sequence, trade id) that no
  other listed deal shares, and reads back unchanged through the live fill normalizer;
* is not in the restored book. The checkpoint lists the deals its positions contain
  (``AppliedFills``): a deal after the cut that is not listed was never in it, a deal
  before the cut is, and one within the clock margin of the cut could be either;
* belongs to this account, and did not trade before a deal the book already contains;
* belongs to one strategy by the platform's order records. There is no default owner: a
  fill without an order record waits in the orphan queue today, it does not become MANUAL;

and the book plus exactly these deals equals the broker's for every symbol. Anything else
raises ``Unproven`` and the conflict stays for a person.

``ProvenRepair`` then writes the evidence to the audit file and hands the fills to the
execution router. Only memory changes, so a crash at any point restores the same
checkpoint and proves the same deals again; once a checkpoint holds them it lists them.

A client whose class defines no ``list_fill_records`` (Fubon) proves nothing.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import math
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any, NamedTuple

from hft_platform.contracts.execution import FillEvent
from hft_platform.contracts.strategy import Side
from hft_platform.core import timebase
from hft_platform.execution.fill_identity import AppliedFills, fill_digest
from hft_platform.ops import release_audit

CLOCK_MARGIN_NS = 2_000_000_000
_IDENTITY_FIELDS = ("ordno", "seqno", "exchange_seq", "trade_id", "account_id")
_NO_OWNER = frozenset({"", "*", "UNKNOWN"})


class Unproven(RuntimeError):
    """The broker's deals do not prove the difference; the message says what is missing."""


class Deal(NamedTuple):
    """One listed deal: the fill it is, its broker identity and its dedup digest."""

    fill: FillEvent
    identity: tuple[str, str, str, str]
    trade_id: str
    digest: str


def _number(value: Any) -> int | float:
    """A finite number, or 0, which no caller accepts."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return 0
    return value


def read_deal(record: Any, normalize: Callable[[Any], FillEvent | None]) -> Deal:
    """The deal in full, or ``Unproven``. No field is defaulted, unlike on the live path."""
    if not isinstance(record, dict):
        raise Unproven(f"a deal record is {type(record).__name__}, not a mapping")
    for name in _IDENTITY_FIELDS:
        value = record.get(name)
        if not isinstance(value, str) or not value.strip():
            raise Unproven(f"a deal has no {name}")
    symbol = record.get("full_code") or record.get("code")
    qty = record.get("quantity")
    if type(qty) is not int or qty <= 0:
        raise Unproven("a deal has no whole quantity")
    if _number(record.get("price")) <= 0:
        raise Unproven("a deal has no price")
    if not 1_000_000_000 <= _number(record.get("ts")) < 10_000_000_000:
        raise Unproven("a deal has no exchange time")
    if record.get("combo"):
        raise Unproven("a deal is a leg of a combination order")
    fill = normalize(record)
    if fill is None:
        raise Unproven("a deal cannot be read as a fill")
    if (fill.account_id, fill.order_id, fill.fill_id, fill.symbol, fill.qty) != (
        record["account_id"],
        record["ordno"],
        record["seqno"],
        symbol,
        qty,
    ):
        raise Unproven("a deal does not read back as itself")
    identity = (fill.account_id, fill.order_id, fill.fill_id, record["exchange_seq"])
    return Deal(fill, identity, record["trade_id"], fill_digest(fill))


def owner_of(deal: Deal, order_records: Mapping[str, str]) -> tuple[str, str]:
    """``(strategy_id, order_key)`` of the one order the platform's records name for this deal.

    The order number never repeats. A fill's can be the order's with a suffix
    (``vA0G6`` / ``vA0G671S``), and then the broker's order id or sequence, which do
    repeat, must name the same order as well.
    """
    ordno = deal.fill.order_id
    exact = order_records.get(ordno)
    prefixes = {order_records[ordno[:n]] for n in range(1, len(ordno)) if ordno[:n] in order_records}
    others = {order_records[token] for token in (deal.trade_id, deal.fill.fill_id) if token in order_records}
    keys = prefixes | others | ({exact} if exact else set())
    owners = {key.partition(":")[0] for key in keys}
    if len(owners) != 1 or not (exact or prefixes & others):
        raise Unproven(f"{len(owners)} strategies in the order records for a {deal.fill.symbol} deal")
    owner = owners.pop()
    if owner in _NO_OWNER:
        raise Unproven(f"no strategy in the order records for a {deal.fill.symbol} deal")
    return owner, exact or min(prefixes & others)


def _distinct(records: list[Any], normalize: Callable[[Any], FillEvent | None], settled_before_ns: int) -> list[Deal]:
    """Each deal once. A repeated row is the same deal; an identity with two contents proves nothing.

    Two deals with one dedup digest are one fill to the router: it applied the first and
    dropped the second, so the list of applied fills cannot tell which is missing.
    """
    by_identity: dict[tuple[str, str, str, str], Deal] = {}
    by_digest: dict[str, tuple[str, str, str, str]] = {}
    for record in records:
        deal = read_deal(record, normalize)
        held = by_identity.setdefault(deal.identity, deal)
        if (held.digest, held.trade_id) != (deal.digest, deal.trade_id):
            raise Unproven("two different deals share one broker identity")
        first = by_digest.setdefault(deal.digest, deal.identity)
        if first != deal.identity and deal.fill.match_ts_ns >= settled_before_ns:
            raise Unproven("two deals cannot be told apart by the fill log")
    return list(by_identity.values())


def _is_missing(deal: Deal, *, applied: AppliedFills, account_id: str, newest_ns: int, now_ns: int) -> bool:
    """False when the book contains the deal, True when it provably does not."""
    traded_ns = deal.fill.match_ts_ns
    if deal.digest in applied.fills or traded_ns < applied.cut_ns - CLOCK_MARGIN_NS:
        return False
    if traded_ns <= applied.cut_ns + CLOCK_MARGIN_NS:
        raise Unproven("a deal traded too close to the start of the fill log to be ordered against it")
    if traded_ns > now_ns + CLOCK_MARGIN_NS:
        raise Unproven("a deal is stamped in the future")
    if deal.fill.account_id != account_id:
        raise Unproven("a deal belongs to another account")
    if traded_ns < newest_ns:
        raise Unproven("a deal traded before one the book already contains")
    return True


def prove(
    records: Any,
    *,
    normalize: Callable[[Any], FillEvent | None],
    applied: AppliedFills,
    order_records: Mapping[str, str],
    account_id: str,
    local: Mapping[str, int],
    broker: Mapping[str, int],
    now_ns: int,
) -> list[Deal]:
    """The deals missing from the book, oldest first and attributed, or ``Unproven``."""
    if not account_id:
        raise Unproven("the trading account is not known")
    if not isinstance(records, list):
        raise Unproven(f"the deal records are {type(records).__name__}, not a list")
    newest_ns = max(applied.fills.values(), default=0)
    missing = [
        deal
        for deal in _distinct(records, normalize, applied.cut_ns - CLOCK_MARGIN_NS)
        if _is_missing(deal, applied=applied, account_id=account_id, newest_ns=newest_ns, now_ns=now_ns)
    ]
    if not missing:
        raise Unproven("the broker lists no deal the book does not contain")
    book = dict(local)
    for deal in missing:
        signed = deal.fill.qty if deal.fill.side == Side.BUY else -deal.fill.qty
        book[deal.fill.symbol] = book.get(deal.fill.symbol, 0) + signed
    differing = sorted(s for s in {*book, *broker} if book.get(s, 0) != broker.get(s, 0))
    if differing:
        raise Unproven(f"{len(missing)} missing deals do not explain {differing}")
    owned: list[Deal] = []
    for deal in sorted(missing, key=lambda d: (d.fill.match_ts_ns, d.identity)):
        strategy_id, order_key = owner_of(deal, order_records)
        fill = dataclasses.replace(deal.fill, strategy_id=strategy_id, client_order_id=order_key)
        owned.append(deal._replace(fill=fill))
    return owned


def record_evidence(
    path: Path, deals: list[Deal], *, applied_cut_ns: int, local: Mapping[str, int], broker: Mapping[str, int]
) -> None:
    """Write what the repair rests on, before anything is applied. Blocking IO.

    A crash before the next checkpoint makes the next boot repair the same deals and
    write the same ``repair_id`` again.
    """
    rows = [
        {
            "ordno": deal.fill.order_id,
            "seqno": deal.fill.fill_id,
            "exchange_seq": deal.identity[3],
            "trade_id": deal.trade_id,
            "fill_digest": deal.digest,
            "symbol": deal.fill.symbol,
            "side": Side(deal.fill.side).name,
            "qty": deal.fill.qty,
            "price_scaled": deal.fill.price,
            "exchange_ts_ns": deal.fill.match_ts_ns,
            "strategy_id": deal.fill.strategy_id,
            "order_key": deal.fill.client_order_id,
        }
        for deal in deals
    ]
    release_audit.append(
        path,
        event="proven_repair",
        actor="engine:auto_recovery",
        reason="the broker's deal records explain the whole difference",
        removed=None,
        repair_id=hashlib.sha256("|".join(deal.digest for deal in deals).encode()).hexdigest()[:16],
        account_digest=hashlib.sha256(deals[0].fill.account_id.encode()).hexdigest()[:16],
        applied_cut_ns=applied_cut_ns,
        local=dict(local),
        broker=dict(broker),
        deals=rows,
    )


class ProvenRepair:
    """Collects the evidence, audits it and has the router apply it."""

    def __init__(
        self,
        client: Any,
        store: Any,
        *,
        account_id: Callable[[], str],
        order_records: Callable[[], Mapping[str, str]],
        router: Any,
        audit_path: Callable[[], Path],
    ) -> None:
        self._client = client
        self._store = store
        self._account_id = account_id
        self._order_records = order_records
        self._router = router
        self._audit_path = audit_path

    async def apply(
        self,
        broker: Mapping[str, int],
        *,
        query: Callable[[Callable[[], Any]], Awaitable[Any]],
        run_blocking: Callable[..., Awaitable[Any]],
        timeout_s: int,
    ) -> list[FillEvent]:
        """Apply the fills that make the book equal *broker* and return them, or raise ``Unproven``.

        The fill generation is read first: the router refuses the fills when anything was
        applied after it, so the book the proof read is the book they are applied to.
        """
        generation = self._store.fill_generation
        if not callable(getattr(type(self._client), "list_fill_records", None)):
            raise Unproven("this broker client lists no deal records")
        records = await query(self._client.list_fill_records)
        applied = self._store.applied_fill_log()
        if applied is None:
            raise Unproven("the restored book does not say which deals it contains")
        local = self._store.net_qty_by_symbol()
        deals = prove(
            records,
            normalize=self._router.normalize_deal,
            applied=applied,
            order_records=self._order_records(),
            account_id=self._account_id(),
            local=local,
            broker=broker,
            now_ns=timebase.now_ns(),
        )
        path = self._audit_path()
        await run_blocking(
            lambda: record_evidence(path, deals, applied_cut_ns=applied.cut_ns, local=local, broker=broker)
        )
        fills = [deal.fill for deal in deals]
        done = self._router.submit_proven_fills(fills, generation)
        if done is None:
            raise Unproven("the execution queue is full")
        refused = await asyncio.wait_for(done, timeout=timeout_s)
        if refused:
            raise Unproven(refused)
        return fills
