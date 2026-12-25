"""Shared pending-exposure admission for both order paths.

One SharedAdmission instance is used by the gateway-off path (RiskEngine.run
before order_queue, and the DLQ revalidation) and by the gateway-on path
(GatewayService before OrderAdapter.execute). Both paths call the same admit()
and revalidate() methods, so for one ledger state they give one decision.

Selection is the boot-only flag HFT_PENDING_LEDGER:

- off: no admission object is built; the assembly is exactly the pre-ledger
  assembly. It has to be asked for by name: it is the rollback, a restart with off.
- enforce (default): each NEW command reserves its quantity in the pending ledger
  atomically before it is queued or handed to the order gate. Working orders on
  the opposite side never net against each other; only the settled position
  does. Under HALT (and not halt-exempt) the reservation must be reduce-only, so
  the pending sells of a long can never cross flat, and it must also fit what the
  account's net position across every strategy leaves to close (_account_refuses).
  A delayed (DLQ) command is
  revalidated excluding its own reservation. The gateway ExposureStore age-based
  release is disabled, because age does not prove an order terminal.

The account is derived once per admission from the broker's
get_default_account_id(); an empty or non-string value fails closed, and a value
that differs from the first admitted account fails closed (one trading account
per process; bootstrap refuses more than one configured account).

Backend: today PendingExposureLedger (risk/pending_exposure.py). The kernel
ledger (packet P3, hotpath/ledger.py) can replace it by implementing
AdmissionBackend. Method mapping, Python ledger -> kernel journal op (see the
shared journal record spec):

- observe_position(account, strategy, symbol, qty) -> SEED_POSITION (15)
- admit(scope, qty, account_limit, strategy_limit, reduce_only) -> ADMIT (1);
  the record carries the issued order_id (journal w2)
- revalidate(key, account_limit, strategy_limit, reduce_only) -> no record
- reject_unsent(key) -> REJECT_UNSENT (3)
- mark_sent(key) -> MARK_SENT (2)
- terminal(key, cumulative) -> TERMINAL (5)
- settle_external(key, cumulative) -> OBSERVE_DEAL (6) + FINISH_APPLY (8)
- sums(account, strategy, symbol, side) -> read only, no record

Every record a backend returns is handed to the journal sink before the command
is published; a sink failure refuses the admission.

Lifecycle hooks, called by the order and execution paths under enforce (never
raise: a ledger or journal failure is logged and the reservation is kept, which
fails closed, over-counting and never under-counting):

- mark_sent(cmd_id): OrderAdapter, after the API guard is acquired and right
  before the first broker attempt. From here the order may exist at the broker,
  so release() refuses it.
- release(cmd): the command is proven never sent (refused before mark_sent).
- fill_applied(cmd_id, cumulative): ExecutionRouter, only after PositionStore
  applied the fill. Cumulative never goes backwards, so a repeat is a no-op.
- terminal_when_applied(cmd_id, target): ExecutionRouter, on a cancel, reject,
  expire or filled status. The reservation is retired once the fills the broker
  reports (target) have been applied; a terminal that arrives before its deals
  is held until they land. A later terminal never lowers an earlier target.
  terminal() retires it at once.
- terminal_unknown(cmd_id, broker_id): ExecutionRouter, on a cancel whose status
  carries no fill count. The reservation is held with an UNKNOWN target: only
  deals reaching the reserved quantity, a later terminal that reports its fills,
  or terminal_when_applied(..., broker_gone=True) after the broker was asked
  (OrderAdapter.requery_unknown_terminals) retire it.

Every path ends in one retirement: the reservation leaves the by-command index
the first time it is released, so a second hook for the same command finds
nothing to retire. The retire hook (set_retire_hook) runs at that single point,
so whatever is tied to the reservation, such as the gateway's per-order exposure,
leaves with it exactly once.

A NEW whose order key (strategy_id:intent_id) already belongs to a live command
is refused with ADMISSION_DUPLICATE: admitting it would overwrite the by-order
index and orphan the live reservation, which no fill or terminal could then find.
"""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Callable, Mapping
from typing import Any, Protocol

from structlog import get_logger

from hft_platform.contracts.strategy import IntentType, Side, StormGuardState
from hft_platform.risk.admission_journal import AdmissionJournal
from hft_platform.risk.pending_exposure import ExposureError, ExposureLimitError, PendingExposureLedger
from hft_platform.risk.validators import PositionLimitValidator

