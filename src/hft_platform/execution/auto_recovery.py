"""Automatic restart recovery: boot in HALT, clear the broker book, check the positions, rearm.

Owner decision (ROADMAP P0, 2026-12-25): a restart needs no human while the restored
positions equal the broker's, or differ by exactly the fills the broker's own deal records
prove a crash lost. Any other difference keeps the platform's, sends only cancels, and a
person decides (``position_conflict`` below). Every boot runs::

    engage()            StormGuard HALT + boot-recovery hold (NEW blocked, cancels allowed)
    run_attempt()       list working orders -> cancel each once
                        -> poll (open orders, positions) until two consecutive
                           identical snapshots with no working order span at
                           least the quiescence window
                        -> compare PositionStore with the broker positions; when they
                           differ, apply the fills the broker's deal records prove
                           missing (``proven_repair``); replace the store only when
                           an operator approved that
                        -> confirm: one more snapshot equal to the last, store
                           equal to broker, no fill applied meanwhile
                        -> release the hold (HALT de-escalates via StormGuard.update)
    run()               repeats run_attempt with exponential backoff until it arms

A failed attempt never releases the hold: it is counted in ``auto_recovery_attempts_total{result=...}``, raises
``auto_recovery_state`` to 3 (retrying) and ``auto_recovery_consecutive_failures``,
and is retried. Those series are the alert surface.

Fail-closed refusals:

* ``mock_in_live``: a client with no SDK session (``api is None``) answers
  ``list_open_orders()`` with ``[]`` by construction. Under
  ``HFT_ORDER_MODE=live`` that empty list is not evidence, so the hold stays.
* ``open_orders_unsupported``: the client class defines no
  ``list_open_orders`` (a client without one; both Fubon clients define it).
  Working orders cannot be enumerated, so the hold stays.
* ``position_conflict``: the platform's positions and the broker's differ, the broker's
  deals do not prove why (the detail says what is missing), and no operator has approved
  adopting the broker's. A fill still on its way settles this by itself on a later
  attempt; after ``CONFLICT_ATTEMPTS`` in a row the ``reconciliation_mismatch`` latch is
  written, with both books in it, and
  ``hft risk rearm reconciliation_mismatch --adopt-broker`` is the way to approve.
* ``broker_query_failed``: any listing or position query error, ``None``
  positions, or a recorded ``last_positions_error``.

Under a paper order path (``sim``/``simulation``/``paper``) the account's
positions cannot confirm the platform's own, the same partition
``StartupPositionVerifier`` draws, so the store is not overwritten from them;
the open-order and stability checks still apply.

The quiescence window must exceed the broker's acknowledgement latency, so a
cancel or fill still in flight shows up as a changed snapshot. Default 2 s
against a measured submit-ack P99 of about 700 ms; ``HFT_AUTO_RECOVERY_QUIESCENCE_MS``.

Off the hot path: runs once per boot on the event loop, broker calls off-loop
through ``asyncio.to_thread`` with a timeout.
"""

from __future__ import annotations

import asyncio
import os
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from prometheus_client import REGISTRY, Counter, Gauge
from structlog import get_logger

from hft_platform.contracts.constants import MANUAL_STRATEGY_ID
from hft_platform.contracts.execution import require_open_orders
from hft_platform.core import timebase
from hft_platform.execution.proven_repair import ProvenRepair
from hft_platform.execution.reconciliation import (
    ReconciliationService,
    _extract_positions_error,
    latch_position_conflict,
    record_approved_adoption,
)

logger = get_logger("auto_recovery")

ENABLED_ENV = "HFT_AUTO_RECOVERY_ENABLED"

STATE_NOT_RUN = 0
STATE_RECOVERING = 1
STATE_ARMED = 2
STATE_RETRYING = 3

RESULT_ARMED = "armed"
RESULT_MOCK_IN_LIVE = "mock_in_live"
RESULT_OPEN_ORDERS_UNSUPPORTED = "open_orders_unsupported"
RESULT_BROKER_QUERY_FAILED = "broker_query_failed"
RESULT_NOT_QUIESCENT = "not_quiescent"
RESULT_EXEC_BACKLOG = "exec_backlog"
RESULT_FILL_DURING_SEED = "fill_during_seed"
RESULT_VERIFY_MISMATCH = "verify_mismatch"
RESULT_POSITION_CONFLICT = "position_conflict"
RESULT_STRATEGY_SEED_FAILED = "strategy_seed_failed"
RESULT_INTERNAL_ERROR = "internal_error"

