import asyncio
import collections
import dataclasses
import os
import tempfile
import threading
import time
from collections.abc import Awaitable, Callable, Iterable
from datetime import datetime as _datetime
from datetime import timezone as _timezone
from functools import partial, wraps
from typing import Any, Dict, NamedTuple, TypeAlias, TypeGuard, cast
from zoneinfo import ZoneInfo

import yaml
from structlog import get_logger

from hft_platform.contracts.constants import KERNEL_IDEMPOTENCY_KEY_PREFIX, is_platform_exit_identity
from hft_platform.contracts.execution import require_open_orders
from hft_platform.contracts.strategy import (
    TIF,
    IntentType,
    OrderCommand,
    OrderIntent,
    Side,
    StormGuardState,
    typed_intent_side,
    typed_intent_symbol,
    typed_intent_type,
)
from hft_platform.core import timebase
from hft_platform.core.background_tasks import spawn_retained
from hft_platform.core.order_ids import OrderIdResolver
from hft_platform.core.pricing import PriceCodec, SymbolMetadataPriceScaleProvider
from hft_platform.core.rate_limiter import PerSymbolRateLimiter, PerSymbolRateResult, RateLimiter
from hft_platform.feed_adapter.normalizer import SymbolMetadata
from hft_platform.feed_adapter.protocol import BrokerOrderCodec
from hft_platform.gateway.dedup import IdempotencyStore, RefusalReleaseLedger
from hft_platform.gateway.exposure import ExposureKey, order_key_for
from hft_platform.observability.latency import LatencyRecorder
from hft_platform.observability.metrics import MetricsRegistry
from hft_platform.ops.platform_degrade import get_shared_platform_degrade_controller
from hft_platform.order.broker_stall import BrokerStallTracker
from hft_platform.order.broker_worker import (
    DEFAULT_CLOSE_TIMEOUT_NS,
    DEFAULT_MAX_SAFETY,
    BrokerCallPool,
    BrokerPoolRefused,
    CloseReport,
)
from hft_platform.order.circuit_breaker import CircuitBreaker, StrategyCircuitBreakerManager
from hft_platform.order.deadletter import DeadLetterQueue, RejectionReason, get_dlq
from hft_platform.order.dispatch_outcome import DispatchOutcome
from hft_platform.order.order_token import OrderTokenAllocator, epoch_path_for
from hft_platform.order.shadow import ShadowOrderSink
from hft_platform.order.shadow_writer import ShadowOrderWriter
from hft_platform.utils import jsonfast

logger = get_logger("order_adapter")

_PENDING_SENTINEL = object()
# ``HFT_ORDER_MODE`` values that may send through a real broker session.
# ``real`` is bootstrap's alias for ``live``; listed so an unnormalized value
# is not mistaken for sim.
_ORDER_MODES_LIVE = frozenset({"live", "real"})
# TTL-expired phantoms remembered so a very late fill can still be claimed.
_EXPIRED_PHANTOM_MAX = 64
_EXPIRED_PHANTOM_RETENTION_S = 4 * 3600.0
_TERMINAL_BEFORE_REGISTERED = object()
_GUARD_TIMEOUT = object()
_ADMISSION_REFUSED = object()
# ``_call_api`` result for a ``cancel_order`` whose wrapper timed out. Distinct from
# ``None`` (a failure that is known to have failed): the first attempt may still be
# running in the SDK thread, so the cancel may well have landed.
_CANCEL_TIMED_OUT = object()
# ``_match_open_order``: more than one broker order fits a phantom; hold its slot.
_AMBIGUOUS_MATCH = object()
# Re-cancels a stale live order gets while the broker still lists it open; past
# this it is held like a failed lookup and released at the max hold.
_STALE_RECANCEL_CAP = 3
_UNKNOWN_TERMINAL_GRACE_NS = 5_000_000_000
_UNREADABLE_QTY = 1 << 31
_UNKNOWN_EMPTY_ID_MAX_LISTINGS = 3
# Keys whose claim left the expired-claim ledger unsettled (evicted, aged out). A
# Trade that still comes for one is cancelled and its order marked finished, so
# its terminal cannot free the strategy's slot a second time.
_FORGOTTEN_CLAIM_MAX = 1024
# Shioaji ``OrderStatus.order_datetime`` is an Asia/Taipei wall time. On live
# 1.7.11 payloads it is AWARE (+08:00; THESHOW engine logs, 2026-11-12); a naive
# value is still read as Taipei. Pinned by test_phantom_claim_identity.py.
_TZ_TAIPEI = ZoneInfo("Asia/Taipei")
_EPOCH_UTC = _datetime(1970, 1, 1, tzinfo=_timezone.utc)


class _CancelWatch(NamedTuple):
    """A cancel the broker call accepted, whose effect has not been seen yet."""

    at: float  # precision-time: monotonic stamp of the dispatch (or of the retry)
    intent: OrderIntent
    cmd_id: int
    attempts: int  # 0 = first cancel only, 1 = retried once
    confirm_s: float | None = None  # precision-time: None uses the global window


def _phantom_side(side: Any) -> int:
    """int(Side) for a phantom record; -1 (unknown, matches either side) when the
    side is missing or malformed. Registration runs after phantom-pending feedback
    was sent and must never raise, or the worker drops the rest of its batch."""
    try:
        return int(side)
    except (TypeError, ValueError):
        return -1


def _unknown_hold_state(owner: Any) -> tuple[dict[int, int], set[int]]:
    """Lazy accessor for the id-less UNKNOWN hold counters (an adapter built with ``__new__`` has none)."""
    listings = getattr(owner, "_unknown_empty_id_listings", None)
    if listings is None:
        listings = {}
        owner._unknown_empty_id_listings = listings
    escalated = getattr(owner, "_unknown_escalated", None)
    if escalated is None:
        escalated = set()
        owner._unknown_escalated = escalated
    return listings, escalated


class _UnprovenOrder(NamedTuple):
    """An order dropped from ``live_orders`` at a reconnect without proof that it ended.

    ``since`` is the monotonic time it was dropped, or last seen in a broker listing.
    """

    intent: OrderIntent
    side: Side
    trade: Any
    since: float  # precision-ok: monotonic seconds, not a price


class _PhantomClaim(NamedTuple):
    """A fill given to a phantom by symbol and side, not yet tied to it by identity.

    A phantom has no broker ids, so the claim is tentative until the phantom's own
    Trade arrives: its ids must contain ``ordno`` (THESHOW 2026-11-12 03:34Z: 6816
    claimed a fill its Trade, stamped 8 s later, could not have made).
    """

    ordno: str  # the fill's broker order number; "" when the deal carried none
    qty: int
    fill_ts_ns: int  # the fill's match time, epoch ns; 0 when unknown
    claimed_at: float  # precision-ok: monotonic seconds, not a price


class _StaleVerify(NamedTuple):
    """A stale live order held while the broker is asked whether it still works."""

    since: float  # precision-ok: monotonic seconds, not a price
    recancels: int  # re-cancels sent because the broker listed it open


class _PhantomEntry(NamedTuple):
    """M4: per-occurrence phantom record. Multiple entries can share the
    same ``(strategy_id, intent_id)`` key when an intent_id is reused in
    the same process — each ``_PhantomEntry`` carries its own
    ``created_ns`` (from ``timebase.now_ns()``) so resolution and
    cleanup operate on the specific occurrence rather than overwriting
    or losing the prior entry.
    """

    monotonic_ts: float
    symbol: str
    created_ns: int
    intent: OrderIntent
    # Side actually placed at the broker (int(Side)); -1 = unknown, matches either
    # side. A FORCE_FLAT places on the closing side derived from the position, not
    # ``intent.side``; legacy-materialised records carry a placeholder intent.
    side: int = -1
    # A fill claimed by symbol+side, kept with the record until the phantom's
    # Trade confirms or refutes it (``_bind_late_trade``). None = unclaimed.
    claim: _PhantomClaim | None = None


# Operations that mutate broker state and must not be retried if the
# timed-out attempt might still succeed in the thread pool.
_MUTATING_OPS: frozenset[str] = frozenset({"place_order", "update_order"})
# Canonical (pre-encode) vocabulary for the market-order check. The check reads these, not
# the broker-encoded values: the Fubon codec returns SDK enums that never equal "MKT"/"ROD".
_MARKET_PRICE_TYPES: frozenset[str] = frozenset({"MKT", "MKP"})
_ROD_TIFS: frozenset[TIF] = frozenset({TIF.LIMIT, TIF.ROD})
# Ops whose duration is a broker round-trip worth reporting to StormGuard's
# ``order_rtt`` input. Cancel is included even though it is not "mutating" in
# the duplicate-order sense: a broker that stops answering cancels is exactly
# the condition the breaker exists for.
_ORDER_RTT_OPS: frozenset[str] = frozenset({"place_order", "cancel_order", "update_order"})
_BROKER_SAFETY_INTENTS: frozenset[IntentType] = frozenset({IntentType.CANCEL, IntentType.FORCE_FLAT})
_BROKER_POOL_REFUSAL_REASONS: tuple[str, ...] = (
    "broker_worker_saturated",
    "broker_worker_closed",
    "broker_worker_unavailable",
)
_DEFERRED_LOG_CAP = 256
# Commands that reduce risk and so outlive their ``deadline_ns``. A NEW or AMEND
# carries a price that goes stale; a CANCEL does not -- a late one is still the
# right command, and a target that already ended is answered by
# ``cancel_already_terminal``. Dropping one leaves the order live at the broker
# with nothing left that will cancel it (THESHOW 2026-10-05: six SELLs).
_DEADLINE_EXEMPT_INTENTS: frozenset[IntentType] = frozenset({IntentType.CANCEL, IntentType.FORCE_FLAT})
# Substrings that identify a broker session that has not come up. Shared by
# ``_is_transient_error`` (which retries them) and
# ``_is_session_establishment_error`` (which counts them toward a reconnect),
# so the two can never drift apart and start disagreeing about what a dead
# session looks like.
_SESSION_ESTABLISHMENT_PATTERNS: tuple[str, ...] = (
    "sessionnotestablished",
    "session not established",
    "to be established",
)

_SESSION_EXPIRED_PATTERNS: tuple[str, ...] = ("token is expired",)


class _TimeoutCancelled(Exception):
    """Raised inside the thread-pool wrapper when the attempt was cancelled."""


TypedOrderCommandFrame: TypeAlias = tuple[
    str,  # marker: typed_order_cmd_v1
    int,  # cmd_id
    int,  # deadline_ns
    int,  # storm_guard_state
    int,  # created_ns
    Any,  # typed_intent_frame
]


def _is_typed_order_cmd_frame(obj: Any) -> TypeGuard[TypedOrderCommandFrame]:
    return isinstance(obj, tuple) and len(obj) >= 6 and obj[0] == "typed_order_cmd_v1"


def _get_trace_sampler() -> Any | None:
    try:
        from hft_platform.diagnostics.trace import get_trace_sampler

        return get_trace_sampler()
    except ImportError as exc:
        logger.debug("operation_fallback", error=str(exc))
        return None


def _release_unsent_on_refusal(gate: Callable[..., Any]) -> Callable[..., Any]:
    """Release the admission reservation of a command the gate did not accept.

    Under HFT_PENDING_LEDGER=enforce every outcome but True frees the command's
    reservation, and so does an exception; SharedAdmission keeps it when the order
    was already marked sent, because then it may exist at the broker. Without an
    admission (off) the gate runs untouched.
    """

    @wraps(gate)
    async def execute_with_outcome(self: Any, cmd: OrderCommand, **kwargs: Any) -> Any:
        admission = getattr(self, "_admission", None)
        if admission is None:
            return await gate(self, cmd, **kwargs)
        try:
            outcome = await gate(self, cmd, **kwargs)
        except Exception:
            admission.release(cmd)
            raise
        if outcome is not True:
            admission.release(cmd)
        return outcome

    return execute_with_outcome


class OrderAdapter:
    __slots__ = (
        "config_path",
        "order_queue",
        "client",
        "_broker_codec",
        "order_id_map",
        "_order_id_map_lock",
        "_order_id_map_max_size",
        "_order_id_map_persist_interval_s",
        "_order_id_map_last_persist_s",
        "_order_id_map_trailing_handle",
        # Serialises the checkpoint's snapshot+write. ``_maybe_persist`` hands
        # the write to the default executor, which has many workers, so two
        # checkpoints could otherwise run concurrently and the older snapshot
        # could win the rename.
        "_order_id_map_io_lock",
        # In-flight executor futures for those writes, so a caller can await
        # the checkpoint it just scheduled instead of guessing.
        "_order_id_map_persist_futures",
        # H3: per-entry metadata for TTL-based ABA prevention. Sidecar to
        # ``order_id_map`` so the (broker_id -> order_key) lookup API stays
        # unchanged. ``_order_id_meta[broker_id] = (created_ns, state)`` where
        # state is "live" until a terminal callback flips it to "terminal".
        # On persist, terminal entries are filtered out; on load, entries
        # older than ``HFT_ORDER_ID_MAP_TTL_S`` or already terminal are dropped.
        "_order_id_meta",
        "_order_id_map_ttl_ns",
        "_order_attribution",
        "running",
        "metrics",
        "latency",
        "_metadata",
        "price_codec",
        "live_orders",
        # Sidecar for ``sweep_stale_live_orders``: ``live_orders`` values are
        # broker Trade objects, which carry no strategy_id/symbol/side, so the
        # sweep cannot tell the strategy which pending slot it just orphaned.
        # Keyed identically to ``live_orders``; evicted on the same paths.
        "_live_order_intents",
        "_halt_close_keys",
        "_voided_orders",
        "_unsent_orders",
        "_flatten_cancels",
        "_unproven_orders",
        "_fills_due",
        "_capacity_refusal_ledger",
        # order_key -> (monotonic stamp, cumulative filled qty). Shioaji's order
        # topic carries no fill quantity, so this ledger is the only place the
        # platform learns how much of an order has traded.
        "_fill_ledger",
        "_fill_ledger_max",
        "_fill_ledger_ttl_s",
        "_early_fills",
        # order_key -> monotonic stamp of the moment the order ended. See ``note_terminal``.
        "_finished_orders",
        "_finished_max",
        "_finished_ttl_s",
        "_order_mode",
        "_live_orders_lock",
        "rate_limiter",
        "circuit_breaker",
        "_consecutive_session_errors",
        "order_id_resolver",
        "_api_timeout_s",
        "_api_guard_timeout_s",
        "_api_max_inflight",
        "_api_semaphore",
        "_api_queue_max",
        "_api_queue",
        "_api_coalesce_window_s",
        "_api_pending",
        "_api_inflight",
        "_api_worker_task",
        "_supports_typed_command_ingress",
        "_trace_sampler",
        "_dlq",
        "per_symbol_rate_limiter",
        "strategy_cb_mgr",
        "shadow_sink",
        "_pending_order_keys",
        "_deferred_terminals",
        "_cmd_created_ns_map",
        "_cmd_tca_map",
        "_cmd_trace_id_map",
        "_cmd_map_max_size",
        "_mid_price_fn",
        "_storm_guard",
        "_dedup_store",
        "_gateway_exposure",
        "_gateway_dedup",
        "_admission",
        "_cancel_inflight_targets",
        "_cancel_inflight_max",
        "_cancel_inflight_ttl_s",
        # target order_key -> _CancelWatch. See ``check_unconfirmed_cancels``.
        "_cancel_watch",
        "_cancel_confirm_s",
        "_cancel_timeout_confirm_s",
        "_cancel_check_last_s",
        "_cancel_check_interval_s",
        "_cancel_retry_tasks",
        "_phantom_bind_tasks",
        "_engine_thread_id",
        # M4: per-occurrence phantom storage. Replaces the parallel
        # ``_phantom_order_keys`` + ``_phantom_intents`` dicts (each keyed
        # by ``"strategy_id:intent_id"`` -> single tuple/intent) with a
        # single dict whose values are append-only lists of
        # ``_PhantomEntry`` so reusing the same intent_id within a process
        # lifetime never overwrites a prior phantom record.
        "_phantom_records",
        # Backwards-compat read/write views — synced by the phantom
        # helpers. Legacy tests that mutate these dicts directly still
        # work because the helpers reconstruct them from
        # ``_phantom_records``. Always reflect the LAST occurrence per
        # key (matching the pre-M4 invariant).
        "_phantom_order_keys",
        "_phantom_intents",
        "_phantom_order_max",
        "_phantom_recovery_ttl_s",
        "_phantom_lock",
        # Broker search for TTL-expired phantoms (``_settle_expired_phantoms``).
        "_phantom_lookup_task",
        "_unknown_requery_task",
        "_unknown_empty_id_listings",
        "_unknown_escalated",
        "_restart_recovery",
        "_phantom_lookup_timeout_s",
        "_phantom_lookup_max_hold_s",
        # order_key -> _StaleVerify: stale live orders held for the broker search
        # that the same lookup task runs. Keys are always live_orders keys.
        "_stale_verify",
        # phantom key -> _PhantomClaim made through the expired-phantom ledger,
        # kept until that order's Trade confirms or refutes it. Bounded.
        "_expired_claims",
        # phantom key -> monotonic stamp: claims dropped unsettled (bounded).
        "_forgotten_claims",
        "_audit_writer",
        "_explanation_assembler",
        "_rejection_sink",
        # Outstanding broker order calls and the last broker answer; source of
        # ``broker_silence_ns`` for StormGuard's back-pressure gate.
        "_broker_stall",
        "_broker_pool",
        "_deferred_logs",
        "_pending_fill_index",
        "_pending_fill_registered_at",
        "_pending_fill_ttl_s",
        "_pending_fifo_strict",
        "_pending_fill_lock",
        "_token_alloc",
        "_order_token_epoch_path",
        "_background_tasks",
        "__dict__",  # needed for test monkey-patching
    )

    def __init__(
        self,
        config_path: str,
        order_queue: asyncio.Queue[OrderCommand],
        broker_client: Any,
        order_id_map: Dict[str, str] | None = None,
        broker_codec: BrokerOrderCodec | None = None,
        cmd_created_ns_map: Dict[str, int] | None = None,
        cmd_tca_map: Dict[str, tuple[int, int]] | None = None,
        cmd_trace_id_map: Dict[str, str] | None = None,
        mid_price_fn: Callable[[str], int] | None = None,
    ) -> None:
        self.config_path = config_path
        self.order_queue = order_queue
        self.client = broker_client
        # Read once: ``services.bootstrap.resolve_order_mode`` has already
        # validated the variable and written the canonical value back to the
        # environment before any adapter is built. Enforced per order in
        # ``_order_mode_refusal``.
        self._order_mode = os.getenv("HFT_ORDER_MODE", "sim").strip().lower()
        self._broker_codec = broker_codec
        # Map broker order IDs -> order_key ("strategy_id:intent_id")
        # P0-E1: protected by a threading.RLock (not asyncio.Lock) because
        # ``_on_exec`` runs on the broker callback thread and calls the
        # resolver pre-hand-off (see ``services/system.py::_on_exec``).
        # Critical sections are small (single dict get / bounded-N eviction),
        # so event-loop latency impact is negligible.
        # P1-8: re-entrant so batch writers (`_register_broker_ids`,
        # `_load_order_id_map`) can hold the lock while delegating individual
        # writes through ``_set_order_id_mapping`` / ``_del_order_id_mapping``
        # without deadlocking. Same-thread re-acquire is O(1).
        self.order_id_map = order_id_map if order_id_map is not None else {}
        self._order_id_map_lock = threading.RLock()
        # Map order_key -> cmd.created_ns for e2e latency tracking (SLO-2)
        # Shared with ExecutionRouter for fill-side lookup
        self._cmd_created_ns_map: Dict[str, int] = cmd_created_ns_map if cmd_created_ns_map is not None else {}
        # TCA price map: order_key -> (decision_price, arrival_price) for fill enrichment
        self._cmd_tca_map: Dict[str, tuple[int, int]] = cmd_tca_map if cmd_tca_map is not None else {}
        # L8 (loop_v1): trace_id map for FillEvent enrichment. Populated alongside
        # ``_cmd_tca_map`` in ``_dispatch_to_api`` and read by ExecutionRouter when
        # a fill is matched to a known order_key. Bounded/evicted in lockstep with
        # ``_cmd_created_ns_map`` so the three maps share a single TTL.
        self._cmd_trace_id_map: Dict[str, str] = cmd_trace_id_map if cmd_trace_id_map is not None else {}
        self._mid_price_fn: Callable[[str], int] | None = mid_price_fn
        self._storm_guard: Any = None  # Set post-init to close TOCTOU gap (M1)
        self._broker_stall = BrokerStallTracker(on_episode=self._observe_broker_silence_episode)
        self._broker_pool = BrokerCallPool()
        self._deferred_logs: collections.deque[tuple[str, str, dict[str, Any]]] = collections.deque()
        self._order_id_map_max_size = int(os.getenv("HFT_ORDER_ID_MAP_MAX_SIZE", "10000"))
        self._order_id_map_persist_path: str = os.getenv("HFT_ORDER_ID_MAP_PERSIST_PATH", ".state/order_id_map.jsonl")
        self._order_id_map_persist_interval_s: float = float(os.getenv("HFT_ORDER_ID_MAP_PERSIST_INTERVAL_S", "1.0"))
        # -inf, not 0.0. ``time.monotonic()`` counts from boot, so 0.0 means
        # "at boot" -- on a host whose uptime is shorter than
        # HFT_ORDER_ID_MAP_PERSIST_INTERVAL_S the very first checkpoint is
        # throttled away instead of being written immediately. The fill-dedup
        # twin had the same sentinel and was fixed in PR #446; this copy was
        # left behind, which is the third time this checkpoint pair has drifted
        # apart. Benign at the 1 s default, live as soon as the interval is
        # configured larger.
        self._order_id_map_last_persist_s: float = float("-inf")  # monotonic timestamp
        self._order_id_map_trailing_handle: asyncio.TimerHandle | None = None
        self._order_id_map_io_lock = threading.Lock()
        self._order_id_map_persist_futures: set[asyncio.Future[None]] = set()
        # H3: per-entry metadata sidecar (broker_id -> (created_ns, state)).
        # ``state`` is "live" or "terminal"; the persist filter drops terminal
        # rows so a future restart cannot resurrect a stale (broker_id ->
        # order_key) binding when the broker re-uses the same id (ABA).
        self._order_id_meta: dict[str, tuple[int, str]] = {}
        # H3: TTL for persisted entries. Default 24h (86400s) — anything older
        # is assumed terminal at the broker even if no terminal callback was
        # observed (callback loss, daemon-thread crash, etc.).
        self._order_id_map_ttl_ns: int = int(float(os.getenv("HFT_ORDER_ID_MAP_TTL_S", "86400")) * 1_000_000_000)
        self._order_attribution: dict[str, tuple[str, int]] = {}
        self._load_order_attribution()
        self._load_order_id_map()
        self._cmd_map_max_size = int(os.getenv("HFT_CMD_MAP_MAX_SIZE", "10000"))
        self.running = False
        self.metrics = MetricsRegistry.get()
        try:
            for _reason in _BROKER_POOL_REFUSAL_REASONS:
                self.metrics.order_local_reject_total.labels(reason=_reason)
        except Exception:
            logger.debug("broker_worker_refusal_metric_init_failed", exc_info=True)
        self.latency = LatencyRecorder.get()
        self._metadata: SymbolMetadata = SymbolMetadata()
        self.price_codec: PriceCodec = PriceCodec(SymbolMetadataPriceScaleProvider(self._metadata))
        self._actual_to_config: dict[str, str] = {}  # reverse alias: TMFE6 → TMFR1
        # Option-3 Gate 3: optional ContractFamilyResolver. When ``intent.contract``
        # is set AND the resolver's snapshot has a native_hint for it, the
        # adapter trusts ``intent.contract.display()`` directly as the broker
        # code, bypassing the ``_actual_to_config`` reverse-alias lookup which
        # was the Bug 12 (alias dict empty on restart) root cause.
        self._contract_resolver: Any = None

        # State - Protected by _live_orders_lock for concurrent access
        self.live_orders: Dict[str, Any] = {}  # Map "strategy_id:intent_id" -> Trade Object or Status dict
        # order_key -> (intent, effective side). FORCE_FLAT places on the
        # closing side, which is the opposite of ``intent.side``, so the side
        # is stored explicitly rather than re-derived at release time.
        self._live_order_intents: Dict[str, tuple[OrderIntent, Side]] = {}
        self._halt_close_keys: dict[str, int] = {}
        self._voided_orders: set[str] = set()
        self._unsent_orders: dict[str, None] = {}
        self._flatten_cancels: dict[str, asyncio.Task[Any]] = {}
        self._unproven_orders: Dict[str, _UnprovenOrder] = {}
        self._fills_due: Dict[str, tuple[str, Side, int, float]] = {}
        self._capacity_refusal_ledger = RefusalReleaseLedger()
        # Bounded (max cardinality + TTL), engine-loop only. The TTL must outlive
        # ``_live_orders_ttl_s`` plus the late reject of a cancel that raced the fill.
        self._fill_ledger: collections.OrderedDict[str, tuple[float, int]] = collections.OrderedDict()
        self._fill_ledger_max: int = int(os.getenv("HFT_FILL_LEDGER_MAX", "8192"))
        self._fill_ledger_ttl_s: float = float(os.getenv("HFT_FILL_LEDGER_TTL_S", "900"))
        self._early_fills: collections.OrderedDict[str, tuple[float, int]] = collections.OrderedDict()
        # Orders that have ended, by any route. A cancel retry the broker rejects
        # arrives as a second terminal status 0.02-1.28 s after the first
        # (THESHOW 2026-10-05, 34 orders); the router asks this ledger so the
        # second one releases nothing. Same bound and TTL as the fill ledger.
        self._finished_orders: collections.OrderedDict[str, float] = collections.OrderedDict()
        self._finished_max: int = self._fill_ledger_max
        self._finished_ttl_s: float = self._fill_ledger_ttl_s
        self._live_orders_lock = asyncio.Lock()
        self._pending_order_keys: set[str] = set()
        # TTL sweep: evict orphaned live_orders entries (missed terminal callbacks)
        self._live_orders_ttl_s: float = float(os.getenv("HFT_LIVE_ORDERS_TTL_S", "300"))  # duration (s)
        self._live_orders_max_size: int = int(os.getenv("HFT_LIVE_ORDERS_MAX_SIZE", "10000"))
        # -inf for the same reason as the checkpoint stamp above: this is a
        # monotonic clock, so 0.0 means "at boot" and the first sweep inside
        # the first 60 s of uptime is skipped rather than run.
        self._live_orders_last_sweep_s: float = float("-inf")  # monotonic timestamp
        self._live_orders_inserted_at: Dict[str, float] = {}  # order_key -> monotonic timestamp
        # Bounded deque: auto-evicts oldest entries when full (OOM protection)
        self._deferred_terminals: collections.deque[tuple[str, str, float]] = collections.deque(maxlen=256)

        # Bug #29: bounded LRU of recently-terminal order_keys, populated by
        # on_terminal_state. Used by CANCEL path to distinguish race-loser
        # (order filled/cancelled just before CANCEL arrived → success) from
        # genuine unknown order_id (typo / strategy bug → preserve WARNING+DLQ).
        self._recently_terminal_orders: collections.OrderedDict[str, tuple[float, str]] = collections.OrderedDict()
        self._recently_terminal_max: int = int(os.getenv("HFT_RECENT_TERMINAL_MAX", "2048"))
        self._recently_terminal_ttl_s: float = float(os.getenv("HFT_RECENT_TERMINAL_TTL_S", "60"))
        self._cancel_inflight_targets: collections.OrderedDict[str, float] = collections.OrderedDict()
        self._cancel_inflight_max: int = int(os.getenv("HFT_CANCEL_INFLIGHT_MAX", "2048"))
        self._cancel_inflight_ttl_s: float = float(os.getenv("HFT_CANCEL_INFLIGHT_TTL_S", "30"))
        # Cancels the broker call accepted but whose order is still live after
        # ``_cancel_confirm_s``. Bounded; engine-loop only.
        self._cancel_watch: collections.OrderedDict[str, _CancelWatch] = collections.OrderedDict()
        self._cancel_confirm_s: float = float(os.getenv("HFT_CANCEL_CONFIRM_S", "60"))  # precision-time
        # A cancel that TIMED OUT is not retried blind (the first attempt may have
        # landed); it is looked at again after this shorter window instead.
        self._cancel_timeout_confirm_s: float = float(os.getenv("HFT_CANCEL_TIMEOUT_CONFIRM_S", "10"))  # precision-time
        self._cancel_check_interval_s: float = 5.0  # precision-time
        self._cancel_check_last_s: float = float("-inf")  # monotonic timestamp
        self._cancel_retry_tasks: set[asyncio.Task[None]] = set()
        self._phantom_bind_tasks: set[asyncio.Task[None]] = set()
        # P1-3: ``_recently_terminal_orders`` and ``_cancel_inflight_targets`` are
        # OrderedDicts mutated by the helpers below. They are designed for
        # engine-loop-only use (no lock). Capture the engine thread id lazily on
        # the first call so a misuse from a broker/recorder thread surfaces as
        # ``RuntimeError`` instead of silently corrupting the LRU state.
        self._engine_thread_id: int | None = None

        # Helpers
        self.rate_limiter = RateLimiter(soft_cap=180, hard_cap=250, window_s=10)
        self.circuit_breaker = CircuitBreaker(threshold=5, timeout_s=60)
        # Counts order attempts lost in a row to a session that never came
        # up. The circuit breaker above stops *sending* into a broken
        # broker; this counts a specific reason so the session watchdog can
        # go and fix it. Neither can substitute for the other: the breaker
        # re-probes every 60 s forever without ever re-authenticating.
        self._consecutive_session_errors = 0
        self.order_id_resolver = OrderIdResolver(
            self.order_id_map, lock=self._order_id_map_lock, is_live=self.is_order_live
        )
        self._api_timeout_s = float(os.getenv("HFT_API_TIMEOUT_S", "3.0"))  # precision-time
        self._api_guard_timeout_s = float(os.getenv("HFT_API_GUARD_TIMEOUT_S", "0.005"))  # precision-time
        self._api_max_inflight = int(os.getenv("HFT_API_MAX_INFLIGHT", "16"))
        self._api_semaphore = asyncio.Semaphore(self._api_max_inflight)
        self._api_queue_max = int(os.getenv("HFT_API_QUEUE_MAX", "1024"))
        self._api_queue: asyncio.Queue[OrderCommand | TypedOrderCommandFrame] = asyncio.Queue(
            maxsize=self._api_queue_max
        )
        self._api_coalesce_window_s = float(os.getenv("HFT_API_COALESCE_WINDOW_S", "0.005"))  # precision-time
        self._api_pending: dict[tuple, OrderCommand] = {}
        # P1-4 hole fix: snapshot of items lifted from _api_pending into the
        # dispatch loop's local `pending` list. Drained per-iteration as each
        # item is finalized; outer cancel/exception handlers release any
        # remainder so dedup slots never leak.
        self._api_inflight: list[OrderCommand] = []
        self._api_worker_task: asyncio.Task | None = None
        self._supports_typed_command_ingress = True
        self._trace_sampler = _get_trace_sampler()

        # Dead Letter Queue for rejected orders
        self._dlq: DeadLetterQueue = get_dlq()

        # Per-symbol rate limiter, per-strategy circuit breaker, shadow mode
        self.per_symbol_rate_limiter = PerSymbolRateLimiter()
        self.strategy_cb_mgr = StrategyCircuitBreakerManager()
        try:
            shadow_batch_size = max(1, int(os.getenv("HFT_SHADOW_ORDER_BATCH_SIZE", "1")))
        except ValueError:
            shadow_batch_size = 1
        self.shadow_sink = ShadowOrderSink(writer=ShadowOrderWriter(batch_size=shadow_batch_size))
        self.platform_degrade_controller = get_shared_platform_degrade_controller(metrics=self.metrics)
        self.position_store: Any = None

        # Idempotency dedup for non-gateway path (avoid double-dedup when Gateway is active)
        _gateway_on = os.getenv("HFT_GATEWAY_ENABLED", "0").lower() in {"1", "true", "yes", "on"}
        self._gateway_enabled = _gateway_on
        self._gateway_exposure = None
        self._gateway_dedup = None
        self._admission: Any | None = None
        self._dedup_store: IdempotencyStore | None = None if _gateway_on else IdempotencyStore(persist_enabled=False)

        # Phantom order tracking: timed-out mutating calls that may have succeeded at broker
        # R2-03: Bounded dict with TTL eviction (Architecture Governance Rule 12)
        # M4 (2026-04-25): per-occurrence list. The same (strategy_id,
        # intent_id) can repeat within one process lifetime (DLQ replay,
        # retry, or just intent_id reuse by the strategy) — each occurrence
        # gets its own ``_PhantomEntry`` so neither side overwrites the
        # other. Resolution and cleanup pop FIFO from the per-key list,
        # keeping each occurrence independently traceable.
        self._phantom_records: dict[str, list[_PhantomEntry]] = {}
        # Backwards-compat views maintained by the helpers below. Legacy
        # tests and metric scrapers can still read these dicts; writes
        # through these dicts are picked up by ``_sync_phantom_views``
        # on the next helper call.
        self._phantom_order_keys: dict[str, tuple[float, str]] = {}
        self._phantom_intents: dict[str, OrderIntent] = {}
        self._phantom_order_max: int = 1000
        self._phantom_recovery_ttl_s: float = float(os.getenv("HFT_PHANTOM_RECOVERY_TTL_S", "300"))
        # Before a TTL-expired phantom gives its slot back, the broker's working
        # orders are searched for it (THESHOW 2026-11-05: R47:33723 timed out,
        # was released at the TTL while it sat at the broker, filled 6 min
        # later and took R47 to -2 against max_pos=1). A failed search keeps the
        # slot; after this long the old unconditional release applies.
        self._phantom_lookup_task: asyncio.Task[None] | None = None
        self._unknown_requery_task: asyncio.Task[int] | None = None
        self._unknown_empty_id_listings: dict[int, int] = {}
        self._unknown_escalated: set[int] = set()
        self._restart_recovery: Any | None = None
        self._phantom_lookup_timeout_s = float(os.getenv("HFT_PHANTOM_LOOKUP_TIMEOUT_S", "25"))
        self._phantom_lookup_max_hold_s = float(os.getenv("HFT_PHANTOM_LOOKUP_MAX_HOLD_S", "1800"))
        # The same search covers stale live orders that carry broker ids: such an
        # order keeps its slot until the broker shows it gone (2026-09-03..10-03:
        # four orders released at the TTL filled 5.6-27 min later). Bounded by
        # live_orders: an entry leaves with its key.
        self._stale_verify: dict[str, _StaleVerify] = {}
        self._expired_claims: collections.OrderedDict[str, _PhantomClaim] = collections.OrderedDict()
        self._forgotten_claims: collections.OrderedDict[str, float] = collections.OrderedDict()
        # P0-E2 + M4: serialises access to ``_phantom_records``. Multiple
        # coroutine tasks (``_call_api``, ``_handle_dispatch_exception``,
        # ``release_stale_phantom_pendings``, ``resolve_phantom_fill``,
        # ``clear_phantom_candidate``, and the over-capacity eviction branch
        # inside ``_call_api``) can observe interleaved reads/writes; the
        # previous unguarded list-comprehension over the records dict
        # inside the capacity eviction path could raise
        # ``RuntimeError: dictionary changed size during iteration`` when a
        # peer task popped keys. ``threading.Lock`` (not asyncio) because
        # ``resolve_phantom_fill`` is documented as callable from other
        # threads in future (it currently runs on the loop, but the lock
        # discipline needs to remain correct if that changes).
        self._phantom_lock = threading.Lock()

        # Pending fill index: maps "{symbol}:{side}" -> [order_key, ...] for strategy_id
        # resolution in deal callbacks where order_id_map has no seed data (Shioaji futures).
        self._pending_fill_index: dict[str, list[str]] = {}
        self._pending_fill_registered_at: dict[str, float] = {}
        self._pending_fill_ttl_s: float = float(os.getenv("HFT_PENDING_FILL_TTL_S", "7200"))  # duration (s)
        # H6: opt-in strict mode. When enabled, resolve_strategy_from_deal
        # returns None on ambiguity (multiple pending entries for the same
        # symbol+side) so the caller routes to UNKNOWN / DLQ rather than
        # silently misattributing a fill via FIFO pop.
        self._pending_fifo_strict: bool = os.getenv("HFT_PENDING_FIFO_STRICT", "0").lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        self._pending_fill_lock = threading.Lock()  # protects _pending_fill_index across threads
        self._token_alloc = OrderTokenAllocator()
        self._order_token_epoch_path: str = epoch_path_for(self._order_id_map_persist_path)

        # Prevent GC of fire-and-forget tasks (safety orders during HALT drain)
        self._background_tasks: set[asyncio.Task] = set()

        # Audit writer for order lifecycle logging (optional, injected post-init)
        self._audit_writer: Any = None
        # L8 (loop_v1): canonical-explanation assembler (optional, injected post-init).
        # Receives lifecycle events alongside _audit_writer so a single
        # OrderExplanation row is emitted per terminal order.
        self._explanation_assembler: Any = None
        # Rejection feedback sink for dispatch failures (optional, injected post-init)
        self._rejection_sink: asyncio.Queue | None = None

        self.load_config()

    @property
    def metadata(self) -> SymbolMetadata:
        return self._metadata

    @metadata.setter
    def metadata(self, value: SymbolMetadata) -> None:
        self._metadata = value
        self.price_codec = PriceCodec(SymbolMetadataPriceScaleProvider(self._metadata))

    def set_audit_writer(self, writer: Any) -> None:
        """Inject audit writer for order lifecycle logging."""
        self._audit_writer = writer

    def set_explanation_assembler(self, assembler: Any) -> None:
        """Inject ``OrderExplanationAssembler`` for canonical per-order explanations.

        L8 (loop_v1): the assembler receives ``on_intent`` at dispatch,
        ``on_command`` for OrderCommand details, and ``on_terminal`` from
        ``on_terminal_state``. Set to ``None`` to disable.
        """
        self._explanation_assembler = assembler

    def set_rejection_sink(self, sink: asyncio.Queue) -> None:
        """Inject rejection feedback queue so strategies learn about dispatch failures."""
        self._rejection_sink = sink

    def set_admission(self, admission: Any | None) -> None:
        """Bind the SharedAdmission built under HFT_PENDING_LEDGER=enforce.

        None (the off default) leaves every admission hook below a no-op.
        """
        self._admission = admission

    def _admission_release(self, cmd: OrderCommand) -> None:
        """Release the admission reservation of a command that never reached the broker.

        SharedAdmission refuses it once mark_sent ran, so calling this on a path
        that may have sent keeps the reservation.
        """
        admission = getattr(self, "_admission", None)
        if admission is not None:
            admission.release(cmd)

    def _admission_broker_refused(self, cmd: OrderCommand) -> None:
        """Retire the reservation of an order the broker call answered with an error and no order."""
        admission = getattr(self, "_admission", None)
        if admission is not None:
            admission.terminal(int(cmd.cmd_id), 0)

    def _admission_refused_for_key(self, order_key: str) -> None:
        """Retire, with nothing filled, the reservation of an order the broker pool refused before the SDK saw it.

        The refusal proves no order exists, so the retirement does not wait for fills: a stale fill ledger
        entry under a reused key must not keep the reservation held.
        """
        admission = getattr(self, "_admission", None)
        if admission is None:
            return
        cmd_id = admission.cmd_id_for(order_key)
        if cmd_id is not None:
            admission.terminal(cmd_id, 0)

    def _admission_terminal_for_key(self, order_key: str) -> None:
        """Retire the reservation of an order proven gone at the broker, once its fills are applied."""
        admission = getattr(self, "_admission", None)
        if admission is None:
            return
        cmd_id = admission.cmd_id_for(order_key)
        if cmd_id is not None:
            admission.terminal_when_applied(cmd_id, self.filled_qty_for(order_key), broker_gone=True)

    def set_restart_recovery(self, recovery: Any | None) -> None:
        """Bind the automatic restart recovery coordinator an id-less UNKNOWN hold escalates to.

        None leaves the escalation at a plain StormGuard HALT, which de-escalates after its cooldown like any
        other trigger; the escalated reservation then stays held until a restart.
        """
        self._restart_recovery = recovery

    def _settle_escalated_unknowns(self, admission: Any) -> None:
        """Retire the escalated UNKNOWN holds once restart recovery has re-armed on a quiescent broker.

        Recovery only arms after every working order is cancelled and two identical snapshots show no
        order and the store matches the broker's positions, so an order it left behind is gone.
        Holds a fill or terminal already retired are forgotten.
        """
        listings, escalated = _unknown_hold_state(self)
        for cmd_id in [c for c in listings if not admission.unknown_held(c)]:
            listings.pop(cmd_id, None)
        if not escalated:
            return
        recovery = getattr(self, "_restart_recovery", None)
        armed = getattr(recovery, "armed", False) is True
        for cmd_id in list(escalated):
            if not admission.unknown_held(cmd_id):
                escalated.discard(cmd_id)
            elif armed:
                order_key = admission.order_key_of(cmd_id)
                if order_key is not None:
                    admission.terminal_when_applied(cmd_id, self.filled_qty_for(order_key), broker_gone=True)
                escalated.discard(cmd_id)

    def _escalate_unknown_hold(self, cmd_id: int, order_key: str) -> None:
        """Hand an id-less UNKNOWN hold to automatic restart recovery: HALT, cancel every working order, rearm.

        The reservation stays held (fail closed) until recovery re-arms. Without a coordinator bound
        (``set_restart_recovery``) the escalation is a plain StormGuard HALT that lifts after its cooldown,
        and the reservation stays held until a restart. Re-listing stops either way.
        """
        _, escalated = _unknown_hold_state(self)
        escalated.add(cmd_id)
        reason = "UNKNOWN_TERMINAL_HOLD: broker order id empty"
        logger.critical(
            "unknown_terminal_hold_escalated_to_restart_recovery",
            cmd_id=cmd_id,
            order_key=order_key,
            listings=_UNKNOWN_EMPTY_ID_MAX_LISTINGS,
        )
        escalate = getattr(getattr(self, "_restart_recovery", None), "escalate", None)
        if callable(escalate):
            try:
                if escalate(reason):
                    return
            except (RuntimeError, OSError, ValueError, TypeError, AttributeError):
                logger.error("restart_recovery_escalation_failed", cmd_id=cmd_id, exc_info=True)
        halt = getattr(getattr(self, "_storm_guard", None), "trigger_halt", None)
        if callable(halt):
            halt(reason)

    def _start_unknown_terminal_requery(self) -> None:
        """Start the one background broker listing for reservations held on a terminal without a fill count."""
        admission = getattr(self, "_admission", None)
        if admission is None:
            return
        self._settle_escalated_unknowns(admission)
        escalated = _unknown_hold_state(self)[1]
        if not [c for c, _ in admission.unknown_terminals(_UNKNOWN_TERMINAL_GRACE_NS) if c not in escalated]:
            return
        task = getattr(self, "_unknown_requery_task", None)
        if task is None or task.done():
            self._unknown_requery_task = asyncio.get_running_loop().create_task(
                self.requery_unknown_terminals(), name="unknown_terminal_requery"
            )

    async def requery_unknown_terminals(self) -> int:
        """Settle reservations a CANCELLED status held UNKNOWN, after asking the broker what it still works.

        One listing of the broker's working orders (update_status + list_trades, the lookup the
        phantom and stale-order sweeps use). A held order the listing does not show is gone: its
        reservation retires once the deals this platform has applied are in, and the broker has
        had the grace period to deliver the rest. An order the listing still shows, an order with
        no broker id, a failed listing or a client that cannot list leave the reservation held.
        Returns the number of reservations retired.
        """
        admission = getattr(self, "_admission", None)
        if admission is None:
            return 0
        listings, escalated = _unknown_hold_state(self)
        held = [h for h in admission.unknown_terminals(_UNKNOWN_TERMINAL_GRACE_NS) if h[0] not in escalated]
        if not held:
            return 0
        trades = await self._list_open_orders_once()
        if trades is None:
            return 0
        working: set[str] = set()
        for trade in trades:
            identities = self._broker_ids_of(trade)
            if not identities:
                return 0
            working |= identities
        retired = 0
        for cmd_id, broker_id in held:
            if not admission.unknown_held(cmd_id):
                continue
            order_key = admission.order_key_of(cmd_id)
            if order_key is None:
                continue
            if not broker_id:
                listings[cmd_id] = listings.get(cmd_id, 0) + 1
                if listings[cmd_id] >= _UNKNOWN_EMPTY_ID_MAX_LISTINGS:
                    self._escalate_unknown_hold(cmd_id, order_key)
                continue
            if broker_id in working:
                continue
            if admission.terminal_when_applied(cmd_id, self.filled_qty_for(order_key), broker_gone=True):
                retired += 1
        return retired

    def set_storm_guard(self, storm_guard: Any) -> None:
        """Inject StormGuard reference for live HALT checks (M1 gap closure).

        Also hands StormGuard this adapter's broker-silence probe, which its
        back-pressure gate and long-stall STORM read.
        """
        self._storm_guard = storm_guard
        wire = getattr(storm_guard, "set_broker_stall_provider", None)
        if wire is not None:
            wire(self.broker_silence_ns)

    def _backpressure_blocks(self, intent: OrderIntent) -> bool:
        """StormGuard's back-pressure predicate; False when unwired or it fails.

        Only NEW and AMEND are ever held; asking for anything else would cost a
        call on the CANCEL/FORCE_FLAT path for an answer that is always no.
        Only a literal ``True`` refuses, so a stand-in guard that answers with
        some truthy object cannot hold orders.
        """
        if intent.intent_type not in (IntentType.NEW, IntentType.AMEND):
            return False
        guard = self._storm_guard
        if guard is None:
            return False
        check = getattr(guard, "backpressure_blocks", None)
        if check is None:
            return False
        try:
            return check(intent) is True
        except Exception:  # noqa: BLE001 - the predicate is advisory; HALT is enforced separately
            logger.warning("backpressure_check_failed", exc_info=True)
            return False

    def broker_silence_ns(self) -> int:
        """Nanoseconds the broker order path has been silent (``order/broker_stall.py``).

        Read-only: StormGuard calls it per NEW/AMEND intent, so it publishes
        nothing. ``order_broker_inflight`` is set where the count changes.
        """
        return self._broker_stall.silence_ns()

    def _publish_broker_inflight(self) -> None:
        try:
            self.metrics.order_broker_inflight.set(self._broker_stall.inflight())
        except Exception:  # noqa: BLE001 - a metric must never block the order path
            logger.debug("order_broker_inflight_publish_failed", exc_info=True)

    def _observe_broker_silence_episode(self, duration_ns: int) -> None:
        try:
            self.metrics.order_broker_silence_episode_seconds.observe(duration_ns / 1e9)  # precision-time
        except Exception:  # noqa: BLE001 - a metric must never block the order path
            logger.debug("order_broker_silence_episode_observe_failed", exc_info=True)

    def _observe_order_rtt(self, op: str, duration_ns: int) -> None:
        """Report one broker round-trip to StormGuard's ``order_rtt`` input.

        Guarded on every side because this runs on the order path: no
        StormGuard bound (unit-test construction), an older StormGuard without
        the hook, or a raising observer must never fail an order.
        """
        if op not in _ORDER_RTT_OPS or duration_ns <= 0:
            return
        guard = self._storm_guard
        if guard is None:
            return
        observe = getattr(guard, "observe_order_rtt_us", None)
        if observe is None:
            return
        try:
            observe(duration_ns // 1000)
        except Exception:  # noqa: BLE001 - a risk-input report must never fail an order
            logger.debug("order_rtt_observe_failed", op=op)

    def _begin_dispatch_ticket(self, intent: OrderIntent) -> int | None:
        """H1: open a dispatch ticket on StormGuard for HALT-TOCTOU detection.

        Returns the ticket id when admitted and None when the guard is
        unavailable or refuses.
        """
        sg = self._storm_guard
        if sg is None:
            return None
        begin = getattr(sg, "begin_dispatch", None)
        if begin is None:
            return None
        try:
            ok, _reason, ticket_id = begin(intent)
        except Exception:  # noqa: BLE001 — never block dispatch on telemetry
            return None
        if not ok:
            return None
        return ticket_id

    async def _end_dispatch_ticket(
        self,
        ticket_id: int | None,
        intent: OrderIntent,
        trade: Any,
        cmd_id: int,
    ) -> None:
        """H1: close a dispatch ticket and emit a defensive cancel when
        StormGuard transitioned to HALT during the broker await window.

        Constitution constraint: cancels are always allowed during HALT
        (`.agent/rules/25-architecture-governance.md §6`), so the
        defensive cancel is dispatched directly via ``client.cancel_order``
        (NOT ``place_order``). Idempotent w.r.t. ticket_id ``None``.
        """
        if ticket_id is None:
            return
        sg = self._storm_guard
        if sg is None:
            return
        end = getattr(sg, "end_dispatch", None)
        if end is None:
            return
        try:
            halted_during_dispatch = bool(end(ticket_id))
        except Exception:  # noqa: BLE001 — never crash the order path
            return
        if not halted_during_dispatch:
            return
        # HALT triggered while we were awaiting the broker. The broker may
        # have accepted the order. Emit a defensive cancel and bump the
        # dedicated metric so SREs can see TOCTOU recoveries in dashboards.
        try:
            self.metrics.order_halt_post_dispatch_cancel_total.inc()
        except Exception:  # noqa: BLE001 — metric must never block
            pass
        if trade is None or trade is _GUARD_TIMEOUT or trade is _ADMISSION_REFUSED:
            # The broker call did not produce a trade object — nothing
            # to cancel locally. The caller has already DLQ'd the intent.
            logger.warning(
                "halt_post_dispatch_no_trade",
                intent_id=intent.intent_id,
                strategy_id=intent.strategy_id,
                symbol=intent.symbol,
                cmd_id=cmd_id,
            )
            return
        logger.warning(
            "halt_post_dispatch_defensive_cancel",
            intent_id=intent.intent_id,
            strategy_id=intent.strategy_id,
            symbol=intent.symbol,
            cmd_id=cmd_id,
        )
        try:
            await asyncio.wait_for(
                self._run_blocking_call(self.client.cancel_order, trade, _track_broker=True),
                timeout=self._api_timeout_s,
            )
        except Exception as exc:  # noqa: BLE001 — best-effort defensive cancel
            logger.error(
                "halt_post_dispatch_defensive_cancel_failed",
                intent_id=intent.intent_id,
                strategy_id=intent.strategy_id,
                symbol=intent.symbol,
                cmd_id=cmd_id,
                error=str(exc),
            )

    def _intent_reduces_position(self, intent: OrderIntent) -> bool:
        """Bug 24: True iff intent strictly reduces |net_position|.

        Delegates to StormGuard's wired predicate so we reuse the single source
        of truth (position_provider injected by RiskEngine at bootstrap).
        Conservative fallback (False) when StormGuard is unwired or raises,
        preserving the legacy HALT blocking behaviour.
        """
        sg = self._storm_guard
        if sg is None:
            return False
        check = getattr(sg, "_intent_reduces_position", None)
        if check is None:
            return False
        try:
            return bool(check(intent))
        except Exception:  # noqa: BLE001 — predicate must never raise
            return False

    def leaves_during_halt(self, intent: Any) -> bool:
        """Whether HALT lets an intent leave: a cancel, a FORCE_FLAT, or a NEW that only closes.

        Reads an ``OrderIntent`` or a ``typed_intent_v1`` frame. The closing limits are asked again when the
        order is sent. The kernel sends nothing during HALT, so what it queued before HALT does not leave either.
        """
        kind = typed_intent_type(intent)
        if kind in (IntentType.CANCEL, IntentType.FORCE_FLAT):
            return True
        if kind != IntentType.NEW:
            return False
        if isinstance(intent, tuple):
            side, symbol, strategy_id = typed_intent_side(intent), typed_intent_symbol(intent), intent[2]
            if side not in (Side.BUY, Side.SELL) or len(intent) < 8:
                return False
            intent = OrderIntent(0, str(strategy_id), symbol, IntentType.NEW, Side(side), 0, intent[7])
        if str(getattr(intent, "idempotency_key", "") or "").startswith(KERNEL_IDEMPOTENCY_KEY_PREFIX):
            return False
        return self._intent_reduces_position(intent)

    def set_alias_map(self, alias_map: dict[str, str]) -> None:
        """Set config→actual alias map and build reverse (actual→config).

        Called from bootstrap post-connect hook so the order adapter can
        translate resolved month codes (e.g. TMFE6) back to config codes
        (e.g. TMFR1) that the broker SDK recognises for contract lookup.
        """
        self._actual_to_config = {actual: config for config, actual in alias_map.items()}

    def set_contract_resolver(self, resolver: Any) -> None:
        """Inject the ContractFamilyResolver so the adapter can trust
        ``intent.contract`` when choosing the broker-side code (Gate 3).

        Bootstrap wires this alongside ``set_alias_map`` so new-style intents
        prefer the structured ref while legacy intents fall back to the
        reverse-alias dict unchanged.
        """
        self._contract_resolver = resolver

    def _resolve_broker_contract_code(self, intent: OrderIntent) -> str:
        """Pick the correct broker-side code for ``intent``.

        Preference order (tracked via ``order_contract_code_resolution_total``):
        1. ``resolver_hit``: ``intent.contract.display()`` when a
           ContractFamilyResolver is wired and recognises the ref via its
           ``native_hints`` snapshot. Gate-3 happy path — independent of
           ``_actual_to_config`` being populated by a post-connect hook.
        2. ``alias_fallback``: ``_actual_to_config[intent.symbol]`` — the
           legacy reverse-alias path, retained for legacy intents and
           brokers that have not yet been populated into the resolver.
        3. ``symbol_raw``: ``intent.symbol`` verbatim (last resort).
        """
        contract = getattr(intent, "contract", None)
        resolver = self._contract_resolver
        if contract is not None and resolver is not None:
            try:
                snapshot = resolver.snapshot
                if snapshot.native_hint(contract) is not None:
                    try:
                        self.metrics.order_contract_code_resolution_total.labels(source="resolver_hit").inc()
                    except Exception:  # noqa: BLE001 — metric must never break order path
                        pass
                    return contract.display()
            except Exception:  # noqa: BLE001 — fall back silently
                pass
        if intent.symbol in self._actual_to_config:
            try:
                self.metrics.order_contract_code_resolution_total.labels(source="alias_fallback").inc()
            except Exception:  # noqa: BLE001
                pass
            return self._actual_to_config[intent.symbol]
        try:
            self.metrics.order_contract_code_resolution_total.labels(source="symbol_raw").inc()
        except Exception:  # noqa: BLE001
            pass
        return intent.symbol

    def _track_live_order_intent(self, order_key: str, intent: OrderIntent, side: Side) -> None:
        """Remember who to tell if this order is later swept as orphaned.

        Called under ``_live_orders_lock`` alongside the ``live_orders`` insert.
        """
        self._live_order_intents[order_key] = (intent, side)

    def _untrack_live_order_intent(self, order_key: str) -> None:
        """Drop release state for an order that reached a terminal state.

        Idempotent — every ``live_orders`` removal path calls this, and several
        of them can run for the same key (terminal callback then sweep).

        An order held for the broker search that ends here (its terminal, its
        completing fill) has been released by that route: the search must not
        release it again, so it leaves the verify set too.
        """
        self._live_order_intents.pop(order_key, None)
        self._get_unproven_orders().pop(order_key, None)
        verify = getattr(self, "_stale_verify", None)
        if verify and verify.pop(order_key, None) is not None:
            self._count_stale_verify("terminal_during_verify")
            logger.info("live_order_ended_during_verify", order_key=order_key)
            self._publish_held_for_verify()

    def _count_stale_verify(self, outcome: str) -> None:
        try:
            self.metrics.live_order_stale_verify_total.labels(outcome=outcome).inc()
        except Exception as exc:  # noqa: BLE001 — a metric must never break the order path
            logger.debug("metric_update_failed", metric="live_order_stale_verify_total", error=repr(exc))

    def _publish_held_for_verify(self) -> None:
        try:
            self.metrics.live_orders_held_for_verify.set(len(getattr(self, "_stale_verify", None) or ()))
        except Exception as exc:  # noqa: BLE001 — a metric must never break the order path
            logger.debug("metric_update_failed", metric="live_orders_held_for_verify", error=repr(exc))

    @staticmethod
    def _deadline_exempt(intent: OrderIntent) -> bool:
        """True for a command that outlives ``deadline_ns`` (CANCEL, FORCE_FLAT)."""
        return intent.intent_type in _DEADLINE_EXEMPT_INTENTS

    def _note_late_dispatch(self, cmd_id: int, intent: OrderIntent) -> None:
        """Count and log a risk-reducing command dispatched past its deadline.

        Called once per command, at the point it is handed to the broker call
        (``_api_worker``): ``run()`` forwards the same command there, so counting
        in both places would read 2N for N late commands.
        """
        try:
            self.metrics.order_deadline_overridden_total.labels(intent_type=intent.intent_type.name).inc()
        except Exception:  # noqa: BLE001 — a metric must never block the order path
            pass
        logger.warning(
            "order_deadline_overridden",
            cmd_id=cmd_id,
            symbol=intent.symbol,
            strategy_id=intent.strategy_id,
            intent_type=intent.intent_type.name,
        )

    def _release_slot_feedback(self, intent: OrderIntent, reason_code: str) -> None:
        """Dispatch-failure feedback for a command that was dropped unsent.

        Only a ``NEW`` ever took a strategy pending slot, and
        ``on_risk_feedback`` decrements purely on ``feedback.side`` -- so a
        dropped CANCEL (``side`` is always BUY) or AMEND would release a slot
        that belongs to some other order. Same rule as ``_reject_before_dispatch``.
        """
        if intent.intent_type == IntentType.NEW:
            self._send_dispatch_rejection(intent, reason_code)

    def _send_dispatch_rejection(
        self,
        intent: OrderIntent,
        reason_code: str,
        phantom_pending: bool = False,
        side: Side | None = None,
    ) -> bool:
        """Non-blocking rejection feedback for dispatch failures.

        Returns True when the feedback was queued for the strategy, False when it
        was dropped (no sink, sink full, or an error).

        Bug 23 (2026-04-17): when ``phantom_pending=True``, the intent was
        registered as a phantom candidate (likely reached the broker despite
        the dispatch-path exception). To prevent the strategy from releasing
        its pending counter and emitting a duplicate order (which then causes
        max_pos breach when both phantoms fill), flag ``was_approved=True``
        so strategy-side ``on_risk_feedback`` skips the pending decrement.
        The phantom fill (if any) will arrive later and update state via
        ``on_fill``. If no fill arrives, pending remains elevated — a safe
        liveness loss preferred over an unsafe max_pos breach.
        """
        # getattr, not attribute access: ``_rejection_sink`` is a __slots__
        # entry, and the HALT rejection in ``execute`` runs OUTSIDE that
        # method's try:, so a half-built adapter would raise AttributeError
        # straight into the order path rather than skipping the feedback.
        sink = getattr(self, "_rejection_sink", None)
        if sink is None:
            return False
        try:
            from hft_platform.contracts.strategy import RiskFeedback

            sink.put_nowait(
                RiskFeedback(
                    intent_id=intent.intent_id if hasattr(intent, "intent_id") else 0,
                    strategy_id=intent.strategy_id,
                    symbol=intent.symbol,
                    reason_code=reason_code,
                    timestamp_ns=timebase.now_ns(),
                    side=side if side is not None else getattr(intent, "side", None),
                    was_approved=phantom_pending,
                )
            )
            return True
        except asyncio.QueueFull:
            self.metrics.rejection_sink_overflow_total.inc()
        except Exception:
            pass  # feedback must never crash order path
        return False

    def _audit_log_order(self, order_data: dict) -> None:
        """Non-blocking audit log for order lifecycle events. Skips silently if no writer."""
        if self._audit_writer is not None:
            try:
                self._audit_writer.log_order(order_data)
            except Exception:  # noqa: BLE001
                pass  # audit must never block or crash order dispatch
        # L8: forward to explanation assembler. Best-effort — exceptions never
        # propagate to the order path (assembler is observability-only).
        asm = self._explanation_assembler
        if asm is None:
            return
        try:
            event = order_data.get("event") if isinstance(order_data, dict) else None
            intent_type = order_data.get("intent_type") if isinstance(order_data, dict) else None
            order_key = order_data.get("order_key") if isinstance(order_data, dict) else None
            target_key = order_data.get("target_key") if isinstance(order_data, dict) else None
            if not order_key:
                return
            if event == "dispatched" and intent_type == "NEW":
                asm.on_command(client_order_id=str(order_key), command_payload=dict(order_data))
            elif event == "dispatched" and intent_type in {"CANCEL", "AMEND"}:
                # Cancel/Amend dispatched against a NEW order — record on the target's
                # explanation entry so the cancel attempt appears in the timeline.
                if target_key:
                    asm.on_cancel(client_order_id=str(target_key), cancel_payload=dict(order_data))
            elif event in {"cancel_no_op_already_inflight", "cancel_no_op_already_terminal"}:
                if target_key:
                    asm.on_cancel(client_order_id=str(target_key), cancel_payload=dict(order_data))
            elif event == "dispatch_failed":
                # Dispatch failure: still record on the originating order_key so
                # the explanation marks the rejected attempt.
                asm.on_cancel(client_order_id=str(order_key), cancel_payload=dict(order_data))
        except Exception:  # noqa: BLE001
            pass

    async def invalidate_live_orders(self, reason: str = "reconnect") -> int:
        """Mark all live orders as stale after broker session reset.

        After a broker reconnect, all pending orders are invalidated at the
        broker side. This clears the local tracking to prevent phantom entries.
        That the broker dropped them is assumed, not checked, so the orders are
        kept in ``_unproven_orders`` for the reduce-only gate until they are
        known to have ended (``_drop_ended_unproven``).

        NOTE: pending_fill_index is intentionally preserved — broker may replay
        fills for orders that were in-flight at disconnect time, and those fills
        still need strategy_id resolution via the pending fill index.
        """
        async with self._live_orders_lock:
            count = len(self.live_orders)
            if count > 0:
                # Do NOT call _remove_pending_fill — keep index alive for fill replay
                logger.warning(
                    "invalidating_live_orders_after_reconnect",
                    count=count,
                    reason=reason,
                    order_keys=list(self.live_orders.keys())[:10],
                    pending_fill_index_preserved=len(self._pending_fill_index),
                )
                now_mono = time.monotonic()
                unproven = self._get_unproven_orders()
                for key, (intent, side) in self._live_order_intents.items():
                    unproven[key] = _UnprovenOrder(intent, side, self.live_orders.get(key), now_mono)
                self.live_orders.clear()
                self._pending_order_keys.clear()
                self._live_orders_inserted_at.clear()
                self._live_order_intents.clear()
            # The keys held for the broker search went with live_orders. A search
            # already running reads this set after its listing returns, so it
            # finds nothing to act on with a pre-reconnect snapshot.
            verify = getattr(self, "_stale_verify", None)
            if verify:
                verify.clear()
                self._publish_held_for_verify()
            return count

    async def sweep_stale_live_orders(self) -> int:
        """Evict live_orders entries older than TTL (missed terminal callbacks).

        Returns the number of evicted entries.  Rate-limited to once per 60s.
        Called from the supervisor loop.

        2026-08-10: eviction alone is not enough. Two orders dispatched with
        broker ids, no terminal callback ever arrived (the SDK payload was
        being dropped at the type boundary), and this sweep logged
        ``evicted=2 remaining=0`` — while R47's ``_pending_buy`` stayed at 1
        and the strategy quoted nothing for two days. ``release_stale_phantom_
        pendings`` does not cover these: a phantom is a *dispatch failure*,
        and these dispatched successfully.

        So every stale eviction now also hands the pending slot back, via the
        same ``was_approved=False`` feedback the phantom janitor uses. The
        strategy dedups a late terminal callback for the released order against
        ``client_order_id`` so the slot is not paid for twice.

        2026-11-13: releasing at the TTL without asking the broker freed slots
        of orders that were still working (2026-09-03..10-03: four filled
        5.6-27 min later, three took R47 to +2). Stale keys now split:

        * A -- no broker ids, or the client cannot list working orders: released
          here, as before.
        * B -- a Trade with broker ids and a client that can list: held in
          ``live_orders`` and marked in ``_stale_verify``; one broker listing per
          sweep (the phantom lookup task) settles them in
          ``_settle_stale_verify``.

        A table still over ``_live_orders_max_size`` after this is logged and
        kept: an entry is the handle a cancel needs, and only a terminal state or
        the TTL rules above may remove it. ``execute_with_outcome`` refuses new
        NEW orders at capacity instead.
        """
        now_mono = time.monotonic()
        # The cancel watch runs on its own, shorter clock: a timed-out cancel is
        # judged after HFT_CANCEL_TIMEOUT_CONFIRM_S, which a once-a-minute check
        # would stretch to a minute. It always runs before eviction, while the
        # Trade handle is still held. A failure here never blocks the sweep.
        if now_mono - self._cancel_check_last_s >= self._cancel_check_interval_s:
            self._cancel_check_last_s = now_mono
            try:
                await self.check_unconfirmed_cancels()
            except Exception as exc:  # noqa: BLE001
                logger.warning("check_unconfirmed_cancels_error", error=str(exc))
            self._start_unknown_terminal_requery()
        if now_mono - self._live_orders_last_sweep_s < 60.0:
            return 0
        self._live_orders_last_sweep_s = now_mono
        cutoff = now_mono - self._live_orders_ttl_s
        evicted = 0
        # Collected under the lock, emitted after it: _send_dispatch_rejection
        # calls into the rejection sink's put_nowait and must not run while the
        # live-orders lock is held.
        orphaned_pendings: list[tuple[str, OrderIntent, Side]] = []
        filled_swept = 0
        can_list = getattr(self, "client", None) is not None and self._open_order_lister() is not None
        verify = self._get_stale_verify()
        held_for_verify = 0
        async with self._live_orders_lock:
            stale_keys = [
                k
                for k, ts in self._live_orders_inserted_at.items()
                if ts < cutoff and k not in self._pending_order_keys
            ]
            for k in stale_keys:
                held = self._live_order_intents.get(k)
                if (
                    can_list
                    and held is not None
                    and self.filled_qty_for(k) < held[0].qty
                    and self._is_broker_trade(self.live_orders.get(k))
                ):
                    # B: the broker may still hold this order; keep its slot
                    # until the listing says it is gone (_settle_stale_verify).
                    if k not in verify:
                        verify[k] = _StaleVerify(since=now_mono, recancels=0)
                        logger.warning(
                            "live_order_stale_held_for_verify",
                            order_key=k,
                            strategy_id=held[0].strategy_id,
                            symbol=held[0].symbol,
                            age_s=round(now_mono - self._live_orders_inserted_at[k], 1),
                        )
                    held_for_verify += 1
                    continue
                verify.pop(k, None)
                self.live_orders.pop(k, None)
                self._live_orders_inserted_at.pop(k, None)
                tracked = self._live_order_intents.pop(k, None)
                if tracked is not None:
                    if self.filled_qty_for(k) >= tracked[0].qty:
                        # Fully filled: the fill already gave the slot back via
                        # on_fill. Releasing again would free a slot a live order
                        # may occupy (2,169 spurious releases in 31 d, THESHOW).
                        filled_swept += 1
                        self._mark_finished(k)  # the fill already freed the slot
                    else:
                        orphaned_pendings.append((k, *tracked))
                self._remove_pending_fill(k)
                evicted += 1
            # Also prune _live_orders_inserted_at for keys no longer in live_orders
            orphaned = [k for k in self._live_orders_inserted_at if k not in self.live_orders]
            for k in orphaned:
                del self._live_orders_inserted_at[k]
        if held_for_verify:
            self._publish_held_for_verify()
        if (self._drop_ended_unproven() and can_list) or held_for_verify:
            self._start_broker_lookup(getattr(self, "_phantom_recovery_ttl_s", 300.0))
        if evicted > 0:
            logger.warning(
                "live_orders_stale_sweep",
                evicted=evicted,
                remaining=len(self.live_orders),
                ttl_s=self._live_orders_ttl_s,
                pendings_released=len(orphaned_pendings),
                filled_not_released=filled_swept,
            )
        if filled_swept:
            try:
                self.metrics.live_order_swept_after_fill_total.inc(filled_swept)
            except Exception:  # noqa: BLE001 — metric must never break order path
                pass
        for key, intent, side in orphaned_pendings:
            released = self._send_dispatch_rejection(
                intent,
                "live_order_ttl_expired",
                phantom_pending=False,
                side=side,
            )
            if released:
                # Only now is the slot known to be on its way back to the strategy.
                # If the feedback was dropped, the order's real terminal is the one
                # release the strategy will still get: do not zero it.
                self._mark_finished(key)
            try:
                self.metrics.live_order_ttl_releases_total.inc()
            except Exception:  # noqa: BLE001 — metric must never break order path
                pass
        if len(self.live_orders) > self._live_orders_max_size:
            async with self._live_orders_lock:
                overflow = max(0, len(self.live_orders) - self._live_orders_max_size)
                if overflow > 0:
                    logger.warning(
                        "live_orders_over_capacity_kept",
                        overflow=overflow,
                        live=len(self.live_orders),
                        max_size=self._live_orders_max_size,
                    )
        # Sweep orphaned pending-fill entries that never entered live_orders.
        # These arise when place_order fails before the order is registered in live_orders.
        now_mono = time.monotonic()
        with self._pending_fill_lock:
            expired_keys = [
                k for k, ts in self._pending_fill_registered_at.items() if (now_mono - ts) > self._pending_fill_ttl_s
            ]
            for k in expired_keys:
                self._pending_fill_registered_at.pop(k, None)
                for pkey, pending in list(self._pending_fill_index.items()):
                    filtered = [item for item in pending if item != k]
                    if len(filtered) != len(pending):
                        pending[:] = filtered
                    if not pending:
                        self._pending_fill_index.pop(pkey, None)
            if expired_keys:
                logger.warning(
                    "pending_fill_orphan_sweep",
                    evicted=len(expired_keys),
                    remaining_registered=len(self._pending_fill_registered_at),
                    remaining_index=len(self._pending_fill_index),
                )
                try:
                    self.metrics.pending_fill_expired_total.inc(len(expired_keys))
                except Exception:
                    pass
        return evicted

    async def _handle_dispatch_exception(self, *, intent: OrderIntent, cmd_id: int) -> bool:
        """Bug D' (2026-04-20): single-source exception handler for _api_worker.

        Phantom-candidate intents (NEW, FORCE_FLAT) take a hygienic path:
        log at WARNING (not ERROR), and do NOT inflate ``order_reject_total``
        or trip the global circuit breaker — the order may have reached the
        broker and counting it as a real reject corrupts dashboards, fires
        false Telegram CRITICAL alerts, and can stop a healthy strategy.

        Genuine non-phantom dispatch failures keep the original full-reject
        accounting (CB armed, reject metric inc'd, ERROR-level log). An order that
        failed before the broker was asked is one of them; True is returned for it.
        """
        order_key = f"{intent.strategy_id}:{intent.intent_id}"
        never_sent = order_key in self._unsent_orders
        self._unsent_orders.pop(order_key, None)
        is_phantom_candidate = intent.intent_type in (IntentType.NEW, IntentType.FORCE_FLAT) and not never_sent

        if not is_phantom_candidate:
            self._dedup_release(intent.idempotency_key)

        if is_phantom_candidate:
            logger.warning(
                "_api_worker: dispatch failed for phantom candidate",
                cmd_id=cmd_id,
                symbol=intent.symbol,
                exc_info=True,
            )
        else:
            logger.error(
                "_api_worker: dispatch failed for single order",
                cmd_id=cmd_id,
                symbol=intent.symbol,
                exc_info=True,
            )
            self.metrics.order_reject_total.inc()
            self.circuit_breaker.record_failure()
            self._update_cb_metric()
            self.strategy_cb_mgr.record_failure(intent.strategy_id)

        # Bug 23: phantom_pending=True keeps strategy pending elevated so the
        # strategy doesn't emit a duplicate while the broker may still fill.
        # The Bug D recovery janitor will release pending after TTL if no
        # callback arrives.
        # Only a phantom candidate (NEW / FORCE_FLAT) is reported: a failed
        # CANCEL or AMEND never took a slot, and its feedback would be applied
        # to ``feedback.side`` -- always BUY for a CANCEL (strategy/base.cancel).
        if is_phantom_candidate:
            self._send_dispatch_rejection(
                intent,
                "dispatch_failed",
                phantom_pending=True,
            )
        elif never_sent:
            self._remove_pending_fill(order_key)
            self._release_slot_feedback(intent, "dispatch_failed")

        if is_phantom_candidate:
            # The phantom must carry the side that went to the broker: a
            # FORCE_FLAT places on ``close_side`` (tracked with the live order),
            # which can differ from ``intent.side``. A FORCE_FLAT that failed
            # before it was tracked has no known side (-1, matches either).
            placed_side: int | None = None
            if intent.intent_type == IntentType.FORCE_FLAT:
                tracked = self._live_order_intents.get(f"{intent.strategy_id}:{intent.intent_id}")
                placed_side = _phantom_side(tracked[1]) if tracked is not None else -1
            # M4: append per-occurrence record under _phantom_lock so concurrent
            # ``resolve_phantom_fill`` / ``clear_phantom_candidate`` cannot
            # race with insert + capacity-eviction sweep.
            with self._phantom_lock:
                phantom_key = self._register_phantom(intent, placed_side)
                if self._phantom_record_count() > self._phantom_order_max:
                    self._evict_stale_phantom_records(max_age_s=3600.0)
            logger.warning(
                "phantom_order_candidate_dispatch_failed",
                strategy_id=intent.strategy_id,
                symbol=intent.symbol,
                order_key=phantom_key,
                cmd_id=cmd_id,
            )
            self.metrics.phantom_order_candidates_total.inc()

        # Clean up live_orders sentinel to prevent permanent slot occupation
        async with self._live_orders_lock:
            if self.live_orders.get(order_key) is _PENDING_SENTINEL:
                del self.live_orders[order_key]
                self._untrack_live_order_intent(order_key)
                self._pending_order_keys.discard(order_key)
        # NOTE: do NOT remove pending_fill for phantom candidates — the order
        # may have reached the broker and fills arriving later need the
        # pending_fill_index for strategy_id resolution.
        return never_sent

    def _note_unsent(self, order_key: str) -> None:
        """Remember that an order has not been given to the broker, until just before it is.

        An error before that point proves that no order exists, so nothing waits for one. Refused orders leave
        their key behind; the oldest are forgotten, and an error then counts as unconfirmed again.
        """
        if len(self._unsent_orders) >= 1024:
            del self._unsent_orders[next(iter(self._unsent_orders))]
        self._unsent_orders[order_key] = None

    # ── M4: phantom record helpers ────────────────────────────────────────
    # Multi-occurrence phantom storage. ``_phantom_records[key]`` is an
    # append-only list of ``_PhantomEntry``, so the same intent_id reused
    # within one process lifetime cannot overwrite a prior record.
    # ALL writes go through these helpers and ALL reads under ``_phantom_lock``.

    def _get_phantom_records(self) -> dict[str, list[_PhantomEntry]]:
        """M4: lazy accessor for the canonical phantom store.

        Tests construct OrderAdapter via ``__new__`` and seed only the
        slots they exercise. ``_phantom_records`` may not be present on
        those skeleton instances, so every helper that touches the
        canonical store goes through this accessor which auto-initialises
        on first use.
        """
        records = getattr(self, "_phantom_records", None)
        if records is None:
            records = {}
            self._phantom_records = records
        return records

    def _get_expired_phantoms(self) -> collections.deque[tuple[float, str, str, int]]:
        """Phantoms whose TTL ran out, newest last: ``(expired_at, key, symbol, side)``.

        An order whose ``place_order`` answer never came back stays live at the broker
        and can fill long after the TTL (THESHOW 2026-10-08: ordno of phantom 3767, TTL
        03:20Z, fill 04:36Z). Keeping the expiry lets that fill be claimed by its
        strategy instead of surfacing as UNKNOWN with the position invisible.
        """
        ledger = getattr(self, "_expired_phantom_ledger", None)
        if ledger is None:
            ledger = collections.deque(maxlen=_EXPIRED_PHANTOM_MAX)
            self._expired_phantom_ledger = ledger
        return ledger

    def _get_phantom_legacy_keys(self) -> dict[str, tuple[float, str]]:
        """M4: lazy accessor for the backwards-compat ``_phantom_order_keys``
        view. Same auto-init rationale as ``_get_phantom_records``.
        """
        view = getattr(self, "_phantom_order_keys", None)
        if view is None:
            view = {}
            self._phantom_order_keys = view
        return view

    def _get_phantom_legacy_intents(self) -> dict[str, OrderIntent]:
        """M4: lazy accessor for the backwards-compat ``_phantom_intents`` view."""
        view = getattr(self, "_phantom_intents", None)
        if view is None:
            view = {}
            self._phantom_intents = view
        return view

    def _register_phantom(self, intent: OrderIntent, side: int | None = None) -> str:
        """M4: append a new ``_PhantomEntry`` for ``intent``. Multiple
        registrations with the same key (same ``strategy_id:intent_id``)
        accumulate as separate list entries — none overwrites another.
        Returns the canonical phantom key (``"strategy_id:intent_id"``).
        Caller MUST be inside ``_phantom_lock`` already (insert is paired
        with a capacity-eviction sweep). ``side`` is the side placed at the
        broker; None means ``intent.side`` (a NEW), -1 means unknown.
        """
        phantom_key = f"{intent.strategy_id}:{intent.intent_id}"
        entry = _PhantomEntry(
            monotonic_ts=time.monotonic(),
            symbol=intent.symbol,
            created_ns=timebase.now_ns(),
            intent=intent,
            side=_phantom_side(intent.side if side is None else side),
        )
        records = self._get_phantom_records()
        records.setdefault(phantom_key, []).append(entry)
        # Backwards-compat: keep the legacy views aligned with the LAST
        # occurrence per key. The canonical multi-occurrence store remains
        # ``_phantom_records``; legacy code reading these dicts sees the
        # most recent occurrence (the pre-M4 contract).
        self._get_phantom_legacy_keys()[phantom_key] = (entry.monotonic_ts, entry.symbol)
        self._get_phantom_legacy_intents()[phantom_key] = entry.intent
        return phantom_key

    def _has_phantom_for(self, intent: OrderIntent) -> bool:
        """Whether a phantom candidate is currently registered for ``intent``.

        ``_call_api`` returns ``None`` for two very different outcomes: a
        mutating call that TIMED OUT (a phantom is registered, the order may
        have reached the broker) and a non-transient failure (nothing was
        registered, nothing reached the broker). The caller must tell them
        apart to decide whether releasing the strategy's pending slot is safe.
        """
        phantom_key = f"{intent.strategy_id}:{intent.intent_id}"
        with self._phantom_lock:
            return bool(self._get_phantom_records().get(phantom_key))

    def _evict_stale_phantom_records(self, max_age_s: float = 3600.0) -> int:
        """M4: drop ``_PhantomEntry`` items older than ``max_age_s``.
        Removes empty per-key lists. Caller MUST be inside ``_phantom_lock``.
        Returns the number of entries removed.
        """
        cutoff = time.monotonic() - max_age_s
        removed = 0
        empty_keys: list[str] = []
        records_dict = self._get_phantom_records()
        legacy_keys = self._get_phantom_legacy_keys()
        legacy_intents = self._get_phantom_legacy_intents()
        for key, records in records_dict.items():
            kept = [r for r in records if r.monotonic_ts > cutoff]
            removed += len(records) - len(kept)
            if kept:
                records_dict[key] = kept
                # Resync legacy views to the surviving last occurrence.
                last = kept[-1]
                legacy_keys[key] = (last.monotonic_ts, last.symbol)
                legacy_intents[key] = last.intent
            else:
                empty_keys.append(key)
        for key in empty_keys:
            records_dict.pop(key, None)
            legacy_keys.pop(key, None)
            legacy_intents.pop(key, None)
        return removed

    def _phantom_record_count(self) -> int:
        """M4: total number of ``_PhantomEntry`` items across all keys.
        Used by capacity-eviction. Caller MUST be inside ``_phantom_lock``.
        """
        return sum(len(records) for records in self._get_phantom_records().values())

    def _phantom_drop_key(self, key: str) -> None:
        """M4: drop ALL records for ``key`` and align legacy views.
        Caller MUST be inside ``_phantom_lock``.
        """
        self._get_phantom_records().pop(key, None)
        self._get_phantom_legacy_keys().pop(key, None)
        self._get_phantom_legacy_intents().pop(key, None)

    def _phantom_resync_legacy(self, key: str) -> None:
        """M4: legacy-view sync for ``key`` after popping one occurrence.
        If records remain, point the legacy dicts at the (new) last
        occurrence; if none remain, drop the key from all dicts.
        Caller MUST be inside ``_phantom_lock``.
        """
        records_dict = self._get_phantom_records()
        legacy_keys = self._get_phantom_legacy_keys()
        legacy_intents = self._get_phantom_legacy_intents()
        records = records_dict.get(key)
        if not records:
            records_dict.pop(key, None)
            legacy_keys.pop(key, None)
            legacy_intents.pop(key, None)
            return
        last = records[-1]
        legacy_keys[key] = (last.monotonic_ts, last.symbol)
        legacy_intents[key] = last.intent

    def _phantom_materialize_legacy(self) -> None:
        """M4: build ``_phantom_records`` entries from any legacy
        ``_phantom_order_keys`` rows that lack a canonical record.

        Some tests still seed the legacy view directly (with or without
        a paired ``_phantom_intents`` write); without this materialiser
        ``resolve_phantom_fill`` and ``release_stale_phantom_pendings``
        would silently miss those entries because they iterate the
        canonical store. Caller MUST be inside ``_phantom_lock``.
        """
        records_dict = self._get_phantom_records()
        legacy_keys = self._get_phantom_legacy_keys()
        legacy_intents = self._get_phantom_legacy_intents()
        for key, view in list(legacy_keys.items()):
            if key in records_dict:
                continue
            try:
                ts, symbol = view if isinstance(view, tuple) else (view, "")
            except (TypeError, ValueError):
                continue
            intent = legacy_intents.get(key)
            if intent is None:
                # Synthesise a minimal intent so feedback / FIFO logic
                # has something to work with. Strategy_id is parsed from
                # the key; intent_id is opportunistic (best-effort).
                strat = key.split(":", 1)[0] if ":" in key else key
                rest = key.split(":", 1)[1] if ":" in key else ""
                try:
                    intent_id = int(rest)
                except ValueError:
                    intent_id = 0
                intent = OrderIntent(
                    intent_id=intent_id,
                    strategy_id=strat,
                    symbol=symbol or "",
                    intent_type=IntentType.NEW,
                    side=Side.BUY,
                    price=0,
                    qty=0,
                )
            records_dict[key] = [
                _PhantomEntry(
                    monotonic_ts=float(ts),
                    symbol=symbol,
                    created_ns=0,
                    intent=intent,
                )
            ]

    async def release_stale_phantom_pendings(self, ttl_s: float | None = None) -> int:
        """Bug D (2026-04-20): settle phantoms past TTL so their slot is not held forever.

        Phantom-pending feedbacks (was_approved=True) keep strategy
        ``_pending_buy/_pending_sell`` counters elevated while waiting for a
        fill or cancel callback. When the broker never sends one, the strategy
        stays frozen; after ``ttl_s`` seconds the phantom is settled.

        The premise that a timed-out order "did not reach the exchange" was
        wrong on THESHOW (2026-10-05..06, SIM: 40 of 40 were accepted). Late
        Trades are bound and cancelled by ``_bind_late_trade``; but when the SDK
        answers with a timeout error and no Trade, nothing ever binds the order
        (2026-11-05: R47:33723 sat at the broker as 1B2839, was released here at
        the TTL, filled 6 min later, R47 -2 against max_pos=1). So when the
        client can list the broker's working orders, the slot is only handed
        back once the broker shows no such order; an order it does show is
        bound and cancelled, and its own terminal hands the slot back
        (``_settle_expired_phantoms``). Without that capability the old
        unconditional release applies.

        Returns the number of phantoms released by this call (a broker search
        runs in the background and releases from there). Called from the
        supervisor loop.
        """
        self._prune_expired_claims()
        # M4: materialise legacy-only entries (see ``resolve_phantom_fill``).
        with self._phantom_lock:
            self._phantom_materialize_legacy()
        if not self._get_phantom_records():
            return 0
        ttl = ttl_s if ttl_s is not None else self._phantom_recovery_ttl_s
        due = self._due_phantoms(ttl)
        if not due:
            return 0
        if self._open_order_lister() is None:
            return await self._release_phantoms(due, ttl)
        self._start_broker_lookup(ttl)
        return 0

    def _start_broker_lookup(self, ttl_s: float) -> None:  # precision-ok: monotonic seconds, not a price
        """Start the one background broker listing, unless it is already running.

        Shared by the phantom janitor and the stale live-order sweep: whichever
        asks first starts it, and the task reads both the due phantoms and the
        held live orders after its listing returns, so one call serves both.
        """
        task = getattr(self, "_phantom_lookup_task", None)
        if task is None or task.done():
            self._phantom_lookup_task = asyncio.get_running_loop().create_task(
                self._settle_expired_phantoms(ttl_s), name="phantom_broker_lookup"
            )

    def _get_stale_verify(self) -> dict[str, _StaleVerify]:
        """Lazy accessor: adapters built with ``__new__`` (tests) have no verify set."""
        verify = getattr(self, "_stale_verify", None)
        if verify is None:
            verify = {}
            self._stale_verify = verify
        return verify

    def _get_forgotten_claims(self) -> collections.OrderedDict[str, float]:
        """Lazy accessor for keys whose claim was dropped unsettled."""
        forgotten = getattr(self, "_forgotten_claims", None)
        if forgotten is None:
            forgotten = collections.OrderedDict()
            self._forgotten_claims = forgotten
        return forgotten

    def _get_expired_claims(self) -> collections.OrderedDict[str, _PhantomClaim]:
        """Lazy accessor for claims made through the expired-phantom ledger."""
        claims = getattr(self, "_expired_claims", None)
        if claims is None:
            claims = collections.OrderedDict()
            self._expired_claims = claims
        return claims

    def _due_phantoms(self, ttl_s: float) -> list[tuple[str, _PhantomEntry]]:
        """Phantom records at least ``ttl_s`` seconds old (snapshot; nothing removed)."""
        now_mono = time.monotonic()
        with self._phantom_lock:
            return [
                (pkey, record)
                for pkey, records in self._get_phantom_records().items()
                for record in records
                if (now_mono - record.monotonic_ts) >= ttl_s
            ]

    def _open_order_lister(self) -> Callable[[], Any] | None:
        """The client's ``list_open_orders``, or None when it cannot list them.

        Read from the client's class: the capability is a method the broker
        client defines, not an attribute any object (a mock, a no-op client)
        answers to.
        """
        if not callable(getattr(type(self.client), "list_open_orders", None)):
            return None
        fn = getattr(self.client, "list_open_orders", None)
        return fn if callable(fn) else None

    async def _settle_expired_phantoms(self, ttl_s: float) -> None:
        """One broker listing: settle TTL-expired phantoms and stale live orders held for it.

        Phantoms: bind what the broker holds, release the rest. Held live orders:
        see ``_settle_stale_verify``.
        """
        asked_at = time.monotonic()
        try:
            trades = await self._list_open_orders_once()
        except Exception:  # noqa: BLE001 — a background task: log it, the next sweep retries
            logger.error("broker_open_order_lookup_crashed", exc_info=True)
            trades = None
        try:
            await self._settle_expired_phantoms_once(ttl_s, trades)
        except Exception:  # noqa: BLE001 — a background task: log it, the next sweep retries
            logger.error("phantom_broker_lookup_crashed", exc_info=True)
            self._count_phantom_bound("lookup_failed")
        try:
            await self._settle_stale_verify(trades)
        except Exception:  # noqa: BLE001 — held keys stay held; the next sweep retries
            logger.error("live_order_stale_verify_crashed", exc_info=True)
        if trades is not None:
            self._settle_unproven_orders(trades, asked_at)

    def _get_unproven_orders(self) -> dict[str, _UnprovenOrder]:
        """Lazy accessor: adapters built with ``__new__`` (tests) have no such store."""
        unproven = getattr(self, "_unproven_orders", None)
        if unproven is None:
            unproven = {}
            self._unproven_orders = unproven
        return unproven

    def _drop_ended_unproven(self) -> dict[str, _UnprovenOrder]:
        """Forget reconnect-cleared orders that ended; return the ones still in doubt.

        Ended: a terminal status or the completing fill arrived, or the live-order
        TTL passed with no listing showing the order. The TTL bounds how long an
        order the broker really dropped can hold back a close.
        """
        unproven = self._get_unproven_orders()
        if unproven:
            cutoff = time.monotonic() - getattr(self, "_live_orders_ttl_s", 300.0)
            for key, order in list(unproven.items()):
                if order.since < cutoff or self.order_finished(key) or self.filled_qty_for(key) >= order.intent.qty:
                    del unproven[key]
        return unproven

    def _settle_unproven_orders(self, trades: list[Any], asked_at: float) -> None:  # precision-ok: monotonic seconds
        """Check the reconnect-cleared orders against one listing of the broker's working orders.

        A listing asked for before the reconnect may predate an order, so it proves
        nothing about it. An order that was sent but never answered has no id to look
        for; its TTL decides. An order the broker no longer works may have filled, so
        its deals get the same grace as after an unclear terminal before it stops
        counting.
        """
        now_mono = time.monotonic()
        grace_s = _UNKNOWN_TERMINAL_GRACE_NS / 1e9  # precision-time
        gone_since = now_mono - getattr(self, "_live_orders_ttl_s", 300.0) + grace_s
        unproven = self._drop_ended_unproven()
        for key, order in list(unproven.items()):
            if order.since > asked_at or not self._is_broker_trade(order.trade):
                continue
            listed = self._match_stale_trade(key, order.trade, trades) is not None
            unproven[key] = order._replace(since=now_mono if listed else min(order.since, gone_since))

    async def _list_open_orders_once(self) -> list[Any] | None:
        """The broker's working orders, off the loop, or None when they are unknown."""
        lister = self._open_order_lister()
        if lister is None:
            return None
        try:
            return require_open_orders(
                await asyncio.wait_for(
                    self._run_blocking_call(lister),
                    timeout=getattr(self, "_phantom_lookup_timeout_s", 25.0),
                )
            )
        except Exception as exc:  # noqa: BLE001 — any failure means "broker state unknown": keep the slot
            logger.warning("phantom_broker_lookup_failed", error=repr(exc))
            return None

    async def _settle_expired_phantoms_once(self, ttl_s: float, trades: list[Any] | None) -> None:
        due = self._due_phantoms(ttl_s)  # re-read: a fill or a late Trade may have settled some meanwhile
        if not due:
            return
        if trades is None:
            self._count_phantom_bound("lookup_failed")
            max_hold = getattr(self, "_phantom_lookup_max_hold_s", 1800.0)
            now_mono = time.monotonic()
            overdue = [(k, r) for k, r in due if (now_mono - r.monotonic_ts) >= ttl_s + max_hold]
            if overdue:
                await self._release_phantoms(overdue, ttl_s)
            return
        release: list[tuple[str, _PhantomEntry]] = []
        leftovers: list[tuple[str, _PhantomEntry]] = []
        claimed: set[int] = set()
        for pkey, record in due:
            if record.claim is not None:
                # Its claimed fill already freed the slot, and parameters are not
                # identity: an order with the same contract/side/qty/price may be
                # an unclaimed twin's. Only a listed order carrying the claimed
                # ordno is this one (``_bind_late_trade`` then confirms it).
                own = self._match_claimed_ordno(pkey, record.claim, trades, claimed)
                if own is None:
                    leftovers.append((pkey, record))  # tried by parameters after the unclaimed ones
                    continue
                claimed.add(id(own))
                self._count_phantom_bound("found_open")
                logger.warning("phantom_found_open_at_broker", order_key=pkey, symbol=record.symbol, by="ordno")
                self._spawn_phantom_bind(record.intent, own)
                continue
            match = self._match_open_order(pkey, record, trades, claimed)
            if match is _AMBIGUOUS_MATCH:
                self._count_phantom_bound("lookup_ambiguous")
                logger.warning("phantom_broker_lookup_ambiguous", order_key=pkey, symbol=record.symbol)
                continue  # held; retried next sweep, released after the max hold
            if match is None:
                release.append((pkey, record))
                continue
            claimed.add(id(match))
            self._count_phantom_bound("found_open")
            logger.warning("phantom_found_open_at_broker", order_key=pkey, symbol=record.symbol)
            self._spawn_phantom_bind(record.intent, match)
        # A claimed record whose ordno is not listed may still have its OWN order
        # working (the claim was another order's fill). Unclaimed twins took their
        # parameter matches first; what is left and fits this record uniquely is
        # bound, and ``_bind_late_trade`` judges the claim (misattributed: cancel,
        # mark finished, page). Two fits: held, released at the max hold.
        max_hold = getattr(self, "_phantom_lookup_max_hold_s", 1800.0)
        now_mono = time.monotonic()
        for pkey, record in leftovers:
            match = self._match_open_order(pkey, record, trades, claimed)
            if match is _AMBIGUOUS_MATCH:
                self._count_phantom_bound("lookup_ambiguous")
                if (now_mono - record.monotonic_ts) >= ttl_s + max_hold:
                    logger.error(
                        "phantom_claim_ambiguous_released",
                        order_key=pkey,
                        symbol=record.symbol,
                        claimed_ordno=record.claim.ordno if record.claim is not None else "",
                    )
                    release.append((pkey, record))
                else:
                    logger.warning(
                        "phantom_broker_lookup_ambiguous", order_key=pkey, symbol=record.symbol, claimed=True
                    )
                continue
            if match is None:
                release.append((pkey, record))  # dropped; its claim waits for a late Trade
                continue
            claimed.add(id(match))
            self._count_phantom_bound("found_open")
            logger.warning("phantom_found_open_at_broker", order_key=pkey, symbol=record.symbol, by="params_claimed")
            self._spawn_phantom_bind(record.intent, match)
        if release:
            await self._release_phantoms(release, ttl_s)

    def _match_claimed_ordno(self, order_key: str, claim: _PhantomClaim, trades: list[Any], claimed: set[int]) -> Any:
        """The one listed order whose ids contain the claim's ordno, else None."""
        if not claim.ordno:
            return None
        hits = [
            t
            for t in trades
            if id(t) not in claimed
            and claim.ordno in self._broker_ids_of(t)
            and not self._trade_bound_elsewhere(t, order_key)
        ]
        return hits[0] if len(hits) == 1 else None

    def _custom_field_token_for(self, order_key: str) -> str | None:
        """The ``custom_field`` token this order was sent with, if still mapped."""
        with self._order_id_map_lock:
            for token, key in self.order_id_map.items():
                if key == order_key and len(token) == 6:
                    return token
        return None

    @staticmethod
    def _sdk_field(obj: Any, name: str) -> Any:
        if obj is None:
            return None
        return obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)

    def _match_open_order(self, order_key: str, record: _PhantomEntry, trades: list[Any], claimed: set[int]) -> Any:
        """The broker order that is this phantom: a Trade, None, or ``_AMBIGUOUS_MATCH``.

        When the SDK echoes ``custom_field`` (any listed order carries one),
        only the order with this phantom's token matches. Otherwise one order
        with the same contract, side, quantity and price, not bound to any
        platform order, is a match; two or more are ambiguous and the slot is
        held.

        A listed order that carries neither an echoed token nor a contract to compare (a Fubon
        ``FubonOrderRecord`` whose row echoed no ``user_def``: its product code is not the trading
        symbol) can be this phantom or not and nothing here can tell; one such order in the listing
        holds the slot (``_AMBIGUOUS_MATCH``) unless another listed order carries the token. The
        phantom is judged gone only when its token, or its broker id, is proven absent.
        """
        intent = record.intent
        token = self._custom_field_token_for(order_key)
        try:
            code = self._resolve_broker_contract_code(intent)
        except Exception:  # noqa: BLE001 — fall back to the platform symbol
            code = intent.symbol
        codec = self._broker_codec
        action = codec.encode_side(intent.side) if codec is not None else ("Buy" if intent.side == Side.BUY else "Sell")
        # An SDK that echoes custom_field on any listed order echoes it on all:
        # then an order without one was not placed by the platform (a manual
        # order on the same account) and must never be taken over.
        echoes = any(self._sdk_field(self._sdk_field(t, "order"), "custom_field") for t in trades)
        candidates: list[Any] = []
        unverifiable = False
        for trade in trades:
            if id(trade) in claimed:
                continue
            order = self._sdk_field(trade, "order")
            if self._trade_bound_elsewhere(trade, order_key):
                continue
            field = self._sdk_field(order, "custom_field")
            contract = self._sdk_field(trade, "contract")
            if echoes:
                if token and field and str(field) == token:
                    return trade
                if not field and not self._sdk_field(contract, "code"):
                    unverifiable = True
                continue
            if not self._sdk_field(contract, "code"):
                unverifiable = True
                continue
            raw_action = self._sdk_field(order, "action")
            if str(self._sdk_field(contract, "code") or "") not in {code, intent.symbol}:
                continue
            if str(getattr(raw_action, "value", raw_action)) != str(action):
                continue
            if self._sdk_field(order, "quantity") != intent.qty:
                continue
            price = self._sdk_field(order, "price")
            if price is None or self.price_codec.scale(intent.symbol, price) != intent.price:
                continue
            candidates.append(trade)
        if len(candidates) == 1 and not unverifiable:
            return candidates[0]
        return _AMBIGUOUS_MATCH if candidates or unverifiable else None

    def _trade_bound_elsewhere(self, trade: Any, order_key: str) -> bool:
        """True when one of the trade's broker ids already maps to another platform order."""
        ids: list[Any] = []
        for holder in (trade, self._sdk_field(trade, "order"), self._sdk_field(trade, "status")):
            for name in ("seq_no", "seqno", "ord_no", "ordno", "id"):
                val = self._sdk_field(holder, name)
                if val:
                    ids.append(val)
        with self._order_id_map_lock:
            return any(self.order_id_map.get(str(v), order_key) != order_key for v in ids)

    @staticmethod
    def _broker_ids_of(trade: Any) -> set[str]:
        """Every broker id ``_register_broker_ids`` maps for ``trade``, as strings.

        Trade level and ``order``: seq_no/seqno/ord_no/ordno/order_id/id;
        ``status``: id/seq_no/seqno/ord_no/ordno. Falsy values are skipped.
        """
        ids: set[str] = set()
        if trade is None:
            return ids
        id_keys = ("seq_no", "seqno", "ord_no", "ordno", "order_id", "id")
        status_keys = ("id", "seq_no", "seqno", "ord_no", "ordno")
        for field, keys in (("", id_keys), ("order", id_keys), ("status", status_keys)):
            holder = trade
            if field:
                holder = trade.get(field) if isinstance(trade, dict) else getattr(trade, field, None)
            if holder is None:
                continue
            for key in keys:
                value = holder.get(key) if isinstance(holder, dict) else getattr(holder, key, None)
                if (type(value) is int and value > 0) or (isinstance(value, str) and value and value == value.strip()):
                    ids.add(str(value))
        return ids

    def _is_broker_trade(self, trade: Any) -> bool:
        """A real broker Trade (not a placeholder) that carries broker ids."""
        if trade is None or trade is _PENDING_SENTINEL or trade is _TERMINAL_BEFORE_REGISTERED:
            return False
        return bool(self._broker_ids_of(trade))

    def _match_stale_trade(self, order_key: str, held: Any, trades: list[Any]) -> Any:
        """The listed order that is ``held``: a Trade, None, or ``_AMBIGUOUS_MATCH``.

        A listed order matches when it carries every broker id the platform
        holds for this order and none of its ids is bound to another platform
        order (a recycled id: THESHOW 2026-11-12/13, the day session reissued
        night-session seqnos). One shared id is not enough. A listed order that
        carries every held id but has an id bound elsewhere, or two that carry
        them, is ``_AMBIGUOUS_MATCH`` (held), never "gone".
        """
        held_ids = self._broker_ids_of(held)
        if not held_ids:
            return None
        carrying = [t for t in trades if held_ids <= self._broker_ids_of(t)]
        matches = [t for t in carrying if not self._trade_bound_elsewhere(t, order_key)]
        if len(matches) == 1 and len(carrying) == 1:
            return matches[0]
        # A listed order carrying every held id but also bound to another platform
        # order may still be this one: not proof it is gone -- hold it.
        return _AMBIGUOUS_MATCH if carrying else None

    async def _settle_stale_verify(self, trades: list[Any] | None) -> None:
        """Act on the broker listing for every stale live order held for it.

        * listed open (``_match_stale_trade``): re-cancel with the held Trade,
          keep the slot, start a new TTL; at most ``_STALE_RECANCEL_CAP`` times;
        * not listed: release the slot (verified gone);
        * listing failed, ambiguous, or open past the cap: keep holding; once
          the order is ``ttl + _phantom_lookup_max_hold_s`` old (since its last
          TTL start), release it unverified with an ERROR.

        No fill is synthesised and no exposure changes here. A key that ended
        meanwhile left the set in ``_untrack_live_order_intent``.
        """
        verify = self._get_stale_verify()
        if not verify:
            return
        now_mono = time.monotonic()
        ttl_s = getattr(self, "_live_orders_ttl_s", 300.0)
        max_hold_s = getattr(self, "_phantom_lookup_max_hold_s", 1800.0)
        recancel: list[tuple[str, Any, OrderIntent, int]] = []
        released: list[tuple[str, OrderIntent, Side, bool, _StaleVerify]] = []
        async with self._live_orders_lock:
            for key, state in list(verify.items()):
                trade = self.live_orders.get(key)
                tracked = self._live_order_intents.get(key)
                if not self._is_broker_trade(trade) or tracked is None:
                    # Ended by a path that did not untrack it: nothing to release.
                    verify.pop(key, None)
                    self._count_stale_verify("terminal_during_verify")
                    continue
                if self._live_orders_inserted_at.get(key, state.since) > now_mono - ttl_s:
                    # Re-cancelled within its current TTL: a lookup another key or a
                    # phantom started must not spend this key's re-cancel budget.
                    continue
                if trades is None:
                    outcome = "lookup_failed"
                else:
                    match = self._match_stale_trade(key, trade, trades)
                    outcome = "gone" if match is None else "ambiguous" if match is _AMBIGUOUS_MATCH else "found_open"
                self._count_stale_verify(outcome)
                if outcome == "gone":
                    released.append((key, tracked[0], tracked[1], True, state))
                elif outcome == "found_open" and state.recancels < _STALE_RECANCEL_CAP:
                    verify[key] = state._replace(recancels=state.recancels + 1)
                    self._live_orders_inserted_at[key] = now_mono  # a new TTL
                    recancel.append((key, trade, tracked[0], state.recancels + 1))
                    continue
                elif now_mono - self._live_orders_inserted_at.get(key, state.since) >= ttl_s + max_hold_s:
                    self._count_stale_verify("released_unverified")
                    released.append((key, tracked[0], tracked[1], False, state))
                else:
                    logger.warning(
                        "live_order_stale_still_held",
                        order_key=key,
                        outcome=outcome,
                        recancels=state.recancels,
                        held_s=round(now_mono - state.since, 1),
                    )
                    continue
                verify.pop(key, None)
                self.live_orders.pop(key, None)
                self._live_orders_inserted_at.pop(key, None)
                self._live_order_intents.pop(key, None)
                self._remove_pending_fill(key)
        self._publish_held_for_verify()
        for key, intent, side, verified, state in released:
            self._release_stale(key, intent, side, verified=verified, state=state, now_mono=now_mono)
        for key, trade, intent, attempt in recancel:
            await self._recancel_stale(key, trade, intent, attempt)

    def _release_stale(
        self,
        key: str,
        intent: OrderIntent,
        side: Side,
        *,
        verified: bool,
        state: _StaleVerify,
        now_mono: float,  # precision-ok: monotonic seconds, not a price
    ) -> None:
        """Hand back the slot of a held stale order (already out of ``live_orders``).

        The RiskFeedback reason stays ``live_order_ttl_expired``: the strategy
        keys its late-terminal dedup on that exact code (r47_maker.py:751).
        """
        if verified:
            self._admission_terminal_for_key(key)
        if self._send_dispatch_rejection(intent, "live_order_ttl_expired", phantom_pending=False, side=side):
            self._mark_finished(key)  # the order's own terminal, if it ever comes, releases nothing
        reason = "live_order_ttl_expired_verified_gone" if verified else "live_order_released_unverified"
        fields: dict[str, Any] = {
            "order_key": key,
            "strategy_id": intent.strategy_id,
            "symbol": intent.symbol,
            "side": str(side),
            "held_s": round(now_mono - state.since, 1),
            "recancels": state.recancels,
        }
        if verified:
            logger.warning(reason, **fields)
        else:
            # A person must compare the broker's working orders with the platform:
            # the slot is free while the order may still be live.
            logger.error(reason, **fields)
            try:
                self.metrics.live_order_ttl_releases_total.inc()
            except Exception as exc:  # noqa: BLE001 — metric must never break order path
                logger.debug("metric_update_failed", metric="live_order_ttl_releases_total", error=repr(exc))
        self._audit_log_order(
            {
                "event": "live_order_released",
                "intent_type": "NEW",
                "order_key": key,
                "symbol": intent.symbol,
                "side": str(side),
                "price": intent.price,
                "qty": intent.qty,
                "strategy_id": intent.strategy_id,
                "details": f"reason={reason} recancels={state.recancels}",
            }
        )

    async def _recancel_stale(self, key: str, trade: Any, intent: OrderIntent, attempt: int) -> None:
        """Cancel again an order the broker still lists open (HALT allows cancels).

        Not put on the cancel watch: the next sweep's listing is this cancel's
        check, so it is not retried or paged a second time from there.
        """
        cancel_intent = dataclasses.replace(
            intent, intent_type=IntentType.CANCEL, target_order_id=key, reason="stale_verify_recancel"
        )
        self._mark_cancel_inflight(key)
        try:
            result = await self._call_api("cancel_order", self.client.cancel_order, trade, intent=cancel_intent)
        except Exception as exc:  # noqa: BLE001 — a failed re-cancel is retried by the next listing
            logger.warning("live_order_stale_recancel_error", order_key=key, error=repr(exc))
            result = None
        if result is _CANCEL_TIMED_OUT:
            label = "timeout"  # may have landed; stays in flight until its TTL or terminal
        elif result is None or result is _GUARD_TIMEOUT:
            label = "failed"
            self._clear_cancel_inflight(key)
        else:
            label = "sent"
            try:
                self.metrics.order_actions_total.labels(type="cancel").inc()
            except Exception as exc:  # noqa: BLE001 — metric must never break order path
                logger.debug("metric_update_failed", metric="order_actions_total", error=repr(exc))
            self.rate_limiter.record()
            self.per_symbol_rate_limiter.record(intent.symbol)
        logger.warning(
            "live_order_stale_recancel",
            order_key=key,
            strategy_id=intent.strategy_id,
            symbol=intent.symbol,
            attempt=attempt,
            result=label,
        )
        self._audit_log_order(
            {
                "event": "cancel_stale_verify",
                "intent_type": "CANCEL",
                "order_key": key,
                "target_key": key,
                "symbol": intent.symbol,
                "strategy_id": intent.strategy_id,
                "details": f"attempt={attempt} result={label}",
            }
        )

    async def _release_phantoms(self, due: list[tuple[str, _PhantomEntry]], ttl_s: float) -> int:
        """Hand the slot back for these phantom records (the pre-lookup TTL release)."""
        now_mono = time.monotonic()
        released = 0
        # P0-E2 + M4: per-occurrence evict under _phantom_lock, emit feedback
        # after. ``_send_dispatch_rejection`` calls into
        # _rejection_sink.put_nowait; we intentionally release the lock
        # before that to avoid holding the phantom lock across queue I/O.
        expired: list[tuple[str, OrderIntent]] = []
        unverified: list[tuple[str, str, _PhantomClaim]] = []
        with self._phantom_lock:
            records_dict = self._get_phantom_records()
            for pkey, record in due:
                records = records_dict.get(pkey)
                if not records or not any(r is record for r in records):
                    continue  # settled meanwhile (fill claim, late Trade bind)
                records_dict[pkey] = [r for r in records if r is not record]
                if records_dict[pkey]:
                    self._phantom_resync_legacy(pkey)
                else:
                    self._phantom_drop_key(pkey)
                if record.claim is not None:
                    # Its claimed fill already freed the slot; no Trade came to
                    # confirm the claim. No second release, and it cannot claim
                    # another fill; the claim waits for a late Trade (below).
                    unverified.append((pkey, record.symbol, record.claim))
                    continue
                expired.append((pkey, record.intent))
                placed = record.side if record.side != -1 else _phantom_side(record.intent.side)
                self._get_expired_phantoms().append((now_mono, pkey, record.symbol, placed))
        for pkey, symbol, claim in unverified:
            # Still unsettled: a Trade that comes back after the TTL is judged
            # against it (``_bind_late_trade``) -- confirmed, no cancel; refuted,
            # cancelled and marked finished. Counted ``unverified`` only if no
            # Trade comes within the retention window (``_prune_expired_claims``).
            self._stash_expired_claim(pkey, claim)
            logger.warning(
                "phantom_claim_kept_after_ttl",
                phantom_key=pkey,
                symbol=symbol,
                claimed_ordno=claim.ordno,
                ttl_s=ttl_s,
            )
        for _pkey, intent in expired:
            # After this the record can no longer claim a fill: a late fill for
            # the order reaches the router as strategy UNKNOWN.
            self._audit_log_order(
                {
                    "event": "phantom_expired",
                    "intent_type": intent.intent_type.name,
                    "order_key": _pkey,
                    "symbol": intent.symbol,
                    "side": str(intent.side),
                    "price": intent.price,
                    "qty": intent.qty,
                    "strategy_id": intent.strategy_id,
                    "error": f"phantom_ttl_{ttl_s:g}s",
                }
            )
            # No Trade, no error, nothing bound, for the whole TTL: this one is a
            # dead letter, and the only kind a timeout produces.
            self.metrics.order_reject_total.inc()
            await self._add_to_dlq(intent, RejectionReason.OUTCOME_UNRESOLVED, f"phantom_ttl_{ttl_s:g}s")
            if intent.intent_type == IntentType.NEW and self._send_dispatch_rejection(
                intent,
                "phantom_recovery_ttl_expired",
                phantom_pending=False,
            ):
                # The slot is back with the strategy; whatever status the order
                # gets later must not release it again. (A dropped feedback leaves
                # the real terminal as the only release, so it is not recorded.)
                self._mark_finished(_pkey)
            released += 1
            try:
                self.metrics.phantom_recovery_releases_total.inc()
            except Exception:
                pass
        if released:
            logger.warning(
                "phantom_recovery_swept",
                released=released,
                ttl_s=ttl_s,
                remaining=len(self._get_phantom_records()),
            )
        return released

    @staticmethod
    def _trade_has_broker_ids(trade: Any) -> bool:
        """True when ``trade`` carries any broker order id (read only; nothing is kept)."""
        names = ("seq_no", "seqno", "ord_no", "ordno", "order_id", "id")
        for holder in (
            trade,
            *(trade.get(sub) if isinstance(trade, dict) else getattr(trade, sub, None) for sub in ("order", "status")),
        ):
            if holder is None:
                continue
            for name in names:
                if holder.get(name) if isinstance(holder, dict) else getattr(holder, name, None):
                    return True
        return False

    def _late_place_reporter(self, intent: OrderIntent | None, start_ns: int) -> Callable[[str, Any], None] | None:
        """Callback for ``_run_blocking_call``: report a place_order answer that came after the timeout."""
        if intent is None:
            return None

        def _report(kind: str, value: Any) -> None:
            elapsed_ns = time.perf_counter_ns() - start_ns
            elapsed_s = elapsed_ns / 1e9
            try:
                has_ids = kind == "trade" and self._trade_has_broker_ids(value)
            except Exception:  # noqa: BLE001 — an odd SDK object must not cost the whole report
                has_ids = False
            order_key = f"{intent.strategy_id}:{intent.intent_id}"
            # When the broker stamped the order, beside when we sent it: a stamp
            # near the send means the order sat at the broker and the answer was
            # slow to come back; a stamp near the answer means it queued before
            # the broker took it. Raw SDK value, no timezone assumed.
            order_datetime = ""
            if kind == "trade":
                try:
                    status = value.get("status") if isinstance(value, dict) else getattr(value, "status", None)
                    stamp = (
                        status.get("order_datetime")
                        if isinstance(status, dict)
                        else getattr(status, "order_datetime", None)
                    )
                    order_datetime = "" if stamp is None else str(stamp)
                except Exception:  # noqa: BLE001 — an odd SDK object must not cost the whole report
                    order_datetime = ""
                if self.latency:
                    # The real duration; api_place_order stopped at the timeout.
                    self.latency.record(
                        "api_place_order_late",
                        elapsed_ns,
                        trace_id=intent.trace_id,
                        symbol=intent.symbol,
                        strategy_id=intent.strategy_id,
                    )
            logger.warning(
                "place_order_late_result",
                order_key=order_key,
                symbol=intent.symbol,
                kind=kind,
                elapsed_s=round(elapsed_s, 1),
                has_ids=has_ids,
                sent_at_ns=timebase.now_ns() - elapsed_ns,
                order_datetime=order_datetime,
            )
            try:
                self.metrics.place_order_late_result_total.labels(kind=kind).inc()
            except Exception:  # noqa: BLE001 — a metric must never break the order path
                pass
            row: dict[str, Any] = {
                "event": "late_result",
                "intent_type": intent.intent_type.name,
                "order_key": order_key,
                "symbol": intent.symbol,
                "side": str(intent.side),
                "price": intent.price,
                "qty": intent.qty,
                "strategy_id": intent.strategy_id,
                "details": f"kind={kind} elapsed_s={elapsed_s:.1f} has_ids={has_ids}",
            }
            if kind == "error":
                row["error"] = type(value).__name__
            self._audit_log_order(row)
            if intent.intent_type not in (IntentType.NEW, IntentType.FORCE_FLAT):
                return
            if kind == "trade" and has_ids:
                self._spawn_phantom_bind(intent, value)
            elif kind == "cancelled_before_send" or (kind == "error" and not self._error_may_have_sent(value)):
                self._release_unsent_phantom(intent)
            else:
                self._count_phantom_bound("kept_for_ttl")

        return _report

    @staticmethod
    def _error_may_have_sent(exc: Any) -> bool:
        """True when an SDK error does not prove the order never reached the broker.

        A request that timed out inside the SDK may still have been accepted;
        so may one the SDK itself reports as ``OrderOutcomeUnknownError``
        (matched by class name so this module imports no SDK). Anything else
        the SDK raised (session not up, token, validation) was refused before
        an order existed.
        """
        if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
            return True
        if OrderAdapter._is_outcome_unknown(exc):
            return True
        text = str(exc).lower()
        return "timeout" in text or "timed out" in text

    @staticmethod
    def _is_outcome_unknown(exc: Any) -> bool:
        return any(cls.__name__ == "OrderOutcomeUnknownError" for cls in type(exc).__mro__)

    def _has_unbound_phantom(self, strategy_id: str, symbol: str) -> bool:
        """True while a timed-out place_order of this strategy and symbol awaits its Trade."""
        with self._phantom_lock:
            self._phantom_materialize_legacy()
            for pkey, records in self._get_phantom_records().items():
                if not pkey.startswith(f"{strategy_id}:"):
                    continue
                if any(r.symbol == symbol for r in records):
                    return True
        return False

    def _count_phantom_bound(self, outcome: str) -> None:
        try:
            self.metrics.phantom_bound_total.labels(outcome=outcome).inc()
        except Exception:  # noqa: BLE001 — a metric must never break the order path
            pass

    def _take_phantom_record(self, order_key: str) -> bool:
        """Remove the oldest phantom record for ``order_key``; True when one existed.

        True means a record existed; the strategy still holds the pending slot
        unless that record carries a fill claim (see ``_pop_phantom_record``).
        """
        return self._pop_phantom_record(order_key) is not None

    def _pop_phantom_record(self, order_key: str) -> _PhantomEntry | None:
        """Remove and return the oldest phantom record for ``order_key``, if any.

        A record with ``claim`` set gave its slot back through the claimed fill
        (``on_fill``); one without still holds it (the TTL sweep removes the
        record when it gives the slot back).
        """
        with self._phantom_lock:
            records = self._get_phantom_records().get(order_key)
            if not records:
                return None
            record = records.pop(0)
            self._phantom_resync_legacy(order_key)
            return record

    def _count_phantom_claim(self, outcome: str) -> None:
        try:
            self.metrics.phantom_claim_total.labels(outcome=outcome).inc()
        except Exception as exc:  # noqa: BLE001 — a metric must never break the order path
            logger.debug("metric_update_failed", metric="phantom_claim_total", error=repr(exc))

    @staticmethod
    def _claim_of(fill_event: Any) -> _PhantomClaim:
        """The identity a fill carries for a later check against the phantom's Trade."""
        ordno = getattr(fill_event, "order_id", "")
        qty = getattr(fill_event, "qty", 0)
        ts_ns = getattr(fill_event, "match_ts_ns", 0)
        return _PhantomClaim(
            ordno=ordno if isinstance(ordno, str) else "",
            qty=qty if isinstance(qty, int) else 0,
            fill_ts_ns=ts_ns if isinstance(ts_ns, int) else 0,
            claimed_at=time.monotonic(),
        )

    @staticmethod
    def _order_datetime_ns(trade: Any) -> int | None:
        """``trade.status.order_datetime`` as epoch ns, or None when absent or unreadable.

        Shioaji 1.7.11 gives an aware Asia/Taipei time (+08:00), as a ``datetime``
        or its ISO text; an aware value is taken as is. A naive one is pinned to
        Asia/Taipei with ``zoneinfo``, never a fixed offset.
        """
        stamp = OrderAdapter._sdk_field(OrderAdapter._sdk_field(trade, "status"), "order_datetime")
        if isinstance(stamp, str):
            text = stamp.strip()
            if not text:
                return None
            try:
                stamp = _datetime.fromisoformat(text)
            except ValueError:
                return None
        if not isinstance(stamp, _datetime):
            return None
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=_TZ_TAIPEI)
        delta = stamp - _EPOCH_UTC
        return (delta.days * 86_400 + delta.seconds) * 1_000_000_000 + delta.microseconds * 1_000

    def _judge_claim(self, claim: _PhantomClaim, trade: Any) -> str:
        """``confirmed`` when the phantom's Trade is the claimed fill's order, else ``misattributed``.

        Confirmed needs all of: the fill carried an ordno, the Trade's ids contain
        it, and the broker did not stamp the order after the fill's match time.
        """
        if not claim.ordno or claim.ordno not in self._broker_ids_of(trade):
            return "misattributed"
        stamped_ns = self._order_datetime_ns(trade)
        if stamped_ns is not None and claim.fill_ts_ns > 0 and stamped_ns > claim.fill_ts_ns:
            return "misattributed"
        return "confirmed"

    def _stash_expired_claim(self, pkey: str, claim: _PhantomClaim) -> None:
        """Keep a claim whose phantom record is gone, for that order's late Trade (bounded)."""
        claims = self._get_expired_claims()
        previous = claims.get(pkey)
        if previous is not None:
            self._forget_claim(pkey, previous, reason="overwritten")
        claims[pkey] = claim
        claims.move_to_end(pkey)
        while len(claims) > _EXPIRED_PHANTOM_MAX:
            old_key, old = claims.popitem(last=False)
            self._forget_claim(old_key, old, reason="evicted")

    def _forget_claim(self, pkey: str, claim: _PhantomClaim, *, reason: str) -> None:
        """A claim leaves the ledger unsettled: count it, and remember the key.

        The claimed fill already freed the order's slot (on_fill). If the order's
        Trade still comes, ``_bind_late_trade`` cancels it and marks it finished,
        so its terminal releases nothing more.
        """
        self._count_phantom_claim("unverified")
        logger.warning("phantom_claim_unverified", phantom_key=pkey, claimed_ordno=claim.ordno, reason=reason)
        forgotten = self._get_forgotten_claims()
        forgotten[pkey] = time.monotonic()
        forgotten.move_to_end(pkey)
        while len(forgotten) > _FORGOTTEN_CLAIM_MAX:
            forgotten.popitem(last=False)

    def _prune_expired_claims(self) -> None:
        """Forget claims no Trade came for within the retention window.

        The whole ledger (<= ``_EXPIRED_PHANTOM_MAX``) is scanned: a claim moved
        from a live record keeps its original stamp, so stamps are not in
        insertion order.
        """
        claims = self._get_expired_claims()
        if not claims:
            return
        cutoff = time.monotonic() - _EXPIRED_PHANTOM_RETENTION_S
        for key, claim in list(claims.items()):
            if claim.claimed_at < cutoff:
                del claims[key]
                self._forget_claim(key, claim, reason="retention")

    def _release_unsent_phantom(self, intent: OrderIntent) -> None:
        """The SDK answered that no order exists: hand the pending slot back now."""
        order_key = f"{intent.strategy_id}:{intent.intent_id}"
        self._admission_terminal_for_key(order_key)
        record = self._pop_phantom_record(order_key)
        if record is None:
            return  # the TTL sweep already settled the slot
        if record.claim is not None:
            # The order never existed, so the fill it claimed was another order's.
            # That fill already freed the slot (on_fill); nothing to release here.
            self._count_phantom_claim("misattributed")
            logger.critical(
                "claim_misattributed",
                order_key=order_key,
                claimed_ordno=record.claim.ordno,
                reason="place_order_not_sent",
            )
            return
        if intent.intent_type == IntentType.NEW:
            if self._send_dispatch_rejection(intent, "place_order_not_sent", phantom_pending=False):
                self._mark_finished(order_key)  # nothing will ever terminal this order
            # Now known to have failed: the reject and dead letter the timeout
            # deferred (``_dispatch_to_api`` books neither for a phantom).
            self.metrics.order_reject_total.inc()
            self._record_broker_failure(intent)
        self._count_phantom_bound("released_not_sent")
        self._spawn_dlq_add(intent, RejectionReason.CONNECTION_ERROR, "place_order_not_sent")
        self._audit_log_order(
            {
                "event": "phantom_released",
                "intent_type": intent.intent_type.name,
                "order_key": order_key,
                "symbol": intent.symbol,
                "side": str(intent.side),
                "price": intent.price,
                "qty": intent.qty,
                "strategy_id": intent.strategy_id,
                "details": "outcome=released_not_sent",
            }
        )

    def _spawn_dlq_add(self, intent: OrderIntent, reason: RejectionReason, error_message: str) -> None:
        """``_add_to_dlq`` from a synchronous loop callback; the task is kept until done."""
        try:
            task = asyncio.get_running_loop().create_task(
                self._add_to_dlq(intent, reason, error_message),
                name=f"dlq_add:{intent.strategy_id}:{intent.intent_id}",
            )
        except RuntimeError:
            logger.warning("dlq_add_no_loop", strategy_id=intent.strategy_id, reason=reason.value)
            return
        self._phantom_bind_tasks.add(task)
        task.add_done_callback(self._dlq_add_done)

    def _dlq_add_done(self, task: asyncio.Task[Any]) -> None:
        self._phantom_bind_tasks.discard(task)
        if task.cancelled():
            logger.warning("dlq_add_cancelled", task=task.get_name())
            return
        exc = task.exception()
        if exc is not None:
            logger.error("dlq_add_failed", task=task.get_name(), error=repr(exc))

    def _record_broker_failure(self, intent: OrderIntent | None) -> None:
        """A broker call is known to have failed: count it toward both breakers."""
        self.circuit_breaker.record_failure()
        self._update_cb_metric()
        if intent is not None and intent.strategy_id:
            self.strategy_cb_mgr.record_failure(intent.strategy_id)

    def _spawn_phantom_bind(self, intent: OrderIntent, trade: Any) -> None:
        task = asyncio.get_running_loop().create_task(
            self._bind_late_trade(intent, trade), name=f"phantom_bind:{intent.strategy_id}:{intent.intent_id}"
        )
        self._phantom_bind_tasks.add(task)
        task.add_done_callback(self._phantom_bind_tasks.discard)

    async def _bind_late_trade(self, intent: OrderIntent, trade: Any) -> None:
        """Take over a timed-out order the broker accepted, and cancel it.

        THESHOW (SIM) 2026-10-05..06: 40 of 40 ``place_order`` calls that hit the
        3 s wrapper timeout were accepted by the broker, the Trade coming back
        3.1-21.4 s later and being dropped. The slot was handed back after 30 s
        while the order sat live, so R47 quoted again and the platform went to
        +2 against ``max_pos=1``; the order's ack was bound to an ended order's
        key. Here the Trade is registered under its own key (overwriting any
        stale binding of the same broker ids), tracked like a normally placed
        order, and cancelled -- the quote is seconds old by now. The pending slot
        is handed back by the order's own terminal (CANCELLED, or the fill),
        once, via the finished-order ledger.
        """
        order_key = f"{intent.strategy_id}:{intent.intent_id}"
        try:
            # The dispatch that timed out removes its placeholder right after the
            # timeout; installing the Trade before that would lose it.
            for _ in range(50):
                async with self._live_orders_lock:
                    if self.live_orders.get(order_key) is not _PENDING_SENTINEL:
                        break
                await asyncio.sleep(0.02)
            if not await self._register_broker_ids(order_key, trade):
                self._count_phantom_bound("kept_for_ttl")
                return
            self._remove_pending_fill(order_key)
            record = self._pop_phantom_record(order_key)
            claim = record.claim if record is not None else None
            from_expired = False
            if record is None:
                claim = self._get_expired_claims().pop(order_key, None)
                from_expired = claim is not None
                if claim is None and self._get_forgotten_claims().pop(order_key, None) is not None:
                    # Its claim left the ledger unsettled; its claimed fill freed the
                    # slot. Cancel it (below) and let its terminal release nothing.
                    self._mark_finished(order_key)
                    logger.warning("phantom_trade_after_forgotten_claim", order_key=order_key)
            # A claimed fill already gave the slot back through on_fill.
            slot_held = record is not None and claim is None
            verdict = self._settle_claim(order_key, claim, trade, from_expired) if claim is not None else None
            # An unconfirmed claim never stops the cancel of a working order.
            filled = verdict != "misattributed" and self.filled_qty_for(order_key) >= intent.qty
            if not filled:
                async with self._live_orders_lock:
                    self.live_orders[order_key] = trade
                    self._live_orders_inserted_at[order_key] = time.monotonic()
                    if slot_held:
                        self._track_live_order_intent(order_key, intent, intent.side)
                await self._drain_deferred_terminals(order_key, trade)
            async with self._live_orders_lock:
                live = self.live_orders.get(order_key) is trade
            if filled:
                outcome = "skipped_filled"
            elif not live:
                outcome = "skipped_gone"  # a terminal that beat the registration ended it
            elif intent.intent_type == IntentType.FORCE_FLAT:
                outcome = "bound_force_flat"  # still wanted, unlike a quote that is seconds old
            elif self._is_cancel_inflight(order_key):
                outcome = "cancel_inflight"  # another cancel is already on its way
            else:
                outcome = await self._cancel_bound_trade(order_key, intent, trade)
            self._count_phantom_bound(outcome)
            self._audit_log_order(
                {
                    "event": "phantom_bound",
                    "intent_type": intent.intent_type.name,
                    "order_key": order_key,
                    "symbol": intent.symbol,
                    "side": str(intent.side),
                    "price": intent.price,
                    "qty": intent.qty,
                    "strategy_id": intent.strategy_id,
                    "details": f"outcome={outcome} slot_held={slot_held}"
                    + ("" if verdict is None else f" claim={verdict}"),
                }
            )
        except Exception:  # noqa: BLE001 — a failed bind falls back to the TTL release
            logger.warning("phantom_bind_failed", order_key=order_key, exc_info=True)
            self._count_phantom_bound("kept_for_ttl")

    def _settle_claim(self, order_key: str, claim: _PhantomClaim, trade: Any, from_expired: bool) -> str:
        """Confirm or refute a phantom's fill claim with its Trade; returns the verdict.

        Confirmed: the fill is noted in the order's ledger (so the bind finds it
        filled and does not cancel it). A claim made after the phantom's TTL was
        already counted ``fill_claimed_after_expiry`` when it was made, and is
        not counted again here. Misattributed: the
        order is still working and is cancelled by the caller; its slot was
        already freed by the claimed fill, so it is marked finished and its own
        terminal releases nothing more.
        """
        verdict = self._judge_claim(claim, trade)
        self._count_phantom_claim(verdict)
        if verdict == "confirmed":
            if getattr(self, "_fill_ledger", None) is not None:
                self._record_fill_ledger(order_key, claim.qty)
            logger.warning(
                "phantom_claim_confirmed", order_key=order_key, claimed_ordno=claim.ordno, expired=from_expired
            )
            return verdict
        self._mark_finished(order_key)
        logger.critical(
            "claim_misattributed",
            order_key=order_key,
            claimed_ordno=claim.ordno,
            trade_ids=sorted(self._broker_ids_of(trade)),
            fill_ts_ns=claim.fill_ts_ns,
            order_datetime_ns=self._order_datetime_ns(trade),
            expired=from_expired,
        )
        return verdict

    async def _cancel_bound_trade(self, order_key: str, intent: OrderIntent, trade: Any) -> str:
        cancel_intent = dataclasses.replace(
            intent, intent_type=IntentType.CANCEL, target_order_id=order_key, reason="phantom_bound_cancel"
        )
        self._mark_cancel_inflight(order_key)
        result = await self._call_api("cancel_order", self.client.cancel_order, trade, intent=cancel_intent)
        if result is _CANCEL_TIMED_OUT:
            self._watch_cancel(order_key, cancel_intent, 0, confirm_s=self._cancel_timeout_confirm_s)
            return "cancel_timeout"
        if result is None or result is _GUARD_TIMEOUT:
            # Nothing landed: look again after the normal window, re-sent once.
            self._clear_cancel_inflight(order_key)
            self._watch_cancel(order_key, cancel_intent, 0)
            return "cancel_failed"
        self.metrics.order_actions_total.labels(type="cancel").inc()
        self.rate_limiter.record()
        self.per_symbol_rate_limiter.record(intent.symbol)
        self._watch_cancel(order_key, cancel_intent, 0)
        return "cancel_sent"

    async def _run_blocking_call(
        self,
        fn: Any,
        *args: Any,
        _on_late: Callable[[str, Any], None] | None = None,
        _track_broker: bool = False,
        _safety: bool | None = None,
        **kwargs: Any,
    ) -> Any:
        """Run a synchronous broker call off-loop on the persistent broker call pool.

        The pool (``order/broker_worker.py``) replaces the thread that used to be started per call;
        its threads are daemon threads, which avoids pytest-asyncio teardown hangs when timed-out
        broker calls are still unwinding in the background, and a call stuck in the SDK never blocks
        another one. ``_safety`` selects the pool lane: True for cancel and force-flat (never starved
        by stuck NEW calls), False for everything that can add exposure, None to treat the client's own
        ``cancel_order`` as safety and anything else as NEW. A call the pool refuses (lane full,
        pool closed, no thread could start) raises ``BrokerPoolRefused`` before the SDK is reached.

        ``_on_late(kind, value)`` is called on the event loop when the call
        finishes AFTER its waiter gave up (the wrapper timed out), instead of the
        answer being dropped: ``kind`` is ``trade`` (a result), ``error`` (the SDK
        raised) or ``cancelled_before_send`` (the guard stopped it before the SDK
        was reached). It must not raise; if it does the exception is swallowed.

        ``_track_broker`` registers the call with ``_broker_stall`` until it
        ends -- including after the waiter timed out, which is exactly the
        stall the back-pressure gate exists to see. A result is a broker
        answer; an exception only stops the call waiting.
        """
        loop = asyncio.get_running_loop()
        result_future: asyncio.Future[Any] = loop.create_future()
        tracker = self._broker_stall if _track_broker else None
        token = -1
        if tracker is not None:
            token = tracker.sent()
            self._publish_broker_inflight()

        def _late(kind: str, value: Any) -> None:
            if _on_late is None:
                return
            try:
                _on_late(kind, value)
            except Exception:  # noqa: BLE001 — observation must never disturb the loop
                logger.warning("late_result_callback_failed", exc_info=True)

        def _set_result(value: Any) -> None:
            if tracker is not None:
                tracker.answered(token)
                self._publish_broker_inflight()
            if not result_future.done():
                result_future.set_result(value)
            else:
                _late("trade", value)

        def _set_exception(exc: BaseException) -> None:
            if tracker is not None:
                tracker.abandoned(token)
                self._publish_broker_inflight()
            if not result_future.done():
                result_future.set_exception(exc)
            else:
                _late("cancelled_before_send" if isinstance(exc, _TimeoutCancelled) else "error", exc)

        def _worker() -> None:
            try:
                result = fn(*args, **kwargs)
            except BaseException as exc:  # noqa: BLE001
                try:
                    loop.call_soon_threadsafe(_set_exception, exc)
                except RuntimeError:
                    return
            else:
                try:
                    loop.call_soon_threadsafe(_set_result, result)
                except RuntimeError:
                    return

        def _refused(exc: BaseException) -> None:
            try:
                loop.call_soon_threadsafe(_set_exception, exc)
            except RuntimeError:
                return

        try:
            self._get_broker_pool().submit(
                _worker, _refused, safety=self._is_cancel_call(fn) if _safety is None else _safety
            )
        except BaseException:
            if tracker is not None:
                tracker.abandoned(token)
                self._publish_broker_inflight()
            raise
        return await result_future

    def _get_broker_pool(self) -> BrokerCallPool:
        """The persistent broker call pool; built on first use for adapters made with ``__new__`` (tests)."""
        pool = getattr(self, "_broker_pool", None)
        if pool is None:
            pool = BrokerCallPool()
            self._broker_pool = pool
        return pool

    def _is_cancel_call(self, fn: Any) -> bool:
        """True when ``fn`` is the client's own ``cancel_order``, which always rides the safety lane."""
        cancel = getattr(getattr(self, "client", None), "cancel_order", None)
        return cancel is not None and fn == cancel

    def _prestart_broker_pool(self) -> None:
        try:
            self._get_broker_pool().prestart()
        except BrokerPoolRefused:
            logger.warning("broker_worker_prestart_failed", exc_info=True)

    def close_broker_pool(self, timeout_ns: int = DEFAULT_CLOSE_TIMEOUT_NS) -> CloseReport:
        """Close the broker call pool: refuse new calls, drain admitted ones, reject the rest with an outcome.

        Blocks up to ``timeout_ns`` nanoseconds; call it off the event loop, or pass 0 to reject queued calls at once.
        HFTSystem shutdown calls it after drain_and_cancel and before any broker logout.
        """
        return self._get_broker_pool().close(timeout_ns)

    def _refuse_broker_call(self, op: str, intent: OrderIntent | None, refusal: BrokerPoolRefused) -> object:
        """Book a call the broker pool refused; it never reached the SDK, so it is answered like a guard timeout.

        Under enforce a refused place_order has already been marked sent (the hook runs before the pool
        submit), and release() refuses a sent command. The refusal proves no order exists, so its
        reservation is retired here, once, with nothing filled.
        """
        if op == "place_order" and intent is not None:
            self._admission_refused_for_key(f"{intent.strategy_id}:{intent.intent_id}")
        reason = refusal.reason
        try:
            self.metrics.order_local_reject_total.labels(reason=reason).inc()
        except Exception:
            logger.debug("broker_worker_refusal_metric_failed", exc_info=True)
        logger.error(
            "broker_worker_refused",
            op=op,
            reason=reason,
            error=str(refusal),
            strategy_id=intent.strategy_id if intent is not None else "",
            symbol=intent.symbol if intent is not None else "",
        )
        return _GUARD_TIMEOUT

    def _defer_log(self, level: str, event: str, fields: dict[str, Any]) -> None:
        """Queue a log call to be emitted by ``_flush_deferred_logs`` once the broker answer is back.

        Same event name, same fields; only the moment moves. Used for the two log lines that sat inside the
        dispatch window (``Placing Order`` and the pending-fill ``order_id_map_set``), whose rendering cost
        about 115 us with the production logging configuration.
        """
        queued = getattr(self, "_deferred_logs", None)
        if queued is None:
            queued = collections.deque()
            self._deferred_logs = queued
        if len(queued) >= _DEFERRED_LOG_CAP:
            self._flush_deferred_logs()
        queued.append((level, event, fields))

    def _flush_deferred_logs(self) -> None:
        queued = getattr(self, "_deferred_logs", None)
        if not queued:
            return
        while queued:
            level, event, fields = queued.popleft()
            getattr(logger, level)(event, **fields)

    def get_phantom_candidates(self) -> frozenset[str]:
        """Return a frozen copy of phantom order keys for reconciliation.

        P0-E2 + M4: snapshots under _phantom_lock so the frozenset construction
        is not racing with a concurrent insert/pop. Returns one entry per key
        regardless of how many occurrences are tracked under that key (the
        external reconciler does not care about per-occurrence counts).
        """
        with self._phantom_lock:
            return frozenset(self._get_phantom_records().keys())

    def clear_phantom_candidate(self, key: str) -> None:
        """Remove ALL phantom records for ``key`` after reconciliation confirms
        resolution.

        P0-E2 + M4: pop entire per-key list atomically under _phantom_lock so
        reconciliation never sees a half-cleared entry. Idempotent w.r.t.
        unknown keys.
        """
        with self._phantom_lock:
            self._phantom_drop_key(key)

    def _note_phantom_fill(self, order_key: str, fill_event: Any) -> None:
        """Record a fill claimed through a phantom record in the fill ledger.

        Skeleton adapters built with ``__new__`` (tests) carry no ledger.
        """
        if getattr(self, "_fill_ledger", None) is None:
            return
        self._record_fill_ledger(order_key, int(getattr(fill_event, "qty", 0) or 0))

    def resolve_phantom_fill(self, fill_event: Any) -> str | None:
        """Attempt to resolve an orphaned fill against phantom order candidates.

        Phantom orders are dispatch-failed orders that may have actually reached
        the broker. This method checks if any phantom candidate matches the fill
        by symbol and side, returning the strategy_id if found.

        P0-E2 + M4: phantom dict mutations are now serialised under
        ``_phantom_lock`` and operate on per-occurrence ``_PhantomEntry`` lists.
        A single fill resolves a single FIFO occurrence — sibling occurrences
        for the same intent_id (re-submitted within the same process) remain
        intact and resolvable independently.

        Returns strategy_id or None.
        """
        # M4: materialise any legacy-only entries so the canonical-store
        # iteration below can resolve them (test fixtures still seed
        # ``_phantom_order_keys`` directly without writing through the
        # helpers).
        with self._phantom_lock:
            self._phantom_materialize_legacy()
        if not self._get_phantom_records() and not self._get_expired_phantoms():
            return None
        symbol = getattr(fill_event, "symbol", "")
        side = getattr(fill_event, "side", None)
        if not symbol:
            return None
        # Bug 16: None side on a fill event is a data integrity error. Previously
        # defaulted to BUY which could misattribute phantom fills. Skip resolution
        # and log; upstream reconciliation will surface the orphan via metrics.
        if side is None:
            logger.warning(
                "phantom_fill_resolution_skipped_none_side",
                symbol=symbol,
                fill_event=repr(fill_event),
            )
            return None
        # Check pending_fill_index first — it has symbol+side specificity.
        # Lock order: _pending_fill_lock → _phantom_lock (no reverse path).
        side_name = "SELL" if int(side) == 1 else "BUY"
        pf_key = f"{symbol}:{side_name}"
        with self._pending_fill_lock:
            pending = self._pending_fill_index.get(pf_key)
            if pending:
                # Found a pending fill entry — pop FIFO and resolve
                order_key = pending.pop(0)
                self._pending_fill_registered_at.pop(order_key, None)
                if not pending:
                    del self._pending_fill_index[pf_key]
                strategy_id = order_key.split(":", 1)[0] if ":" in order_key else order_key
                # M4: claim ONE phantom occurrence (FIFO) for ``order_key`` so a
                # sibling occurrence (same intent_id, second submission) stays
                # resolvable for its own fill. The pending index matched by
                # symbol+side only, so the claim is tentative: the record is kept
                # until its Trade confirms it (``_bind_late_trade``).
                tentative = False
                with self._phantom_lock:
                    records = self._get_phantom_records().get(order_key)
                    if records:
                        # Oldest unclaimed occurrence of THIS side: a reused intent_id
                        # may hold an opposite-side occurrence that is not this fill's.
                        idx = next(
                            (i for i, r in enumerate(records) if r.claim is None and r.side in (-1, int(side))),
                            None,
                        )
                        if idx is not None:
                            records[idx] = records[idx]._replace(claim=self._claim_of(fill_event))
                            self._phantom_resync_legacy(order_key)
                            tentative = True
                if tentative:
                    self._count_phantom_claim("tentative")
                else:
                    # Not a phantom of this side: the order is known by key.
                    self._note_phantom_fill(order_key, fill_event)
                logger.warning(
                    "phantom_fill_resolved_via_pending_index",
                    symbol=symbol,
                    side=side_name,
                    order_key=order_key,
                    strategy_id=strategy_id,
                    tentative=tentative,
                )
                return strategy_id
        # Fallback: match phantom key with verified symbol match.
        now_mono = time.monotonic()
        with self._phantom_lock:
            # Snapshot inside the lock; process candidates below (still holding
            # the lock for the matching pop to avoid a concurrent task stealing
            # the same key between our match decision and the pop).
            # Oldest eligible occurrence across ALL keys (registration time), not the
            # first key in dict order: a reused key's newer occurrence must not beat
            # another key's older one. Eligible = fresh, on the fill's symbol, on the
            # fill's side. A fill can only belong to an order of its own side: a SELL
            # fill popping an older BUY phantom leaked the strategy's BUY pending slot
            # forever (THESHOW 2026-11-11, R47). Side -1 (unknown: legacy record,
            # untracked FORCE_FLAT, malformed side) matches either side.
            best: tuple[float, str, int] | None = None
            fill_side = int(side)
            for key, recs in self._get_phantom_records().items():
                for i, rec in enumerate(recs):
                    # A record holding a claim awaits its Trade; one fill per record.
                    if rec.claim is not None:
                        continue
                    # Skip entries older than 2 hours (stale phantoms)
                    if (now_mono - rec.monotonic_ts) > 7200.0:
                        continue
                    # C-2 fix: MUST verify symbol match to prevent cross-strategy misattribution
                    if rec.symbol and rec.symbol != symbol:
                        continue
                    if rec.side != -1 and rec.side != fill_side:
                        continue
                    if best is None or rec.monotonic_ts < best[0]:
                        best = (rec.monotonic_ts, key, i)
                    break  # occurrences are appended in order: the first eligible is this key's oldest
            if best is not None:
                _, pkey, idx = best
                records = self._get_phantom_records()[pkey]
                strategy_id = pkey.split(":", 1)[0] if ":" in pkey else pkey
                # M4: claim ONE occurrence; siblings retained. Symbol+side is not
                # identity (THESHOW 2026-11-12 03:34Z, 6816): the position is booked
                # to the strategy now, the record is KEPT with the claim, and the
                # order's Trade confirms or refutes it in ``_bind_late_trade``. The
                # ledger is noted only on confirmation, so an unconfirmed claim can
                # never make the bind skip the cancel of a working order.
                records[idx] = records[idx]._replace(claim=self._claim_of(fill_event))
                self._phantom_resync_legacy(pkey)
                self._count_phantom_claim("tentative")
                logger.warning(
                    "phantom_fill_resolved_via_phantom_keys",
                    symbol=symbol,
                    side=side_name,
                    phantom_key=pkey,
                    strategy_id=strategy_id,
                    tentative=True,
                )
                return strategy_id
            # Last resort: a phantom whose TTL ran out with no answer from the SDK.
            # Oldest first, same symbol and side, within the retention window.
            ledger = self._get_expired_phantoms()
            for entry in tuple(ledger):
                expired_at, pkey, esymbol, eside = entry
                if (now_mono - expired_at) > _EXPIRED_PHANTOM_RETENTION_S:
                    ledger.remove(entry)
                    continue
                if esymbol != symbol or eside != int(side):
                    continue
                ledger.remove(entry)
                strategy_id = pkey.split(":", 1)[0] if ":" in pkey else pkey
                # The phantom's slot was already handed back at its TTL, so this fill
                # is an unresolved outcome now: it pages (``fill_claimed_after_expiry``)
                # here, once. The claim itself stays tentative, kept for the order's
                # Trade (``_settle_claim``), which does not count it again.
                self._count_phantom_bound("fill_claimed_after_expiry")
                self._count_phantom_claim("tentative")
                self._stash_expired_claim(pkey, self._claim_of(fill_event))
                logger.warning(
                    "phantom_fill_resolved_via_expired_phantom",
                    symbol=symbol,
                    side=side_name,
                    phantom_key=pkey,
                    strategy_id=strategy_id,
                    expired_s=round(now_mono - expired_at, 1),
                    tentative=True,
                )
                return strategy_id
        return None

    def load_config(self) -> None:
        with open(self.config_path, "r") as f:
            cfg = yaml.safe_load(f) or {}
            rate_cfg = cfg.get("rate_limits", {})
            self.rate_limiter.update(
                soft_cap=rate_cfg.get("shioaji_soft_cap"),
                hard_cap=rate_cfg.get("shioaji_hard_cap"),
                window_s=rate_cfg.get("window_seconds"),
            )
            cb_cfg = cfg.get("circuit_breaker", {})
            if "threshold" in cb_cfg:
                self.circuit_breaker.threshold = cb_cfg.get("threshold", self.circuit_breaker.threshold)
            if "timeout_seconds" in cb_cfg:
                self.circuit_breaker.timeout_s = cb_cfg.get("timeout_seconds", self.circuit_breaker.timeout_s)

    def _intent_to_command(self, intent: OrderIntent) -> OrderCommand:
        mono_ns = time.monotonic_ns()  # monotonic clock for deadline comparison
        created_ns = timebase.now_ns()  # epoch wall-clock for TCA / recording
        ttl_ns = int(intent.ttl_ns) if intent.ttl_ns > 0 else 5_000_000_000
        # Stamp HALT only for legitimate HaltFlattener intents (FORCE_FLAT + halt_flatten reason)
        storm_guard_state = (
            StormGuardState.HALT
            if intent.reason == "halt_flatten" and intent.intent_type == IntentType.FORCE_FLAT
            else StormGuardState.NORMAL
        )
        # TCA: arrival_price = current LOB mid-price (not decision_price)
        if self._mid_price_fn is not None:
            try:
                arrival = self._mid_price_fn(intent.symbol)
            except Exception:  # noqa: BLE001
                arrival = int(intent.decision_price)
        else:
            arrival = int(intent.decision_price)
        # Fall back to decision_price if LOB returned 0 (book not ready)
        if arrival <= 0:
            arrival = int(intent.decision_price)
        return OrderCommand(
            cmd_id=int(intent.intent_id),
            intent=intent,
            deadline_ns=mono_ns + ttl_ns,
            storm_guard_state=storm_guard_state,
            created_ns=created_ns,
            decision_price=int(intent.decision_price),
            arrival_price=arrival,
        )

    async def submit_intent(self, intent: OrderIntent) -> bool:
        """Public async submission API for platform-owned flatteners. False when nothing was sent.

        Sent at once and not through the API queue: a queued order is refused after the caller has gone.
        A caller that runs out of time does not cut a send off halfway: it goes on, and its outcome is recorded.

        Only CANCEL and FORCE_FLAT intents are allowed — these are safety-critical
        operations that intentionally bypass risk evaluation.
        """
        if intent.intent_type not in (IntentType.CANCEL, IntentType.FORCE_FLAT):
            raise ValueError(f"submit_intent only accepts CANCEL/FORCE_FLAT, got {intent.intent_type!r}")
        send = self.execute_with_outcome(self._intent_to_command(intent), direct=True)
        return await asyncio.shield(spawn_retained(send, name="submit_intent")) is True

    async def run(self) -> None:
        self.running = True
        logger.info("OrderAdapter started")
        self._api_worker_task = asyncio.create_task(self._api_worker())
        self._prestart_broker_pool()

        try:
            while self.running:
                # Allow exceptions to crash the task (Supervisor will handle)
                try:
                    cmd: OrderCommand = await asyncio.wait_for(
                        self.order_queue.get(),
                        timeout=1.0,  # Check running flag periodically
                    )
                except asyncio.TimeoutError:
                    continue

                # Check Deadline
                if time.monotonic_ns() > cmd.deadline_ns and not self._deadline_exempt(cmd.intent):
                    logger.warning("Order Timeout (Pre-dispatch)", cmd_id=cmd.cmd_id)
                    try:
                        self.metrics.order_deadline_expired_total.inc()
                    except Exception:  # noqa: BLE001
                        pass
                    try:
                        self.metrics.order_reject_total.inc()
                    except Exception:  # noqa: BLE001
                        pass
                    self._dedup_release(cmd.intent.idempotency_key)
                    await self._add_to_dlq(
                        cmd.intent,
                        RejectionReason.DEADLINE_EXCEEDED,
                        "DEADLINE_EXPIRED",
                    )
                    self._admission_release(cmd)
                    self._release_slot_feedback(cmd.intent, "dispatch_deadline_expired")
                    self.order_queue.task_done()
                    continue

                await self.execute(cmd)
                self.order_queue.task_done()
        finally:
            # Ensure worker task is properly cancelled and awaited
            if self._api_worker_task:
                self._api_worker_task.cancel()
                try:
                    await asyncio.wait_for(self._api_worker_task, timeout=2.0)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    pass
                self._api_worker_task = None
            try:
                self.shadow_sink.flush()
            except Exception as exc:  # noqa: BLE001
                logger.warning("shadow_sink_flush_failed", error=str(exc))
            logger.info("OrderAdapter stopped")

    def check_rate_limit(self) -> bool:
        """Sliding window check."""
        return self.rate_limiter.check()

    # ── P1-8: order_id_map mutation helpers ────────────────────────────────
    # Every write into ``self.order_id_map`` MUST go through these helpers so
    # the lock discipline cannot drift. ``_order_id_map_lock`` is an RLock so
    # batch writers (`_register_broker_ids`) can hold it while delegating to
    # the helpers without deadlocking. Each call emits a ``debug`` log with
    # the ``source=`` argument for forensic tracing of the mutation site.

    def _get_order_id_meta(self) -> dict[str, tuple[int, str]]:
        """H3: lazy accessor for the metadata sidecar.

        Tests construct OrderAdapter via ``__new__`` and seed only the
        slots they exercise. ``_order_id_meta`` may not be present on
        those skeleton instances, so every helper that touches the
        sidecar goes through this accessor which auto-initialises on
        first use. ``getattr`` guard keeps the production path
        zero-overhead.
        """
        meta = getattr(self, "_order_id_meta", None)
        if meta is None:
            meta = {}
            self._order_id_meta = meta
        return meta

    def _set_order_id_mapping(
        self,
        token: str,
        order_key: str,
        *,
        source: str,
        created_ns: int | None = None,
        state: str = "live",
        defer_log: bool = False,
    ) -> None:
        """Set ``order_id_map[token] = order_key`` under the shared RLock.

        H3: also stamps ``_order_id_meta[token] = (created_ns, state)`` so
        the persistence layer can drop terminal/expired entries on
        restart. ``created_ns`` defaults to ``timebase.now_ns()`` for new
        registrations; the loader supplies the persisted timestamp so a
        round-trip preserves age. ``source`` is a stable identifier for
        the call site, surfaced in the debug log to help correlate broker-ID
        registration with downstream order_key resolution failures.
        ``defer_log`` queues that debug line (same fields, ``t_ns`` still the registration time)
        for ``_flush_deferred_logs`` instead of rendering it now; the dispatch window uses it.
        """
        ts_ns = int(created_ns) if created_ns is not None else timebase.now_ns()
        meta = self._get_order_id_meta()
        with self._order_id_map_lock:
            self.order_id_map[token] = order_key
            meta[token] = (ts_ns, state)
        if defer_log:
            self._defer_log(
                "debug",
                "order_id_map_set",
                {"token": token, "order_key": order_key, "source": source, "t_ns": ts_ns, "state": state},
            )
            return
        logger.debug(
            "order_id_map_set",
            token=token,
            order_key=order_key,
            source=source,
            t_ns=ts_ns,
            state=state,
        )

    def _del_order_id_mapping(self, token: str, *, source: str) -> str | None:
        """Pop ``order_id_map[token]`` under the shared RLock.

        Returns the prior mapped value (or ``None`` if absent). Logs the
        delete with ``source=`` for the same forensic reasons as the setter.
        H3: also drops the metadata sidecar entry.
        """
        meta = self._get_order_id_meta()
        with self._order_id_map_lock:
            prior = self.order_id_map.pop(token, None)
            meta.pop(token, None)
        logger.debug("order_id_map_del", token=token, prior=prior, source=source)
        return prior

    def _mark_order_id_terminal(self, order_key: str) -> int:
        """H3: flag every broker_id mapped to ``order_key`` as terminal.

        Called from ``on_terminal_state`` so the next persist drops these
        rows, preventing a future restart from resurrecting (broker_id ->
        order_key) bindings whose underlying order is already done — which
        is the ABA window the broker exploits when it re-uses a numeric id.
        Returns the number of entries marked. Idempotent.
        """
        meta = self._get_order_id_meta()
        marked = 0
        with self._order_id_map_lock:
            for token, mapped in list(self.order_id_map.items()):
                if mapped != order_key:
                    continue
                prior = meta.get(token)
                if prior is None:
                    meta[token] = (timebase.now_ns(), "terminal")
                else:
                    meta[token] = (prior[0], "terminal")
                marked += 1
        if marked:
            logger.debug(
                "order_id_map_marked_terminal",
                order_key=order_key,
                count=marked,
            )
        return marked

    def _load_order_id_map(self) -> None:
        """Load order_id_map from disk on startup (restart-safe strategy resolution).

        H3: supports two schemas:

        * Old ``{k, v}`` — pre-H3 format. Treated as terminal-stale and
          dropped on first load. Old persisted state is inherently stale
          (no creation timestamp, no terminal-state tracking); resurrecting
          it can revive a (broker_id -> order_key) binding whose underlying
          order is long gone, which is the ABA attack vector the new
          schema closes.
        * New ``{k, v, t_ns, s}`` — H3 format. Filters entries where
          ``s == "terminal"`` or ``now_ns - t_ns > _order_id_map_ttl_ns``.
          Surviving entries are inserted with their persisted ``t_ns`` so
          their age clock continues across the restart.
        """
        path = self._order_id_map_persist_path
        if not os.path.exists(path):
            return
        try:
            loaded = 0
            skipped_terminal = 0
            skipped_ttl = 0
            skipped_legacy = 0
            now_ns = timebase.now_ns()
            ttl_ns = getattr(self, "_order_id_map_ttl_ns", 86400 * 1_000_000_000)
            with open(path, "rb") as f:
                for raw in f:
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        obj = jsonfast.loads(raw)
                    except Exception:
                        continue
                    if not (isinstance(obj, dict) and "k" in obj and "v" in obj):
                        continue
                    token = str(obj["k"])
                    order_key = str(obj["v"])
                    t_ns_raw = obj.get("t_ns")
                    state_raw = obj.get("s")
                    if t_ns_raw is None or state_raw is None:
                        # Legacy schema — drop. Pre-H3 entries have no age
                        # info, so we cannot honour TTL for them; skipping
                        # is the conservative choice (a missing mapping
                        # falls back to UNKNOWN attribution downstream,
                        # which is far safer than an ABA misattribution).
                        skipped_legacy += 1
                        continue
                    try:
                        t_ns = int(t_ns_raw)
                    except (TypeError, ValueError):
                        skipped_legacy += 1
                        continue
                    state = str(state_raw)
                    if state != "live":
                        skipped_terminal += 1
                        continue
                    if ttl_ns > 0 and (now_ns - t_ns) > ttl_ns:
                        skipped_ttl += 1
                        continue
                    self._set_order_id_mapping(
                        token,
                        order_key,
                        source="persisted_load",
                        created_ns=t_ns,
                        state=state,
                    )
                    loaded += 1
            # Enforce max size
            while len(self.order_id_map) > self._order_id_map_max_size:
                first_key = next(iter(self.order_id_map))
                self._del_order_id_mapping(first_key, source="persisted_evict")
            logger.info(
                "order_id_map_loaded",
                count=loaded,
                path=path,
                skipped_terminal=skipped_terminal,
                skipped_ttl=skipped_ttl,
                skipped_legacy=skipped_legacy,
            )
        except Exception as exc:
            logger.warning("order_id_map_load_failed", error=str(exc), path=path)

    def _attribution(self) -> dict[str, tuple[str, int]]:
        """The attribution records, created on first use like ``_get_order_id_meta``."""
        held = getattr(self, "_order_attribution", None)
        if held is None:
            held = self._order_attribution = {}
        return held

    def _order_attribution_path(self) -> str:
        return os.path.join(os.path.dirname(self._order_id_map_persist_path) or ".", "order_attribution.jsonl")

    def _load_order_attribution(self) -> None:
        """Read which order each broker id belonged to, finished orders included.

        Evidence for boot recovery only (``durable_order_records``). It never enters
        ``order_id_map``: a finished order must not claim a live report through an id the
        broker reused. An unreadable line costs its own id, whose deals then stay unowned.
        """
        path = self._order_attribution_path()
        if not os.path.exists(path):
            return
        skipped = 0
        try:
            with open(path, "rb") as f:
                for raw in f:
                    try:
                        row = jsonfast.loads(raw)
                        self._attribution()[str(row["k"])] = (str(row["v"]), int(row["t_ns"]))
                    except (KeyError, TypeError, ValueError):
                        skipped += 1
        except OSError as exc:
            logger.error("order_attribution_load_failed", error=str(exc))
        logger.info("order_attribution_loaded", count=len(self._attribution()), skipped=skipped)

    def durable_order_records(self) -> dict[str, str]:
        """Broker id to order key for every order of the last day, this process's and the previous ones'."""
        with self._order_id_map_lock:
            records = {token: key for token, (key, _) in self._attribution().items()}
            records.update(self.order_id_map)
        return records

    def _persist_order_attribution(self) -> None:
        """Save every id of the last day, before the map drops those of finished orders.

        The fills a crash loses are mostly the last ones of finished orders, which
        ``persist_order_id_map`` removes from disk. Caller holds ``_order_id_map_io_lock``.
        """
        now_ns = timebase.now_ns()
        meta = self._get_order_id_meta()
        known = dict(self._attribution())
        # The order path waits for this lock to register an order, so only the copy is taken under it.
        with self._order_id_map_lock:
            current = list(self.order_id_map.items())
        for token, key in current:
            held = known.get(token)
            stamped = meta.get(token)
            t_ns = stamped[0] if stamped else held[1] if held and held[0] == key else now_ns
            known[token] = (key, t_ns)
        if self._order_id_map_ttl_ns > 0:
            oldest_ns = now_ns - self._order_id_map_ttl_ns
            known = {t: row for t, row in known.items() if row[1] >= oldest_ns}
        self._order_attribution = known
        rows = list(known.items())
        path = self._order_attribution_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(suffix=".tmp", dir=os.path.dirname(path))
        try:
            with os.fdopen(fd, "wb") as f:
                for token, (key, t_ns) in rows:
                    f.write(jsonfast.dumps({"k": token, "v": key, "t_ns": t_ns}) + b"\n")
                f.flush()
                os.fsync(f.fileno())
            os.rename(tmp_path, path)
        finally:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)

    def persist_order_id_map(self) -> None:
        """Persist order_id_map to disk atomically (temp+fsync+rename).

        Called during graceful shutdown. Safe to call from thread pool.

        Serialised on ``_order_id_map_io_lock``. ``_maybe_persist_order_id_map``
        hands this to the default executor, whose pool has many workers, so two
        checkpoints could previously run at once: each takes its own snapshot
        and each ends in ``os.rename``, and the rename that lands last wins.
        Nothing ordered those renames by snapshot age, so an older view of the
        map could overwrite a newer one and a restart would then resolve a fill
        against a mapping that had already moved on. Taking the snapshot inside
        this lock makes the last writer necessarily the one holding the newest
        view.

        H3: writes the new schema ``{k, v, t_ns, s}`` and filters out any
        entry whose state has been flipped to ``"terminal"`` (via
        ``_mark_order_id_terminal``). Terminal entries are dropped from
        disk so a subsequent restart cannot resurrect a stale binding —
        even though the broker may still echo the old broker_id when it
        re-uses the numeric id (the ABA attack vector). Snapshotting under
        the lock guarantees the state and order_id_map views agree.
        """
        with self._order_id_map_io_lock:
            try:
                self._persist_order_attribution()
            except (OSError, RuntimeError, TypeError, ValueError) as exc:
                logger.error("order_attribution_persist_failed", error=str(exc))
            path = self._order_id_map_persist_path
            # Snapshot under the lock so the order_id_map and metadata views agree.
            meta_dict = self._get_order_id_meta()
            with self._order_id_map_lock:
                snapshot: list[tuple[str, str, int, str]] = []
                now_ns = timebase.now_ns()
                for k, v in self.order_id_map.items():
                    meta = meta_dict.get(k)
                    if meta is None:
                        # Defensive: unmetered entry (direct mutation, legacy
                        # callsite, or test path) — stamp as live with the
                        # current timestamp so a future load applies TTL only.
                        snapshot.append((k, v, now_ns, "live"))
                        continue
                    t_ns, state = meta
                    if state == "terminal":
                        continue  # H3: drop terminals from the persisted snapshot
                    snapshot.append((k, v, t_ns, state))
            try:
                persist_dir = os.path.dirname(path) or "."
                os.makedirs(persist_dir, exist_ok=True)
                fd, tmp_path = tempfile.mkstemp(suffix=".tmp", dir=persist_dir)
                try:
                    with os.fdopen(fd, "wb") as f:
                        for k, v, t_ns, state in snapshot:
                            f.write(jsonfast.dumps({"k": k, "v": v, "t_ns": t_ns, "s": state}) + b"\n")
                        f.flush()
                        os.fsync(f.fileno())
                    os.rename(tmp_path, path)
                finally:
                    # M2 (2026-04-25): finally-cleanup so orphan tmpfiles don't
                    # accumulate when the worker dies between fsync and rename.
                    if os.path.exists(tmp_path):
                        try:
                            os.unlink(tmp_path)
                        except OSError:
                            pass
                logger.info("order_id_map_persisted", count=len(snapshot), path=path)
            except Exception as exc:
                logger.warning("order_id_map_persist_failed", error=str(exc), path=path)

    def _maybe_persist_order_id_map(self, *, force: bool = False) -> None:
        """Throttle order-id checkpointing to bound crash-recovery loss.

        Offloads the synchronous fsync to the default thread pool executor
        to avoid blocking the event loop (Constitution Law 3).
        """
        now_s = time.monotonic()
        if not force and self._order_id_map_persist_interval_s > 0:
            if (now_s - self._order_id_map_last_persist_s) < self._order_id_map_persist_interval_s:
                # Leading-edge-only throttling silently dropped this write, and
                # nothing ever retried it: ``force=True`` has no call site, so a
                # mapping registered inside the interval was persisted only if
                # another order happened to arrive after it. A two-sided quote
                # registers both legs ~0.3 s apart, so the second leg was never
                # checkpointed and could not be recovered after a restart.
                # Schedule the trailing edge so the newest mapping always
                # reaches disk within one interval.
                self._schedule_trailing_persist(now_s)
                return
        self._cancel_trailing_persist()
        self._order_id_map_last_persist_s = now_s
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # No running loop (shutdown or non-async context) — persist inline
            self.persist_order_id_map()
            return
        # Keep the future. It used to be dropped on the floor, which left no
        # way to tell a scheduled checkpoint from a completed one: the caller
        # could only guess how long the executor needed. ``flush_order_id_map``
        # turns that guess into a wait.
        future = loop.run_in_executor(None, self.persist_order_id_map)
        self._order_id_map_persist_futures.add(future)
        future.add_done_callback(self._order_id_map_persist_futures.discard)

    async def flush_order_id_map(self) -> None:
        """Wait for every checkpoint already scheduled to reach disk.

        ``_maybe_persist_order_id_map`` returns as soon as the write is queued
        on the executor, so "the mapping was registered" and "the mapping is
        recoverable" are two different instants. Anything that needs the second
        one -- shutdown, a restart-durability test -- awaits this.
        """
        pending = [f for f in tuple(self._order_id_map_persist_futures) if not f.done()]
        if not pending:
            return
        # ``return_exceptions`` because the write itself already logs and
        # swallows its own failures: a shutdown must not be aborted by one.
        await asyncio.gather(*pending, return_exceptions=True)

    def _schedule_trailing_persist(self, now_seconds: float) -> None:
        """Arm a one-shot flush for the end of the current throttle window."""
        if self._order_id_map_trailing_handle is not None:
            return  # already armed; it will capture this write too
        delay = max(0.0, self._order_id_map_persist_interval_s - (now_seconds - self._order_id_map_last_persist_s))
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # No running loop (shutdown or a sync caller): there is nothing to
            # defer onto. Persisting inline here would honour durability at the
            # cost of the throttle's only job — bounding fsync frequency — so
            # the write is left for the next call, exactly as before. The adapter
            # always runs under a loop in production, which is where the dropped
            # trailing write actually cost us.
            return
        self._order_id_map_trailing_handle = loop.call_later(delay, self._run_trailing_persist)

    def _run_trailing_persist(self) -> None:
        self._order_id_map_trailing_handle = None
        self._maybe_persist_order_id_map(force=True)

    def _cancel_trailing_persist(self) -> None:
        handle = self._order_id_map_trailing_handle
        if handle is not None:
            handle.cancel()
            self._order_id_map_trailing_handle = None

    def is_order_live(self, order_key: str) -> bool:
        """True while ``order_key`` is in flight (placeholder or Trade in ``live_orders``).

        Read from the broker thread too: a dict membership test is atomic.
        """
        return order_key in self.live_orders

    @property
    def _custom_field_counter(self) -> int:
        """Compatibility view of the sequence this boot epoch has consumed."""
        return self._token_alloc.sequence

    @_custom_field_counter.setter
    def _custom_field_counter(self, value: int) -> None:
        self._token_alloc.sequence = value

    def boot_order_token_epoch(self) -> bool:
        """Persist this process's token epoch once; False means order tokens are refused.

        Called from system startup before orders are enabled. A caller that skips it (a
        script or a test) gets the same boot on its first token request.
        """
        return self._token_alloc.boot(self._order_token_epoch_path)

    def _token_in_use(self, token: str) -> bool:
        return token in self.order_id_map

    def _next_custom_field_token(self, *, safety: bool = False) -> str | None:
        """Allocate a 6-char broker-safe token unique across boot epochs and current map keys.

        Returns None, and the caller must refuse the order, when the epoch is not persisted,
        the 64-boot epoch window is still live, the epoch's sequence is exhausted (NEW stops
        ``SAFETY_RESERVE`` tokens early; ``safety=True`` orders use the reserve), or every
        candidate is already mapped. A token is never reused or wrapped. See
        ``order_token`` for the layout and capacity.
        """
        alloc = self._token_alloc
        if not alloc.booted:
            self.boot_order_token_epoch()
        token = alloc.next_token(self._token_in_use, max(len(self.order_id_map) + 1, 16), safety=safety)
        if token is None:
            logger.error(
                "order_token_refused",
                reason=alloc.last_refusal,
                boot_count=alloc.boot_count,
                sequence=alloc.sequence,
                safety=safety,
            )
        return token

    @staticmethod
    def _pending_fill_key(symbol: str, side: Side) -> str:
        return f"{symbol}:{side.name}"

    async def _register_pending_fill(
        self, order_key: str, symbol: str, side: Side, custom_field_token: str, *, defer_log: bool = False
    ) -> None:
        """Register strong and weak early-fill correlation before broker IDs exist.

        Uses threading.Lock (not asyncio.Lock) because resolve_strategy_from_deal()
        is called from the broker callback thread. The critical section is sub-μs
        (dict/list ops only). Both pending_fill_index AND order_id_map are updated
        atomically under the same lock to eliminate the window where a fill could
        arrive between the two registrations.

        P0-E1: acquires ``_order_id_map_lock`` in addition to the pending-fill
        lock so the single write at ``self.order_id_map[custom_field_token]``
        is visible to broker-thread readers under the same lock discipline as
        ``_register_broker_ids``. Lock order is strictly
        ``_pending_fill_lock`` → ``_order_id_map_lock``; no reverse path.
        """
        key = self._pending_fill_key(symbol, side)
        with self._pending_fill_lock:
            pending = self._pending_fill_index.setdefault(key, [])
            if order_key not in pending:
                pending.append(order_key)
            self._pending_fill_registered_at[order_key] = time.monotonic()
            # P1-8: route through the shared helper so every writer site has
            # the same lock + audit-log discipline. Lock order is preserved
            # (``_pending_fill_lock`` already held → helper takes the
            # re-entrant ``_order_id_map_lock``).
            self._set_order_id_mapping(
                custom_field_token, order_key, source="register_pending_fill", defer_log=defer_log
            )
        self._maybe_persist_order_id_map()

    def _remove_pending_fill(self, order_key: str) -> None:
        """Drop stale pending-fill fallback state for an order."""
        with self._pending_fill_lock:
            self._pending_fill_registered_at.pop(order_key, None)
            empty_keys: list[str] = []
            for key, pending in self._pending_fill_index.items():
                filtered = [item for item in pending if item != order_key]
                if len(filtered) != len(pending):
                    pending[:] = filtered
                if not pending:
                    empty_keys.append(key)
            for key in empty_keys:
                self._pending_fill_index.pop(key, None)

    def _drained_leaves(self, cmd: OrderCommand, keep_halt_closes: bool) -> bool:
        intent = getattr(cmd, "intent", None)
        if intent is None:
            return False
        if intent.intent_type in (IntentType.CANCEL, IntentType.FORCE_FLAT):
            return True
        stale = bool(cmd.deadline_ns) and time.monotonic_ns() > cmd.deadline_ns
        return keep_halt_closes and not stale and self.leaves_during_halt(intent)

    def _drop_drained(self, cmd: OrderCommand) -> None:
        """Release everything a queued command held, its strategy's pending slot included: it never left.

        What a repeat of a live order seems to hold belongs to the live order, so that stays.
        """
        if getattr(cmd, "intent", None) is not None and self.release_unsent(cmd, "drained"):
            self._release_slot_feedback(cmd.intent, "drained")

    def release_unsent(self, cmd: OrderCommand, reason: str) -> bool:
        """Release the reservations of a command dropped unsent; False for a repeat of a live order."""
        if self._refuse_live_duplicate(cmd.intent):
            self._admission_release(cmd)
            return False
        self._resolve_not_sent(cmd, reason)
        return True

    async def _dispatch_direct(self, cmd: OrderCommand) -> bool:
        """Send a command without the worker, and settle its reservations as the worker would."""
        key = cmd.intent.idempotency_key
        try:
            sent = await self._dispatch_to_api(cmd)
        except Exception:
            logger.exception("direct_dispatch_failed", cmd_id=cmd.cmd_id)
            self._admission_release(cmd)
            if await self._handle_dispatch_exception(intent=cmd.intent, cmd_id=cmd.cmd_id) is True:
                self._resolve_gateway_reservation(cmd, "dispatch_failed")
            return False
        if not sent:
            self._admission_release(cmd)
            return False
        self._dedup_commit(key, True, "dispatched", cmd.cmd_id)
        if self._gateway_dedup is not None:
            self._gateway_dedup.commit(key, True, "dispatched", cmd.cmd_id)
        return True

    def _halt_episode(self) -> int:
        return getattr(self._storm_guard, "halt_episode", 0)

    def _halt_close_stays(self, order_key: str) -> bool:
        """Whether a close sent during HALT may keep working: it must still fit what may be closed."""
        tracked = self._live_order_intents.get(order_key)
        this_halt = self._halt_close_keys.get(order_key) == self._halt_episode()
        return this_halt and tracked is not None and self._registered_send_allowed(tracked[0])

    async def cancel_all_for_symbols(self, symbols: Iterable[str] | None, timeout_s: float = 5.0) -> int:
        """End every order on *symbols* (None: on all), and wait until they ended or the time is up.

        For the flattener: a FORCE_FLAT leaves out the lots of closes that may still trade, and an opening order
        that stays would reopen the position. A NEW still in a queue is dropped, a resting order is cancelled and
        asked again every second. The platform's own exits stay. Also waits for the fills of ended orders that the
        broker reported and has not sent. Returns how many orders are still live, at least 1 while such a fill is due.
        """
        wanted = None if symbols is None else set(symbols)
        deadline = time.monotonic() + timeout_s
        next_ask_ns: dict[str, int] = {}
        while True:
            self._drop_queued_orders(wanted)
            async with self._live_orders_lock:
                live = {
                    key: trade
                    for key, trade in self.live_orders.items()
                    if trade is not _TERMINAL_BEFORE_REGISTERED
                    and key in self._live_order_intents
                    and self._flatten_ends(self._live_order_intents[key][0], wanted)
                }
            due = self._fills_outstanding(wanted)
            if time.monotonic() >= deadline or not (live or due):
                if live or due:
                    logger.warning("cancel_for_symbols_incomplete", order_keys=list(live), fills_outstanding=due)
                return len(live) or int(due)
            self._ask_flatten_cancels(live, next_ask_ns)
            await asyncio.sleep(0.02)

    def _fills_outstanding(self, wanted: set[str] | None) -> bool:
        symbols = {due[0] for due in self._fills_due.values() if wanted is None or due[0] in wanted}
        return any(self._fills_due_qty(symbol, side) for symbol in symbols for side in Side)

    def _ask_flatten_cancels(self, live: dict[str, Any], next_ask_ns: dict[str, int]) -> None:
        """Ask the broker to cancel the orders that are due, one request per order at a time.

        A request that hangs keeps its place among the broker calls until the SDK returns. The requests stay
        within half of that lane, so the closes that follow find room.
        """
        now_ns = time.monotonic_ns()
        for key, trade in live.items():
            if trade is _PENDING_SENTINEL or key in self._flatten_cancels:
                continue
            if now_ns < next_ask_ns.setdefault(key, now_ns + 1_000_000_000 * self._is_cancel_inflight(key)):
                continue
            if len(self._flatten_cancels) >= DEFAULT_MAX_SAFETY // 2:
                return
            next_ask_ns[key] = now_ns + 1_000_000_000
            self._flatten_cancels[key] = spawn_retained(self._ask_cancel(key, trade), name="flatten_cancel")

    async def _ask_cancel(self, order_key: str, trade: Any) -> None:
        try:
            await self._run_blocking_call(self.client.cancel_order, trade, _track_broker=True)
        except Exception:
            logger.exception("cancel_for_symbols_failed", order_key=order_key)
        finally:
            self._flatten_cancels.pop(order_key, None)

    @staticmethod
    def _flatten_ends(intent: OrderIntent, wanted: set[str] | None) -> bool:
        """Whether a flatten of *wanted* ends this order: any but the platform's own exits."""
        own = is_platform_exit_identity(intent.strategy_id, int(intent.intent_id), intent.reason)
        return not own and (wanted is None or intent.symbol in wanted)

    def _drop_queued_orders(self, wanted: set[str] | None) -> None:
        """Drop every NEW a flatten ends that has not been sent. One the worker holds is refused when it registers."""

        def ends(cmd: OrderCommand) -> bool:
            intent = getattr(cmd, "intent", None)
            return intent is not None and intent.intent_type == IntentType.NEW and self._flatten_ends(intent, wanted)

        queues: tuple[asyncio.Queue[Any], ...] = (self.order_queue, self._api_queue)
        for queue in queues:
            for _ in range(queue.qsize()):
                item = queue.get_nowait()
                queue.task_done()
                cmd = self._materialize_typed_command(item) if _is_typed_order_cmd_frame(item) else item
                if ends(cmd):
                    self._drop_drained(cmd)
                else:
                    queue.put_nowait(item)
        for pending_key, cmd in list(self._api_pending.items()):
            if ends(cmd):
                del self._api_pending[pending_key]
                self._drop_drained(cmd)
        held = {f"{cmd.intent.strategy_id}:{cmd.intent.intent_id}": cmd for cmd in self._api_inflight}
        self._voided_orders &= held.keys()
        self._voided_orders |= {key for key, cmd in held.items() if ends(cmd) and key not in self.live_orders}

    async def drain_and_cancel(self, timeout_s: float = 5.0, *, keep_halt_closes: bool = False) -> int:  # precision-ok
        """Drain pending orders and cancel all live orders.

        With ``keep_halt_closes`` (HALT, not shutdown), queued closes are sent instead of dropped, and a
        close sent during this HALT keeps working while it fits the closing limits. The supervisor calls this
        every tick of a HALT, so without that every close would be cancelled within a second.
        """
        cancelled = 0
        self._halt_close_keys = {key: halt for key, halt in self._halt_close_keys.items() if key in self.live_orders}
        order_safety: list[OrderCommand] = []
        while not self.order_queue.empty():
            try:
                order_cmd = self.order_queue.get_nowait()
                self.order_queue.task_done()
                if self._drained_leaves(order_cmd, keep_halt_closes):
                    order_safety.append(order_cmd)
                else:
                    self._drop_drained(order_cmd)
            except asyncio.QueueEmpty:
                break

        async def dispatch_order_safety(cmd: OrderCommand) -> None:
            try:
                if not await self.execute(cmd):
                    logger.error("order_drain_safety_cmd_refused", cmd_id=cmd.cmd_id)
            except Exception:
                logger.exception("order_drain_safety_cmd_failed", cmd_id=cmd.cmd_id)

        for order_cmd in order_safety:
            task = asyncio.create_task(dispatch_order_safety(order_cmd))
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)
        # Also drain _api_queue (gateway mode dispatches directly to it)
        _api_drained = 0
        _api_safety: list = []
        while not self._api_queue.empty():
            try:
                queued = self._api_queue.get_nowait()
                self._api_queue.task_done()
                cmd = (
                    self._materialize_typed_command(queued)
                    if _is_typed_order_cmd_frame(queued)
                    else cast(OrderCommand, queued)
                )
                if self._drained_leaves(cmd, keep_halt_closes):
                    _api_safety.append(cmd)
                else:
                    _api_drained += 1
                    self._drop_drained(cmd)
            except asyncio.QueueEmpty:
                break
        # Dispatch safety commands directly via _dispatch_to_api (bypasses stopped _api_worker)
        for cmd in _api_safety:
            try:
                _task = asyncio.create_task(self._dispatch_direct(cmd))
                self._background_tasks.add(_task)
                _task.add_done_callback(self._background_tasks.discard)
                logger.info(
                    "halt_drain_api_safety_cmd_dispatched",
                    cmd_id=getattr(cmd, "cmd_id", "?"),
                    intent_type=str(getattr(getattr(cmd, "intent", None), "intent_type", "?")),
                )
            except Exception as exc:
                logger.critical(
                    "halt_drain_api_safety_cmd_dispatch_failed",
                    cmd_id=getattr(cmd, "cmd_id", "?"),
                    error=str(exc),
                )
        if _api_drained > 0:
            logger.warning(
                "Drained commands from _api_queue during HALT",
                count=_api_drained,
                safety_preserved=len(_api_safety),
            )
        async with self._live_orders_lock:
            live_keys = list(self.live_orders.keys())
        for key in live_keys:
            async with self._live_orders_lock:
                trade = self.live_orders.get(key)
            if trade is None or trade is _PENDING_SENTINEL or trade is _TERMINAL_BEFORE_REGISTERED:
                continue
            if keep_halt_closes and self._halt_close_stays(key):
                continue
            try:
                await asyncio.wait_for(
                    self._run_blocking_call(self.client.cancel_order, trade, _track_broker=True), timeout=timeout_s
                )
                cancelled += 1
                logger.info("Drained live order", order_key=key)
            except asyncio.TimeoutError:
                logger.warning("Cancel timeout during drain", order_key=key)
            except Exception as exc:
                logger.warning("Cancel failed during drain", order_key=key, error=str(exc))
        logger.info("Order drain complete", cancelled=cancelled, total=len(live_keys))
        return cancelled

    def _assert_engine_thread(self) -> None:
        """P1-3: enforce engine-loop-only access to terminal LRU trackers.

        ``_recently_terminal_orders`` and ``_cancel_inflight_targets`` are plain
        ``OrderedDict`` instances without locks because every legitimate caller
        (``_record_recent_terminal``, ``_prune_cancel_inflight``,
        ``_mark_cancel_inflight``, ``_clear_cancel_inflight``,
        ``_is_recently_terminal``) runs on the asyncio loop thread. If a future
        edit calls one from the broker callback thread or a worker pool, the
        ``move_to_end`` / ``popitem`` mutations would race silently. This guard
        lazily pins the engine thread id on first use and raises afterwards on
        mismatch so the regression is loud.
        """
        tid = threading.get_ident()
        # ``__slots__`` storage: tests that build adapters via ``__new__``
        # without invoking ``__init__`` may not have the slot populated.
        # ``getattr`` with default keeps the helper robust to both paths.
        engine_tid = getattr(self, "_engine_thread_id", None)
        if engine_tid is None:
            self._engine_thread_id = tid
            return
        if tid != engine_tid:
            raise RuntimeError(
                f"OrderAdapter terminal-tracking accessed from non-engine thread (expected={engine_tid} got={tid})"
            )

    def _record_recent_terminal(self, order_key: str, reason: str) -> None:
        """Bug #29: remember recently-terminal order_keys for idempotent cancel.
        Bounded LRU + TTL eviction; called next to live_orders deletion."""
        self._assert_engine_thread()
        self._clear_cancel_inflight(order_key)
        self._mark_finished(order_key)
        now = time.monotonic()
        self._recently_terminal_orders[order_key] = (now, reason)
        self._recently_terminal_orders.move_to_end(order_key)
        cutoff = now - self._recently_terminal_ttl_s
        while self._recently_terminal_orders:
            oldest_key = next(iter(self._recently_terminal_orders))
            ts, _ = self._recently_terminal_orders[oldest_key]
            if ts < cutoff or len(self._recently_terminal_orders) > self._recently_terminal_max:
                self._recently_terminal_orders.popitem(last=False)
                if oldest_key not in self.live_orders:
                    self._cmd_trace_id_map.pop(oldest_key, None)
            else:
                break

    def _is_recently_terminal(self, order_key: str) -> bool:
        self._assert_engine_thread()
        entry = self._recently_terminal_orders.get(order_key)
        if entry is None:
            return False
        ts, _ = entry
        if time.monotonic() - ts > self._recently_terminal_ttl_s:
            self._recently_terminal_orders.pop(order_key, None)
            if order_key not in self.live_orders:
                self._cmd_trace_id_map.pop(order_key, None)
            return False
        return True

    def _prune_cancel_inflight(self) -> None:
        self._assert_engine_thread()
        if not self._cancel_inflight_targets:
            return
        cutoff = time.monotonic() - self._cancel_inflight_ttl_s
        while self._cancel_inflight_targets:
            oldest_key = next(iter(self._cancel_inflight_targets))
            ts = self._cancel_inflight_targets[oldest_key]
            if ts < cutoff or len(self._cancel_inflight_targets) > self._cancel_inflight_max:
                self._cancel_inflight_targets.popitem(last=False)
            else:
                break

    def _is_cancel_inflight(self, target_key: str) -> bool:
        self._prune_cancel_inflight()
        return target_key in self._cancel_inflight_targets

    def _mark_cancel_inflight(self, target_key: str) -> None:
        self._prune_cancel_inflight()
        self._cancel_inflight_targets[target_key] = time.monotonic()
        self._cancel_inflight_targets.move_to_end(target_key)

    def _clear_cancel_inflight(self, target_key: str) -> None:
        self._assert_engine_thread()
        self._cancel_inflight_targets.pop(target_key, None)

    def _watch_cancel(
        self,
        target_key: str,
        intent: OrderIntent,
        cmd_id: int,
        confirm_s: float | None = None,  # precision-time
    ) -> None:
        """Remember a cancel whose effect nobody checks.

        2026-09-03..10-03: 4 orders had a cancel dispatched ~1 s after the NEW,
        no CANCELLED row ever followed, and each filled 5.6-27 minutes later
        (3 of them took the position to +2 against max_pos=1). Nothing in the
        platform looked at whether a dispatched cancel took effect.
        """
        self._assert_engine_thread()
        self._cancel_watch[target_key] = _CancelWatch(time.monotonic(), intent, cmd_id, 0, confirm_s)
        self._cancel_watch.move_to_end(target_key)
        while len(self._cancel_watch) > self._cancel_inflight_max:
            self._cancel_watch.popitem(last=False)

    async def check_unconfirmed_cancels(self) -> int:
        """Report, and once retry, cancels whose order is still live.

        A watch is confirmed (dropped) as soon as its order leaves
        ``live_orders``: cancelled, filled and completed, or swept. A cancel
        still unconfirmed after ``HFT_CANCEL_CONFIRM_S`` is counted and audited,
        and re-sent ONCE with the Trade handle the platform still holds, before
        the TTL sweep drops that handle for good. The strategy's pending slot
        is not touched here. Returns the number of unconfirmed cancels seen.
        """
        self._assert_engine_thread()
        if not self._cancel_watch:
            return 0
        now = time.monotonic()
        due: list[tuple[str, _CancelWatch, Any]] = []
        async with self._live_orders_lock:
            for key, watch in list(self._cancel_watch.items()):
                trade = self.live_orders.get(key)
                if trade is None:
                    del self._cancel_watch[key]  # confirmed: the order is gone
                elif now - watch.at >= (self._cancel_confirm_s if watch.confirm_s is None else watch.confirm_s):
                    due.append((key, watch, trade))
        for key, watch, trade in due:
            can_retry = watch.attempts == 0 and trade is not _PENDING_SENTINEL
            outcome = "retried" if can_retry else "gave_up"
            age_s = round(now - watch.at, 1)
            logger.warning(
                "cancel_unconfirmed",
                target=key,
                strategy_id=watch.intent.strategy_id,
                age_s=age_s,
                attempts=watch.attempts,
                outcome=outcome,
            )
            try:
                self.metrics.cancel_unconfirmed_total.labels(outcome=outcome).inc()
            except Exception:  # noqa: BLE001 — metric must never break order path
                pass
            self._audit_log_order(
                {
                    "event": "cancel_unconfirmed",
                    "intent_type": "CANCEL",
                    "order_key": f"{watch.intent.strategy_id}:{watch.intent.intent_id}",
                    "target_key": key,
                    "symbol": watch.intent.symbol,
                    "strategy_id": watch.intent.strategy_id,
                    "cmd_id": watch.cmd_id,
                    "details": f"age_s={age_s} attempts={watch.attempts} outcome={outcome}",
                }
            )
            if can_retry:
                self._cancel_watch[key] = watch._replace(at=now, attempts=1, confirm_s=None)
                task = asyncio.create_task(self._retry_cancel(key, watch, trade), name=f"cancel_retry:{key}")
                self._cancel_retry_tasks.add(task)
                task.add_done_callback(self._cancel_retry_tasks.discard)
            else:
                self._cancel_watch.pop(key, None)
        return len(due)

    async def _send_cancel_retry(self, key: str, watch: _CancelWatch, trade: Any) -> str:
        try:
            result = await self._call_api("cancel_order", self.client.cancel_order, trade, intent=watch.intent)
        except Exception as exc:  # noqa: BLE001 — a failed retry must not escape the task
            logger.warning("cancel_retry_error", target=key, error=str(exc))
            return "error"
        if result is _CANCEL_TIMED_OUT:
            return "timeout"
        return "failed" if result is None or result is _GUARD_TIMEOUT else "sent"

    async def _retry_cancel(self, key: str, watch: _CancelWatch, trade: Any) -> None:
        """One more cancel for an order the first one did not remove.

        If the held handle is refused, once more with the broker's own listed
        Trade: a relogin empties the SDK's trade cache, and the held handle then
        names nothing.
        """
        result_label = await self._send_cancel_retry(key, watch, trade)
        if result_label in {"failed", "error"}:
            listed = await self._list_open_orders_once()
            match = None if listed is None else self._match_stale_trade(key, trade, listed)
            if match is not None and match is not _AMBIGUOUS_MATCH and self.live_orders.get(key) is trade:
                result_label = await self._send_cancel_retry(key, watch, match)
        if result_label == "sent":
            self.rate_limiter.record()
            self.per_symbol_rate_limiter.record(watch.intent.symbol)
        try:
            self.metrics.cancel_retry_total.labels(result=result_label).inc()
        except Exception:  # noqa: BLE001 — metric must never break order path
            pass
        self._audit_log_order(
            {
                "event": "cancel_retry",
                "intent_type": "CANCEL",
                "order_key": f"{watch.intent.strategy_id}:{watch.intent.intent_id}",
                "target_key": key,
                "symbol": watch.intent.symbol,
                "strategy_id": watch.intent.strategy_id,
                "cmd_id": watch.cmd_id,
                "details": f"result={result_label}",
            }
        )

    def filled_qty_for(self, order_key: str) -> int:
        """Cumulative quantity the platform has seen traded for ``order_key``."""
        entry = self._fill_ledger.get(order_key)
        if entry is None:
            return 0
        stamp, cum = entry
        if time.monotonic() - stamp > self._fill_ledger_ttl_s:
            self._fill_ledger.pop(order_key, None)
            return 0
        return cum

    def _record_fill_ledger(self, order_key: str, qty: int) -> int:
        now = time.monotonic()
        cum = self.filled_qty_for(order_key) + max(0, int(qty))
        self._fill_ledger[order_key] = (now, cum)
        self._fill_ledger.move_to_end(order_key)
        cutoff = now - self._fill_ledger_ttl_s
        while self._fill_ledger:
            oldest_key = next(iter(self._fill_ledger))
            if self._fill_ledger[oldest_key][0] < cutoff or len(self._fill_ledger) > self._fill_ledger_max:
                self._fill_ledger.popitem(last=False)
            else:
                break
        return cum

    def note_unmatched_fill(self, broker_order_id: str, qty: int) -> None:
        """Keep a fill whose broker order number belongs to no platform order yet.

        On the paper server a deal can reach the platform 12-105 ms before
        ``place_order`` returns the Trade that carries its order number (THESHOW
        2026-12-23, 6 orders). The fill was booked, but nothing finished the order:
        its Trade was then stored as live, the strategy's cancel was refused until
        the watch gave up, and the TTL sweep handed the pending slot back a second
        time. ``_register_broker_ids`` credits the fill to the order whose Trade
        carries this number. The pending-fill index is not used to pick the order:
        it only guesses, and a wrong guess would drop a working order.
        """
        self._assert_engine_thread()
        if not broker_order_id or qty <= 0:
            return
        now = time.monotonic()
        _, held = self._early_fills.pop(broker_order_id, (now, 0))
        self._early_fills[broker_order_id] = (now, held + qty)
        cutoff = now - self._live_orders_ttl_s
        while self._early_fills:
            stamp, _ = next(iter(self._early_fills.values()))
            if stamp >= cutoff and len(self._early_fills) <= self._cancel_inflight_max:
                break
            self._early_fills.popitem(last=False)

    def expect_fills(self, order_key: str, filled_qty: int) -> None:
        """An order ended with ``filled_qty`` lots traded in all; some of its deals are still on the way.

        The order leaves ``live_orders`` with its terminal status, but the position
        still holds those lots until the deals arrive, so ``_pending_close_qty``
        keeps counting them. ``_fills_due`` maps the order key to
        ``(symbol, side, final filled qty, monotonic stamp)``.
        """
        sent = self._live_order_intents.get(order_key) or self._get_unproven_orders().get(order_key)
        if sent is None or filled_qty <= self.filled_qty_for(order_key):
            return
        now = time.monotonic()
        for key in [k for k, due in self._fills_due.items() if due[3] < now - self._fill_ledger_ttl_s]:
            del self._fills_due[key]
        self._fills_due[order_key] = (sent[0].symbol, sent[1], filled_qty, now)

    def _fills_due_qty(self, symbol: str, side: Side, owner: str = "") -> int:
        """Lots of ``symbol``/``side`` the broker reported traded whose deals have not arrived.

        ``owner`` limits the count to order keys that start with it.
        """
        fills_due = getattr(self, "_fills_due", None)
        if not fills_due:
            return 0
        cutoff = time.monotonic() - self._fill_ledger_ttl_s
        lots = 0
        for key, (due_symbol, due_side, filled_qty, since) in list(fills_due.items()):
            missing = filled_qty - self.filled_qty_for(key)
            if missing <= 0 or since < cutoff:
                del fills_due[key]
            elif not key.startswith(owner) or key in self.live_orders:
                continue
            elif due_symbol == symbol and due_side == side:
                lots += missing
        return lots

    def _credit_early_fills(self, order_key: str, broker_ids: Iterable[str]) -> None:
        """Enter fills that beat the order's Trade in its ledger (``note_unmatched_fill``)."""
        early = getattr(self, "_early_fills", None)
        if not early:
            return
        qty = sum(early.pop(broker_id)[1] for broker_id in broker_ids if broker_id in early)
        if qty <= 0:
            return
        cum = self._record_fill_ledger(order_key, qty)
        logger.warning("early_fill_matched", order_key=order_key, qty=qty, filled_qty=cum)
        admission = self._admission
        if admission is None:
            return
        cmd_id = admission.cmd_id_for(order_key)
        if cmd_id is not None:
            admission.fill_applied(cmd_id, admission.applied(cmd_id) + qty)

    def order_finished(self, order_key: str) -> bool:
        """True when ``order_key`` has already ended (terminal status, completing
        fill, TTL-sweep give-up or expired phantom record)."""
        stamp = self._finished_orders.get(order_key)
        if stamp is None:
            return False
        if time.monotonic() - stamp > self._finished_ttl_s:
            self._finished_orders.pop(order_key, None)
            return False
        return True

    def _mark_finished(self, order_key: str) -> None:
        now = time.monotonic()
        self._finished_orders[order_key] = now
        self._finished_orders.move_to_end(order_key)
        cutoff = now - self._finished_ttl_s
        while self._finished_orders:
            oldest_key = next(iter(self._finished_orders))
            if self._finished_orders[oldest_key] < cutoff or len(self._finished_orders) > self._finished_max:
                self._finished_orders.popitem(last=False)
            else:
                break

    def note_terminal(self, order_key: str) -> bool:
        """A terminal status event arrived for ``order_key``.

        Returns True when the order had ALREADY ended before this event -- so the
        event is a repeat and must release nothing -- and records the order as
        ended either way. The check comes before the record, so the first
        terminal of an order is never a repeat; that includes a live FAILED for
        insufficient margin, which is the only terminal such an order gets.
        """
        repeat = self.order_finished(order_key)
        self._mark_finished(order_key)
        return repeat

    async def on_order_fill(self, order_key: str, qty: int) -> bool:
        """A deal arrived for ``order_key``: finish the order once it is fully traded.

        Shioaji's order topic carries no fill data, so nothing else ever marks a
        filled order done. It stayed in ``live_orders`` until the 300 s sweep,
        which released the strategy's pending slot a second time, and a cancel the
        strategy sent in the meantime reached the broker, was rejected and came
        back as FAILED (a third path to the same double release).

        The strategy's slot is NOT released here: ``on_fill`` already did that.
        Returns True when the order was completed.
        """
        self._assert_engine_thread()
        cum = self._record_fill_ledger(order_key, qty)
        async with self._live_orders_lock:
            tracked = self._live_order_intents.get(order_key)
            if tracked is None or cum < tracked[0].qty:
                return False
            if self.live_orders.pop(order_key, None) is None:
                return False
            self._live_orders_inserted_at.pop(order_key, None)
            self._untrack_live_order_intent(order_key)
            self._record_recent_terminal(order_key, reason="filled")
            self._cmd_created_ns_map.pop(order_key, None)
            self._cmd_tca_map.pop(order_key, None)
        self._remove_pending_fill(order_key)
        try:
            self.metrics.live_order_completed_by_fill_total.inc()
        except Exception:  # noqa: BLE001 — metric must never break order path
            pass
        return True

    async def on_terminal_state(self, strategy_id: str, order_id: str) -> None:
        """Called when an order reaches a terminal state (Filled, Cancelled, Rejected)."""
        resolved_order_key = f"{strategy_id}:{order_id}" if order_id is not None else f"{strategy_id}:"
        async with self._live_orders_lock:
            order_key = self.order_id_resolver.resolve_order_key(strategy_id, order_id, self.live_orders)
            resolved_order_key = order_key
            entry = self.live_orders.get(order_key)

            if entry is not None and entry is not _PENDING_SENTINEL:
                # Normal path — order is registered, clean up
                logger.info("Removing terminal order", key=order_key)
                del self.live_orders[order_key]
                self._untrack_live_order_intent(order_key)
                self._record_recent_terminal(order_key, reason="terminal")
                # Clean up e2e latency tracking entry (SLO-2)
                self._cmd_created_ns_map.pop(order_key, None)
                # Clean up TCA price tracking entry
                self._cmd_tca_map.pop(order_key, None)
                self._remove_pending_fill(order_key)
                # L8: emit canonical explanation. The lifecycle_status here is
                # coarse — finer-grained classification (filled vs partial vs
                # canceled) is best-effort future work; "filled" is the most
                # common terminal in the steady state.
                if self._explanation_assembler is not None:
                    try:
                        self._explanation_assembler.on_terminal(
                            client_order_id=order_key,
                            lifecycle_status="filled",
                            ts_emit_ns=int(time.time_ns()),
                        )
                    except Exception:  # noqa: BLE001
                        pass
                return

            # A cancel/reject that trails the fill which already finished this
            # order. Without this it would be parked as "terminal before
            # registration" whenever the strategy has a new order in flight.
            completed = self._recently_terminal_orders.get(order_key)
            if completed is not None and completed[1] == "filled":
                logger.info("terminal_after_fill_ignored", key=order_key)
                return

            # Check if any order for this strategy is in-flight
            has_pending = any(k.startswith(f"{strategy_id}:") for k in self._pending_order_keys)
            if has_pending:
                if len(self._deferred_terminals) == self._deferred_terminals.maxlen:
                    # Evicted entry's order will linger in live_orders until TTL sweep.
                    # Proactively clean it up to avoid blocking new orders for that strategy.
                    evicted = self._deferred_terminals[0]  # will be popped by append
                    evicted_key = f"{evicted[0]}:{evicted[1]}"
                    self.live_orders.pop(evicted_key, None)
                    self._untrack_live_order_intent(evicted_key)
                    self._live_orders_inserted_at.pop(evicted_key, None)
                    self._cmd_created_ns_map.pop(evicted_key, None)
                    self._cmd_tca_map.pop(evicted_key, None)
                    self._cmd_trace_id_map.pop(evicted_key, None)
                    self.metrics.deferred_terminal_overflow_total.inc()
                    logger.error(
                        "deferred_terminal_overflow",
                        strategy_id=strategy_id,
                        broker_order_id=order_id,
                        evicted_key=evicted_key,
                        msg="Oldest deferred terminal evicted — live_orders entry cleaned up",
                    )
                self._deferred_terminals.append((strategy_id, order_id, time.monotonic()))
                self.metrics.terminal_before_registration_total.inc()
                logger.warning(
                    "terminal_before_registration",
                    strategy_id=strategy_id,
                    broker_order_id=order_id,
                )
                return

            # No pending orders — genuine orphan or already cleaned up
            if order_key in self.live_orders:
                logger.info("Removing terminal order", key=order_key)
                del self.live_orders[order_key]
                self._untrack_live_order_intent(order_key)
                self._record_recent_terminal(order_key, reason="terminal")
        self._remove_pending_fill(resolved_order_key)

    def register_broker_ids_bulk(self, ids: Iterable[str], order_key: str) -> bool:
        """P0-E1: external-writer helper that acquires ``_order_id_map_lock``.

        Callable from any thread (CPython ``threading.RLock`` is re-entrant
        safe; our critical sections are non-nested except where a batch writer
        delegates per-key writes through ``_set_order_id_mapping``).
        ExecutionRouter's ``_backfill_order_id_map`` calls this instead of
        mutating ``order_id_map`` directly so there is a single writer-side
        lock discipline across Decision and Execution planes.

        Returns True if any new mapping was added.
        """
        changed = False
        # P1-8: hold the RLock across the whole batch so the get/set pair is
        # atomic (no peer writer can slip a different value between the
        # ``.get(key)`` check and the helper's write). The helper re-acquires
        # the same RLock per write; re-entrant acquire is O(1).
        with self._order_id_map_lock:
            for broker_id in ids:
                key = str(broker_id or "")
                if not key:
                    continue
                if self.order_id_map.get(key) == order_key:
                    continue
                self._set_order_id_mapping(key, order_key, source="register_broker_ids_bulk")
                changed = True
        return changed

        # Also clean up rate limit window if needed? No, rate limit is distinct.

    async def _register_broker_ids(self, order_key: str, trade: Any) -> bool:
        """Register broker IDs to order_key mapping with lock protection."""
        # Shared with the stale-order and phantom-claim matching, so what is
        # registered and what is matched against can never drift apart.
        ids = self._broker_ids_of(trade)

        changed = False
        # P0-E1: synchronous lock, because broker-thread readers (_on_exec)
        # also take this lock. All critical sections here are dict ops only.
        # P1-8: ``_order_id_map_lock`` is now an RLock so the per-key writes
        # below can re-route through ``_set_order_id_mapping`` /
        # ``_del_order_id_mapping`` (which take the lock again) without
        # deadlocking. This ensures every mutation path emits a uniform
        # ``order_id_map_set`` / ``order_id_map_del`` debug log keyed by
        # ``source=``.
        with self._order_id_map_lock:
            # Evict oldest entries if at limit — skip entries whose order_key
            # is still in live_orders to prevent orphaning active fills (M6).
            if len(self.order_id_map) >= self._order_id_map_max_size:
                evict_target = max(1, len(self.order_id_map) // 10)
                evicted = 0
                for k in list(self.order_id_map.keys()):
                    if evicted >= evict_target:
                        break
                    mapped_key = self.order_id_map[k]
                    # Protect entries linked to live orders or pending fills (recently placed)
                    if mapped_key in self.live_orders:
                        continue
                    if mapped_key in self._pending_fill_registered_at:
                        continue
                    self._del_order_id_mapping(k, source="register_broker_ids_evict")
                    evicted += 1
                    changed = True
                logger.info("Evicted stale order IDs", count=evicted, remaining=len(self.order_id_map))

            for oid in ids:
                oid_key = str(oid)
                if self.order_id_map.get(oid_key) == order_key:
                    continue
                self._set_order_id_mapping(oid_key, order_key, source="register_broker_ids")
                changed = True
        if changed:
            self._maybe_persist_order_id_map()
        self._credit_early_fills(order_key, ids)
        return bool(ids)

    def resolve_strategy_from_deal(self, symbol: str, action: str) -> str | None:
        """Resolve strategy_id from pending fills index.

        Called from broker thread (_on_exec) for deal callbacks where
        order_id_map has no seed data (Shioaji futures: place_order returns
        empty broker IDs).

        Thread-safe: uses _pending_fill_lock to protect list mutations
        against concurrent access from the main asyncio loop.

        Returns strategy_id string or None if no pending order matches.
        """
        return self._lookup_pending_strategy(symbol, action, consume=True)

    def _lookup_pending_strategy(self, symbol: str, action: str, *, consume: bool) -> str | None:
        """Strategy id from the pending-fill index. See ``_lookup_pending_order_key``."""
        order_key = self._lookup_pending_order_key(symbol, action, consume=consume)
        if not order_key:
            return None
        # order_key is "STRATEGY_ID:intent_id"
        return order_key.split(":", 1)[0] if ":" in order_key else order_key

    def _lookup_pending_order_key(self, symbol: str, action: str, *, consume: bool) -> str | None:
        """Shared body of the consuming and peeking pending-fill lookups.

        ``consume=True`` pops the matched entry (the deal callback owns the
        fill). ``consume=False`` leaves it in place (the order-ACK callback
        only needs to know who the order belongs to; the fill that follows is
        the rightful consumer).

        Expiry is NOT conditional on ``consume``: an entry past its TTL is
        stale for every reader, and leaving it would let a peek resolve against
        a record the next consuming call is about to discard.
        """
        action_text = str(action).lower()
        side = "SELL" if "sell" in action_text or action == -1 else "BUY"
        key = f"{symbol}:{side}"
        with self._pending_fill_lock:
            pending = self._pending_fill_index.get(key)
            now = time.monotonic()
            while pending:
                head = pending[0]
                registered_at = self._pending_fill_registered_at.get(head, now)
                if (now - registered_at) < self._pending_fill_ttl_s:
                    break
                pending.pop(0)
                self._pending_fill_registered_at.pop(head, None)
                try:
                    self.metrics.pending_fill_expired_total.inc()
                except Exception:
                    pass  # metric may not exist during tests
                logger.warning("pending_fill_index_expired", symbol=symbol, action=action, order_key=head)
            if not pending:
                return None
            remaining_before_pop = len(pending)
            # H6: under strict mode, refuse ambiguous FIFO pops so the
            # caller can DLQ / UNKNOWN-route the fill rather than silently
            # misattribute. Permissive mode (default) preserves the legacy
            # behaviour — FIFO head wins, warning emitted.
            if remaining_before_pop > 1 and self._pending_fifo_strict:
                logger.warning(
                    "pending_fill_fifo_ambiguous_blocked",
                    symbol=symbol,
                    action=action,
                    candidates=list(pending),
                    msg="strict mode — fill refused to avoid cross-strategy misattribution",
                )
                try:
                    self.metrics.pending_fill_ambiguous_blocked_total.inc()
                except Exception:  # noqa: BLE001
                    pass
                return None
            # FIFO: takes the oldest pending order for this symbol+side.
            if consume:
                order_key = pending.pop(0)
                self._pending_fill_registered_at.pop(order_key, None)
            else:
                order_key = pending[0]
            if remaining_before_pop > 1:
                logger.warning(
                    "pending_fill_fifo_ambiguous",
                    symbol=symbol,
                    action=action,
                    chosen_key=order_key,
                    remaining_candidates=len(pending) - (0 if consume else 1),
                    msg="FIFO fallback with multiple candidates — fill may be misattributed",
                )
            if consume and not pending:
                del self._pending_fill_index[key]
        logger.info(
            "pending_fill_index_resolved",
            symbol=symbol,
            action=action,
            order_key=order_key,
            consumed=consume,
        )
        return order_key

    def resolve_strategy_from_deal_candidates(self, symbols: list[str], action: str) -> str | None:
        for symbol in symbols:
            if not symbol:
                continue
            resolved = self.resolve_strategy_from_deal(symbol, action)
            if resolved:
                return resolved
        return None

    def peek_strategy_from_pending(self, symbol: str, action: str) -> str | None:
        """Resolve strategy_id from the pending-fill index WITHOUT consuming it.

        The order-ACK callback needs the same answer the deal callback needs,
        but it must not take the entry: the fill for that same order arrives
        later and is the rightful consumer. ``resolve_strategy_from_deal``
        pops, so calling it from the order topic would attribute the ACK
        correctly and then leave the fill with nothing to match -- trading a
        100% order-attribution failure for a fill-attribution failure.

        Shares ``_lookup_pending_strategy`` with the consuming path so the TTL
        sweep, the strict-mode ambiguity refusal and the FIFO choice cannot
        drift apart between them.
        """
        return self._lookup_pending_strategy(symbol, action, consume=False)

    def peek_strategy_from_pending_candidates(self, symbols: list[str], action: str) -> str | None:
        for symbol in symbols:
            if not symbol:
                continue
            resolved = self.peek_strategy_from_pending(symbol, action)
            if resolved:
                return resolved
        return None

    def peek_order_key_from_pending_candidates(self, symbols: list[str], action: str) -> str | None:
        """Full ``STRATEGY_ID:intent_id`` order key, without consuming the entry.

        This is what ``hft.orders.client_order_id`` needs. The resolver-based
        lookup cannot supply it on an order ACK, because it keys off broker ids
        that ``_register_broker_ids`` has not written yet -- which is why that
        column was empty on 414 of 414 rows, leaving hft.orders and hft.fills
        with no join key on the orders side.
        """
        for symbol in symbols:
            if not symbol:
                continue
            resolved = self._lookup_pending_order_key(symbol, action, consume=False)
            if resolved:
                return resolved
        return None

    async def _drain_deferred_terminals(self, order_key: str, trade: Any) -> None:
        """Re-process deferred terminal callbacks now that broker IDs are registered."""
        now = time.monotonic()
        remaining: collections.deque[tuple[str, str, float]] = collections.deque(maxlen=256)
        async with self._live_orders_lock:
            for sid, oid, ts in self._deferred_terminals:
                if now - ts >= 30.0:
                    logger.error(
                        "deferred_terminal_expired",
                        strategy_id=sid,
                        broker_order_id=oid,
                        age_s=round(now - ts, 1),
                    )
                    self.metrics.deferred_terminal_expired_total.inc()
                    continue
                resolved = self.order_id_resolver.resolve_order_key(sid, oid, self.live_orders)
                if resolved in self.live_orders:
                    del self.live_orders[resolved]
                    self._untrack_live_order_intent(resolved)
                    self._remove_pending_fill(resolved)
                    logger.info(
                        "deferred_terminal_cleanup",
                        key=resolved,
                        broker_order_id=oid,
                        defer_age_ms=int((now - ts) * 1000),
                    )
                else:
                    remaining.append((sid, oid, ts))
            self._deferred_terminals = remaining

    async def execute(self, cmd: OrderCommand) -> bool:
        """Preserve the boolean interface used by the legacy risk path."""
        return (await self.execute_with_outcome(cmd)) is True

    @_release_unsent_on_refusal
    async def execute_with_outcome(
        self, cmd: OrderCommand, *, prepare_only: bool = False, direct: bool = False
    ) -> bool | DispatchOutcome:
        """The single pre-dispatch gate every order path goes through.

        ``RiskEngine`` (via ``run``), ``GatewayService`` and the HALT drain all
        hand commands here; nothing else may put a command on ``_api_queue``.
        Returns True when accepted, NOT_SENT for a proven local refusal, and
        False when the outcome is not proven. Local refusals are booked and,
        for a NEW, fed back to the strategy.

        With pending admission enforced, any outcome but True releases the
        command's reservation; SharedAdmission keeps it when the order was
        already marked sent.
        """
        intent = cmd.intent
        if getattr(getattr(self, "_trace_sampler", None), "enabled", False):
            self._emit_trace("order_command", intent, {"cmd_id": cmd.cmd_id, "prepare_only": prepare_only})

        order_mode_reason = self._order_mode_refusal(intent)
        if order_mode_reason:
            if self._refuse_live_duplicate(intent):
                return False
            await self._reject_before_dispatch(
                intent,
                RejectionReason.ORDER_MODE,
                f"HFT_ORDER_MODE={getattr(self, '_order_mode', 'sim')} forbids this order",
                order_mode_reason,
            )
            return DispatchOutcome.NOT_SENT

        if self._position_conflict_refuses(intent):
            if self._refuse_live_duplicate(intent):
                return False
            await self._reject_before_dispatch(
                intent,
                RejectionReason.STORMGUARD_HALT,
                "Platform and broker positions disagree",
                "dispatch_position_conflict",
            )
            return DispatchOutcome.NOT_SENT

        # StormGuard HALT check — both stamped and live state (closes TOCTOU gap)
        if intent.intent_type not in (IntentType.CANCEL, IntentType.FORCE_FLAT):
            live_state = getattr(self._storm_guard, "state", StormGuardState.NORMAL)
            if cmd.storm_guard_state not in (0, 1, 2, 3) or live_state not in (0, 1, 2, 3):
                await self._reject_before_dispatch(
                    intent, RejectionReason.STORMGUARD_HALT, "Unknown StormGuard state", "dispatch_unknown_guard"
                )
                return DispatchOutcome.NOT_SENT
        _is_halt = cmd.storm_guard_state == StormGuardState.HALT
        if not _is_halt and self._storm_guard is not None:
            _is_halt = getattr(self._storm_guard, "state", None) == StormGuardState.HALT
        # Constitution: HALT blocks new orders but allows CANCEL/FORCE_FLAT through.
        # halt_flatten requires conjunction with FORCE_FLAT to prevent spoofing.
        # Bug 24 (2026-04-17): reducing cover orders also bypass (mirrors Bug 21/22
        # reduce-only bypass at validator / Gateway layers — adapter is the last gate
        # and must remain consistent under HALT, else cover orders stranded in DLQ).
        if _is_halt and not self.leaves_during_halt(intent):
            if self._refuse_live_duplicate(intent):
                return False
            await self._reject_before_dispatch(
                intent,
                RejectionReason.STORMGUARD_HALT,
                "StormGuard HALT",
                "dispatch_halt_reject",
            )
            return DispatchOutcome.NOT_SENT

        # Safety-critical intents (CANCEL/FORCE_FLAT) bypass rate limiters and
        # circuit breakers — they must never be blocked during HALT evacuation.
        _safety_exempt = intent.intent_type in (IntentType.CANCEL, IntentType.FORCE_FLAT)

        # Idempotency dedup check (D-01) — skip for safety-exempt and empty keys
        if not _safety_exempt and self._dedup_store is not None and intent.idempotency_key:
            existing = self._dedup_store.check_or_reserve_protected(intent.idempotency_key)
            if existing is not None and existing.key == "" and existing.reason_code == "DEDUP_CAPACITY":
                self.metrics.order_reject_total.inc()
                if self._idempotency_key_is_live(intent) or not self._claim_capacity_release(intent):
                    self._record_local_reject(
                        intent, RejectionReason.IDEMPOTENCY_DUPLICATE, "Idempotency window is full"
                    )
                else:
                    await self._reject_before_dispatch(
                        intent,
                        RejectionReason.IDEMPOTENCY_DUPLICATE,
                        "Idempotency window is full",
                        "dedup_capacity",
                    )
                return False
            if existing is not None:
                self._emit_trace("order_reject", intent, {"reason": "duplicate_idempotency_key"})
                logger.warning(
                    "duplicate_idempotency_key",
                    key=intent.idempotency_key,
                    strategy_id=intent.strategy_id,
                    symbol=intent.symbol,
                    prior_approved=existing.approved,
                )
                self.metrics.order_reject_total.inc()

                return False

        # R2-01: Track whether we reserved a dedup slot so we can release it on
        # unexpected exception (prevents orphaned slots blocking re-submission).
        _dedup_key = (
            intent.idempotency_key
            if (not _safety_exempt and self._dedup_store is not None and intent.idempotency_key)
            else ""
        )
        try:
            if intent.intent_type == IntentType.NEW and self._live_order_capacity_reached():
                return await self._refuse_at_live_order_capacity(intent)

            # Per-symbol rate limit check (WU-06)
            if not _safety_exempt:
                ps_result = self.per_symbol_rate_limiter.check(intent.symbol)
                if ps_result == PerSymbolRateResult.HARD:
                    await self._reject_before_dispatch(
                        intent,
                        RejectionReason.RATE_LIMIT,
                        "Per-symbol hard rate limit",
                        "per_symbol_rate_limit",
                    )
                    return DispatchOutcome.NOT_SENT

            # Per-strategy circuit breaker check (WU-09)
            if not _safety_exempt and self.strategy_cb_mgr.is_open(intent.strategy_id):
                await self._reject_before_dispatch(
                    intent,
                    RejectionReason.CIRCUIT_BREAKER,
                    "Per-strategy circuit breaker open",
                    "strategy_circuit_breaker_open",
                )
                return DispatchOutcome.NOT_SENT

            # Circuit Breaker Check
            if not _safety_exempt and self.circuit_breaker.is_open():
                logger.warning("Circuit Breaker Open - Rejecting", cmd_id=cmd.cmd_id)
                await self._reject_before_dispatch(
                    intent,
                    RejectionReason.CIRCUIT_BREAKER,
                    "Circuit breaker open",
                    "circuit_breaker_open",
                )
                return DispatchOutcome.NOT_SENT

            if not _safety_exempt and not self.check_rate_limit():
                # Rate limit exceeded
                await self._reject_before_dispatch(
                    intent,
                    RejectionReason.RATE_LIMIT,
                    "Rate limit exceeded",
                    "rate_limit_exceeded",
                )
                return DispatchOutcome.NOT_SENT

            if not self._platform_degrade_allows(intent):
                self.metrics.order_reject_total.inc()
                self._emit_trace("order_reject", intent, {"reason": "platform_reduce_only", "cmd_id": int(cmd.cmd_id)})
                await self._reject_before_dispatch(
                    intent,
                    RejectionReason.PLATFORM_REDUCE_ONLY,
                    "Platform is in reduce-only mode",
                    "platform_reduce_only",
                )
                return DispatchOutcome.NOT_SENT

            # Shadow mode intercept (WU-10)
            if self.shadow_sink.enabled:
                self.shadow_sink.intercept(intent)
                self._emit_trace("order_reject", intent, {"reason": "shadow_intercepted", "cmd_id": int(cmd.cmd_id)})
                self.per_symbol_rate_limiter.record(intent.symbol)
                if intent.intent_type == IntentType.NEW:
                    self._send_dispatch_rejection(intent, "shadow_intercepted", phantom_pending=False)
                return DispatchOutcome.NOT_SENT

            if not self._validate_client(intent):
                self.metrics.order_reject_total.inc()
                self.circuit_breaker.record_failure()
                self._update_cb_metric()
                self.strategy_cb_mgr.record_failure(intent.strategy_id)
                await self._reject_before_dispatch(
                    intent,
                    RejectionReason.VALIDATION_ERROR,
                    "Client validation failed",
                    "client_validation_failed",
                )
                return DispatchOutcome.NOT_SENT

            if prepare_only:
                return True

            if direct or not self.running:
                if cmd.created_ns:
                    self._record_queue_latency(cmd)
                return await self._dispatch_direct(cmd)
            # Dedup remains in 'reserved' state until _api_worker resolves it
            # (commit on dispatch success, release on failure/skip).
            return True if await self._enqueue_api(cmd) else DispatchOutcome.NOT_SENT
        except Exception:
            if _dedup_key:
                self._dedup_commit(_dedup_key, False, "internal_error", 0)
            raise

    async def prepare_kernel_send(self, cmd: OrderCommand, epoch: int) -> Any:
        """Loop-only preflight, sharing every execute gate; never calls the broker.

        Rate credits are consumed before handing off a finite single-use ticket.
        Production assembly requires kernel admission before enabling this seam.
        """
        from hft_platform.order.kernel_dispatch import PreparedKernelSend

        intent = cmd.intent
        if intent.intent_type not in (IntentType.NEW, IntentType.CANCEL) or epoch <= 0:
            return None
        accepted = await self.execute_with_outcome(cmd, prepare_only=True)
        if accepted is not True:
            return None
        key = f"{intent.strategy_id}:{intent.intent_id}"
        if intent.intent_type == IntentType.CANCEL:
            target_key = self.order_id_resolver.resolve_order_key(
                intent.strategy_id, intent.target_order_id, self.live_orders
            )
            target = self.live_orders.get(target_key)
            if (
                target is None
                or target is _PENDING_SENTINEL
                or target is _TERMINAL_BEFORE_REGISTERED
                or self._is_cancel_inflight(target_key)
            ):
                return None
            ticket = PreparedKernelSend(cmd, {}, epoch)
            ticket.target = target
            ticket.target_key = target_key
            return ticket
        try:
            if len(self._cmd_created_ns_map) >= self._cmd_map_max_size:
                self.reject_kernel_unsent(cmd)
                return None
            if self._backpressure_blocks(intent):
                self.reject_kernel_unsent(cmd)
                return None
            if cmd.deadline_ns and time.monotonic_ns() > cmd.deadline_ns:
                self.reject_kernel_unsent(cmd)
                return None
            codec = self._broker_codec
            if codec is None:
                self.reject_kernel_unsent(cmd)
                return None
            if getattr(self.client, "activate_ca", False) and not getattr(self.client, "ca_active", False):
                self.reject_kernel_unsent(cmd)
                return None
            token = self._next_custom_field_token()
            if token is None:
                self.reject_kernel_unsent(cmd)
                return None
            meta = self.metadata
            params = dict(meta.order_params(intent.symbol) or {}) if hasattr(meta, "order_params") else {}
            raw_price_type = str(params.pop("price_type", "LMT")).strip().upper()
            if raw_price_type != "LMT" or getattr(intent, "price_type", "LMT") != "LMT":
                self.reject_kernel_unsent(cmd)
                return None
            exchange = meta.exchange(intent.symbol) if hasattr(meta, "exchange") else ""
            exchange = exchange or self.client.get_exchange(intent.symbol)
            if not exchange:
                self.reject_kernel_unsent(cmd)
                return None
            kwargs = dict(
                contract_code=self._resolve_broker_contract_code(intent),
                exchange=exchange,
                action=codec.encode_side(intent.side),
                price=self.price_codec.descale(intent.symbol, intent.price),
                qty=intent.qty,
                order_type=codec.encode_tif(intent.tif),
                tif=codec.encode_tif(intent.tif),
                custom_field=token,
                product_type=meta.product_type(intent.symbol) if hasattr(meta, "product_type") else None,
                price_type=codec.encode_price_type(raw_price_type),
                **params,
            )
            async with self._live_orders_lock:
                if key in self.live_orders:
                    self._admission_release(cmd)
                    return None
                if not self._platform_degrade_allows(intent):
                    self.reject_kernel_unsent(cmd)
                    return None
                self.live_orders[key] = _PENDING_SENTINEL
                self._pending_order_keys.add(key)
                self._live_orders_inserted_at[key] = time.monotonic()
                self._track_live_order_intent(key, intent, intent.side)
            await self._register_pending_fill(key, intent.symbol, intent.side, token, defer_log=True)
            self._cmd_created_ns_map[key] = cmd.created_ns
            if intent.trace_id:
                self._cmd_trace_id_map[key] = intent.trace_id
            self._cmd_tca_map[key] = (int(cmd.decision_price), int(cmd.arrival_price or cmd.decision_price))
            self.rate_limiter.record()
            self.per_symbol_rate_limiter.record(intent.symbol)
            return PreparedKernelSend(cmd, kwargs, epoch)
        except Exception:
            self.reject_kernel_unsent(cmd)
            raise

    def reject_kernel_unsent(self, cmd: OrderCommand, ticket: Any = None) -> None:
        """Loop-only cleanup after a ticket provably did not enter the SDK."""
        key = f"{cmd.intent.strategy_id}:{cmd.intent.intent_id}"
        if cmd.intent.intent_type == IntentType.CANCEL:
            target_key = self.order_id_resolver.resolve_order_key(
                cmd.intent.strategy_id, cmd.intent.target_order_id, self.live_orders
            )
            if (
                ticket is not None
                and ticket.cancel_marker is not None
                and self._cancel_inflight_targets.get(target_key) is ticket.cancel_marker
            ):
                self._clear_cancel_inflight(target_key)
            return
        if self.live_orders.get(key) is _PENDING_SENTINEL:
            self.live_orders.pop(key, None)
            self._pending_order_keys.discard(key)
            self._live_orders_inserted_at.pop(key, None)
            self._untrack_live_order_intent(key)
            self._remove_pending_fill(key)
        self._dedup_release(cmd.intent.idempotency_key)
        self._admission_release(cmd)

    def register_kernel_send(self, ticket: Any) -> bool:
        self._assert_engine_thread()
        cmd = ticket.cmd
        intent = cmd.intent
        if self._order_mode_refusal(intent):
            return False
        if cmd.deadline_ns and time.monotonic_ns() > cmd.deadline_ns and intent.intent_type == IntentType.NEW:
            return False
        if intent.intent_type == IntentType.CANCEL:
            if self.live_orders.get(ticket.target_key) is not ticket.target or self._is_cancel_inflight(
                ticket.target_key
            ):
                return False
            self._mark_cancel_inflight(ticket.target_key)
            ticket.cancel_marker = self._cancel_inflight_targets[ticket.target_key]
            return True
        key = f"{intent.strategy_id}:{intent.intent_id}"
        return (
            self.live_orders.get(key) is _PENDING_SENTINEL
            and key in self._pending_order_keys
            and self.order_id_map.get(ticket.kwargs.get("custom_field")) == key
            and key in self._pending_fill_registered_at
            and not self.order_finished(key)
            and not self._is_recently_terminal(key)
            and self._registered_send_allowed(intent)
        )

    def complete_kernel_send(self, cmd: OrderCommand, trade: Any) -> None:
        """Loop callback after SDK entry; failures retain the uncertain reservation."""
        task = asyncio.create_task(self._register_kernel_send(cmd, trade))
        self._background_tasks.add(task)
        task.add_done_callback(self._kernel_registration_done)

    def _kernel_registration_done(self, task: asyncio.Task[Any]) -> None:
        self._background_tasks.discard(task)
        if task.cancelled():
            self._order_mode = "disabled"
            logger.critical("kernel_send_registration_cancelled")
            return
        error = task.exception()
        if error is not None:
            self._order_mode = "disabled"
            self.circuit_breaker.record_failure()
            self._update_cb_metric()
            logger.critical("kernel_send_registration_failed", error=repr(error))
            task.get_loop().call_exception_handler(
                {"message": "kernel send registration failed; orders disabled", "exception": error, "task": task}
            )

    async def _register_kernel_send(self, cmd: OrderCommand, trade: Any) -> None:
        if cmd.intent.intent_type == IntentType.CANCEL:
            target_key = self.order_id_resolver.resolve_order_key(
                cmd.intent.strategy_id, cmd.intent.target_order_id, self.live_orders
            )
            if target_key in self.live_orders:
                self._watch_cancel(target_key, cmd.intent, int(cmd.cmd_id))
            if trade is not None:
                self.metrics.order_actions_total.labels(type="cancel").inc()
                self.rate_limiter.record()
                self.per_symbol_rate_limiter.record(cmd.intent.symbol)
            return
        key = f"{cmd.intent.strategy_id}:{cmd.intent.intent_id}"
        if trade is None:
            if not self.order_finished(key) and not self._is_recently_terminal(key):
                await self._handle_dispatch_exception(intent=cmd.intent, cmd_id=cmd.cmd_id)
            return
        has_ids = await self._register_broker_ids(key, trade)
        if has_ids:
            self._remove_pending_fill(key)
        if self.filled_qty_for(key) >= cmd.intent.qty:
            await self.on_order_fill(key, 0)
        async with self._live_orders_lock:
            if self.order_finished(key) or self._is_recently_terminal(key):
                self.live_orders.pop(key, None)
                self._untrack_live_order_intent(key)
            else:
                self.live_orders[key] = trade
            self._pending_order_keys.discard(key)
        await self._drain_deferred_terminals(key, trade)
        self._dedup_commit(cmd.intent.idempotency_key, True, "OK", cmd.cmd_id)
        self.circuit_breaker.record_success()
        self.strategy_cb_mgr.record_success(cmd.intent.strategy_id)
        self._update_cb_metric()
        self.metrics.order_actions_total.labels(type="new").inc()

    def cancel_kernel_side(self, strategy_id: str, symbol: str, side: int) -> None:
        """Expand the loop-owned live NEW intents and use normal cancel gates."""
        from hft_platform.hotpath.layout import SIDE_BUY

        if side not in (0, 1):
            raise ValueError("unknown kernel cancel side")
        wanted = Side.BUY if side == SIDE_BUY else Side.SELL
        for key, (original, placed_side) in tuple(self._live_order_intents.items()):
            if original.strategy_id != strategy_id or original.symbol != symbol or placed_side != wanted:
                continue
            if key not in self.live_orders:
                continue
            intent = dataclasses.replace(original, intent_type=IntentType.CANCEL, target_order_id=key)
            cmd = OrderCommand(
                cmd_id=original.intent_id,
                intent=intent,
                deadline_ns=0,
                storm_guard_state=StormGuardState.NORMAL,
                created_ns=timebase.now_ns(),
            )
            task = asyncio.create_task(self.execute_with_outcome(cmd))
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)

    def _idempotency_key_is_live(self, intent: OrderIntent) -> bool:
        """True when ``intent`` repeats an order this adapter still has in flight.

        Used when the full dedup window refuses a NEW. A refusal that reserved
        nothing must give the strategy its pending slot back, but a repeat of a
        live order must not: that slot belongs to the live order and is returned
        by its fill or cancel. Only the adapter's own order tracking can tell
        them apart, because the window holds no record for either key. Held
        stale orders stay in ``live_orders`` and count as live, and so does an
        order that timed out and may exist at the broker. The exposure
        store is not consulted: under the gateway it already holds a reservation
        for the very intent being refused.
        """
        live_orders = getattr(self, "live_orders", None)
        if live_orders is not None and f"{intent.strategy_id}:{intent.intent_id}" in live_orders:
            return True
        key = intent.idempotency_key
        if not key:
            return False
        for tracked, _side in tuple((getattr(self, "_live_order_intents", None) or {}).values()):
            if getattr(tracked, "idempotency_key", "") == key:
                return True
        unconfirmed = tuple(getattr(self, "_phantom_records", None) or {}) and self._get_phantom_records().values()
        return any(getattr(entry.intent, "idempotency_key", "") == key for entries in unconfirmed for entry in entries)

    def _refuse_live_duplicate(self, intent: OrderIntent) -> bool:
        """True when ``intent`` is a NEW repeating a live order; it is then refused silently.

        For the gates that run before the idempotency check. A refused NEW is
        normally fed back to the strategy, and ``on_risk_feedback`` decrements
        its pending slot on that alone. For a repeat of a live order that slot
        belongs to the live order and returns with its fill or cancel, so the
        repeat is counted and logged but neither fed back nor committed to the
        dedup window, which still holds the original's record.
        """
        if intent.intent_type != IntentType.NEW or not self._idempotency_key_is_live(intent):
            return False
        self.metrics.order_reject_total.inc()
        logger.warning(
            "duplicate_live_order_refused",
            key=intent.idempotency_key,
            intent_id=intent.intent_id,
            strategy_id=intent.strategy_id,
            symbol=intent.symbol,
        )
        return True

    def _claim_capacity_release(self, intent: OrderIntent) -> bool:
        """True the first time a NEW refused for dedup capacity may release its pending slot.

        The same intent refused again must not release twice: the strategy
        decrements on the feedback alone, and the second decrement would free a
        slot that belongs to another live order.
        """
        if intent.intent_type != IntentType.NEW:
            return False
        ledger = getattr(self, "_capacity_refusal_ledger", None)
        if ledger is None:
            ledger = RefusalReleaseLedger()
            self._capacity_refusal_ledger = ledger
        return ledger.claim(intent.strategy_id, intent.intent_id, intent.idempotency_key)

    def _live_order_capacity_reached(self) -> bool:
        """True when ``live_orders`` holds ``_live_orders_max_size`` entries or more.

        ``getattr`` because tests build adapters through ``__new__`` and seed
        only the slots they exercise; an unset table is not full.
        """
        live_orders = getattr(self, "live_orders", None)
        limit = getattr(self, "_live_orders_max_size", None)
        return live_orders is not None and limit is not None and len(live_orders) >= limit

    async def _refuse_at_live_order_capacity(self, intent: OrderIntent) -> bool | DispatchOutcome:
        """Refuse a NEW because ``live_orders`` is full; no live order is ever evicted.

        An entry in ``live_orders`` is the handle a cancel needs, so a full
        table refuses the order that would not fit instead of dropping one that
        may still rest at the broker. A repeat of a live order is refused without
        feedback, for the reason given in ``_refuse_live_duplicate``.
        """
        self.metrics.order_reject_total.inc()
        if self._idempotency_key_is_live(intent):
            self._record_local_reject(intent, RejectionReason.LIVE_ORDER_CAPACITY, "Live order tracking is full")
            return False
        await self._reject_before_dispatch(
            intent,
            RejectionReason.LIVE_ORDER_CAPACITY,
            "Live order tracking is full",
            "live_order_capacity",
        )
        return DispatchOutcome.NOT_SENT

    def _dedup_commit(self, key: str, approved: bool, reason_code: str, cmd_id: int) -> None:
        """Commit dedup result if store is active and key is non-empty."""
        if self._dedup_store is not None and key:
            self._dedup_store.commit(key, approved, reason_code, cmd_id)

    def _dedup_release(self, key: str) -> None:
        """Release a dedup slot so the same key can be resubmitted on dispatch failure."""
        if self._dedup_store is not None and key:
            self._dedup_store.release(key)

    async def _add_to_dlq(
        self,
        intent: OrderIntent,
        reason: RejectionReason,
        error_message: str,
    ) -> None:
        """Add a rejected order to the dead letter queue."""
        self._emit_trace("order_dead_letter", intent, {"reason": str(reason), "detail": error_message})
        self._dedup_commit(intent.idempotency_key, False, error_message, 0)
        if self.running and self._gateway_dedup is not None:
            self._gateway_dedup.commit(intent.idempotency_key, False, error_message, 0)
        try:
            await self._dlq.add(
                order_id=str(intent.intent_id),
                strategy_id=intent.strategy_id,
                symbol=intent.symbol,
                side=str(intent.side.name if hasattr(intent.side, "name") else intent.side),
                price=intent.price,
                qty=intent.qty,
                reason=reason,
                error_message=error_message,
                intent_type=str(intent.intent_type.name if hasattr(intent.intent_type, "name") else intent.intent_type),
                trace_id=getattr(intent, "trace_id", ""),
            )
        except (TypeError, ValueError, OSError) as e:
            logger.error("Failed to add to DLQ", error=str(e))

    async def _refuse_registered(self, cmd: OrderCommand, order_key: str, reason_code: str) -> None:
        """Refuse a NEW after it was registered as in flight and before the broker was asked."""
        self.metrics.order_reject_total.inc()
        async with self._live_orders_lock:
            self.live_orders.pop(order_key, None)
            self._untrack_live_order_intent(order_key)
            self._pending_order_keys.discard(order_key)
        self._remove_pending_fill(order_key)
        self._dedup_release(cmd.intent.idempotency_key)
        await self._reject_before_dispatch(cmd.intent, RejectionReason.VALIDATION_ERROR, reason_code, reason_code)
        self._resolve_gateway_reservation(cmd, reason_code)

    async def _reject_before_dispatch(
        self,
        intent: OrderIntent,
        reason: RejectionReason,
        error_message: str,
        reason_code: str,
    ) -> None:
        """Refuse an intent at a guard that runs BEFORE any broker call.

        Every caller of this helper rejects on a local guard -- rate limit,
        circuit breaker, platform reduce-only, StormGuard HALT, idempotency,
        a full API queue -- and returns without ever touching ``self.client``.
        Nothing reached the broker.

        Two consequences follow from that one fact, and both live here so that
        a future guard cannot implement half of them:

        **The strategy's pending slot must be released immediately.** No
        phantom exists, so ``phantom_pending=False``. Recording the rejection
        is NOT a complete rejection: without a ``RiskFeedback``, a strategy
        that incremented ``_pending_buy`` / ``_pending_sell`` at submit never
        decrements it. On 2026-09-07 the broker's paper order session went to
        ``SessionNotEstablished`` at the 08:45 CST open; five consecutive
        failures tripped the global circuit breaker at 00:45:06Z, and the two
        intents rejected by it leaked their slots.
        ``strategy_pending_qty{side="SELL"}`` pinned at 2 and R47_MAKER_TMF
        stopped quoting for the rest of the session -- while the five
        *dispatch* failures immediately before it released correctly, because
        that path already called ``_send_dispatch_rejection``.

        **It is not a dead letter.** A dead letter is an order whose fate the
        platform does not know: it was dispatched and timed out, or the
        transport failed mid-call, and someone may have to reconcile or replay
        it. A refusal is the opposite -- a decision, taken here, with a known
        outcome and nothing to replay. Replaying one later would be actively
        wrong: the price that justified it is gone.

        These used to go to ``_add_to_dlq`` anyway, which made
        ``dlq_size_total{source="order"}`` a rejection counter wearing a
        queue's name::

            2026-08-28..09-16, THESHOW order DLQ
              circuit_breaker    1733   <- refusals; never left the platform
              connection_error    334   <- genuine dead letters
            OrderDeadLetterQueueGrowing (critical) fires on increase() of the
            sum, so 84% of its pages were the platform correctly saying no.

        They are counted on ``order_local_reject_total{reason=...}`` instead,
        which is strictly more information than the DLQ ever carried: the DLQ
        counter has no reason label, and the order DLQ's buffer is flushed to
        disk nowhere in the codebase, so the entries were never readable
        anyway.

        Only ``NEW`` releases. ``on_risk_feedback`` decrements
        ``_pending_buy`` / ``_pending_sell`` purely on ``feedback.side``, and
        only a ``NEW`` submit ever incremented one. CANCEL and FORCE_FLAT
        cannot reach most of these guards (they are ``_safety_exempt``), but
        AMEND can, and releasing on an AMEND rejection would decrement a slot
        that this intent never took.
        """
        self._emit_trace("order_reject", intent, {"reason": reason_code})
        self._record_local_reject(intent, reason, error_message)
        if intent.intent_type == IntentType.NEW:
            self._send_dispatch_rejection(intent, reason_code, phantom_pending=False)

    def _record_local_reject(
        self,
        intent: OrderIntent,
        reason: RejectionReason,
        error_message: str,
    ) -> None:
        """Book a pre-dispatch refusal: dedup commit, counter, audit row, structured log.

        The dedup commit is the half that used to live inside ``_add_to_dlq``
        and is the reason this cannot simply be deleted -- an idempotency key
        reserved at submit stays reserved until something resolves it, and a
        refused intent must resolve it as *not approved*.

        The audit row puts these refusals in ``audit.risk_log`` beside
        RiskEngine's, prefixed ``ADAPTER_`` to tell the two gates apart. On
        2026-10-21 about 965 platform reduce-only refusals existed only in logs,
        which were gone before anyone asked how long the platform had refused.
        """
        self._dedup_commit(intent.idempotency_key, False, error_message, 0)
        reason_label = reason.value if isinstance(reason, RejectionReason) else str(reason)
        try:
            self.metrics.order_local_reject_total.labels(reason=reason_label).inc()
        except Exception:  # noqa: BLE001 — a metric must never block the order path
            pass
        audit = self._audit_writer
        if audit is not None:
            try:
                audit.log_risk_decision(
                    {
                        "strategy_id": str(intent.strategy_id),
                        "symbol": str(intent.symbol),
                        "intent_type": int(intent.intent_type),
                        "price": int(intent.price),
                        "qty": int(intent.qty),
                        "approved": False,
                        "reason_code": f"ADAPTER_{reason_label.upper()}",
                    }
                )
            except Exception:  # noqa: BLE001 — audit must never block or crash the order path
                pass
        logger.warning(
            "order_rejected_before_dispatch",
            intent_id=getattr(intent, "intent_id", 0),
            strategy_id=intent.strategy_id,
            symbol=intent.symbol,
            side=str(intent.side.name if hasattr(intent.side, "name") else intent.side),
            intent_type=str(intent.intent_type.name if hasattr(intent.intent_type, "name") else intent.intent_type),
            qty=intent.qty,
            price=intent.price,
            reason=reason_label,
            error_message=error_message,
            trace_id=getattr(intent, "trace_id", ""),
        )

    def _order_mode_refusal(self, intent: OrderIntent) -> str:
        """Return a reason code when ``HFT_ORDER_MODE`` forbids sending *intent*.

        Until this check existed the mode only chose which client bootstrap
        built: ``disabled`` swapped in a no-op client, ``sim`` put the order
        client on Shioaji's simulation server. Nothing on the order path read
        it, so a client wired by any other route (a test harness, a future
        broker, a facade built outside ``_build_broker_clients``) sent whatever
        it was given. Enforced here, the mode means the same thing on every
        path: ``disabled`` sends nothing but cancels, and a ``sim`` engine
        refuses to place, amend or flatten through a client that reports a
        real session. A client that reports no mode is not refused: only the
        Shioaji client reports one today.

        CANCEL always passes: a cancel only ever removes exposure.
        """
        if intent.intent_type == IntentType.CANCEL:
            return ""
        order_mode = getattr(self, "_order_mode", "sim")
        if order_mode == "disabled":
            return "order_mode_disabled"
        if order_mode not in _ORDER_MODES_LIVE and self._client_session_mode() == "real":
            return "order_mode_sim_on_real_session"
        return ""

    def _client_session_mode(self) -> str:
        mode = getattr(getattr(self, "client", None), "mode", None)
        return mode if isinstance(mode, str) else ""

    def _validate_client(self, intent: OrderIntent) -> bool:
        if intent.intent_type in (IntentType.NEW, IntentType.FORCE_FLAT):
            return hasattr(self.client, "place_order") and hasattr(self.client, "get_exchange")
        if intent.intent_type == IntentType.CANCEL:
            return hasattr(self.client, "cancel_order")
        if intent.intent_type == IntentType.AMEND:
            return hasattr(self.client, "update_order")
        return True

    def _platform_degrade_allows(self, intent: OrderIntent) -> bool:
        """The platform reduce-only gate.

        Asked in ``execute_with_outcome`` and again in the step that registers the
        order as in flight: a NEW waits in the API queue uncounted, while other closes
        are accepted or the platform enters reduce-only.
        """
        # FORCE_FLAT and CANCEL are always allowed regardless of platform degrade state
        if intent.intent_type in (IntentType.CANCEL, IntentType.FORCE_FLAT):
            return True
        controller = getattr(self, "platform_degrade_controller", None)
        if self._position_conflict_refuses(intent):
            return False
        if self._halt_holds_to_closing(intent) and not self._platform_reduce_only_new_order_allowed(intent):
            return False
        if controller is None:
            return True
        if getattr(controller, "reduce_only_active", False) and intent.intent_type == IntentType.NEW:
            return self._platform_reduce_only_new_order_allowed(intent)
        return controller.allow_intent(
            intent_type=intent.intent_type,
            opens_risk=self._intent_opens_risk(intent),
        )

    def _halt_holds_to_closing(self, intent: OrderIntent) -> bool:
        """HALT lets this NEW through only because it closes."""
        return (
            intent.intent_type == IntentType.NEW and getattr(self._storm_guard, "state", None) == StormGuardState.HALT
        )

    def _platform_reduce_only_new_order_allowed(self, intent: OrderIntent) -> bool:
        """A NEW may only close lots that no order already sent could close first.

        It must fit the smaller of what its own strategy and what the account can still
        close. Strategies can hold opposite sides of one symbol: a strategy at +2 beside
        one at -1 may close two lots of its own, but the account only has one to give.
        """
        return int(intent.qty) <= min(self._strategy_closable(intent), self._account_closable(intent))

    def close_room(self, symbol: str, strategy_id: str, side: Side) -> int:
        """Lots a new closing order may still use while HALT or reduce-only holds; 0 when none. Loop only."""
        probe = OrderIntent(0, strategy_id, symbol, IntentType.NEW, side, 0, 1)
        return max(0, min(self._strategy_closable(probe), self._account_closable(probe)))

    def _registered_send_allowed(self, intent: OrderIntent) -> bool:
        """Recheck a NEW that is already registered as in flight, so its own lots count as working."""
        if self._position_conflict_refuses(intent):
            return False
        controller = getattr(self, "platform_degrade_controller", None)
        held = self._halt_holds_to_closing(intent) or getattr(controller, "reduce_only_active", False)
        return not held or min(self._strategy_closable(intent), self._account_closable(intent)) >= 0

    def _strategy_closable(self, intent: OrderIntent) -> int:
        """Lots of the strategy's own position that its orders already sent leave to close."""
        net = getattr(getattr(self, "position_store", None), "net_qty_for_symbol", None)
        own_net = net(intent.symbol, intent.strategy_id) if callable(net) else None
        if type(own_net) is not int:
            own_net = sum(
                int(getattr(pos, "net_qty", 0))
                for pos in getattr(getattr(self, "position_store", None), "positions", {}).values()
                if getattr(pos, "symbol", None) == intent.symbol
                and getattr(pos, "strategy_id", None) == intent.strategy_id
            )
        sent = self._pending_close_qty(intent.symbol, intent.side, intent.strategy_id)
        return self._close_capacity(own_net, intent.side) - sent

    def _account_closable(self, intent: OrderIntent) -> int:
        """Lots of the account's net position that orders already sent leave to close.

        Closable is the larger of what the platform's own book and the reconciled
        reference book hold, because either can miss a position the other knows.
        Working closes come off that maximum, not off one book: a close reduces the
        real position whichever book showed it.
        """
        closable = self._close_capacity(self._platform_net_position_for_symbol(intent.symbol), intent.side)
        reference_net = self._reference_net_position_for_intent(intent)
        closable = max(closable, self._close_capacity(reference_net, intent.side))
        return closable - self._pending_close_qty(intent.symbol, intent.side)

    def _intent_opens_risk(self, intent: OrderIntent) -> bool:
        if intent.intent_type != IntentType.NEW:
            return False

        net_qty = self._reference_net_position_for_intent(intent)
        if net_qty == 0:
            return True
        if net_qty > 0:
            return not (intent.side == Side.SELL and intent.qty <= net_qty)
        return not (intent.side == Side.BUY and intent.qty <= abs(net_qty))

    def _reference_net_position_for_intent(self, intent: OrderIntent) -> int:
        local_net = self._platform_net_position_for_symbol(intent.symbol)
        controller = getattr(self, "platform_degrade_controller", None)
        if controller is not None:
            ref_qty = controller.reference_net_qty_after_fills(intent.symbol, local_net)
            if ref_qty is not None:
                return int(ref_qty)
        return local_net

    def _force_flat_qty(self, intent: OrderIntent, close_side: Side) -> int:
        """Lots a FORCE_FLAT may send, less closes already sent.

        A strategy's own closes no more than the strategy holds, within the account's net.
        The platform's exits act on the account's net, whichever strategy it is booked to.
        """
        closable = self._close_capacity(self._platform_net_position_for_symbol(intent.symbol), close_side)
        account = closable - self._pending_close_qty(intent.symbol, close_side)
        if is_platform_exit_identity(intent.strategy_id, int(intent.intent_id), intent.reason):
            return account
        return min(account, self._strategy_closable(dataclasses.replace(intent, side=close_side)))

    @staticmethod
    def _close_capacity(net_qty: int, side: Side) -> int:
        if net_qty > 0 and side == Side.SELL:
            return int(net_qty)
        if net_qty < 0 and side == Side.BUY:
            return int(abs(net_qty))
        return 0

    def _pending_close_qty(self, symbol: str, side: Side, strategy_id: str | None = None) -> int:
        """Lots on ``symbol``/``side`` that were sent, or are being sent, and may still trade.

        With ``strategy_id``, only that strategy's orders: every order key starts with it.

        Read from the platform's own record of each order (``_live_order_intents``),
        less what the fill ledger has seen. An order counts once, by key, from:

        * ``live_orders``, the in-flight placeholder included;
        * a ``place_order`` that timed out and may have reached the broker (phantom);
        * orders a reconnect cleared without proof that they ended;
        * an ended order whose reported fills have not arrived.

        Safe to iterate live_orders directly: asyncio is single-threaded and
        this method contains no await points, so no other coroutine can mutate
        live_orders during execution.
        """
        owner = "" if strategy_id is None else f"{strategy_id}:"
        lots = self._fills_due_qty(symbol, side, owner)
        tracked = getattr(self, "_live_order_intents", None) or {}
        for key, trade in self.live_orders.items():
            if trade is _TERMINAL_BEFORE_REGISTERED or not key.startswith(owner):
                continue
            sent = tracked.get(key)
            if sent is not None:
                if sent[0].symbol == symbol and sent[1] == side:
                    lots += max(0, sent[0].qty - self.filled_qty_for(key))
            else:
                lots += self._untracked_trade_qty(key, trade, symbol, side)
        for key, order in self._drop_ended_unproven().items():
            if not key.startswith(owner) or key in self.live_orders:
                continue
            if order.intent.symbol == symbol and order.side == side:
                lots += max(0, order.intent.qty - self.filled_qty_for(key))
        return lots + self._phantom_qty(symbol, side, owner)

    def _phantom_qty(self, symbol: str, side: Side, owner: str = "") -> int:
        """Unfilled lots of timed-out orders that may be working at the broker."""
        if getattr(self, "_phantom_lock", None) is None:
            return 0
        lots = 0
        with self._phantom_lock:
            for key, records in self._get_phantom_records().items():
                if key in self.live_orders or not key.startswith(owner):
                    continue
                for record in records:
                    if record.symbol == symbol and record.side in (-1, int(side)):
                        claimed = record.claim.qty if record.claim is not None else 0
                        lots += max(0, record.intent.qty - claimed)
        return lots

    def _untracked_trade_qty(self, order_key: str, trade: Any, symbol: str, side: Side) -> int:
        """Unfilled lots of a live Trade the platform holds no intent for, if it is on ``symbol``/``side``.

        Only a late Trade whose slot was already handed back is stored without one
        (``_bind_late_trade``). Read with the SDK's own layout: ``contract.code``,
        ``order.action`` and ``order.quantity``. The code is the broker's, which can
        be the alias the platform ordered under. What cannot be read counts as a
        close larger than any position (fail closed); such an order is being
        cancelled, so it does not stay.
        """
        order = self._sdk_field(trade, "order")
        code = self._sdk_field(self._sdk_field(trade, "contract"), "code")
        if code and str(code) not in {symbol, self._actual_to_config.get(symbol, symbol)}:
            return 0
        action = self._sdk_field(order, "action")
        name = str(getattr(action, "value", action)).upper()
        if name in {"BUY", "SELL"} and name != side.name:
            return 0
        quantity = self._sdk_field(order, "quantity")
        if type(quantity) is not int:
            return _UNREADABLE_QTY
        return max(0, quantity - self.filled_qty_for(order_key))

    def _platform_net_position_for_symbol(self, symbol: str) -> int:
        """The platform's whole net holding in *symbol*, recovered lots included.

        A position carried across a restart sits in the store's recovery map
        until its first fill. Reading ``positions`` alone made a FORCE_FLAT for
        such a lot a no-op ("already flat"), so nothing could close it.
        ``PositionStore.net_qty_for_symbol`` with no strategy filter sums both.
        """
        position_store = getattr(self, "position_store", None)
        if position_store is None:
            return 0
        net_qty_for_symbol = getattr(position_store, "net_qty_for_symbol", None)
        if callable(net_qty_for_symbol):
            total = net_qty_for_symbol(symbol)
            if isinstance(total, int):
                return total
        positions = getattr(position_store, "positions", {})
        net_qty = 0
        for pos in positions.values():
            if getattr(pos, "symbol", None) != symbol:
                continue
            net_qty += int(getattr(pos, "net_qty", 0))
        return net_qty

    def _platform_reference_price_for_symbol(self, symbol: str) -> int:
        position_store = getattr(self, "position_store", None)
        if position_store is None:
            return 0
        positions = getattr(position_store, "positions", {})
        ref_price = 0
        for pos in positions.values():
            if getattr(pos, "symbol", None) != symbol:
                continue
            ref_price = max(ref_price, int(getattr(pos, "avg_price_scaled", 0) or 0))
        return ref_price

    def _force_flat_price(self, symbol: str, close_side: Side, requested_price: int) -> int:
        if requested_price > 0:
            return int(requested_price)

        scale = int(self.metadata.price_scale(symbol))
        ref_price = self._platform_reference_price_for_symbol(symbol)
        if ref_price <= 0:
            ref_price = scale * 1000

        if close_side == Side.BUY:
            # Cap at +7% above reference to stay within exchange daily price limits (±10%).
            # Previous 2x multiplier exceeded TAIFEX limits, causing HALT evacuation failure.
            return max(ref_price + scale, int(ref_price * 1.07))
        return max(scale, int(ref_price * 0.93))

    def _position_conflict_refuses(self, intent: OrderIntent) -> bool:
        """While the books disagree only a cancel may go out, FORCE_FLAT and exempt strategies included."""
        return (
            intent.intent_type != IntentType.CANCEL and getattr(self._storm_guard, "position_conflict", False) is True
        )

    def _amend_refusal(self, intent: OrderIntent, target_key: str) -> str:
        """Why an AMEND may not reprice its target; empty when it may.

        The gates before this one judge the side and quantity the AMEND declares, but the broker reprices
        the order it names, so that order's own side and unfilled lots decide.
        """
        state = getattr(self._storm_guard, "state", None)
        controller = getattr(self, "platform_degrade_controller", None)
        closing_only = state in (StormGuardState.STORM, StormGuardState.HALT) or (
            getattr(controller, "reduce_only_active", False) is True
        )
        tracked = self._live_order_intents.get(target_key)
        if tracked is None:
            return "amend_target_unknown" if closing_only else ""
        original, side = tracked
        if original.symbol != intent.symbol or side != intent.side:
            return "amend_target_mismatch"
        if state == StormGuardState.HALT:
            return "amend_during_halt"
        working = max(0, original.qty - self.filled_qty_for(target_key))
        target = dataclasses.replace(intent, side=side, qty=working)
        if self._backpressure_blocks(target):
            return "amend_broker_backpressure"
        if closing_only and not (
            self._intent_reduces_position(target)
            and min(self._strategy_closable(target), self._account_closable(target)) >= 0
        ):
            return "amend_target_opens"
        return ""

    def _send_guard(self, cmd: OrderCommand, owner: Any) -> bool:
        """Refresh volatile NEW gates after API capacity and journal durability waits."""
        if self._admission is not owner or self._position_conflict_refuses(cmd.intent):
            return False
        if self._order_mode_refusal(cmd.intent) or (cmd.deadline_ns and time.monotonic_ns() > cmd.deadline_ns):
            return False
        state = StormGuardState.NORMAL if self._storm_guard is None else getattr(self._storm_guard, "state", None)
        if type(state) not in (int, StormGuardState) or state not in (0, 1, 2, 3):
            return False
        if StormGuardState.HALT in (cmd.storm_guard_state, state):
            return self._intent_reduces_position(cmd.intent)
        return True

    async def _dispatch_to_api(self, cmd: OrderCommand) -> bool:
        intent = cmd.intent
        # Re-checked at the broker boundary: the HALT drain dispatches queued
        # safety commands straight here, past ``execute``.
        order_mode_reason = self._order_mode_refusal(intent)
        if order_mode_reason:
            await self._reject_before_dispatch(
                intent,
                RejectionReason.ORDER_MODE,
                f"HFT_ORDER_MODE={getattr(self, '_order_mode', 'sim')} forbids this order",
                order_mode_reason,
            )
            return False
        if self._position_conflict_refuses(intent):
            await self._reject_before_dispatch(
                intent,
                RejectionReason.STORMGUARD_HALT,
                "Platform and broker positions disagree",
                "dispatch_position_conflict",
            )
            return False
        admission = getattr(self, "_admission", None)
        if intent.intent_type == IntentType.NEW and admission is not None and not admission.matches_unsent(cmd):
            if not self._refuse_live_duplicate(intent):
                await self._reject_before_dispatch(
                    intent, RejectionReason.VALIDATION_ERROR, "Missing NEW reservation", "admission_mismatch"
                )
            return False
        cancel_target_key = ""
        self._emit_trace(
            "order_dispatch_start", intent, {"cmd_id": int(cmd.cmd_id), "intent_type": int(intent.intent_type)}
        )
        try:
            order_key = f"{intent.strategy_id}:{intent.intent_id}"

            # Record dispatch timestamp for e2e latency tracking (SLO-2)
            if cmd.created_ns > 0:
                self._cmd_created_ns_map[order_key] = cmd.created_ns
            # L8: stamp trace_id for fill-side enrichment. NEW only — AMEND/CANCEL
            # share the original NEW's trace via target_order_key, not their own
            # intent_id. Empty string (never None) so the FillEvent default holds.
            if intent.intent_type == IntentType.NEW:
                _t = str(getattr(intent, "trace_id", "") or "")
                if _t:
                    self._cmd_trace_id_map[order_key] = _t
            # TCA: store decision/arrival prices for fill enrichment (NEW only —
            # AMEND/CANCEL should not overwrite the original arrival reference point)
            if intent.intent_type == IntentType.NEW:
                arrival = int(cmd.arrival_price)
                # RiskEngine path leaves arrival_price=0; stamp from LOB mid-price
                if arrival <= 0 and self._mid_price_fn is not None:
                    try:
                        arrival = self._mid_price_fn(intent.symbol)
                    except Exception:  # noqa: BLE001
                        arrival = int(cmd.decision_price)
                if arrival <= 0:
                    arrival = int(cmd.decision_price)
                self._cmd_tca_map[order_key] = (int(cmd.decision_price), arrival)

            # Bound cmd maps — evict oldest FIFO entries, skipping live orders (M6 pattern).
            # Use _cmd_created_ns_map as the trigger since it is the superset (populated for
            # all intent types, while _cmd_tca_map is NEW-only).
            if len(self._cmd_created_ns_map) >= self._cmd_map_max_size:
                evict_target = max(1, len(self._cmd_created_ns_map) // 10)
                evicted = 0
                for k in list(self._cmd_created_ns_map.keys()):
                    if evicted >= evict_target:
                        break
                    if k not in self.live_orders:
                        del self._cmd_created_ns_map[k]
                        self._cmd_tca_map.pop(k, None)
                        self._cmd_trace_id_map.pop(k, None)
                        evicted += 1
                if evicted:
                    logger.warning(
                        "cmd_map_eviction",
                        evicted=evicted,
                        remaining_created=len(self._cmd_created_ns_map),
                        remaining_tca=len(self._cmd_tca_map),
                    )

            if intent.intent_type in (IntentType.NEW, IntentType.FORCE_FLAT):
                self._note_unsent(f"{intent.strategy_id}:{intent.intent_id}")
            if intent.intent_type == IntentType.NEW:
                if self._broker_codec is None:
                    logger.error("No broker codec configured — cannot dispatch order", symbol=intent.symbol)
                    self.metrics.order_reject_total.inc()
                    self._dedup_commit(intent.idempotency_key, False, "no_broker_codec", cmd.cmd_id)
                    await self._reject_before_dispatch(
                        intent,
                        RejectionReason.BROKER_CODEC_MISSING,
                        "no_broker_codec",
                        "no_broker_codec",
                    )
                    return False
                self._defer_log(
                    "info",
                    "Placing Order",
                    {"symbol": intent.symbol, "price": intent.price, "qty": intent.qty, "side": intent.side},
                )

                # Dynamic Exchange Lookup (prefer config metadata)
                meta = self.metadata
                meta_exchange = ""
                if hasattr(meta, "exchange"):
                    try:
                        meta_exchange = meta.exchange(intent.symbol)
                    except (KeyError, TypeError, AttributeError) as ex_err:
                        logger.warning(
                            "Metadata exchange lookup failed",
                            symbol=intent.symbol,
                            error=str(ex_err),
                        )
                        meta_exchange = ""

                client_exchange = ""
                if hasattr(self.client, "get_exchange"):
                    client_exchange = self.client.get_exchange(intent.symbol) or ""
                exchange = meta_exchange or client_exchange or "TSE"

                if not meta_exchange and not client_exchange:
                    logger.warning(
                        "Exchange unknown - using default TSE",
                        symbol=intent.symbol,
                    )

                product_type = None
                if hasattr(meta, "product_type"):
                    try:
                        product_type = meta.product_type(intent.symbol) or None
                    except (KeyError, TypeError, AttributeError) as pt_err:
                        logger.warning(
                            "Product type lookup failed",
                            symbol=intent.symbol,
                            error=str(pt_err),
                        )
                        product_type = None

                order_params: Dict[str, Any] = {}
                if hasattr(meta, "order_params"):
                    try:
                        order_params = meta.order_params(intent.symbol) or {}
                    except (KeyError, TypeError, AttributeError) as op_err:
                        logger.warning(
                            "Order params lookup failed",
                            symbol=intent.symbol,
                            error=str(op_err),
                        )
                        order_params = {}

                _intent_pt = getattr(intent, "price_type", "LMT")
                _raw_pt = _intent_pt if _intent_pt != "LMT" else str(order_params.get("price_type", "LMT"))
                _canonical_pt = str(_raw_pt).strip().upper()
                if self._gateway_enabled and _canonical_pt in _MARKET_PRICE_TYPES:
                    if self._gateway_exposure is not None:
                        self._gateway_exposure.release_by_command(order_key_for(intent), cmd)
                    if self._gateway_dedup is not None:
                        self._gateway_dedup.commit(intent.idempotency_key, False, "gateway_unbounded_market_order", 0)
                    await self._reject_before_dispatch(
                        intent,
                        RejectionReason.VALIDATION_ERROR,
                        "Gateway cannot bound market order exposure",
                        "gateway_unbounded_market_order",
                    )
                    return False

                # Convert Side IntEnum to broker-specific string
                action_str = self._broker_codec.encode_side(intent.side)

                # De-scale price (Fixed Point -> Float limit price)
                price_float = self.price_codec.descale(intent.symbol, intent.price)

                # TIF Mapping via broker codec
                tif_str = self._broker_codec.encode_tif(intent.tif)

                c_field = self._next_custom_field_token()
                if c_field is None:
                    self.metrics.order_reject_total.inc()
                    await self._reject_before_dispatch(
                        intent,
                        RejectionReason.ORDER_TOKEN_UNAVAILABLE,
                        "order_token_unavailable",
                        "order_token_unavailable",
                    )
                    self._resolve_gateway_reservation(cmd, "order_token_unavailable")
                    return False

                # D2: Pre-register sentinel to track in-flight order
                async with self._live_orders_lock:
                    still_allowed = order_key not in self._voided_orders and self._platform_degrade_allows(intent)
                    self._voided_orders.discard(order_key)
                    if still_allowed:
                        self.live_orders[order_key] = _PENDING_SENTINEL
                        self._pending_order_keys.add(order_key)
                        self._live_orders_inserted_at[order_key] = time.monotonic()
                        self._track_live_order_intent(order_key, intent, intent.side)
                        if self._halt_holds_to_closing(intent):
                            self._halt_close_keys[order_key] = self._halt_episode()
                if not still_allowed:
                    self.metrics.order_reject_total.inc()
                    self._emit_trace(
                        "order_reject", intent, {"reason": "platform_reduce_only", "cmd_id": int(cmd.cmd_id)}
                    )
                    self._dedup_release(intent.idempotency_key)
                    await self._reject_before_dispatch(
                        intent,
                        RejectionReason.PLATFORM_REDUCE_ONLY,
                        "Platform is in reduce-only mode",
                        "platform_reduce_only",
                    )
                    self._resolve_gateway_reservation(cmd, "platform_reduce_only")
                    return False

                await self._register_pending_fill(order_key, intent.symbol, intent.side, c_field, defer_log=True)

                # Broker-specific price type encoding + validation
                price_type = self._broker_codec.encode_price_type(_raw_pt)
                if _canonical_pt in _MARKET_PRICE_TYPES and intent.tif in _ROD_TIFS:
                    logger.error(
                        "Rejecting invalid order type",
                        reason="MKT/MKP requires IOC/FOK",
                        symbol=intent.symbol,
                        price_type=_canonical_pt,
                        tif=tif_str,
                    )
                    await self._refuse_registered(cmd, order_key, "market_order_needs_ioc_or_fok")
                    return False

                # Live safety: CA must be active when enabled
                if getattr(self.client, "mode", "") != "simulation" and getattr(self.client, "activate_ca", False):
                    if not getattr(self.client, "ca_active", False):
                        logger.error(
                            "Rejecting order: CA not active",
                            symbol=intent.symbol,
                        )
                        await self._refuse_registered(cmd, order_key, "ca_not_active")
                        return False

                # Resolve the broker-side contract code. Gate 3 prefers
                # ``intent.contract.display()`` when the resolver has a native
                # hint for it (structured path); falls back to the reverse
                # alias dict for legacy intents. See
                # :meth:`_resolve_broker_contract_code` for ordering rationale.
                order_contract_code = self._resolve_broker_contract_code(intent)
                # H1: open a StormGuard ticket so a HALT triggered during the
                # broker await window is observable post-dispatch and we can
                # emit a defensive cancel for an order that may have reached
                # the broker after we were told to stop. ``ticket_id`` is None
                # when StormGuard is unwired (unit tests) — disabling the
                # post-dispatch check is safe because there is no HALT source.
                ticket_id = self._begin_dispatch_ticket(intent)
                trade: Any = None
                send_hooks: dict[str, Any] = {}
                if admission is not None:

                    async def authorize_new() -> bool:
                        try:
                            return await admission.authorize_send(cmd, partial(self._send_guard, cmd, admission))
                        except asyncio.CancelledError:
                            self.reject_kernel_unsent(cmd)
                            self._resolve_gateway_reservation(cmd, "admission_cancelled")
                            raise

                    send_hooks["before_send"] = authorize_new
                self._unsent_orders.pop(order_key, None)
                try:
                    trade = await self._call_api(
                        "place_order",
                        self.client.place_order,
                        contract_code=order_contract_code,
                        exchange=exchange,
                        action=action_str,
                        price=price_float,
                        qty=intent.qty,
                        order_type=tif_str,
                        tif=tif_str,
                        custom_field=c_field,
                        product_type=product_type,
                        price_type=price_type,
                        intent=intent,
                        **order_params,
                        **send_hooks,
                    )
                finally:
                    # F-D1: ticket MUST be closed even when the broker call
                    # raises (OSError/TimeoutError/ConnectionError/RuntimeError
                    # are caught by the outer except). Without this finally,
                    # exception-failed dispatches leak tickets in
                    # _inflight_dispatch_tickets forever. trade is None on
                    # exception → _end_dispatch_ticket skips the defensive
                    # cancel branch (no broker artefact to cancel).
                    await self._end_dispatch_ticket(ticket_id, intent, trade, cmd.cmd_id)
                if trade is _ADMISSION_REFUSED:
                    self.reject_kernel_unsent(cmd)
                    self._resolve_gateway_reservation(cmd, "admission_not_confirmed")
                    await self._reject_before_dispatch(
                        intent,
                        RejectionReason.VALIDATION_ERROR,
                        "Unconfirmed NEW reservation",
                        "admission_not_confirmed",
                    )
                    return False
                if trade is None or trade is _GUARD_TIMEOUT:
                    _is_timeout = trade is _GUARD_TIMEOUT
                    _fail_reason = "api_timeout" if _is_timeout else "api_failure"
                    _dlq_reason = RejectionReason.API_TIMEOUT if _is_timeout else RejectionReason.CONNECTION_ERROR
                    # Read BEFORE the live_orders teardown below, which is what
                    # blinds the other reclaim paths.
                    _phantom_pending = (not _is_timeout) and self._has_phantom_for(intent)
                    async with self._live_orders_lock:
                        self.live_orders.pop(order_key, None)
                        self._untrack_live_order_intent(order_key)
                        self._pending_order_keys.discard(order_key)
                    if not _is_timeout:
                        self._remove_pending_fill(order_key)
                    if not _phantom_pending:
                        # A phantom's reject (or not) is booked when its outcome
                        # is known; ``_call_api`` counted it as unknown.
                        self.metrics.order_reject_total.inc()
                    if not _phantom_pending:
                        self._dedup_commit(intent.idempotency_key, False, _fail_reason, cmd.cmd_id)
                    # A timed-out place_order left no row in audit.orders_log: the
                    # order is accepted by the broker later, shows up as UNKNOWN
                    # and cannot be traced back to the intent that produced it.
                    self._audit_log_order(
                        {
                            "event": "dispatch_failed",
                            "intent_type": "NEW",
                            "order_key": order_key,
                            "symbol": intent.symbol,
                            "side": str(intent.side),
                            "price": intent.price,
                            "qty": intent.qty,
                            "strategy_id": intent.strategy_id,
                            "cmd_id": int(cmd.cmd_id),
                            "error": _fail_reason,
                            # True: the call may have reached the broker (a phantom
                            # candidate is registered). False: it never did.
                            "phantom": _phantom_pending,
                        }
                    )
                    if not _phantom_pending:
                        # A phantom is not a dead letter yet: the broker answers
                        # most of them late, and _bind_late_trade cancels those.
                        # It is dead-lettered once it is known to be one --
                        # never sent (_release_unsent_phantom) or never answered
                        # (release_stale_phantom_pendings).
                        await self._add_to_dlq(intent, _dlq_reason, _fail_reason)
                    # The strategy is still holding the pending slot it took to
                    # emit this intent, and this is the last point at which
                    # anything can tell it otherwise. Returning False without
                    # feedback blinded all three reclaim paths at once:
                    # release_stale_phantom_pendings had no phantom to find on a
                    # non-transient failure, sweep_stale_live_orders had just had
                    # the entry deleted above, and no RiskFeedback was emitted.
                    # A maker holding one slot per side then has can_buy and
                    # can_sell both false -- a silent freeze that needs a human.
                    # That is what kept R47_MAKER_TMF dead for 10 days after the
                    # 2026-08-31 "401 Token is expired", which _is_transient_error
                    # correctly classifies as non-transient.
                    #
                    # phantom_pending decides who owns the slot from here:
                    #   _GUARD_TIMEOUT -> the semaphore was never acquired, so
                    #     the broker call was never made: release now.
                    #   None + phantom  -> a mutating call timed out and may have
                    #     reached the broker. Keep the slot held (Bug 23) and let
                    #     the phantom TTL release it, or a fill claim it.
                    #   None, no phantom -> nothing reached the broker: release.
                    if not _is_timeout and not _phantom_pending:
                        self._admission_broker_refused(cmd)
                    self._send_dispatch_rejection(
                        intent,
                        _fail_reason,
                        phantom_pending=_phantom_pending,
                        side=intent.side,
                    )
                    return False

                self.metrics.order_actions_total.labels(type="new").inc()
                # Bug #35 (2026-04-21): Removed `trade.timestamp = ...` setattr
                # block. Shioaji Trade is a strict Pydantic model that rejects
                # unknown fields with ValueError, generating one warning per
                # order with no benefit — TTL tracking already uses the
                # `_live_orders_inserted_at` sidecar populated at line 1730.

                # Register broker IDs BEFORE removing from pending keys so that
                # fast fill callbacks arriving during this window are still
                # deferred (DECISION-007 race fix).
                has_broker_ids = await self._register_broker_ids(order_key, trade)
                if has_broker_ids:
                    self._remove_pending_fill(order_key)

                # D2: Replace sentinel with real trade and leave pending state
                async with self._live_orders_lock:
                    filled_early = self.filled_qty_for(order_key) >= intent.qty
                    if not filled_early:
                        self.live_orders[order_key] = trade
                    self._pending_order_keys.discard(order_key)
                if filled_early:
                    await self.on_order_fill(order_key, 0)

                # Process any deferred terminal callbacks now that IDs are mapped.
                await self._drain_deferred_terminals(order_key, trade)

                self.rate_limiter.record()
                self.per_symbol_rate_limiter.record(intent.symbol)
                self.circuit_breaker.record_success()
                self._update_cb_metric()
                self.strategy_cb_mgr.record_success(intent.strategy_id)
                # L8: register the intent with the explanation assembler BEFORE
                # the audit log so any deferred terminal that fires during the
                # audit_log_order call still finds the entry.
                if self._explanation_assembler is not None:
                    try:
                        self._explanation_assembler.on_intent(
                            client_order_id=order_key,
                            trace_id=str(getattr(intent, "trace_id", "") or ""),
                            strategy_id=intent.strategy_id,
                            symbol=intent.symbol,
                            intent_payload={
                                "intent_type": "NEW",
                                "side": str(intent.side),
                                "price": int(intent.price),
                                "qty": int(intent.qty),
                                "reason": str(getattr(intent, "reason", "") or ""),
                                "decision_price": int(getattr(intent, "decision_price", 0) or 0),
                            },
                        )
                    except Exception:  # noqa: BLE001
                        pass
                self._audit_log_order(
                    {
                        "event": "dispatched",
                        "intent_type": "NEW",
                        "order_key": order_key,
                        "symbol": intent.symbol,
                        "side": str(intent.side),
                        "price": intent.price,
                        "qty": intent.qty,
                        "strategy_id": intent.strategy_id,
                        "cmd_id": int(cmd.cmd_id),
                    }
                )

            elif intent.intent_type == IntentType.FORCE_FLAT:
                if self._broker_codec is None:
                    logger.error("No broker codec configured — cannot dispatch force-flat order", symbol=intent.symbol)
                    self.metrics.order_reject_total.inc()
                    return False

                net_qty = self._platform_net_position_for_symbol(intent.symbol)
                if net_qty == 0:
                    logger.info("Force-flat no-op: already flat", symbol=intent.symbol, strategy_id=intent.strategy_id)
                    return False

                meta = self.metadata
                meta_exchange = ""
                if hasattr(meta, "exchange"):
                    try:
                        meta_exchange = meta.exchange(intent.symbol)
                    except (KeyError, TypeError, AttributeError) as ex_err:
                        logger.warning("Metadata exchange lookup failed", symbol=intent.symbol, error=str(ex_err))

                client_exchange = ""
                if hasattr(self.client, "get_exchange"):
                    client_exchange = self.client.get_exchange(intent.symbol) or ""
                exchange = meta_exchange or client_exchange or "TSE"

                product_type = None
                if hasattr(meta, "product_type"):
                    try:
                        product_type = meta.product_type(intent.symbol) or None
                    except (KeyError, TypeError, AttributeError) as pt_err:
                        logger.warning("Product type lookup failed", symbol=intent.symbol, error=str(pt_err))

                force_flat_order_params: Dict[str, Any] = {}
                if hasattr(meta, "order_params"):
                    try:
                        force_flat_order_params = meta.order_params(intent.symbol) or {}
                    except (KeyError, TypeError, AttributeError) as op_err:
                        logger.warning("Order params lookup failed", symbol=intent.symbol, error=str(op_err))

                close_side = Side.SELL if net_qty > 0 else Side.BUY
                action_str = self._broker_codec.encode_side(close_side)
                tif_str = self._broker_codec.encode_tif(TIF.IOC)
                price_type = self._broker_codec.encode_price_type("LMT")
                price_scaled = self._force_flat_price(intent.symbol, close_side, intent.price)
                price_float = self.price_codec.descale(intent.symbol, price_scaled)

                c_field = self._next_custom_field_token(safety=True)
                if c_field is None:
                    self.metrics.order_reject_total.inc()
                    return False

                order_key = f"{intent.strategy_id}:{intent.intent_id}"
                async with self._live_orders_lock:
                    close_qty = self._force_flat_qty(intent, close_side)
                    if self._position_conflict_refuses(intent):
                        close_qty = 0
                    if close_qty > 0:
                        self.live_orders[order_key] = _PENDING_SENTINEL
                        self._pending_order_keys.add(order_key)
                        self._live_orders_inserted_at[order_key] = time.monotonic()
                        # FORCE_FLAT places on the closing side, not intent.side.
                        sent_intent = dataclasses.replace(intent, qty=close_qty, side=close_side)
                        self._track_live_order_intent(order_key, sent_intent, close_side)
                if close_qty <= 0:
                    logger.warning(
                        "force_flat_waits_for_working_closes",
                        symbol=intent.symbol,
                        strategy_id=intent.strategy_id,
                        net_qty=net_qty,
                        reason=intent.reason,
                    )
                    self.metrics.order_reject_total.inc()
                    return False

                await self._register_pending_fill(order_key, intent.symbol, close_side, c_field, defer_log=True)

                self._unsent_orders.pop(order_key, None)
                trade = await self._call_api(
                    "place_order",
                    self.client.place_order,
                    contract_code=intent.symbol,
                    exchange=exchange,
                    action=action_str,
                    price=price_float,
                    qty=close_qty,
                    order_type=tif_str,
                    tif=tif_str,
                    custom_field=c_field,
                    product_type=product_type,
                    price_type=price_type,
                    intent=sent_intent,
                    **force_flat_order_params,
                )
                if trade is None or trade is _GUARD_TIMEOUT or trade is _ADMISSION_REFUSED:
                    async with self._live_orders_lock:
                        self.live_orders.pop(order_key, None)
                        self._untrack_live_order_intent(order_key)
                        self._pending_order_keys.discard(order_key)
                    if trade is not _GUARD_TIMEOUT and not self._has_phantom_for(intent):
                        self._remove_pending_fill(order_key)
                    return False

                # Bug #35: TTL tracked via `_live_orders_inserted_at` sidecar
                # (line 1910). No need to mutate the Pydantic Trade object.

                async with self._live_orders_lock:
                    self.live_orders[order_key] = trade
                    self._pending_order_keys.discard(order_key)

                has_broker_ids = await self._register_broker_ids(order_key, trade)
                if has_broker_ids:
                    self._remove_pending_fill(order_key)
                await self._drain_deferred_terminals(order_key, trade)
                self.metrics.order_actions_total.labels(type="force_flat").inc()
                self.rate_limiter.record()
                self.per_symbol_rate_limiter.record(intent.symbol)
                self.circuit_breaker.record_success()
                self._update_cb_metric()
                self.strategy_cb_mgr.record_success(intent.strategy_id)
                self._audit_log_order(
                    {
                        "event": "dispatched",
                        "intent_type": "FORCE_FLAT",
                        "order_key": order_key,
                        "symbol": intent.symbol,
                        "side": str(close_side),
                        "qty": close_qty,
                        "strategy_id": intent.strategy_id,
                        "cmd_id": int(cmd.cmd_id),
                    }
                )

            elif intent.intent_type == IntentType.CANCEL:
                async with self._live_orders_lock:
                    target_key = self.order_id_resolver.resolve_order_key(
                        intent.strategy_id, intent.target_order_id, self.live_orders
                    )
                    target_trade = self.live_orders.get(target_key)

                if (
                    target_trade
                    and target_trade is not _PENDING_SENTINEL
                    and target_trade is not _TERMINAL_BEFORE_REGISTERED
                ):
                    cancel_target_key = target_key
                    if self._is_cancel_inflight(target_key):
                        logger.info(
                            "cancel_already_inflight",
                            target=target_key,
                            strategy_id=intent.strategy_id,
                            cmd_id=int(cmd.cmd_id),
                        )
                        self._audit_log_order(
                            {
                                "event": "cancel_no_op_already_inflight",
                                "intent_type": "CANCEL",
                                "order_key": f"{intent.strategy_id}:{intent.intent_id}",
                                "target_key": target_key,
                                "symbol": intent.symbol,
                                "strategy_id": intent.strategy_id,
                                "cmd_id": int(cmd.cmd_id),
                            }
                        )
                        return True
                    self._mark_cancel_inflight(target_key)
                    logger.info("Canceling Order", target=target_key)
                    result = await self._call_api("cancel_order", self.client.cancel_order, target_trade, intent=intent)
                    if result is _CANCEL_TIMED_OUT:
                        # The SDK thread is still running: this cancel may have
                        # landed. Watch it on the short window -- re-sent once
                        # only if the order is still live then. The target stays
                        # marked in flight (its TTL, or the order's terminal,
                        # clears it): a strategy that asks again meanwhile gets
                        # ``cancel_already_inflight`` instead of a blind repeat.
                        self._audit_log_order(
                            {
                                "event": "cancel_timeout",
                                "intent_type": "CANCEL",
                                "order_key": f"{intent.strategy_id}:{intent.intent_id}",
                                "target_key": target_key,
                                "symbol": intent.symbol,
                                "strategy_id": intent.strategy_id,
                                "cmd_id": int(cmd.cmd_id),
                            }
                        )
                        self._watch_cancel(
                            target_key, intent, int(cmd.cmd_id), confirm_s=self._cancel_timeout_confirm_s
                        )
                        return False
                    if result is None or result is _GUARD_TIMEOUT:
                        self._clear_cancel_inflight(target_key)
                        if result is None:
                            self._watch_cancel(
                                target_key, intent, int(cmd.cmd_id), confirm_s=self._cancel_timeout_confirm_s
                            )
                        return False
                    self.metrics.order_actions_total.labels(type="cancel").inc()
                    self.rate_limiter.record()
                    self.per_symbol_rate_limiter.record(intent.symbol)
                    self._audit_log_order(
                        {
                            "event": "dispatched",
                            "intent_type": "CANCEL",
                            "order_key": f"{intent.strategy_id}:{intent.intent_id}",
                            "target_key": target_key,
                            "symbol": intent.symbol,
                            "strategy_id": intent.strategy_id,
                            "cmd_id": int(cmd.cmd_id),
                        }
                    )
                    self._watch_cancel(target_key, intent, int(cmd.cmd_id))
                elif target_trade is _PENDING_SENTINEL:
                    logger.warning("Cancel target still pending", target=target_key)
                    self.metrics.order_reject_total.inc()
                    await self._add_to_dlq(intent, RejectionReason.CANCEL_TARGET_PENDING, "Cancel target still pending")
                elif target_trade is _TERMINAL_BEFORE_REGISTERED:
                    logger.warning("Cancel target terminated before registered", target=target_key)
                    self.metrics.order_reject_total.inc()
                    await self._add_to_dlq(
                        intent, RejectionReason.CANCEL_TARGET_TERMINAL, "Cancel target terminated before registered"
                    )
                else:
                    # Bug #29: distinguish race-loser cancels (target was just
                    # filled/cancelled, removed from live_orders before CANCEL
                    # arrived) from true unknown order_ids (typo, strategy bug).
                    if self._is_recently_terminal(target_key):
                        logger.info(
                            "cancel_already_terminal",
                            target=target_key,
                            cancel_outcome="not_found_local",
                            strategy_id=intent.strategy_id,
                            cmd_id=int(cmd.cmd_id),
                        )
                        self.metrics.order_cancel_already_terminal_total.labels(reason="not_found_local").inc()
                        self._audit_log_order(
                            {
                                "event": "cancel_no_op_already_terminal",
                                "intent_type": "CANCEL",
                                "order_key": f"{intent.strategy_id}:{intent.intent_id}",
                                "target_key": target_key,
                                "symbol": intent.symbol,
                                "strategy_id": intent.strategy_id,
                                "cmd_id": int(cmd.cmd_id),
                            }
                        )
                        return True
                    if self._has_unbound_phantom(intent.strategy_id, intent.symbol):
                        # The strategy named the order by the broker's ack id, which
                        # reached it before the timed-out place_order's Trade did
                        # (R47 10/8 04:21:43, 20 ms ahead). That Trade is bound and
                        # cancelled on arrival, so this cancel is already covered.
                        logger.info(
                            "cancel_deferred_to_phantom_bind",
                            target=target_key,
                            strategy_id=intent.strategy_id,
                            cmd_id=int(cmd.cmd_id),
                        )
                        self._count_phantom_bound("cancel_target_deferred")
                        return True
                    logger.warning("Cancel target not found", target=target_key)
                    self.metrics.order_reject_total.inc()
                    await self._add_to_dlq(intent, RejectionReason.CANCEL_TARGET_NOT_FOUND, "Cancel target not found")
                    return False

            elif intent.intent_type == IntentType.AMEND:
                async with self._live_orders_lock:
                    target_key = self.order_id_resolver.resolve_order_key(
                        intent.strategy_id, intent.target_order_id, self.live_orders
                    )
                    target_trade = self.live_orders.get(target_key)

                if (
                    target_trade
                    and target_trade is not _PENDING_SENTINEL
                    and target_trade is not _TERMINAL_BEFORE_REGISTERED
                ):
                    refusal = self._amend_refusal(intent, target_key)
                    if refusal:
                        self.metrics.order_reject_total.inc()
                        await self._reject_before_dispatch(
                            intent, RejectionReason.VALIDATION_ERROR, "Amend refused by its target order", refusal
                        )
                        self._resolve_gateway_reservation(cmd, refusal)
                        return False
                    # Descale price
                    price_f = self.price_codec.descale(intent.symbol, intent.price)

                    logger.info("Amending Order", target=target_key, new_price=price_f)
                    # H1: same TOCTOU window applies to AMEND because update_order
                    # can also take ~395ms on Shioaji P95. The defensive cancel
                    # post-HALT cancels the underlying live order (target_trade),
                    # not the amend itself.
                    amend_ticket_id = self._begin_dispatch_ticket(intent)
                    # P3-?: rename to avoid mypy [no-redef] (shadows `result`
                    # bound at line 2767 inside the CANCEL branch above).
                    amend_result: Any = None
                    try:
                        amend_result = await self._call_api(
                            "update_order",
                            self.client.update_order,
                            target_trade,
                            price=price_f,
                            intent=intent,
                        )
                    finally:
                        # F-D1: ticket close paired with begin_dispatch via
                        # finally so broker exceptions don't leak tickets.
                        # target_trade is the AMEND target — defensive cancel
                        # cancels the underlying live order on HALT mid-await.
                        await self._end_dispatch_ticket(amend_ticket_id, intent, target_trade, cmd.cmd_id)
                    if amend_result is None or amend_result is _GUARD_TIMEOUT:
                        return False
                    self.metrics.order_actions_total.labels(type="amend").inc()
                    self.rate_limiter.record()
                    self.per_symbol_rate_limiter.record(intent.symbol)
                    self._audit_log_order(
                        {
                            "event": "dispatched",
                            "intent_type": "AMEND",
                            "order_key": f"{intent.strategy_id}:{intent.intent_id}",
                            "target_key": target_key,
                            "symbol": intent.symbol,
                            "new_price": intent.price,
                            "strategy_id": intent.strategy_id,
                            "cmd_id": int(cmd.cmd_id),
                        }
                    )
                elif target_trade is _PENDING_SENTINEL:
                    logger.warning("Amend target still pending", target=target_key)
                    self.metrics.order_reject_total.inc()
                    await self._add_to_dlq(intent, RejectionReason.AMEND_TARGET_PENDING, "Amend target still pending")
                elif target_trade is _TERMINAL_BEFORE_REGISTERED:
                    logger.warning("Amend target terminated before registered", target=target_key)
                    self.metrics.order_reject_total.inc()
                    await self._add_to_dlq(
                        intent, RejectionReason.AMEND_TARGET_TERMINAL, "Amend target terminated before registered"
                    )
                else:
                    logger.warning("Amend target not found", target=target_key)
                    self.metrics.order_reject_total.inc()
                    await self._add_to_dlq(intent, RejectionReason.AMEND_TARGET_NOT_FOUND, "Amend target not found")

            else:
                self.metrics.order_reject_total.inc()
                self._audit_log_order(
                    {
                        "event": "dispatch_rejected",
                        "intent_type": str(intent.intent_type),
                        "order_key": order_key,
                        "symbol": intent.symbol,
                        "strategy_id": intent.strategy_id,
                        "cmd_id": int(cmd.cmd_id),
                        "reason": "unsupported_intent_type",
                    }
                )
                await self._add_to_dlq(intent, RejectionReason.UNKNOWN, "unsupported_intent_type")
                return False

        except (OSError, TimeoutError, ConnectionError, RuntimeError) as e:
            logger.error("Broker Error", error=str(e))
            self.metrics.order_reject_total.inc()
            self.circuit_breaker.record_failure()
            self._update_cb_metric()
            self.strategy_cb_mgr.record_failure(intent.strategy_id)
            self._emit_trace("order_dispatch_error", intent, {"cmd_id": int(cmd.cmd_id), "error": str(e)})
            self._audit_log_order(
                {
                    "event": "dispatch_failed",
                    "intent_type": str(intent.intent_type),
                    "order_key": order_key,
                    "symbol": intent.symbol,
                    "strategy_id": intent.strategy_id,
                    "cmd_id": int(cmd.cmd_id),
                    "error": str(e),
                }
            )
            # Clean up sentinel to prevent permanent slot occupation (D2 rollback)
            if cancel_target_key:
                self._clear_cancel_inflight(cancel_target_key)
            async with self._live_orders_lock:
                if order_key in self.live_orders and self.live_orders.get(order_key) is _PENDING_SENTINEL:
                    del self.live_orders[order_key]
                    self._untrack_live_order_intent(order_key)
                    self._pending_order_keys.discard(order_key)
            self._remove_pending_fill(order_key)
            if order_key in self._unsent_orders:
                self._unsent_orders.pop(order_key, None)
                self._dedup_release(intent.idempotency_key)
                self._release_slot_feedback(intent, "dispatch_failed")
                self._resolve_gateway_reservation(cmd, "dispatch_failed")
            return False
        else:
            self._emit_trace("order_dispatch_ok", intent, {"cmd_id": int(cmd.cmd_id)})
        finally:
            self._flush_deferred_logs()
        return True

    # M3: priority ordering for the api-queue eviction policy. Higher
    # numbers preempt lower numbers when the queue is full. CANCEL and
    # FORCE_FLAT are safety intents (must reach the broker even under
    # pressure); AMEND mutates an existing live order and is preferred
    # over NEW which can usually be retried by the strategy.
    _API_INTENT_PRIORITY: dict[IntentType, int] = {
        IntentType.CANCEL: 4,
        IntentType.FORCE_FLAT: 3,
        IntentType.AMEND: 2,
        IntentType.NEW: 1,
    }

    @classmethod
    def _api_intent_priority(cls, intent_type: IntentType | None) -> int:
        if intent_type is None:
            return 0
        return cls._API_INTENT_PRIORITY.get(intent_type, 0)

    async def _enqueue_api(self, cmd: OrderCommand) -> bool:
        """Enqueue command to API worker. Returns True on success, False if DLQ'd.

        M3: when the queue is full, the incoming intent can preempt the
        oldest queued intent of strictly lower priority (CANCEL > FORCE_FLAT
        > AMEND > NEW). The evicted command is routed to the DLQ. NEW
        intents never preempt anything — strategies retry them organically.
        """
        try:
            self._api_queue.put_nowait(cmd)
            self._emit_trace("order_enqueue_api", cmd.intent, {"cmd_id": int(cmd.cmd_id)})
            return True
        except asyncio.QueueFull:
            evictor_type = cmd.intent.intent_type
            evicted = self._evict_lower_priority_for_safety_intent(evictor_type)
            if evicted is not None:
                evicted_type = evicted.intent.intent_type
                try:
                    self._api_queue.put_nowait(cmd)
                except asyncio.QueueFull:
                    # Race: queue filled again before we could put; put
                    # the evicted command back and fall through to DLQ.
                    try:
                        self._api_queue.put_nowait(evicted)
                    except asyncio.QueueFull:
                        await self._reject_before_dispatch(
                            evicted.intent,
                            RejectionReason.RATE_LIMIT,
                            "Lost during priority eviction race",
                            "api_queue_eviction_lost",
                        )
                        self._resolve_not_sent(evicted, "api_queue_eviction_lost")
                else:
                    self._emit_trace(
                        "order_enqueue_api_preempt",
                        cmd.intent,
                        {
                            "cmd_id": int(cmd.cmd_id),
                            "evicted_cmd_id": int(evicted.cmd_id),
                            "evictor_intent_type": evictor_type.name,
                            "evicted_intent_type": evicted_type.name,
                        },
                    )
                    logger.warning(
                        "api_queue_priority_eviction",
                        stage="enqueue_api",
                        evicted_cmd_id=int(evicted.cmd_id),
                        evictor_cmd_id=int(cmd.cmd_id),
                        evicted_intent_type=evicted_type.name,
                        evictor_intent_type=evictor_type.name,
                        queue_depth=self._api_queue.qsize(),
                    )
                    try:
                        self.metrics.api_queue_priority_eviction_total.labels(
                            evicted_intent_type=evicted_type.name,
                            evictor_intent_type=evictor_type.name,
                        ).inc()
                    except Exception:  # noqa: BLE001 — metric must never block path
                        pass
                    await self._reject_before_dispatch(
                        evicted.intent,
                        RejectionReason.RATE_LIMIT,
                        f"Preempted by higher-priority {evictor_type.name}",
                        "api_queue_preempted",
                    )
                    self._resolve_not_sent(evicted, "api_queue_preempted")
                    return True
            logger.warning(
                "API queue full - routing to DLQ",
                cmd_id=cmd.cmd_id,
                strategy_id=cmd.intent.strategy_id,
                symbol=cmd.intent.symbol,
                intent_type=str(cmd.intent.intent_type),
            )
            self.metrics.order_reject_total.inc()
            self._emit_trace("order_reject", cmd.intent, {"reason": "API_QUEUE_FULL", "cmd_id": int(cmd.cmd_id)})
            await self._reject_before_dispatch(
                cmd.intent,
                RejectionReason.RATE_LIMIT,
                "API queue full",
                "api_queue_full",
            )
            return False

    def _evict_lower_priority_for_safety_intent(self, evictor_intent_type: IntentType) -> OrderCommand | None:
        """M3: remove and return the oldest queued command whose intent
        priority is strictly less than ``evictor_intent_type``.

        Priority order from highest to lowest: CANCEL > FORCE_FLAT > AMEND
        > NEW. Lowest-priority queued items are preferred targets so a
        single high-priority arrival doesn't churn the entire queue.
        Accesses ``asyncio.Queue._queue`` (collections.deque) directly —
        stable CPython behaviour but guarded with a try/except.
        Returns None when no eligible victim exists or the queue internals
        are unavailable.
        """
        evictor_pri = self._api_intent_priority(evictor_intent_type)
        if evictor_pri <= self._api_intent_priority(IntentType.NEW):
            return None  # NEW (or unknown) cannot evict anything
        try:
            internal = self._api_queue._queue  # type: ignore[attr-defined]
        except AttributeError:
            return None
        if not internal:
            return None
        # Pick the lowest-priority victim, breaking ties by oldest (FIFO).
        # ``enumerate(list(internal))`` snapshots the deque so concurrent
        # mutations (defensive — single asyncio loop owns this queue) do
        # not invalidate iteration.
        target: tuple[int, OrderCommand] | None = None
        target_pri = evictor_pri  # must be strictly lower than evictor
        for idx, item in enumerate(list(internal)):
            intent = getattr(item, "intent", None)
            if intent is None:
                continue
            pri = self._api_intent_priority(intent.intent_type)
            if pri >= evictor_pri:
                continue  # not evictable by this evictor
            if target is None or pri < target_pri:
                target = (idx, item)
                target_pri = pri
                if pri == self._api_intent_priority(IntentType.NEW):
                    # Lowest possible victim already found at this index;
                    # FIFO break: keep the first one found.
                    break
        if target is None:
            return None
        try:
            internal.remove(target[1])
        except ValueError:
            return None
        return target[1]

    # H7 backwards-compat alias retained for any external callers; the
    # new policy supersedes "evict NEW for CANCEL" with a general
    # priority-based eviction. M3 (2026-04-25).
    def _evict_new_for_cancel(self) -> OrderCommand | None:
        return self._evict_lower_priority_for_safety_intent(IntentType.CANCEL)

    def submit_typed_command_nowait(self, frame: TypedOrderCommandFrame) -> None:
        """Prototype typed command ingress from GatewayService (avoids early materialization)."""
        if not _is_typed_order_cmd_frame(frame):
            raise ValueError("Invalid typed order command frame")
        self._api_queue.put_nowait(frame)

    def _materialize_typed_command(self, frame: TypedOrderCommandFrame) -> OrderCommand:
        from hft_platform.gateway.channel import typed_frame_to_intent

        _, cmd_id, deadline_ns, storm_guard_state, created_ns, typed_intent_frame = frame
        intent = typed_frame_to_intent(typed_intent_frame)
        return OrderCommand(
            cmd_id=int(cmd_id),
            intent=intent,
            deadline_ns=int(deadline_ns),
            storm_guard_state=StormGuardState(int(storm_guard_state)),
            created_ns=int(created_ns),
        )

    def _coalesce_key(self, cmd: OrderCommand) -> tuple:
        intent = cmd.intent
        if intent.intent_type == IntentType.NEW:
            return ("new", intent.strategy_id, intent.symbol, intent.intent_id)
        if intent.intent_type == IntentType.CANCEL:
            return ("cancel", intent.strategy_id, intent.target_order_id)
        if intent.intent_type == IntentType.AMEND:
            return ("amend", intent.strategy_id, intent.target_order_id)
        return ("other", intent.strategy_id, intent.intent_id)

    def _resolve_not_sent(self, cmd: OrderCommand, reason: str) -> None:
        """Resolve a queued command discarded locally before any broker call."""
        self._dedup_release(cmd.intent.idempotency_key)
        self._resolve_gateway_reservation(cmd, reason)

    def _resolve_gateway_reservation(self, cmd: OrderCommand, reason: str) -> None:
        """Close the gateway's dedup entry and exposure for a command that provably never left.

        Without this a NEW the worker refuses locally keeps its gateway dedup
        record reserved (approved is None) and its exposure reserved, so the
        window fills with entries nothing will resolve and later fresh orders
        are refused for capacity. A no-op when the gateway is not wired.
        """
        if self._gateway_dedup is not None:
            self._gateway_dedup.commit(cmd.intent.idempotency_key, False, reason, 0)
        self._release_gateway_exposure(cmd)

    def _release_gateway_exposure(self, cmd: OrderCommand) -> None:
        """Release the gateway exposure reserved for a command that provably never left.

        The dedup half is separate because ``_add_to_dlq`` already commits the
        gateway record for the HALT-skip and deadline refusals, and a second
        commit is refused with a warning (first commit wins). The admission
        reservation of the same command is released here for the same reason: this
        is the one place every locally dropped command passes.

        Every NEW, keyed or not, is released by identity under ``order_key_for``: the admission
        retire hook above has already released the record of a keyless one, and a second release
        that fell back to notional subtraction would take other orders' exposure.
        """
        self._admission_release(cmd)
        intent = cmd.intent
        if self._gateway_exposure is not None:
            if intent.intent_type == IntentType.NEW:
                self._gateway_exposure.release_by_command(order_key_for(intent), cmd)
            elif intent.intent_type == IntentType.AMEND:
                self._gateway_exposure.release_amend_command(
                    ExposureKey.from_intent(intent, account="default"),
                    intent.target_order_id or intent.idempotency_key,
                    cmd,
                )

    def _store_pending(self, cmd: OrderCommand) -> None:
        intent = cmd.intent
        key = self._coalesce_key(cmd)
        if intent.intent_type == IntentType.CANCEL:
            amend_key = ("amend", intent.strategy_id, intent.target_order_id)
            superseded = self._api_pending.pop(amend_key, None)
            if superseded is not None:
                self._resolve_not_sent(superseded, "COALESCED")
            previous = self._api_pending.get(key)
            if previous is not None:
                self._resolve_not_sent(previous, "COALESCED")
            self._api_pending[key] = cmd
            return
        if intent.intent_type == IntentType.AMEND:
            cancel_key = ("cancel", intent.strategy_id, intent.target_order_id)
            if cancel_key in self._api_pending:
                self._resolve_not_sent(cmd, "COALESCED")
                return
        previous = self._api_pending.get(key)
        if previous is not None and intent.intent_type == IntentType.AMEND:
            self._resolve_not_sent(previous, "COALESCED")
        self._api_pending[key] = cmd

    async def _api_worker(self) -> None:
        while self.running:
            current_cmd: OrderCommand | None = None
            try:
                item = await self._api_queue.get()
            except asyncio.CancelledError:
                # P1-4: drain any residual coalesced pending before exit.
                # Rare, but if a previous iteration stored items into
                # ``_api_pending`` and we were cancelled before clearing,
                # those dedup slots would leak otherwise.
                self._release_pending_on_cancel()
                raise
            try:
                cmd: OrderCommand = (
                    self._materialize_typed_command(item)
                    if _is_typed_order_cmd_frame(item)
                    else cast(OrderCommand, item)
                )
                current_cmd = cmd
                if cmd.created_ns:
                    self._record_queue_latency(cmd)
                self._store_pending(cmd)

                # Fast-path: skip coalesce window for urgent intent types (CANCEL,
                # FORCE_FLAT) to minimise latency on safety-critical orders.
                _urgent = cmd.intent.intent_type in (IntentType.CANCEL, IntentType.FORCE_FLAT)
                if not _urgent and self._api_coalesce_window_s > 0:
                    start = time.monotonic()
                    while True:
                        remaining = self._api_coalesce_window_s - (time.monotonic() - start)
                        if remaining <= 0:
                            break
                        try:
                            item = await asyncio.wait_for(self._api_queue.get(), timeout=remaining)
                            cmd = (
                                self._materialize_typed_command(item)
                                if _is_typed_order_cmd_frame(item)
                                else cast(OrderCommand, item)
                            )
                            self._store_pending(cmd)
                            # Urgent command arrived — break out immediately so
                            # CANCEL/FORCE_FLAT is not delayed by coalesce window.
                            if cmd.intent.intent_type in (
                                IntentType.CANCEL,
                                IntentType.FORCE_FLAT,
                            ):
                                break
                        except asyncio.TimeoutError:
                            break
                        except asyncio.CancelledError:
                            # P1-4: Python 3.12 wait_for / Queue.get cancel race.
                            # Even if ``wait_for`` successfully retrieved an item
                            # (materialised into ``cmd`` above) we will never
                            # reach the store step here; release anything that
                            # was already staged. Re-raise after cleanup.
                            self._release_pending_on_cancel()
                            raise

                pending = list(self._api_pending.values())
                self._api_pending.clear()
                # Prioritize urgent intents (CANCEL, FORCE_FLAT) ahead of NEWs
                # to ensure risk-reducing orders execute before risk-increasing ones.
                pending.sort(
                    key=lambda c: 0 if c.intent.intent_type in (IntentType.CANCEL, IntentType.FORCE_FLAT) else 1
                )
                # P1-4 hole fix: stage the snapshot in _api_inflight so
                # cancel / unexpected-exception handlers see un-dispatched
                # items and can release their dedup slots. Each branch below
                # removes its item from _api_inflight only on the SUCCESS
                # path; if CancelledError fires mid-await the remove is
                # skipped and the outer handler picks the item up.
                self._api_inflight = list(pending)
                for item in pending:
                    _sg_halt = (
                        self._storm_guard is not None
                        and getattr(self._storm_guard, "state", None) == StormGuardState.HALT
                    )
                    if _sg_halt and not self.leaves_during_halt(item.intent):
                        logger.warning(
                            "api_worker_halt_skip",
                            cmd_id=item.cmd_id,
                            symbol=item.intent.symbol,
                            strategy_id=item.intent.strategy_id,
                            intent_type=item.intent.intent_type.name,
                        )
                        self.metrics.order_halt_skip_total.inc()
                        self.metrics.order_reject_total.inc()
                        self._dedup_release(item.intent.idempotency_key)
                        await self._add_to_dlq(
                            item.intent,
                            RejectionReason.STORMGUARD_HALT,
                            "STORMGUARD_HALT_SKIP",
                        )
                        self._release_gateway_exposure(item)
                        self._release_slot_feedback(item.intent, "dispatch_halt_skip")
                        try:
                            self._api_inflight.remove(item)
                        except ValueError:
                            pass
                        continue
                    # Broker back-pressure, re-asked at the last moment: this
                    # worker is serial, so a NEW queued behind a call that just
                    # timed out reaches here while that call is still waiting
                    # at the broker -- RiskEngine approved it before the stall
                    # began. Refused, not dead-lettered: nothing was sent, and
                    # the price that justified it will be stale by the answer.
                    if self._backpressure_blocks(item.intent):
                        self._dedup_release(item.intent.idempotency_key)
                        await self._reject_before_dispatch(
                            item.intent,
                            RejectionReason.BROKER_BACKPRESSURE,
                            "BROKER_BACKPRESSURE",
                            "dispatch_broker_backpressure",
                        )
                        self._resolve_gateway_reservation(item, "dispatch_broker_backpressure")
                        try:
                            self._api_inflight.remove(item)
                        except ValueError:
                            pass
                        continue
                    past_deadline = bool(item.deadline_ns) and time.monotonic_ns() > item.deadline_ns
                    if past_deadline and self._deadline_exempt(item.intent):
                        self._note_late_dispatch(item.cmd_id, item.intent)
                    elif past_deadline:
                        logger.warning(
                            "api_worker_deadline_expired",
                            cmd_id=item.cmd_id,
                            symbol=item.intent.symbol,
                            strategy_id=item.intent.strategy_id,
                        )
                        self._dedup_release(item.intent.idempotency_key)
                        self.metrics.order_reject_total.inc()
                        await self._add_to_dlq(
                            item.intent,
                            RejectionReason.DEADLINE_EXCEEDED,
                            "DEADLINE_EXPIRED",
                        )
                        self._release_gateway_exposure(item)
                        self._release_slot_feedback(item.intent, "dispatch_deadline_expired")
                        try:
                            self._api_inflight.remove(item)
                        except ValueError:
                            pass
                        continue
                    try:
                        ok = await self._dispatch_to_api(item)
                        if ok:
                            self._dedup_commit(item.intent.idempotency_key, True, "dispatched", item.cmd_id)
                            if self._gateway_dedup is not None:
                                self._gateway_dedup.commit(item.intent.idempotency_key, True, "dispatched", item.cmd_id)
                        else:
                            self._admission_release(item)
                        # Reached here = dispatch finished without cancel.
                        # On a CancelledError flight from _dispatch_to_api,
                        # this remove is skipped and the outer handler at
                        # line ~2750 picks the item up via _api_inflight.
                        try:
                            self._api_inflight.remove(item)
                        except ValueError:
                            pass
                    except Exception:
                        self._admission_release(item)
                        if await self._handle_dispatch_exception(intent=item.intent, cmd_id=item.cmd_id) is True:
                            self._resolve_gateway_reservation(item, "dispatch_failed")
                        try:
                            self._api_inflight.remove(item)
                        except ValueError:
                            pass
            except asyncio.CancelledError:
                # P1-4: shutdown / task-cancel path. Release any dedup slots
                # for commands in ``_api_pending`` that we have not yet
                # dispatched, so the same idempotency_key can be resubmitted
                # cleanly on the next worker lifetime. Re-raise after cleanup.
                await self._settle_cut_sends()
                self._release_pending_on_cancel()
                raise
            except Exception:
                logger.error("_api_worker: unexpected exception in dispatch loop", exc_info=True)
                self.metrics.order_reject_total.inc()
                self.circuit_breaker.record_failure()
                self._update_cb_metric()
                if current_cmd is not None:
                    self.strategy_cb_mgr.record_failure(current_cmd.intent.strategy_id)
                # Release dedup slots for orphaned commands before clearing.
                # P1-4 hole fix: also drain _api_inflight (un-dispatched
                # snapshot items), not just _api_pending.
                for orphaned in self._api_pending.values():
                    self._dedup_release(orphaned.intent.idempotency_key)
                    self._admission_release(orphaned)
                self._api_pending.clear()
                for orphaned in self._api_inflight:
                    self._dedup_release(orphaned.intent.idempotency_key)
                    self._admission_release(orphaned)
                self._api_inflight.clear()

    async def _settle_cut_sends(self) -> None:
        """Settle an order the worker had registered as in flight when it was stopped, as a send that failed.

        HALT stops the worker. Left as it was, the order counted as a working close for ever, so no later close
        and no FORCE_FLAT could leave. One the broker may have is kept as unconfirmed until it answers.
        """
        for item in list(self._api_inflight):
            intent = item.intent
            if self.live_orders.get(f"{intent.strategy_id}:{intent.intent_id}") is not _PENDING_SENTINEL:
                continue
            self._admission_release(item)
            if await self._handle_dispatch_exception(intent=intent, cmd_id=item.cmd_id) is True:
                self._resolve_gateway_reservation(item, "dispatch_failed")
            self._api_inflight.remove(item)

    def _release_pending_on_cancel(self) -> None:
        """P1-4: release dedup slots + drop `_api_pending` AND `_api_inflight`
        on cancellation.

        Called from `_api_worker`'s CancelledError handlers so a shutdown
        that catches us in the coalesce window OR mid-dispatch-loop does
        not leak dedup reservations.

        Two collections to drain:
          * ``_api_pending`` — items staged in the coalesce window but not
            yet snapshotted into the dispatch loop.
          * ``_api_inflight`` — items that were snapshotted (and removed
            from ``_api_pending``) but have not yet been finalized
            (dispatched / halted / deadline-expired / exception-handled).

        Without draining ``_api_inflight``, a cancel during
        ``await self._dispatch_to_api(item)`` would leak that item's dedup
        reservation (P1-4 hole found by Codex stop-time review).
        """
        released = 0
        for orphaned in self._api_pending.values():
            try:
                self._dedup_release(orphaned.intent.idempotency_key)
            except Exception:  # noqa: BLE001 — dedup release must never raise
                pass
            self._admission_release(orphaned)
            released += 1
        self._api_pending.clear()
        for orphaned in self._api_inflight:
            try:
                self._dedup_release(orphaned.intent.idempotency_key)
            except Exception:  # noqa: BLE001 — dedup release must never raise
                pass
            self._admission_release(orphaned)
            released += 1
        self._api_inflight.clear()
        if released:
            try:
                logger.warning("_api_worker_cancel_released_pending", count=released)
            except Exception:  # noqa: BLE001 — log must never mask CancelledError
                pass

    def _update_cb_metric(self) -> None:
        """Emit global circuit-breaker state to Prometheus (0=closed, 1=open)."""
        try:
            self.metrics.circuit_breaker_state.labels(component="order_adapter").set(
                1 if self.circuit_breaker.is_open() else 0
            )
        except Exception:  # noqa: BLE001 — metrics must never crash the hot path
            pass

    def _record_queue_latency(self, cmd: OrderCommand) -> None:
        if not self.latency:
            return
        if not cmd.created_ns:
            return
        queue_latency_ns = timebase.now_ns() - cmd.created_ns
        self.latency.record(
            "order_queue",
            queue_latency_ns,
            trace_id=cmd.intent.trace_id,
            symbol=cmd.intent.symbol,
            strategy_id=cmd.intent.strategy_id,
        )

    def _is_transient_error(self, exc: Exception) -> bool:
        """Check if error is transient and worth retrying."""
        if self._is_outcome_unknown(exc):
            return False
        # Connection errors
        if isinstance(exc, (ConnectionError, ConnectionResetError, ConnectionRefusedError)):
            return True
        # Timeout errors
        if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
            return True
        # Check error message for common transient patterns
        err_str = str(exc).lower()
        # The session-establishment group was added 2026-09-10. The Shioaji
        # SDK reports a broker session that has not come up yet as
        #
        #   place_order: Shioaji error Session error SolClient send request
        #   api/v1/paper/place_order, code: NotReady, Error ErrorInfo {
        #   sub_code: SubCode(SessionNotEstablished), error_str: "Unable to
        #   wait for session '(cN,sN)_sinopac' to be established" }
        #
        # and none of the five original substrings appear anywhere in it, so
        # the most obviously retryable condition there is -- a session still
        # coming up -- was classified permanent. ``_call_api`` then skips its
        # retry loop entirely and the order goes to the DLQ on the first
        # attempt. Measured on THESHOW: 166 occurrences over the log retention
        # window, escalating 6 -> 30 -> 34 -> 96 per day, driving
        # ``dlq_size_total{source="order"}`` from 6 to 31 inside one night
        # session and tripping the circuit breaker.
        #
        # This does NOT come back as a ``TimeoutError``: the SDK raises fast,
        # so the failing call costs tens of milliseconds, not the 3 s
        # ``HFT_API_TIMEOUT_S``. It therefore reaches the plain non-transient
        # return below rather than the mutating-timeout guard above, which is
        # exactly why no retry ever happened and why this is safe to retry --
        # a call that never reached the broker cannot have placed an order.
        transient_patterns = (
            "econnrefused",
            "econnreset",
            "etimedout",
            "connection reset",
            "temporarily unavailable",
            *_SESSION_ESTABLISHMENT_PATTERNS,
        )
        return any(p in err_str for p in transient_patterns)

    @staticmethod
    def _is_session_establishment_error(exc: Exception) -> bool:
        """True when the broker refused because its session is down or expired.

        A session that has not come up is also transient: retrying is the right
        immediate response and ``_call_api`` already does it, but a retry only
        helps a session that is *coming up*. The 2026-09-08 outage was a
        session that stayed down for 45 hours, and no number of retries fixes
        that -- something has to log in again. Separating this class of error
        from the rest is what lets the session watchdog tell "the broker
        blipped" apart from "this session is gone", without treating an
        ordinary connection reset as a reason to re-authenticate.
        """
        err_str = str(exc).lower()
        return any(p in err_str for p in (*_SESSION_ESTABLISHMENT_PATTERNS, *_SESSION_EXPIRED_PATTERNS))

    def reset_session_errors(self) -> None:
        """A relogin replaced the session the counted errors came from."""
        self._consecutive_session_errors = 0

    @property
    def consecutive_session_errors(self) -> int:
        """Order attempts lost in a row to a session that never came up.

        Reset to zero by any successful broker call, so a non-zero value means
        the session is failing *now*, not that it once failed. Read by the
        order-session watchdog in ``services/system.py``; nothing in the order
        path branches on it, so a stale read can delay a reconnect but can
        never affect an order.
        """
        return self._consecutive_session_errors

    async def _call_api(
        self,
        op: str,
        fn: Any,
        *args: Any,
        intent: OrderIntent | None = None,
        max_retries: int = 2,
        before_send: Callable[[], Awaitable[bool]] | None = None,
        **kwargs: Any,
    ) -> Any | None:
        try:
            await asyncio.wait_for(self._api_semaphore.acquire(), timeout=self._api_guard_timeout_s)
        except asyncio.TimeoutError:
            logger.warning("API guard tripped", op=op)
            self.metrics.api_guard_timeout_total.inc()
            return _GUARD_TIMEOUT
        except asyncio.CancelledError:
            if op == "place_order" and intent is not None:
                self._note_unsent(f"{intent.strategy_id}:{intent.intent_id}")
            raise

        base_delay_s = 0.01  # 10ms initial backoff
        is_mutating = op in _MUTATING_OPS
        is_safety = op == "cancel_order" or (intent is not None and intent.intent_type in _BROKER_SAFETY_INTENTS)

        try:
            if before_send is not None:
                if await before_send() is not True:
                    return _ADMISSION_REFUSED
                max_retries = 0
            elif (
                op == "place_order"
                and getattr(self, "_admission", None) is not None
                and (intent is None or intent.intent_type != IntentType.FORCE_FLAT)
            ):
                return _ADMISSION_REFUSED
            elif op == "place_order" and intent is not None and self._position_conflict_refuses(intent):
                return _ADMISSION_REFUSED
            for attempt in range(max_retries + 1):
                # For mutating operations, wrap the broker call with a
                # cancellation guard so a timed-out thread cannot actually
                # execute the broker SDK call after we move on to retry.
                cancelled = threading.Event() if is_mutating else None

                def _guarded_call(
                    _fn: Any = fn,
                    _args: tuple[Any, ...] = args,
                    _kwargs: dict[str, Any] = kwargs,
                    _cancelled: threading.Event | None = cancelled,
                ) -> Any:
                    if _cancelled is not None and _cancelled.is_set():
                        raise _TimeoutCancelled()
                    return _fn(*_args, **_kwargs)

                try:
                    start_ns = time.perf_counter_ns()
                    try:
                        result = await asyncio.wait_for(
                            self._run_blocking_call(
                                _guarded_call,
                                _on_late=self._late_place_reporter(intent, start_ns) if op == "place_order" else None,
                                _track_broker=op in _ORDER_RTT_OPS,
                                _safety=is_safety,
                            ),
                            timeout=self._api_timeout_s,
                        )
                    finally:
                        self._flush_deferred_logs()
                    duration = time.perf_counter_ns() - start_ns
                    if self.latency:
                        self.latency.record(
                            f"api_{op}",
                            duration,
                            trace_id=intent.trace_id if intent else "",
                            symbol=intent.symbol if intent else "",
                            strategy_id=intent.strategy_id if intent else "",
                        )
                        if intent and intent.source_ts_ns:
                            e2e_ns = timebase.now_ns() - intent.source_ts_ns
                            self.latency.record(
                                "e2e_order",
                                e2e_ns,
                                trace_id=intent.trace_id,
                                symbol=intent.symbol,
                                strategy_id=intent.strategy_id,
                            )
                    # Feed the broker round-trip to StormGuard. This is the
                    # only place in the platform that measures it, and until
                    # now the value stopped at the histogram: the ``order_rtt``
                    # breaker input had no producer at all, so it sat at a
                    # structural zero that reads exactly like a healthy input.
                    # Recording only -- ``StormGuard.update()`` stays the sole
                    # evaluator, so the breaker cannot be escalated from a path
                    # its own state machine cannot see.
                    self._observe_order_rtt(op, duration)
                    # Any answer at all means the session is up. Reset here
                    # rather than only on place_order so a successful cancel
                    # also clears it -- the watchdog must not relogin a session
                    # that is demonstrably working.
                    self._consecutive_session_errors = 0
                    self.circuit_breaker.record_success()
                    self._update_cb_metric()
                    if intent and intent.strategy_id:
                        self.strategy_cb_mgr.record_success(intent.strategy_id)
                    return result

                except BrokerPoolRefused as refusal:
                    if cancelled is not None:
                        cancelled.set()
                    return self._refuse_broker_call(op, intent, refusal)

                except Exception as exc:  # noqa: BLE001 — broker SDK retry
                    # Signal the in-flight thread to abort if it hasn't
                    # started the broker call yet (best-effort guard).
                    if cancelled is not None:
                        cancelled.set()

                    # Treat our internal cancellation as a timeout
                    if isinstance(exc, _TimeoutCancelled):
                        exc = asyncio.TimeoutError()

                    is_transient = self._is_transient_error(exc)
                    # A cancel that timed out is not repeated blind either: the
                    # first attempt may have landed, and the repeat is answered
                    # "already cancelled" -- a FAILED after CANCELLED (E3,
                    # 2026-10-05). It is counted once, below, and handed back as
                    # ``_CANCEL_TIMED_OUT`` so the caller can watch it.
                    cancel_timed_out = op == "cancel_order" and isinstance(exc, (asyncio.TimeoutError, TimeoutError))
                    if cancel_timed_out:
                        is_transient = False

                    # For mutating ops that timed out, do NOT retry — the
                    # original thread-pool call may still complete at the
                    # broker side, and retrying would create a duplicate.
                    timed_out = isinstance(exc, (asyncio.TimeoutError, TimeoutError))
                    if is_mutating and (timed_out or self._is_outcome_unknown(exc)):
                        # A broker that never answers is the strongest possible
                        # round-trip signal; reporting only successes would keep
                        # the input quiet exactly when it matters most.
                        self._observe_order_rtt(op, time.perf_counter_ns() - start_ns)
                        logger.error(
                            "Mutating API call timed out, skipping retry to prevent duplicate",
                            op=op,
                            attempt=attempt + 1,
                            timeout_s=self._api_timeout_s,
                            error_type=type(exc).__name__,
                        )
                        # Outcome unknown, not failed: on THESHOW 116 of 120 of
                        # these were accepted and answered 5-30 s later. Counting
                        # them as rejects and breaker failures tripped the breaker
                        # on orders that existed; what each one turns into is
                        # booked when it is known (_late_place_reporter,
                        # release_stale_phantom_pendings). A broker that stops
                        # answering is held by StormGuard's broker back-pressure
                        # and long-stall STORM instead.
                        # Only a NEW is booked as failed later; a FORCE_FLAT or AMEND is counted here.
                        try:
                            self.metrics.order_outcome_unknown_total.labels(op=op).inc()
                        except Exception:  # noqa: BLE001 - a metric must never block the order path
                            logger.debug("order_outcome_unknown_metric_failed", exc_info=True)
                        if intent is None or intent.intent_type != IntentType.NEW:
                            self.metrics.order_reject_total.inc()
                            self._record_broker_failure(intent)
                        # D-03: Track phantom order candidates for reconciliation
                        # R2-02: Use 2-part order_key format for reconciliation parity
                        # Bug #29: only NEW and FORCE_FLAT produce an order. A forgotten
                        # FORCE_FLAT is sent again and turns the position around.
                        if intent is not None and intent.intent_type in (IntentType.NEW, IntentType.FORCE_FLAT):
                            # M4: append per-occurrence record under _phantom_lock.
                            # Multiple registrations with the same key (intent_id
                            # reused within process lifetime) accumulate as
                            # separate entries; resolution / cleanup pop FIFO.
                            with self._phantom_lock:
                                phantom_key = self._register_phantom(intent)
                                # R2-03: Evict entries older than 1 hour when over capacity.
                                if self._phantom_record_count() > self._phantom_order_max:
                                    self._evict_stale_phantom_records(max_age_s=3600.0)
                            logger.warning(
                                "phantom_order_candidate",
                                strategy_id=intent.strategy_id,
                                symbol=intent.symbol,
                                op=op,
                                order_key=phantom_key,
                            )
                            self.metrics.phantom_order_candidates_total.inc()
                        if intent and self.latency and intent.source_ts_ns:
                            e2e_ns = timebase.now_ns() - intent.source_ts_ns
                            self.latency.record(
                                "e2e_order",
                                e2e_ns,
                                trace_id=intent.trace_id,
                                symbol=intent.symbol,
                                strategy_id=intent.strategy_id,
                            )
                        return None

                    if is_transient and attempt < max_retries:
                        # Exponential backoff: 10ms, 20ms, 40ms...
                        delay = base_delay_s * (2**attempt)
                        logger.warning(
                            "API call failed, retrying",
                            op=op,
                            error=str(exc),
                            attempt=attempt + 1,
                            max_retries=max_retries,
                            delay_ms=delay * 1000,
                        )
                        await asyncio.sleep(delay)
                        continue

                    # Non-transient error or exhausted retries
                    # Count only here, where the order is actually given up on:
                    # counting per attempt would treat one lost order as three
                    # and trip the watchdog at a third of the intended
                    # threshold.
                    if self._is_session_establishment_error(exc):
                        self._consecutive_session_errors += 1
                    logger.error(
                        "API call failed",
                        op=op,
                        error=str(exc),
                        error_type=type(exc).__name__,
                        attempts=attempt + 1,
                        is_transient=is_transient,
                        consecutive_session_errors=self._consecutive_session_errors,
                    )
                    self.metrics.order_reject_total.inc()
                    self.circuit_breaker.record_failure()
                    self._update_cb_metric()
                    if intent and intent.strategy_id:
                        self.strategy_cb_mgr.record_failure(intent.strategy_id)
                    if intent and self.latency and intent.source_ts_ns:
                        e2e_ns = timebase.now_ns() - intent.source_ts_ns
                        self.latency.record(
                            "e2e_order",
                            e2e_ns,
                            trace_id=intent.trace_id,
                            symbol=intent.symbol,
                            strategy_id=intent.strategy_id,
                        )
                    return _CANCEL_TIMED_OUT if cancel_timed_out else None

            # Should not reach here, but handle gracefully
            return None
        finally:
            self._api_semaphore.release()

    def _emit_trace(self, stage: str, intent: OrderIntent, payload: dict[str, Any]) -> None:
        sampler = getattr(self, "_trace_sampler", None)
        if sampler is None or not getattr(sampler, "enabled", True):
            return
        try:
            from hft_platform.diagnostics.trace import ensure_trace_id

            # L5: every adapter trace is order-bearing (takes OrderIntent),
            # so bypass sample_every — incomplete chains break replay/explain.
            sampler.emit_always(
                stage=stage,
                trace_id=ensure_trace_id(intent),
                payload={
                    "strategy_id": intent.strategy_id,
                    "symbol": intent.symbol,
                    "source_ts_ns": getattr(intent, "source_ts_ns", 0),
                    "intent_type": int(intent.intent_type),
                    **payload,
                },
            )
        except Exception as exc:
            logger.debug("operation_fallback", error=str(exc))
            pass