logger = get_logger("risk_admission")

PENDING_LEDGER_ENV = "HFT_PENDING_LEDGER"
TRADING_ACCOUNTS_ENV = "HFT_TRADING_ACCOUNTS"
MODE_OFF = "off"
MODE_ENFORCE = "enforce"
_MODES = (MODE_OFF, MODE_ENFORCE)
_NEW = int(IntentType.NEW)
_BYPASS = (int(IntentType.CANCEL), int(IntentType.FORCE_FLAT))

OK = "OK"
R_ACCOUNT_UNAVAILABLE = "ACCOUNT_UNAVAILABLE"
R_ACCOUNT_CHANGED = "ACCOUNT_CHANGED"
R_POSITION_UNAVAILABLE = "POSITION_UNAVAILABLE"
R_LIMIT_UNAVAILABLE = "POSITION_LIMIT_UNAVAILABLE"
R_PENDING_LIMIT = "PENDING_EXPOSURE_LIMIT"
R_PENDING_FAULT = "PENDING_EXPOSURE_FAULT"
R_UNSUPPORTED = "ADMISSION_UNSUPPORTED_INTENT"
R_DUPLICATE = "ADMISSION_DUPLICATE"
R_CAPACITY = "ADMISSION_CAPACITY"
R_UNKNOWN = "ADMISSION_UNKNOWN"
R_JOURNAL = "ADMISSION_JOURNAL_FAILED"


def pending_ledger_mode(value: str | None = None) -> str:
    """Parse HFT_PENDING_LEDGER; unset or empty means enforce, anything unknown raises."""
    raw = os.getenv(PENDING_LEDGER_ENV, "") if value is None else value
    mode = str(raw).strip().lower() or MODE_ENFORCE
    if mode not in _MODES:
        raise ValueError(f"{PENDING_LEDGER_ENV} must be one of {_MODES}, got {raw!r}")
    return mode


def configured_trading_accounts(settings: Mapping[str, Any] | None = None) -> frozenset[str]:
    """Distinct trading accounts named in settings['trading_accounts'] and HFT_TRADING_ACCOUNTS."""
    names: set[str] = set()
    listed = (settings or {}).get("trading_accounts") if isinstance(settings, Mapping) else None
    if isinstance(listed, str):
        listed = listed.split(",")
    if isinstance(listed, (list, tuple, set, frozenset)):
        names.update(str(item).strip() for item in listed)
    names.update(part.strip() for part in os.getenv(TRADING_ACCOUNTS_ENV, "").split(","))
    names.discard("")
    return frozenset(names)


def refuse_multiple_accounts(settings: Mapping[str, Any] | None = None) -> None:
    """Raise RuntimeError when more than one trading account is configured."""
    accounts = configured_trading_accounts(settings)
    if len(accounts) > 1:
        raise RuntimeError(f"{len(accounts)} trading accounts configured; pending admission supports exactly one")


class AdmissionBackend(Protocol):
    """Ledger operations SharedAdmission needs; see the module docstring for the kernel mapping."""

    def observe_position(self, account: str, strategy: str, symbol: str, qty: int) -> dict[str, Any] | None: ...

    def admit(
        self,
        scope: tuple[str, str, str, str],
        qty: int,
        account_limit: int,
        strategy_limit: int,
        reduce_only: bool = False,
    ) -> dict[str, Any]: ...

    def revalidate(
        self, key: tuple[str, str, str, str, int], account_limit: int, strategy_limit: int, reduce_only: bool = False
    ) -> None: ...

    def revalidate_marked(
        self, key: tuple[str, str, str, str, int], account_limit: int, strategy_limit: int, reduce_only: bool
    ) -> None: ...

    def reject_unsent(self, key: tuple[str, str, str, str, int]) -> dict[str, Any] | None: ...

    def abort_uncalled(self, key: tuple[str, str, str, str, int]) -> dict[str, Any] | None: ...

    def mark_sent(self, key: tuple[str, str, str, str, int]) -> dict[str, Any] | None: ...

    def terminal(self, key: tuple[str, str, str, str, int], cumulative: int | None = None) -> dict[str, Any] | None: ...

    def settle_external(self, key: tuple[str, str, str, str, int], cumulative: int) -> dict[str, Any] | None: ...

    def sums(self, account: str, strategy: str, symbol: str, side: str) -> tuple[int, int]: ...

    def account_working(self, account: str, symbol: str, side: str) -> int: ...

    def frozen(self, account: str, symbol: str) -> bool: ...