RESULTS = (
    RESULT_ARMED,
    RESULT_MOCK_IN_LIVE,
    RESULT_OPEN_ORDERS_UNSUPPORTED,
    RESULT_BROKER_QUERY_FAILED,
    RESULT_NOT_QUIESCENT,
    RESULT_EXEC_BACKLOG,
    RESULT_FILL_DURING_SEED,
    RESULT_VERIFY_MISMATCH,
    RESULT_POSITION_CONFLICT,
    RESULT_STRATEGY_SEED_FAILED,
    RESULT_INTERNAL_ERROR,
)

_NON_COMPARABLE_ORDER_MODES = frozenset({"sim", "simulation", "paper"})
_FALSE_WORDS = frozenset({"0", "false", "no", "off"})
BOOT_HALT_REASON = "BOOT_RECOVERY: restart"
CONFLICT_ATTEMPTS = 3
VERDICT_FAILURES = 10


def auto_recovery_enabled() -> bool:
    """``HFT_AUTO_RECOVERY_ENABLED``, on unless set to a false word. Off restores the legacy latch."""
    return os.getenv(ENABLED_ENV, "1").strip().lower() not in _FALSE_WORDS


def _env_ms(name: str, default: int, minimum: int) -> int:
    """A duration in integer milliseconds from the environment; malformed or too small values fall back loudly."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        logger.warning("auto_recovery_config_invalid", name=name, value=raw, default=default)
        return default
    if value < minimum:
        logger.warning("auto_recovery_config_below_minimum", name=name, value=value, minimum=minimum)
        return minimum
    return value


@dataclass(frozen=True, slots=True)
class AutoRecoveryConfig:
    """Timing of one recovery attempt and of the retries, in integer milliseconds.

    query_timeout_ms must outlast the slowest broker read it waits for. Shioaji's ``list_open_orders``
    refreshes the futopt and the stock account one after the other, up to 10 s each, so 15 s gave up on
    answers that were on their way: on 2026-12-21 the simulation server took about 15.5 s per listing and
    every boot-recovery attempt failed, holding HALT for hours.
    """

    quiescence_window_ms: int = 2000
    poll_interval_ms: int = 1000
    max_wait_ms: int = 30000
    backoff_initial_ms: int = 1000
    backoff_max_ms: int = 60000
    query_timeout_ms: int = 25000

    @classmethod
    def from_env(cls) -> AutoRecoveryConfig:
        """Read ``HFT_AUTO_RECOVERY_*``; the poll interval never exceeds the window."""
        window = _env_ms("HFT_AUTO_RECOVERY_QUIESCENCE_MS", 2000, 100)
        poll = min(_env_ms("HFT_AUTO_RECOVERY_POLL_MS", 1000, 10), window)
        max_wait = max(_env_ms("HFT_AUTO_RECOVERY_MAX_WAIT_MS", 30000, 1000), window * 2)
        backoff_max = _env_ms("HFT_AUTO_RECOVERY_BACKOFF_MAX_MS", 60000, 1000)
        timeout = _env_ms("HFT_AUTO_RECOVERY_QUERY_TIMEOUT_MS", 25000, 1000)
        return cls(
            quiescence_window_ms=window,
            poll_interval_ms=poll,
            max_wait_ms=max_wait,
            backoff_max_ms=backoff_max,
            query_timeout_ms=timeout,
        )


@dataclass(frozen=True, slots=True)
class BrokerSnapshot:
    """One broker reading: working-order identities and net position per symbol, sorted."""

    open_orders: tuple[str, ...]
    positions: tuple[tuple[str, int], ...]
    taken_ns: int

    def same_book(self, other: BrokerSnapshot) -> bool:
        """Identical working orders and positions; the read time is not compared."""
        return self.open_orders == other.open_orders and self.positions == other.positions

    def position_map(self) -> dict[str, int]:
        """Positions as ``{symbol: net_qty}`` without flat symbols."""
        return {sym: qty for sym, qty in self.positions if qty != 0}


@dataclass(slots=True)
class AttemptResult:
    """Outcome of one ``run_attempt``."""

    armed: bool
    result: str
    cancels_issued: int = 0
    detail: str = ""
    corrections: list[dict[str, Any]] = field(default_factory=list)
    snapshot: BrokerSnapshot | None = None


class _BrokerQueryError(RuntimeError):
    """A broker read that cannot be trusted as a snapshot."""


def _get_or_create(kind: type, name: str, doc: str, labelnames: tuple[str, ...] = ()) -> Any:
    """Return the collector registered as *name*, registering it when absent.

    Created on first use after ``MetricsRegistry`` has started, not at import:
    its start-up sweep unregisters every custom collector that already exists,
    and a module-level collector would never reach ``/metrics``.
    """
    existing = REGISTRY._names_to_collectors.get(name)
    if existing is not None:
        return existing
    return kind(name, doc, labelnames) if labelnames else kind(name, doc)


class AutoRecoveryMetrics:
    """The alert surface of automatic restart recovery; every labelled child is born at 0."""

    __slots__ = ("state", "boot_hold", "consecutive_failures", "attempts", "cancels", "last_cancels", "repaired")

    def __init__(self) -> None:
        self.state = _get_or_create(
            Gauge,
            "auto_recovery_state",
            "Automatic restart recovery (0=not_run, 1=recovering, 2=armed, 3=retrying after a failure)",
        )
        self.boot_hold = _get_or_create(
            Gauge, "auto_recovery_boot_hold", "1 while the boot HALT hold blocks new orders after a restart"
        )
        self.consecutive_failures = _get_or_create(
            Gauge, "auto_recovery_consecutive_failures", "Failed recovery attempts since the last success"
        )
        self.attempts = _get_or_create(Counter, "auto_recovery_attempts", "Recovery attempts by result", ("result",))
        self.cancels = _get_or_create(
            Counter, "auto_recovery_cancels", "Cancels issued for working orders found at restart"
        )
        self.last_cancels = _get_or_create(
            Gauge, "auto_recovery_last_attempt_cancels", "Cancels issued by the most recent attempt"
        )
        self.repaired = _get_or_create(
            Counter, "auto_recovery_repaired_fills", "Lost fills applied from the broker's deal records at restart"
        )
        for result in RESULTS:
            self.attempts.labels(result=result)


def _field(holder: Any, name: str) -> Any:
    if holder is None:
        return None
    return holder.get(name) if isinstance(holder, dict) else getattr(holder, name, None)


def _text(value: Any) -> str | None:
    """A log-safe text form of an SDK value: enum members by their value, anything else by str()."""
    if value is None:
        return None
    raw = getattr(value, "value", value)
    return str(raw)


def describe_working_order(trade: Any) -> dict[str, Any]:
    """What a broker working order (or a cancel's returned trade) says about itself, for the recovery log.

    2026-12-21: boot recovery cancelled the same three sim orders every round and still listed them as
    open, and nothing logged which orders they were or what each cancel returned. Every field is read
    defensively, as text, because the shape is the broker SDK's.
    """
    order = _field(trade, "order")
    status = _field(trade, "status")
    contract = _field(trade, "contract")
    return {
        "order": _order_identity(trade),
        "ordno": _text(_field(order, "ordno")),
        "seqno": _text(_field(order, "seqno")),
        "code": _text(_field(contract, "code")),
        "action": _text(_field(order, "action")),
        "price": _text(_field(order, "price")),
        "quantity": _text(_field(order, "quantity")),
        "status": _text(_field(status, "status")),
        "status_code": _text(_field(status, "status_code")),
        "msg": _text(_field(status, "msg")),
        "order_datetime": _text(_field(status, "order_datetime")),
        "cancel_quantity": _text(_field(status, "cancel_quantity")),
    }


def _order_identity(trade: Any) -> str:
    """A stable text identity for a broker working order, for snapshot equality and logs."""
    order = getattr(trade, "order", None)
    status = getattr(trade, "status", None)
    for holder, attr in (
        (order, "id"),
        (order, "seqno"),
        (order, "ordno"),
        (status, "id"),
        (trade, "order_no"),
        (trade, "seq_no"),
        (trade, "order_id"),
    ):
        value = getattr(holder, attr, None) if holder is not None else None
        if isinstance(value, (str, int)) and str(value):
            return f"{attr}:{value}"
    return f"obj:{type(trade).__name__}:{id(trade)}"


def broker_session_is_mock(client: Any) -> bool:
    """True when the client has no SDK session that could hold an order.

    The Shioaji facade and the role-guarded no-op client both expose ``api``
    and return ``[]`` from ``list_open_orders`` while it is ``None``. An
    explicit ``is_mock`` attribute set to True counts too.
    """
    if getattr(client, "is_mock", False) is True:
        return True
    try:
        has_api = hasattr(client, "api")
        return has_api and client.api is None
    except Exception:
        return True


def _log_escalation_end(task: asyncio.Task[AttemptResult]) -> None:
    """Surface an escalation task that ended by an exception; ``run`` itself never raises one."""
    if task.cancelled():
        logger.warning("auto_recovery_escalation_cancelled")
        return
    exc = task.exception()
    if exc is not None:
        logger.critical("auto_recovery_escalation_crashed", error=repr(exc))


class AutoRecoveryCoordinator:
    """Drives one boot from HALT to armed, or keeps HALT and retries."""

    def __init__(
        self,
        client: Any,
        position_store: Any,
        storm_guard: Any,
        *,
        order_mode: str,
        account_id: str,
        config: AutoRecoveryConfig | None = None,
        exec_backlog: Callable[[], int] | None = None,
        strategies: Callable[[], Iterable[Any]] | None = None,
        on_armed: Callable[[], None] | None = None,
        repair: ProvenRepair | None = None,
        sleep: Callable[[float], Any] = asyncio.sleep,
        clock_ns: Callable[[], int] = time.monotonic_ns,
        run_blocking: Callable[..., Any] = asyncio.to_thread,
    ) -> None:
        self._client = client
        self._store = position_store
        self._guard = storm_guard
        self._order_mode = (order_mode or "").strip().lower()
        self._account_id = account_id or ""
        self.config = config or AutoRecoveryConfig()
        self._exec_backlog = exec_backlog
        self._strategies = strategies
        self._on_armed = on_armed
        self._repair = repair
        self._book_read_ns = 0
        self._hotpath: Any = None
        self._sleep = sleep
        self._clock_ns = clock_ns
        self._run_blocking = run_blocking
        self.metrics = AutoRecoveryMetrics()
        self.attempts = 0
        self.consecutive_failures = 0
        self.armed = False
        self._conflicts = 0
        self.first_verdict_pending = True
        self._stopped = False
        self._running = False
        self._escalation_task: asyncio.Task[AttemptResult] | None = None

    @property
    def positions_comparable(self) -> bool:
        """False under a paper order path, where account positions cannot confirm the platform's."""
        return self._order_mode not in _NON_COMPARABLE_ORDER_MODES

    def engage(self, reason: str = BOOT_HALT_REASON) -> None:
        """Boot into HALT under the boot-recovery hold, before any order service starts."""
        if self._hotpath is not None:
            self._hotpath.disarm()
        self._guard.engage_boot_recovery_halt(reason)
        self.metrics.boot_hold.set(1)
        self.metrics.state.set(STATE_RECOVERING)
        logger.warning(
            "auto_recovery_boot_halt_engaged",
            order_mode=self._order_mode,
            quiescence_window_ms=self.config.quiescence_window_ms,
        )

    def stop(self) -> None:
        """Ask ``run`` to stop retrying and cancel an escalation task still running; the hold is left as it is."""
        if self._hotpath is not None:
            self._hotpath.disarm()
        self._stopped = True
        task = self._escalation_task
        if task is not None and not task.done():
            task.cancel()

    def escalate(self, reason: str) -> bool:
        """Re-enter recovery on a running system: HALT, cancel every working order, rearm once the books agree.

        For a condition the order path cannot settle itself (a reservation held on a terminal the
        broker never identified). The same sequence a boot runs: ``engage`` (HALT under the
        boot-recovery hold), then ``run`` as a task, which arms only after the broker book is empty and
        quiescent and the store matches it. True when a recovery is running, started now or already in
        flight; False when there is no running event loop to host it, in which case nothing changed.
        """
        if self._stopped:
            return False
        if self._running or self._boot_run_pending():
            return True
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        self._running = True
        self.armed = False
        self._repair = None
        self.consecutive_failures = 0
        self.engage(reason)
        task = loop.create_task(self.run(), name="auto_recovery_escalation")
        task.add_done_callback(_log_escalation_end)
        self._escalation_task = task
        return True

    def _boot_run_pending(self) -> bool:
        """True between ``engage`` at boot and the boot ``run`` arming: that run will cancel and rearm."""
        return not self.armed and getattr(self._guard, "boot_recovery_hold", False) is True

    async def run(self) -> AttemptResult:
        """Attempt until armed or stopped, backing off exponentially between failures."""
        last = AttemptResult(armed=False, result=RESULT_INTERNAL_ERROR, detail="not_started")
        self._running = True
        try:
            while not self._stopped:
                try:
                    last = await self.run_attempt()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.exception("auto_recovery_attempt_crashed")
                    last = self._fail(RESULT_INTERNAL_ERROR, repr(exc), 0)
                if last.armed:
                    return last
                await self._sleep(self.backoff_ms(self.consecutive_failures) / 1000)
            return last
        finally:
            self._running = False

    def backoff_ms(self, failures: int) -> int:
        """Delay in milliseconds before the next attempt after *failures* consecutive failures."""
        cfg = self.config
        exponent = max(0, min(failures - 1, 16))
        return min(cfg.backoff_max_ms, cfg.backoff_initial_ms * (2**exponent))

    async def run_attempt(self) -> AttemptResult:
        """One full pass; arms only when every check passes, otherwise keeps HALT."""
        if self._stopped:
            return self._fail(RESULT_INTERNAL_ERROR, "recovery stopped", 0)
        self.attempts += 1
        self.metrics.state.set(STATE_RECOVERING)
        if self._order_mode == "live" and broker_session_is_mock(self._client):
            return self._fail(RESULT_MOCK_IN_LIVE, "no broker SDK session under HFT_ORDER_MODE=live", 0)
        lister = self._open_order_lister()
        if lister is None:
            return self._fail(RESULT_OPEN_ORDERS_UNSUPPORTED, type(self._client).__name__, 0)
        try:
            working = require_open_orders(await self._call(lister))
        except Exception as exc:
            return self._fail(RESULT_BROKER_QUERY_FAILED, f"list_open_orders: {exc!r}", 0)

        cancels = await self._cancel_all(working)

        try:
            final = await self._await_quiescence(lister)
        except _BrokerQueryError as exc:
            return self._fail(RESULT_BROKER_QUERY_FAILED, str(exc), cancels)
        except TimeoutError as exc:
            return self._fail(RESULT_NOT_QUIESCENT, str(exc), cancels)

        if self._backlog() > 0:
            return self._fail(RESULT_EXEC_BACKLOG, f"raw_exec backlog {self._backlog()}", cancels)
        if self.positions_comparable and self.local_position_map() != final.position_map():
            self._guard.set_position_conflict("boot", True)
            unproven = await self._repair_from_deals(final)
            compared = self._store.fill_generation
            refused = await self._refuse_unapproved_conflict(final, unproven) if unproven else ""
            if refused:
                return self._fail(RESULT_POSITION_CONFLICT, refused, cancels)
            if self._store.fill_generation != compared:
                return self._fail(RESULT_FILL_DURING_SEED, "a fill was applied before seeding", cancels)
        self._conflicts = 0
        generation = self._store.fill_generation
        corrections = self.seed_store(final) if self.positions_comparable else []
        if self._store.fill_generation != generation:
            return self._fail(RESULT_FILL_DURING_SEED, "a fill was applied while seeding", cancels, corrections)

        await self._sleep(self.config.quiescence_window_ms / 1000)
        try:
            confirm = await self._snapshot(lister)
        except _BrokerQueryError as exc:
            return self._fail(RESULT_BROKER_QUERY_FAILED, str(exc), cancels, corrections)
        mismatch = self._verify(final, confirm, generation)
        if mismatch:
            return self._fail(RESULT_VERIFY_MISMATCH, mismatch, cancels, corrections)

        return await self._prepare_and_arm(lister, confirm, generation, cancels, corrections)

    async def _repair_from_deals(self, final: BrokerSnapshot) -> str:
        """Empty when the broker's deals proved the difference and it is gone, else why not.

        Boot only: a running system that re-enters recovery did not lose its memory, so a
        difference there is not a crash's.
        """
        if self._repair is None:
            return "no deal evidence is available"
        try:
            fills = await self._repair.apply(
                final.position_map(),
                query=self._query,
                run_blocking=self._run_blocking,
                timeout_s=max(1, self.config.query_timeout_ms // 1000),
            )
        except (RuntimeError, OSError) as exc:
            logger.warning("auto_recovery_difference_not_proven", reason=str(exc) or repr(exc))
            return str(exc) or repr(exc)
        self.metrics.repaired.inc(len(fills))
        logger.warning(
            "auto_recovery_lost_fills_applied",
            fills=[{"symbol": f.symbol, "side": f.side.name, "qty": f.qty, "strategy": f.strategy_id} for f in fills],
        )
        return "" if self.local_position_map() == final.position_map() else "the book still differs after the repair"

    async def _refuse_unapproved_conflict(self, final: BrokerSnapshot, unproven: str) -> str:
        """Empty when an operator approved replacing the platform's positions, else why not.

        Both books go to the audit file before the store changes, because the store is
        the only place the platform's own record of them lives.
        """
        broker = final.position_map()
        local = [
            {"symbol": p.symbol, "strategy_id": str(p.strategy_id or ""), "net_qty": int(p.net_qty)}
            for entries in self._local_by_symbol().values()
            for p in entries
        ]
        platform = self.local_position_map()
        books = [
            {"symbol": s, "local": platform.get(s, 0), "broker": broker.get(s, 0)}
            for s in sorted(set(platform) | set(broker))
            if platform.get(s, 0) != broker.get(s, 0)
        ]
        try:
            approved = await self._run_blocking(lambda: record_approved_adoption(books, local))
        except (OSError, RuntimeError) as exc:
            return f"adoption could not be audited: {exc!r}"
        if approved:
            return ""
        self._conflicts += 1
        if self._conflicts >= CONFLICT_ATTEMPTS:
            try:
                await self._run_blocking(lambda: latch_position_conflict(books, local))
            except (OSError, RuntimeError) as exc:
                logger.error("auto_recovery_conflict_latch_failed", error=repr(exc))
        return f"platform and broker positions differ: {books}; not proven by deals: {unproven}"

    async def _prepare_and_arm(
        self,
        lister: Callable[[], Any],
        confirmed: BrokerSnapshot,
        generation: int,
        cancels: int,
        corrections: list[dict[str, Any]],
    ) -> AttemptResult:
        """Recheck the confirmed book after any asynchronous strategy preparation."""
        latest = confirmed
        try:
            self.seed_strategies(confirmed)
        except Exception as exc:
            return self._fail(RESULT_STRATEGY_SEED_FAILED, repr(exc), cancels, corrections)

        if self._hotpath is not None:
            if await self._hotpath.prepare_recovery() is not True:
                return self._fail(RESULT_INTERNAL_ERROR, "hotpath_reseed_failed", cancels, corrections)
            if self._stopped:
                return self._fail(RESULT_INTERNAL_ERROR, "recovery stopped", cancels, corrections)
            try:
                latest = await self._snapshot(lister)
            except _BrokerQueryError as exc:
                return self._fail(RESULT_BROKER_QUERY_FAILED, str(exc), cancels, corrections)

        mismatch = self._verify(confirmed, latest, generation)
        if mismatch:
            return self._fail(RESULT_VERIFY_MISMATCH, mismatch, cancels, corrections)
        return self._arm(cancels, corrections, latest)

    def _open_order_lister(self) -> Callable[[], Any] | None:
        """The client's ``list_open_orders`` when its class defines one, else None."""
        if not callable(getattr(type(self._client), "list_open_orders", None)):
            return None
        fn = getattr(self._client, "list_open_orders", None)
        return fn if callable(fn) else None

    async def _call(self, fn: Callable[..., Any], *args: Any) -> Any:
        return await asyncio.wait_for(self._run_blocking(fn, *args), timeout=self.config.query_timeout_ms / 1000)

    async def _cancel_all(self, working: list[Any]) -> int:
        """Issue exactly one cancel per working order; failures are logged, the polling decides."""
        issued = 0
        if working:
            logger.warning("auto_recovery_working_orders", orders=[describe_working_order(t) for t in working])
        for trade in working:
            issued += 1
            try:
                returned = await self._call(self._client.cancel_order, trade)
            except Exception as exc:
                logger.warning("auto_recovery_cancel_failed", order=_order_identity(trade), error=repr(exc))
                continue
            logger.warning(
                "auto_recovery_cancel_returned",
                order=_order_identity(trade),
                returned=describe_working_order(returned) if returned is not None else None,
            )
        self.metrics.cancels.inc(issued)
        self.metrics.last_cancels.set(issued)
        if issued:
            logger.warning("auto_recovery_cancelled_working_orders", count=issued)
        return issued

    async def _query(self, fn: Callable[[], Any]) -> Any:
        """One broker read; every failure is ``_BrokerQueryError``, never an empty answer."""
        try:
            return await self._call(fn)
        except Exception as exc:
            raise _BrokerQueryError(f"broker snapshot failed: {exc!r}") from exc

    async def _snapshot(self, lister: Callable[[], Any]) -> BrokerSnapshot:
        read_ns = timebase.now_ns()
        orders = await self._query(lambda: require_open_orders(lister()))
        raw_positions = await self._query(self._client.get_positions)
        if raw_positions is None or _extract_positions_error(self._client):
            raise _BrokerQueryError("broker position snapshot unavailable or incomplete")
        try:
            broker_map = ReconciliationService._build_broker_map(raw_positions)
        except (TypeError, ValueError, OverflowError) as exc:
            raise _BrokerQueryError("malformed broker positions") from exc
        self._book_read_ns = read_ns
        return BrokerSnapshot(
            open_orders=tuple(sorted(_order_identity(t) for t in orders)),
            positions=tuple(sorted((sym, int(qty)) for sym, qty in broker_map.items() if int(qty) != 0)),
            taken_ns=self._clock_ns(),
        )

    async def _await_quiescence(self, lister: Callable[[], Any]) -> BrokerSnapshot:
        """Return the later of two identical, order-free snapshots at least one window apart."""
        cfg = self.config
        window_ns = cfg.quiescence_window_ms * 1_000_000
        deadline_ns = self._clock_ns() + cfg.max_wait_ms * 1_000_000
        anchor = await self._snapshot(lister)
        while True:
            if self._clock_ns() >= deadline_ns:
                logger.warning("auto_recovery_still_open_orders", orders=list(anchor.open_orders))
                raise TimeoutError(f"no quiet book within {cfg.max_wait_ms}ms; open_orders={len(anchor.open_orders)}")
            await self._sleep(cfg.poll_interval_ms / 1000)
            current = await self._snapshot(lister)
            if current.open_orders or not current.same_book(anchor):
                anchor = current
                continue
            if current.taken_ns - anchor.taken_ns >= window_ns:
                return current

    def _backlog(self) -> int:
        if self._exec_backlog is None:
            return 0
        try:
            backlog = self._exec_backlog()
            return backlog if type(backlog) is int and backlog >= 0 else 1
        except Exception:
            return 1

    def _local_by_symbol(self) -> dict[str, list[Any]]:
        out: dict[str, list[Any]] = {}
        for pos in self._store.snapshot_open_positions().values():
            if int(pos.net_qty) != 0:
                out.setdefault(pos.symbol, []).append(pos)
        return out

    def local_position_map(self) -> dict[str, int]:
        """Store net quantity per symbol, recovered lots included, flat symbols dropped."""
        totals = {sym: sum(int(p.net_qty) for p in entries) for sym, entries in self._local_by_symbol().items()}
        return {sym: qty for sym, qty in totals.items() if qty != 0}

    def bind_account(self, account_id: str) -> None:
        """Name the account the login gave; the coordinator is built before the broker login."""
        self._account_id = account_id

    def seed_store(self, snapshot: BrokerSnapshot) -> list[dict[str, Any]]:
        """Make the store hold exactly the broker's net quantity for every symbol.

        Symbols that already agree are left untouched, attribution included. A
        disagreeing symbol is cleared (realized PnL banked by
        ``clear_symbol_positions``) and reloaded as one recovered lot: owned by
        the single strategy that held it, else by ``MANUAL``. Its cost basis
        survives only for a same-side lot that did not grow; otherwise it is the
        ``-1`` unknown-basis sentinel.
        """
        broker = snapshot.position_map()
        local = self._local_by_symbol()
        corrections: list[dict[str, Any]] = []
        for symbol in sorted(set(broker) | set(local)):
            entries = local.get(symbol, [])
            local_qty = sum(int(p.net_qty) for p in entries)
            broker_qty = broker.get(symbol, 0)
            if local_qty == broker_qty:
                continue
            owners = {str(p.strategy_id or "") for p in entries}
            owner = next(iter(owners)) if len(owners) == 1 else ""
            if owner in ("", MANUAL_STRATEGY_ID):
                owner = MANUAL_STRATEGY_ID
            account = next((str(p.account_id) for p in entries if p.account_id), self._account_id)
            same_side = (local_qty > 0 and broker_qty > 0) or (local_qty < 0 and broker_qty < 0)
            avg = -1
            if same_side and abs(broker_qty) <= abs(local_qty) and len(entries) == 1:
                avg = int(entries[0].avg_price_scaled) if int(entries[0].avg_price_scaled) >= 0 else -1
            fees = sum(int(p.fees_scaled or 0) for p in entries)
            self._store.clear_symbol_positions(symbol)
            if broker_qty != 0:
                with self._store._fill_lock:
                    self._store.load_recovery(
                        account_id=account,
                        symbol=symbol,
                        net_qty=broker_qty,
                        avg_price_scaled=avg,
                        realized_pnl_scaled=0,
                        fees_scaled=fees,
                        strategy_id=owner,
                    )
            corrections.append(
                {"symbol": symbol, "local_qty": local_qty, "broker_qty": broker_qty, "owner": owner, "avg": avg}
            )
        if corrections:
            logger.warning("auto_recovery_store_seeded_from_broker", corrections=corrections)
        return corrections

    def _verify(self, final: BrokerSnapshot, confirm: BrokerSnapshot, generation: int) -> str:
        """Empty when every arming condition holds, else the first one that failed."""
        if self._stopped:
            return "recovery stopped"
        if confirm.open_orders:
            return f"working orders reappeared: {len(confirm.open_orders)}"
        if not confirm.same_book(final):
            return "broker book changed after quiescence"
        if self._backlog() > 0:
            return "raw_exec backlog after seeding"
        if self._store.fill_generation != generation:
            return "a fill was applied after seeding"
        if self.positions_comparable and self.local_position_map() != confirm.position_map():
            return "store does not match broker after seeding"
        return ""

    def seed_strategies(self, snapshot: BrokerSnapshot) -> int:
        """Hand each strategy that exposes ``seed_local_pos`` its own non-zero store position.

        Symbols come from the broker snapshot and the store; quantities are the
        store's per-strategy view, so a MANUAL-owned lot is not attributed to
        any strategy. Returns the number of strategies seeded.
        """
        if self._strategies is None:
            return 0
        symbols = set(snapshot.position_map()) | set(self.local_position_map())
        seeded = 0
        for strategy in self._strategies():
            seed = getattr(strategy, "seed_local_pos", None)
            strategy_id = getattr(strategy, "strategy_id", None)
            if not callable(seed) or not strategy_id:
                continue
            own = {sym: self._store.net_qty_for_symbol(sym, strategy_id) for sym in sorted(symbols)}
            own = {sym: qty for sym, qty in own.items() if qty != 0}
            if own:
                seed(own)
                seeded += 1
        return seeded

    def _fail(
        self,
        result: str,
        detail: str,
        cancels: int,
        corrections: list[dict[str, Any]] | None = None,
    ) -> AttemptResult:
        """Keep HALT and back off.

        Boot recovery has judged the books once a conflict stood ``CONFLICT_ATTEMPTS``
        times. ``VERDICT_FAILURES`` failures of any kind, about five minutes, end the wait
        too, so that a broker that never answers cannot keep the periodic check from latching.
        """
        self.consecutive_failures += 1
        if self._conflicts >= CONFLICT_ATTEMPTS or self.consecutive_failures >= VERDICT_FAILURES:
            self.first_verdict_pending = False
        self.metrics.attempts.labels(result=result).inc()
        self.metrics.state.set(STATE_RETRYING)
        self.metrics.consecutive_failures.set(self.consecutive_failures)
        logger.error(
            "auto_recovery_attempt_failed_halt_kept",
            result=result,
            detail=detail,
            attempt=self.attempts,
            consecutive_failures=self.consecutive_failures,
            next_retry_ms=self.backoff_ms(self.consecutive_failures),
        )
        return AttemptResult(
            armed=False, result=result, cancels_issued=cancels, detail=detail, corrections=list(corrections or [])
        )

    def _arm(self, cancels: int, corrections: list[dict[str, Any]], snapshot: BrokerSnapshot) -> AttemptResult:
        """Arm the kernel and record the arm under the hot path's arming lock.

        A disarm takes the same lock, so it lands either before the arm, which is then
        refused as superseded, or after ``armed`` is recorded, which it then clears.
        """
        if self._hotpath is not None:
            from hft_platform.hotpath.control import arm_trading

            state = self._hotpath.arm_state()
            if not isinstance(state, tuple) or len(state) != 4 or state[1] is not True or state[2] is not True:
                return self._fail(RESULT_INTERNAL_ERROR, "hotpath_waiting_for_lockstep_and_publish", cancels)
            with self._hotpath.arming_lock:
                if (
                    type(state[3]) is not int
                    or type(self._hotpath.arm_generation) is not int
                    or self._hotpath.arm_generation != state[3]
                    or self._hotpath._mismatch_pending is not False
                ):
                    return self._fail(RESULT_INTERNAL_ERROR, "hotpath_arm_superseded", cancels)
                mode = self._hotpath.mode
                if mode not in ("shadow", "enforce"):
                    return self._fail(RESULT_INTERNAL_ERROR, "hotpath_unknown_mode", cancels)
                if (
                    mode == "enforce"
                    and arm_trading(state[0], reconciled=True, ledger_enforce=True, fresh_publish=state[1]) is not True
                ):
                    return self._fail(RESULT_INTERNAL_ERROR, "hotpath_arm_refused", cancels)
                self._guard.release_boot_recovery_hold()
                self.armed = True
        else:
            self._guard.release_boot_recovery_hold()
            self.armed = True
        self._guard.set_position_conflict("boot", False)
        self.first_verdict_pending = False
        if self.positions_comparable:
            self._store.begin_applied_fill_log(self._book_read_ns)
        self.consecutive_failures = 0
        self.metrics.attempts.labels(result=RESULT_ARMED).inc()
        self.metrics.boot_hold.set(0)
        self.metrics.consecutive_failures.set(0)
        self.metrics.state.set(STATE_ARMED)
        logger.warning(
            "auto_recovery_armed",
            attempt=self.attempts,
            cancels_issued=cancels,
            corrections=len(corrections),
            broker_position_count=len(snapshot.positions),
            positions_comparable=self.positions_comparable,
        )
        if self._on_armed is not None:
            try:
                self._on_armed()
            except Exception:
                logger.exception("auto_recovery_on_armed_failed")
        return AttemptResult(
            armed=True, result=RESULT_ARMED, cancels_issued=cancels, corrections=corrections, snapshot=snapshot
        )