def engine_limit_provider(engine: Any) -> Callable[[str], int]:
    """Max position lots per strategy, read from the engine's live PositionLimitValidator."""

    def limit(strategy_id: str) -> int:
        for validator in engine.validators:
            if isinstance(validator, PositionLimitValidator):
                return validator.max_position_lots(strategy_id)
        raise RuntimeError("position limit validator unavailable")

    return limit


def engine_reduce_only_provider(engine: Any) -> Callable[[str], bool]:
    """Reduce-only while the engine's StormGuard is in HALT and the strategy is not halt-exempt."""

    def reduce_only(strategy_id: str) -> bool:
        state = engine.storm_guard.state
        if not isinstance(state, int) or isinstance(state, bool) or state not in (0, 1, 2, 3):
            raise RuntimeError("unknown StormGuard state")
        return state == StormGuardState.HALT and not engine._is_halt_exempt(strategy_id)

    return reduce_only


def engine_account_position_provider(engine: Any) -> Callable[[str], int]:
    """Account net lots per symbol: every strategy, manual and recovered lots included."""

    def account_net(symbol: str) -> int:
        net = getattr(engine._position_provider, "net_qty_for_symbol", None)
        if not callable(net):
            raise RuntimeError("account position unavailable")
        return net(symbol)

    return account_net


def bind_risk_engine(
    engine: Any, account_provider: Callable[[], Any], journal: Callable[[dict[str, Any]], Any] | None = None
) -> "SharedAdmission":
    """Build the SharedAdmission for a RiskEngine and attach it (boot only, before run())."""
    shared = SharedAdmission(
        account_provider=account_provider,
        position_provider=engine._current_strategy_symbol_net_position,
        limit_provider=engine_limit_provider(engine),
        reduce_only_provider=engine_reduce_only_provider(engine),
        account_position_provider=engine_account_position_provider(engine),
        journal=journal,
    )
    engine.attach_admission(shared)
    return shared


def _discard_record(record: dict[str, Any]) -> None:
    """In-memory ledger for standalone model tests. Service bootstrap supplies an AdmissionJournal."""
    return None


def _signature(cmd: Any) -> tuple[Any, ...]:
    """Freeze dispatch fields independently of the mutable intent, including across typed queue copies."""
    intent = cmd.intent
    return (
        intent.strategy_id,
        intent.intent_id,
        intent.symbol,
        intent.side,
        intent.qty,
        intent.price,
        intent.tif,
        intent.price_type,
        intent.contract,
        intent.idempotency_key,
        cmd.deadline_ns,
        cmd.storm_guard_state,
    )


def _valid_new(cmd: Any) -> bool:
    intent = cmd.intent
    return (
        type(intent.intent_type) in (int, IntentType)
        and intent.intent_type == IntentType.NEW
        and type(cmd.cmd_id) is int
        and type(intent.intent_id) is int
        and type(intent.qty) is int
        and intent.qty > 0
        and type(intent.price) is int
        and type(cmd.deadline_ns) is int
        and cmd.deadline_ns >= 0
        and type(intent.side) in (int, Side)
        and intent.side in (Side.BUY, Side.SELL)
        and isinstance(intent.strategy_id, str)
        and bool(intent.strategy_id)
        and isinstance(intent.symbol, str)
        and bool(intent.symbol)
        and type(cmd.storm_guard_state) in (int, StormGuardState)
        and cmd.storm_guard_state in (0, 1, 2, 3)
    )


class SharedAdmission:
    """Pending-exposure admission shared by the gateway-on and gateway-off paths.

    account_provider: zero-argument callable returning the broker account id.
    position_provider: (symbol, strategy_id) -> settled signed net lots.
    limit_provider: strategy_id -> max position lots (account and strategy limit).
    reduce_only_provider: strategy_id -> True when only reducing orders may open
    (HALT and the strategy is not halt-exempt).
    account_position_provider: symbol -> settled signed net lots of the whole
    account. Service assembly always supplies it; without one a reduce-only order is
    held to its strategy's position alone.
    journal: callable receiving every ledger record before the command is
    published; an exception refuses the admission.
    All methods run on the single event-loop owner of the order path.
    """

    __slots__ = (
        "_backend",
        "_account_provider",
        "_position_provider",
        "_limit_provider",
        "_reduce_only_provider",
        "_account_position_provider",
        "_journal",
        "_journal_failed",
        "_signatures",
        "_capacity",
        "_by_cmd",
        "_by_order",
        "_order_of",
        "_sent",
        "_applied",
        "_deferred",
        "_unknown",
        "_cmd_of",
        "_on_retire",
        "_account",
    )

    def __init__(
        self,
        account_provider: Callable[[], Any],
        position_provider: Callable[[str, str], Any],
        limit_provider: Callable[[str], Any],
        reduce_only_provider: Callable[[str], bool],
        backend: AdmissionBackend | None = None,
        journal: Callable[[dict[str, Any]], Any] | None = None,
        capacity: int = 10_000,
        account_position_provider: Callable[[str], Any] | None = None,
    ) -> None:
        if type(capacity) is not int or capacity < 1:
            raise ValueError("capacity must be a positive integer")
        self._backend: AdmissionBackend = backend if backend is not None else PendingExposureLedger()
        self._account_provider = account_provider
        self._position_provider = position_provider
        self._limit_provider = limit_provider
        self._reduce_only_provider = reduce_only_provider
        self._account_position_provider = account_position_provider
        self._journal = journal if journal is not None else _discard_record
        self._journal_failed = False
        self._signatures: dict[int, tuple[Any, ...]] = {}
        self._capacity = capacity
        self._by_cmd: dict[int, tuple[str, str, str, str, int]] = {}
        self._by_order: dict[str, int] = {}
        self._order_of: dict[int, tuple[str, int]] = {}
        self._sent: set[int] = set()
        self._applied: dict[int, int] = {}
        self._deferred: dict[int, int] = {}
        self._unknown: dict[int, tuple[str, int]] = {}
        self._cmd_of: dict[int, Any] = {}
        self._on_retire: Callable[[Any], None] | None = None
        self._account = ""

    @property
    def durable_journal(self) -> AdmissionJournal | None:
        return self._journal if isinstance(self._journal, AdmissionJournal) else None

    def _ready(self) -> bool:
        journal = self.durable_journal
        return not self._journal_failed and (journal is None or journal.ready)

    def set_retire_hook(self, hook: Callable[[Any], None] | None) -> None:
        """Register the callback run with the command each time a reservation retires (boot only).

        The gateway uses it to give back the per-order exposure it reserved for the command, so the
        exposure leaves the book exactly when the reservation does: a fill that reaches the reserved
        quantity, a terminal status, a broker refusal, or a release of a never-sent command.
        """
        self._on_retire = hook

    @property
    def account(self) -> str:
        """The account pinned by the first successful admission, or empty."""
        return self._account

    def reserved(self, cmd_id: int) -> bool:
        """True while the command holds a reservation."""
        return int(cmd_id) in self._by_cmd

    def cmd_id_for(self, order_key: str) -> int | None:
        """The command holding a reservation for the order key "strategy_id:intent_id", else None."""
        return self._by_order.get(order_key)

    def quantity(self, cmd_id: int) -> int:
        """Quantity the command reserved (0 when it holds no reservation)."""
        held = self._order_of.get(int(cmd_id))
        return held[1] if held is not None else 0

    def applied(self, cmd_id: int) -> int:
        """Cumulative quantity already settled for the command (0 when none or not reserved)."""
        return self._applied.get(int(cmd_id), 0)

    def __len__(self) -> int:
        return len(self._by_cmd)

    def _derive_account(self) -> tuple[str, str]:
        try:
            account = self._account_provider()
        except Exception as exc:
            logger.warning("admission_account_provider_failed", error_type=type(exc).__name__)
            return "", R_ACCOUNT_UNAVAILABLE
        if not isinstance(account, str) or not account.strip():
            return "", R_ACCOUNT_UNAVAILABLE
        if self._account and account != self._account:
            logger.error("admission_account_changed")
            return "", R_ACCOUNT_CHANGED
        return account, OK

    def _inputs(self, intent: Any, account: str) -> tuple[int, int, bool, str]:
        symbol = str(intent.symbol)
        strategy = str(intent.strategy_id)
        try:
            position = self._position_provider(symbol, strategy)
            if type(position) is not int:
                if isinstance(position, bool) or not hasattr(position, "__index__"):
                    raise TypeError("position is not an integer")
                position = int(position)
        except Exception as exc:
            logger.warning("admission_position_unavailable", error_type=type(exc).__name__)
            return 0, 0, False, R_POSITION_UNAVAILABLE
        try:
            limit = self._limit_provider(strategy)
            if isinstance(limit, bool) or not hasattr(limit, "__index__") or int(limit) < 0:
                raise TypeError("limit is not a non-negative integer")
            limit = int(limit)
            reduce_only = self._reduce_only_provider(strategy)
            if type(reduce_only) is not bool:
                raise TypeError("unknown reduce-only state")
        except Exception as exc:
            logger.warning("admission_limit_unavailable", error_type=type(exc).__name__)
            return 0, 0, False, R_LIMIT_UNAVAILABLE
        try:
            if not self._emit(self._backend.observe_position(account, strategy, symbol, position)):
                return 0, 0, False, R_JOURNAL
        except ExposureError as exc:
            return 0, 0, False, self._fault_reason(exc)
        return position, limit, reduce_only, OK

    def _account_refuses(self, account: str, intent: Any, own: int = 0) -> str:
        """OK when a reduce-only order fits what the account as a whole can still close.

        The ledger holds each strategy to its own position. With one strategy at +2 and
        another at -1 the account is at +1, and two sells the first strategy is entitled
        to would leave the account short. ``own`` is the order's own reservation.
        """
        provider = self._account_position_provider
        if provider is None:
            return OK
        symbol = str(intent.symbol)
        try:
            net = provider(symbol)
            if type(net) is not int:
                raise TypeError("account position is not an integer")
        except Exception as exc:
            logger.warning("admission_account_position_unavailable", error_type=type(exc).__name__)
            return R_POSITION_UNAVAILABLE
        selling = intent.side == Side.SELL
        closable = max(0, net if selling else -net)
        working = self._backend.account_working(account, symbol, "SELL" if selling else "BUY") - own
        return OK if intent.qty <= closable - working else R_PENDING_LIMIT

    def _emit(self, record: dict[str, Any] | None) -> bool:
        if record is None:
            return True
        if self._journal_failed:
            return False
        try:
            receipt = self._journal(record)
            if receipt is not None and receipt is not True and (type(receipt) is not int or receipt != record["seq"]):
                raise RuntimeError("journal rejected the record")
        except Exception as exc:
            self._journal_failed = True
            logger.error("admission_journal_failed", error_type=type(exc).__name__)
            return False
        return True

    def _fault_reason(self, exc: ExposureError) -> str:
        if not self._emit(exc.record):
            return R_JOURNAL
        return R_PENDING_LIMIT if isinstance(exc, ExposureLimitError) else R_PENDING_FAULT

    def _hook_failed(self, op: str, exc: Exception) -> None:
        if isinstance(exc, ExposureError):
            self._emit(exc.record)
        else:
            self._journal_failed = True
        logger.error("admission_hook_failed", op=op, error_type=type(exc).__name__)

    def admit(self, cmd: Any) -> tuple[bool, str]:
        """Reserve the command's quantity; (True, "OK") when it may be queued."""
        intent = cmd.intent
        if type(intent.intent_type) not in (int, IntentType):
            return False, R_UNSUPPORTED
        intent_type = int(intent.intent_type)
        if intent_type in _BYPASS:
            return True, OK
        if intent_type != _NEW:
            return False, R_UNSUPPORTED
        if not self._ready():
            return False, R_JOURNAL
        if not _valid_new(cmd):
            return False, R_PENDING_LIMIT
        cmd_id = int(cmd.cmd_id)
        if cmd_id in self._by_cmd:
            return False, R_DUPLICATE
        order_key = f"{intent.strategy_id}:{intent.intent_id}"
        if order_key in self._by_order:
            return False, R_DUPLICATE
        if len(self._by_cmd) >= self._capacity:
            return False, R_CAPACITY
        account, reason = self._derive_account()
        if reason != OK:
            return False, reason
        qty = intent.qty
        side = "BUY" if intent.side == Side.BUY else "SELL"
        _, limit, reduce_only, reason = self._inputs(intent, account)
        if reason == OK and reduce_only:
            reason = self._account_refuses(account, intent)
        if reason != OK:
            return False, reason
        scope = (account, str(intent.strategy_id), str(intent.symbol), side)
        try:
            record = self._backend.admit(scope, qty, limit, limit, reduce_only)
        except ExposureError as exc:
            return False, self._fault_reason(exc)
        key = (scope[0], scope[1], scope[2], scope[3], int(record["order_id"]))
        if not self._emit(record):
            self._release_key(key)
            return False, R_JOURNAL
        self._by_cmd[cmd_id] = key
        self._signatures[cmd_id] = _signature(cmd)
        self._order_of[cmd_id] = (order_key, qty)
        self._by_order[order_key] = cmd_id
        self._cmd_of[cmd_id] = cmd
        if not self._account:
            self._account = account
        return True, OK

    def revalidate(self, cmd: Any) -> tuple[bool, str]:
        """Recheck a held reservation against current state, excluding its own quantity."""
        intent = cmd.intent
        if type(intent.intent_type) not in (int, IntentType):
            return False, R_UNSUPPORTED
        intent_type = int(intent.intent_type)
        if intent_type in _BYPASS:
            return True, OK
        if intent_type != _NEW:
            return False, R_UNSUPPORTED
        if not self._ready():
            return False, R_JOURNAL
        key = self._by_cmd.get(int(cmd.cmd_id))
        if key is None or not self.matches_unsent(cmd):
            return False, R_UNKNOWN
        account, reason = self._derive_account()
        if reason != OK:
            return False, reason
        if account != key[0]:
            return False, R_ACCOUNT_CHANGED
        _, limit, reduce_only, reason = self._inputs(intent, account)
        if reason == OK and reduce_only:
            reason = self._account_refuses(account, intent, self.quantity(cmd.cmd_id))
        if reason != OK:
            return False, reason
        try:
            self._backend.revalidate(key, limit, limit, reduce_only)
        except ExposureError as exc:
            return False, self._fault_reason(exc)
        return True, OK

    def _release_key(self, key: tuple[str, str, str, str, int]) -> None:
        try:
            self._emit(self._backend.reject_unsent(key))
        except Exception as exc:
            self._hook_failed("reject_unsent", exc)

    def _forget(self, cmd_id: int) -> tuple[str, str, str, str, int] | None:
        """Drop every index entry of the command; the single place a reservation leaves the book."""
        key = self._by_cmd.pop(cmd_id, None)
        self._signatures.pop(cmd_id, None)
        held = self._order_of.pop(cmd_id, None)
        if held is not None and self._by_order.get(held[0]) == cmd_id:
            del self._by_order[held[0]]
        self._sent.discard(cmd_id)
        self._applied.pop(cmd_id, None)
        self._deferred.pop(cmd_id, None)
        self._unknown.pop(cmd_id, None)
        cmd = self._cmd_of.pop(cmd_id, None)
        if key is not None and cmd is not None and self._on_retire is not None:
            try:
                self._on_retire(cmd)
            except Exception as exc:
                logger.error("admission_retire_hook_failed", cmd_id=cmd_id, error_type=type(exc).__name__)
        return key

    def release(self, cmd: Any) -> bool:
        """Release the reservation of a command proven never sent; True when one was released.

        Refused (False, reservation kept) once mark_sent ran: after that the order
        may exist at the broker and only a fill or a terminal status may retire it.
        """
        cmd_id = int(cmd.cmd_id)
        intent = cmd.intent
        held = self._order_of.get(cmd_id)
        if held is None or held[0] != f"{intent.strategy_id}:{intent.intent_id}":
            return False
        return self.release_id(cmd_id)

    def release_id(self, cmd_id: int) -> bool:
        """release() by command id; same refusal after mark_sent."""
        cmd_id = int(cmd_id)
        if cmd_id not in self._by_cmd:
            return False
        if cmd_id in self._sent:
            logger.warning("admission_release_refused_after_send", cmd_id=cmd_id)
            return False
        key = self._forget(cmd_id)
        if key is None:
            return False
        self._release_key(key)
        return True

    def matches_unsent(self, cmd: Any) -> bool:
        return _valid_new(cmd) and cmd.cmd_id not in self._sent and self._signatures.get(cmd.cmd_id) == _signature(cmd)

    def mark_sent(self, cmd_id: int) -> bool:
        """Consume one reservation. Only authorize_send may turn this transition into an SDK call."""
        key = self._by_cmd.get(cmd_id)
        if key is None or cmd_id in self._sent or not self._ready():
            return False
        self._sent.add(cmd_id)
        try:
            record = self._backend.mark_sent(key)
            if record is None:
                self._journal_failed = True
                return False
            return self._emit(record)
        except Exception as exc:
            self._hook_failed("mark_sent", exc)
            return False

    async def authorize_send(self, cmd: Any, guard: Callable[[], bool]) -> bool:
        """Called once after API capacity is acquired. No SDK entry until the mark is durable."""
        if not self.matches_unsent(cmd) or not self.revalidate(cmd)[0]:
            return False
        cmd_id = cmd.cmd_id
        key = self._by_cmd[cmd_id]
        allowed = False
        try:
            if not self.mark_sent(cmd_id):
                return False
            journal = self.durable_journal
            if journal is not None:
                async with asyncio.timeout(1):
                    await journal.confirm()
                if (
                    self._by_cmd.get(cmd_id) != key
                    or self._derive_account() != (key[0], OK)
                    or self.terminal_held(cmd_id)
                    or not self._ready()
                ):
                    return False
                _, limit, reducing, reason = self._inputs(cmd.intent, key[0])
                if reason == OK and reducing:
                    reason = self._account_refuses(key[0], cmd.intent, self.quantity(cmd_id))
                if reason != OK:
                    return False
                self._backend.revalidate_marked(key, limit, limit, reducing)
            allowed = (
                _valid_new(cmd)
                and self._signatures.get(cmd_id) == _signature(cmd)
                and cmd.cmd_id == cmd_id
                and guard() is True
            )
            return allowed
        except Exception as exc:
            self._hook_failed("authorize_send", exc)
            return False
        finally:
            if not allowed and self._by_cmd.get(cmd_id) == key and cmd_id in self._sent:
                try:
                    record = self._backend.abort_uncalled(key)
                    if record is not None:
                        self._emit(record)
                        self._forget(cmd_id)
                except Exception as exc:
                    self._hook_failed("abort_uncalled", exc)

    def fill_applied(self, cmd_id: int, cumulative: int) -> None:
        """Execution hook: call after PositionStore applied the fill (cumulative filled qty).

        A cumulative that does not exceed what is already settled is a repeat and
        settles nothing, so a duplicate or replayed fill cannot retire the
        reservation twice. Reaching the reserved quantity, or the quantity a held
        terminal waits for, retires it.
        """
        cmd_id = int(cmd_id)
        key = self._by_cmd.get(cmd_id)
        if key is None:
            return
        cumulative = int(cumulative)
        if cumulative > self._applied.get(cmd_id, 0):
            try:
                self._emit(self._backend.settle_external(key, cumulative))
            except Exception as exc:
                self._hook_failed("fill_applied", exc)
                return
            self._applied[cmd_id] = cumulative
        applied = self._applied.get(cmd_id, 0)
        target = self._deferred.get(cmd_id)
        if applied >= self._order_of[cmd_id][1] or (target is not None and applied >= target):
            self.terminal(cmd_id, applied)

    def terminal(self, cmd_id: int, cumulative: int) -> None:
        """Execution hook: the order is terminal with the given cumulative fill.

        Retires the reservation at once; a cumulative below what is already
        settled is raised to it.
        """
        cmd_id = int(cmd_id)
        if cmd_id not in self._by_cmd:
            return
        cumulative = max(int(cumulative), self._applied.get(cmd_id, 0))
        key = self._forget(cmd_id)
        if key is None:
            return
        try:
            self._emit(self._backend.settle_external(key, cumulative))
            self._emit(self._backend.terminal(key, cumulative))
        except Exception as exc:
            self._hook_failed("terminal", exc)

    def terminal_when_applied(self, cmd_id: int, target: int, *, broker_gone: bool = False) -> bool:
        """Retire the reservation once the fills a terminal status reports have been applied.

        target is the cumulative fill the broker reports for the terminal order.
        True when the reservation was retired now; False when it stays held for
        deals that have not been applied yet (fill_applied retires it), or when
        there is nothing to retire.

        A terminal that repeats an earlier one never lowers the target it already holds,
        so a late reject after a cancel that reported fills cannot retire the reservation
        before those deals land. broker_gone=True is for a caller that asked the broker and
        found the order gone: its target replaces an UNKNOWN hold, but never lowers a known
        target a status already fixed (the deals that status reported must still land).
        """
        cmd_id = int(cmd_id)
        if cmd_id not in self._by_cmd:
            return False
        applied = self._applied.get(cmd_id, 0)
        target = max(int(target), self._deferred.get(cmd_id, 0))
        self._unknown.pop(cmd_id, None)
        if applied >= target:
            self.terminal(cmd_id, applied)
            return True
        self._deferred[cmd_id] = target
        return False

    def terminal_held(self, cmd_id: int) -> bool:
        """True while a terminal status holds the reservation for deals (known target or UNKNOWN)."""
        cmd_id = int(cmd_id)
        return cmd_id in self._deferred or cmd_id in self._unknown

    def terminal_unknown(self, cmd_id: int, broker_id: str = "") -> bool:
        """Hold the reservation of an order whose terminal status reported no fill count.

        The target is UNKNOWN, never zero: nothing retires it but the deals reaching the reserved
        quantity (fill_applied), a terminal that reports its fills (terminal_when_applied), or
        terminal_when_applied(..., broker_gone=True) after the broker was asked. An earlier terminal
        that already fixed a target keeps it. True when the reservation is held.
        """
        cmd_id = int(cmd_id)
        if cmd_id not in self._by_cmd:
            return False
        if cmd_id not in self._deferred and cmd_id not in self._unknown:
            self._unknown[cmd_id] = (str(broker_id or ""), time.monotonic_ns())
            logger.warning("admission_terminal_unknown_held", cmd_id=cmd_id)
        return True

    def unknown_held(self, cmd_id: int) -> bool:
        """True while the reservation is held on an UNKNOWN terminal target (no status has fixed one since)."""
        return int(cmd_id) in self._unknown

    def unknown_terminals(self, older_than_ns: int = 0) -> list[tuple[int, str]]:
        """(cmd_id, broker order id) of reservations held UNKNOWN for at least older_than_ns nanoseconds."""
        cutoff = time.monotonic_ns() - older_than_ns
        return [(cmd_id, held[0]) for cmd_id, held in self._unknown.items() if held[1] <= cutoff]

    def order_key_of(self, cmd_id: int) -> str | None:
        """The order key "strategy_id:intent_id" the command reserved under, else None."""
        held = self._order_of.get(int(cmd_id))
        return held[0] if held is not None else None

    def close_room(self, symbol: str, strategy_id: str, side: Side) -> int:
        """Lots a reduce-only order on side may still use: the smaller of the strategy's and the account's.

        Both are net of every reservation, so an order that is queued, sent, uncertain or partly filled
        counts. 0 while admit would refuse every order: the journal cannot take a record, the account is not
        known, or a ledger fault froze the symbol. Raises TypeError for a position that is not an int.
        """
        if not self._ready():
            return 0
        account, reason = self._derive_account()
        if reason != OK or self._backend.frozen(account, symbol):
            return 0
        sign = 1 if side == Side.SELL else -1
        name = "SELL" if side == Side.SELL else "BUY"
        own = self._position_provider(symbol, strategy_id)
        nets = [(own, self._backend.sums(account, strategy_id, symbol, name)[0])]
        if self._account_position_provider is not None:
            net = self._account_position_provider(symbol)
            nets.append((net, self._backend.account_working(account, symbol, name)))
        if any(type(net) is not int for net, _ in nets):
            raise TypeError("position is not an integer")
        return max(0, min(max(0, sign * net) - working for net, working in nets))

    def pending_quantities(self, symbol: str, strategy_id: str) -> tuple[int, int]:
        """Working (buys, sells) reserved for the pinned account."""
        account = self._account
        if not account:
            return 0, 0
        return (
            self._backend.sums(account, strategy_id, symbol, "BUY")[0],
            self._backend.sums(account, strategy_id, symbol, "SELL")[0],
        )
