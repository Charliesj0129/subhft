import asyncio
import os
import re
import time
from decimal import Decimal
from types import MappingProxyType
from typing import Any, List, Mapping

from structlog import get_logger

from hft_platform.contracts.constants import (
    FLATTENER_STRATEGY_ID,
    LOSS_EXIT_REASON_PREFIX,
    PLATFORM_EXIT_INTENT_ID_BASE,
)
from hft_platform.contracts.execution import PositionDelta
from hft_platform.contracts.strategy import (
    TIF,
    IntentType,
    OrderIntent,
    RiskFeedback,
    Side,
)
from hft_platform.contracts.strategy import (
    typed_intent_identity as _typed_intent_identity,
)
from hft_platform.contracts.strategy import (
    typed_intent_side as _typed_intent_side,
)
from hft_platform.contracts.strategy import (
    typed_intent_symbol as _typed_intent_symbol,
)
from hft_platform.contracts.strategy import (
    typed_intent_tif as _typed_intent_tif,
)
from hft_platform.contracts.strategy import (
    typed_intent_type as _typed_intent_type,
)
from hft_platform.core import timebase
from hft_platform.core.pricing import PriceCodec, SymbolMetadataPriceScaleProvider
from hft_platform.diagnostics.trace import ensure_trace_id
from hft_platform.events import GapEvent
from hft_platform.feed_adapter.normalizer import SymbolMetadata
from hft_platform.observability.latency import LatencyRecorder
from hft_platform.observability.metrics import MetricsRegistry
from hft_platform.ops.strategy_governor import StrategyHealthGovernor
from hft_platform.strategy.base import BaseStrategy, StrategyContext
from hft_platform.strategy.compat import check_strategy_feature_compat
from hft_platform.strategy.registry import StrategyRegistry

logger = get_logger("strategy_runner")

_KNOWN_TUPLE_TAGS: frozenset[str] = frozenset({"tick", "bidask", "lobstats", "typed_intent_v1"})


def _typed_intent_with_decision_price(intent: tuple, decision_price: int) -> tuple:
    """Return *intent* with index 16 (decision_price) replaced, tail preserved.

    This used to be inlined at its one call site as ``(*intent[:16], _mid)``,
    which produced a 17-element frame and silently dropped index 17,
    ``price_type``. ``typed_intent_price_type`` requires ``len(intent) >= 18``
    and otherwise returns its legacy-frame default "LMT", so every
    ``ctx.place_order(price_type="MKT")`` was downgraded to a limit order
    whenever the LOB had a positive mid -- essentially always, and with no
    error raised anywhere on the path.

    Named and hoisted out of the loop so the frame layout is stated once and
    can be tested directly; splicing the tail rather than enumerating fields
    keeps it correct if the frame grows again.
    """
    return (*intent[:16], decision_price, *intent[17:])


_MAX_INTENTS_PER_EVENT: int = int(os.getenv("HFT_MAX_INTENTS_PER_EVENT", "20"))


def _feedback_side(value: int | None) -> Side | None:
    if value is None:
        return None
    try:
        return Side(value)
    except ValueError:
        return None


# Shared read-only empty view for strategies without positions. Hand the same
# singleton to every strategy — MappingProxyType is immutable so this is safe.
_EMPTY_POSITION_VIEW: Mapping[str, int] = MappingProxyType({})


def _get_trace_sampler():
    try:
        from hft_platform.diagnostics.trace import get_trace_sampler

        return get_trace_sampler()
    except ImportError:
        return None


def _obs_policy() -> str:
    value = str(os.getenv("HFT_OBS_POLICY", "")).strip().lower()
    if value in {"minimal", "balanced", "debug"}:
        return value
    return ""


def _get_symbol_net_qty(position_store: Any, symbol: str, strategy_id: str | None = None) -> int:
    """Return net_qty for *symbol*, optionally filtered to *strategy_id*.

    When *strategy_id* is provided, only that strategy's exposure is counted.
    This prevents CLOSE_ONLY from allowing a flat strategy to open positions
    based on another strategy's offsetting exposure.

    O(n) over the position map, but only called during CLOSE_ONLY phase
    (not on every tick). Returns 0 if position_store is None or empty.

    Wave 3 (2026-04-25): snapshot positions under _fill_lock (or via
    snapshot_positions when available) so concurrent on_fill_async
    writers cannot raise "dictionary changed size during iteration".
    """
    if position_store is None:
        return 0
    snapshot_fn = getattr(position_store, "snapshot_positions", None)
    if callable(snapshot_fn):
        positions = snapshot_fn()
    else:
        raw = getattr(position_store, "positions", None)
        if not raw:
            return 0
        _fill_lock = getattr(position_store, "_fill_lock", None)
        if _fill_lock is not None:
            with _fill_lock:
                positions = dict(raw)
        else:
            positions = dict(raw)
    if not positions:
        return 0
    _total = 0
    for _key, _pos in positions.items():
        # Key format: "account:strategy:symbol"
        if not _key.endswith(f":{symbol}"):
            continue
        if strategy_id is not None and f":{strategy_id}:" not in _key:
            continue
        _total += _pos.net_qty
    return _total


def _stamp_intent_session_phase(intent: Any, phase: Any) -> None:
    """Record the session phase an intent was emitted under (§7 parity).

    Observability metadata only — never alters routing/risk. Best-effort:
    only ``OrderIntent`` objects carry a ``session_phase`` slot, so the
    ``typed_intent_v1`` tuple fast-path (immutable) is left untouched — a
    further reason session_phase is not yet a live-comparable parity
    dimension. ``phase.name`` is a cached enum attribute, so this allocates
    nothing on the order path.
    """
    try:
        intent.session_phase = getattr(phase, "name", str(phase))
    except (AttributeError, TypeError):
        pass


def _identity_refusal(strategy_id_of_sender: str, intent: Any) -> str:
    """Why a strategy may not send this intent under the name it carries; empty when it may.

    The platform's own exits close the account's net, and another strategy's name spends that strategy's
    lots and limits, so a strategy sends only as itself.
    """
    intent_id, strategy_id, _symbol, _side = _typed_intent_identity(intent)
    reason = intent[12] if isinstance(intent, tuple) and len(intent) > 12 else getattr(intent, "reason", "")
    if (
        strategy_id == FLATTENER_STRATEGY_ID
        or str(reason).startswith(LOSS_EXIT_REASON_PREFIX)
        or (str(intent_id).isdecimal() and int(intent_id) >= PLATFORM_EXIT_INTENT_ID_BASE)
    ):
        return "PLATFORM_EXIT_IDENTITY"
    return "" if strategy_id == strategy_id_of_sender else "FOREIGN_STRATEGY_ID"


class StrategyRunner:
    __slots__ = (
        "bus",
        "risk_queue",
        "lob_engine",
        "feature_engine",
        "position_store",
        "registry",
        "strategies",
        "_strat_executors",
        "_start_cursor",
        "_risk_submit",
        "_risk_submit_typed",
        "_typed_intent_fastpath",
        "_lob_snapshot_source",
        "_lob_l1_source",
        "_feature_value_source",
        "_feature_view_source",
        "_feature_set_source",
        "_feature_profile_source",
        "_feature_tuple_source",
        "_feature_staleness_source",
        "_staleness_counter",
        "_consumer_seq",
        "metrics",
        "latency",
        "_trace_sampler",
        "_obs_policy",
        "_diagnostic_metrics_enabled",
        "symbol_metadata",
        "price_codec",
        "_intent_seq",
        "_positions_cache",
        "_positions_views",
        "_positions_dirty",
        "_current_source_ts_ns",
        "_current_trace_id",
        # Tag of the event being processed, kept so _intent_factory can build a
        # trace id for events that carry no seq of their own. Holding the tag
        # costs a reference assignment per event; building the string costs an
        # allocation, so that is deferred to intent creation.
        "_current_trace_tag",
        # Monotonic per-event counter. Two ticks for one symbol can carry the
        # same exchange timestamp (the LOB only rejects timestamps that go
        # backwards), so a tag+symbol+ts id would merge the causal timelines of
        # unrelated decisions. The counter is what makes the derived id unique;
        # the timestamp is kept so ids stay unique across process restarts too.
        "_current_event_seq",
        "_strategy_metrics_sample_every",
        "_strategy_metrics_batch",
        "_strategy_metrics_seq",
        "_strategy_pending_intents",
        "_strategy_pending_alpha_intent",
        "_strategy_pending_alpha_flat",
        "_pending_intent_locks",
        "_circuit_threshold",
        "_circuit_recovery_threshold",
        "_circuit_cooldown_ns",
        "_failure_counts",
        "_circuit_states",
        "_circuit_success_counts",
        "_circuit_halted_at_ns",
        "_position_key_cache",
        "_strat_index",
        "_feature_compat_fail_fast",
        "track_gate",
        "_strategies_version",
        "_executors_version",
        # Timeout circuit breaker (wall-clock)
        "_timeout_ns",
        "_timeout_strikes_limit",
        "_timeout_recover_ns",
        "_timeout_consecutive",
        "_timeout_broken",
        "_timeout_broken_at_ns",
        "_default_intent_ttl_ns",
        "_rejection_sink",
        "_rejection_queue",
        "_storm_guard",
        "_stale_event_threshold_ns",
        "_stale_event_skip_total",
        "_stale_event_metric",
        # Slice C task 3: opt-in OrderIntent recorder producer hook
        "_intent_recorder_enabled",
        "_recorder_queue",
        "__dict__",  # needed for test monkey-patching
    )

    def __init__(
        self,
        bus,
        risk_queue,  # asyncio.Queue or LocalIntentChannel (CE2-03 backward compat)
        lob_engine=None,
        position_store=None,
        feature_engine=None,
        config_path: str = "config/live/strategies.yaml",
        symbol_metadata: SymbolMetadata | None = None,
        recorder_queue: "asyncio.Queue | None" = None,
    ):
        self.bus = bus
        self.risk_queue = risk_queue
        self.lob_engine = lob_engine
        self.feature_engine = feature_engine or getattr(lob_engine, "feature_engine", None)
        self.position_store = position_store
        cfg_path = os.getenv("HFT_STRATEGY_CONFIG") or config_path
        self.registry = StrategyRegistry(cfg_path)
        self.strategies: List[BaseStrategy] = []
        # Cache of (strategy, ctx, lat_m, int_m, alpha_intent_m, alpha_flat_m, alpha_last_ts_g)
        self._strat_executors: list[tuple[BaseStrategy, StrategyContext, Any, Any, Any, Any, Any]] = []
        self._risk_submit = self._resolve_risk_submit(risk_queue)
        self._risk_submit_typed = getattr(risk_queue, "submit_typed_nowait", None)
        self._typed_intent_fastpath = callable(self._risk_submit_typed) and os.getenv(
            "HFT_TYPED_INTENT_CHANNEL", "1"
        ).lower() not in {"0", "false", "no", "off"}
        self._lob_snapshot_source = getattr(lob_engine, "get_book_snapshot", None) if lob_engine else None
        self._lob_l1_source = getattr(lob_engine, "get_l1_scaled", None) if lob_engine else None
        fe = self.feature_engine
        self._feature_value_source = getattr(fe, "get_feature", None) if fe else None
        self._feature_view_source = getattr(fe, "get_feature_view", None) if fe else None
        self._feature_set_source = getattr(fe, "feature_set_id", None) if fe else None
        self._feature_profile_source = getattr(fe, "active_profile_id", None) if fe else None
        self._feature_tuple_source = getattr(fe, "get_feature_tuple", None) if fe else None
        self._feature_staleness_source = getattr(fe, "last_update_ns", None) if fe else None
        self._consumer_seq: int = -1  # tracks last-processed bus sequence for drain
        self._start_cursor: int | None = None  # set externally to replay events published before runner started
        self.metrics = MetricsRegistry.get()
        self._staleness_counter = getattr(self.metrics, "feature_staleness_detected_total", None)
        self.latency = LatencyRecorder.get()
        self.strategy_governor = StrategyHealthGovernor(metrics=self.metrics)
        self._trace_sampler = _get_trace_sampler()
        self._obs_policy = _obs_policy()
        self._diagnostic_metrics_enabled = self._obs_policy != "minimal"
        self.symbol_metadata = symbol_metadata or SymbolMetadata()
        self.price_codec = PriceCodec(SymbolMetadataPriceScaleProvider(self.symbol_metadata))
        self._intent_seq = 0
        self._positions_cache: dict = {}
        self._positions_views: dict[str, Mapping[str, int]] = {}
        self._positions_dirty = True
        self._current_source_ts_ns = 0
        self._current_trace_id = ""
        self._current_trace_tag = ""
        self._current_event_seq = 0
        # Option-3 Gate 3 slice: propagated from the currently-processed
        # event (see ``process_event``). Read by ``_intent_factory`` for the
        # object-form intent path.
        self._current_contract: Any = None
        _stale_ms = int(os.getenv("HFT_STALE_EVENT_THRESHOLD_MS", "500"))
        self._stale_event_threshold_ns: int = _stale_ms * 1_000_000
        self._stale_event_skip_total: int = 0
        self._stale_event_metric = getattr(self.metrics, "stale_event_skip_total", None)
        try:
            default_sample = "1"
            if self._obs_policy == "balanced":
                default_sample = "2"
            elif self._obs_policy == "minimal":
                default_sample = "8"
            self._strategy_metrics_sample_every = max(
                1, int(os.getenv("HFT_STRATEGY_METRICS_SAMPLE_EVERY", default_sample))
            )
        except ValueError:
            self._strategy_metrics_sample_every = 1
        try:
            default_batch = "1"
            if self._obs_policy == "balanced":
                default_batch = "8"
            elif self._obs_policy == "minimal":
                default_batch = "32"
            self._strategy_metrics_batch = max(1, int(os.getenv("HFT_STRATEGY_METRICS_BATCH", default_batch)))
        except ValueError:
            self._strategy_metrics_batch = 1
        self._strategy_metrics_seq: dict[str, int] = {}
        self._strategy_pending_intents: dict[str, int] = {}
        self._strategy_pending_alpha_intent: dict[str, int] = {}
        self._strategy_pending_alpha_flat: dict[str, int] = {}
        # P1-9: per-strategy asyncio.Lock guards the read-modify-write pattern
        # on ``_strategy_pending_intents`` so two concurrent ``process_event``
        # tasks for the same ``sid`` cannot interleave their increment and
        # the periodic ``int_m.inc(pending) + reset to 0`` decrement step,
        # which would otherwise drop intent counts on the floor.
        self._pending_intent_locks: dict[str, asyncio.Lock] = {}

        # Circuit breaker: 3-state FSM (normal → degraded → halted) per strategy
        _threshold_env = os.getenv("HFT_STRATEGY_CIRCUIT_THRESHOLD", "10")
        self._circuit_threshold: int = int(_threshold_env) if _threshold_env.isdecimal() else 10
        self._circuit_recovery_threshold: int = max(1, self._circuit_threshold // 2)
        _cooldown_s = float(os.getenv("HFT_STRATEGY_CIRCUIT_COOLDOWN_S", "60"))
        self._circuit_cooldown_ns: int = max(1_000_000_000, int(_cooldown_s * 1_000_000_000))
        self._failure_counts: dict[str, int] = {}
        self._circuit_states: dict[str, str] = {}  # "normal" | "degraded" | "halted"
        self._circuit_success_counts: dict[str, int] = {}
        self._circuit_halted_at_ns: dict[str, int] = {}
        # TrackGate: per-event session phase filtering (set externally by SessionGovernor)
        self.track_gate: Any = None  # TrackGate | None

        # Default intent TTL: intents older than this are rejected by RiskEngine TTL check
        self._default_intent_ttl_ns: int = int(os.getenv("HFT_DEFAULT_INTENT_TTL_MS", "5000")) * 1_000_000

        # Timeout circuit breaker: wall-clock protection per strategy
        _timeout_ms = float(os.getenv("HFT_STRATEGY_TIMEOUT_MS", "50"))
        self._timeout_ns: int = int(_timeout_ms * 1_000_000)
        _strikes = os.getenv("HFT_STRATEGY_TIMEOUT_STRIKES", "3")
        self._timeout_strikes_limit: int = int(_strikes) if _strikes.isdecimal() else 3
        _recover_s = float(os.getenv("HFT_STRATEGY_TIMEOUT_RECOVER_S", "60"))
        self._timeout_recover_ns: int = int(_recover_s * 1_000_000_000)
        self._timeout_consecutive: dict[str, int] = {}
        self._timeout_broken: dict[str, bool] = {}
        self._timeout_broken_at_ns: dict[str, int] = {}

        # Per-strategy intent flood cap: limits intents submitted per event
        self._max_intents_per_event: int = int(os.getenv("HFT_MAX_INTENTS_PER_EVENT", "20"))

        # Slice C task 3: opt-in OrderIntent recorder hook. Off by default; set
        # ``HFT_INTENT_RECORDER_ENABLED=1`` to record emitted intents to the
        # ``hft.order_intents`` table via ``RecorderService``. Drops silently
        # on QueueFull to preserve the hot-path no-block invariant.
        self._intent_recorder_enabled: bool = os.getenv("HFT_INTENT_RECORDER_ENABLED", "0").lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        self._recorder_queue: "asyncio.Queue | None" = recorder_queue

        # Cache for parsed position keys: "pos:strat_id:symbol" → (strat_id, symbol)
        self._position_key_cache: dict[str, tuple[str, str]] = {}
        # Unit 10: Strategy-by-id index for O(1) targeted dispatch
        self._strat_index: dict[str, list[int]] = {}
        # M-2: Version counters for O(1) executor staleness check (replaces O(n) list scan)
        self._strategies_version: int = 0
        self._executors_version: int = 0
        self._feature_compat_fail_fast = os.getenv("HFT_STRATEGY_FEATURE_COMPAT_FAIL_FAST", "1").lower() not in {
            "0",
            "false",
            "no",
            "off",
        }

        # Rejection sink: receives RiskFeedback when risk_queue is full (set by bootstrap)
        self._rejection_sink: asyncio.Queue | None = None

        # Rejection queue: shared queue for consuming RiskFeedback dispatched to strategies (set by bootstrap)
        self._rejection_queue: asyncio.Queue | None = None

        # StormGuard reference: set by bootstrap to trigger HALT on persistent risk_queue_full
        self._storm_guard: Any = None

        # Gradual queue-full degradation: STORM first, HALT after N consecutive failures
        self._queue_full_consecutive: int = 0
        self._queue_full_halt_threshold: int = int(os.getenv("HFT_QUEUE_FULL_HALT_THRESHOLD", "3"))

        # Option-3 Gate 1 prod: ContractFamily-based subscriptions. Set via
        # :meth:`set_family_resolver` after construction. A strategy that
        # declares ``contract_families`` gets ``strategy.symbols`` populated
        # from the resolver at register + auto-updated on snapshot swap.
        self._family_resolver: Any = None

        # Load initial
        for strat in self.registry.instantiate():
            self.register(strat)

        self.running = False

    def set_start_cursor(self, cursor: int) -> None:
        """Set the bus cursor to replay from, capturing events published before runner started."""
        self._start_cursor = cursor

    def set_rejection_sink(self, sink: asyncio.Queue) -> None:
        """Set the queue where StrategyRunner writes RiskFeedback on risk_queue overflow."""
        self._rejection_sink = sink

    def set_rejection_queue(self, queue: asyncio.Queue) -> None:
        """Set the shared queue for consuming RiskFeedback dispatched to strategies."""
        self._rejection_queue = queue

    def reset_stale_counter(self) -> None:
        """Reset stale event skip counter (called after reconnect)."""
        prev = self._stale_event_skip_total
        self._stale_event_skip_total = 0
        if prev > 0:
            logger.info("stale_event_counter_reset", previous_total=prev)

    def set_storm_guard(self, storm_guard: Any) -> None:
        """Set StormGuard reference for triggering HALT on persistent queue-full."""
        self._storm_guard = storm_guard

    def resolve_symbol_aliases(self) -> None:
        """Re-resolve strategy symbols using the current alias map.

        Called after broker login+subscription when alias_to_actual is populated.
        Must be called before the first event is processed.
        """
        if not self.symbol_metadata or not self.symbol_metadata.alias_to_actual:
            return
        for strategy in self.strategies:
            self._resolve_strategy_symbols(strategy)
            self._resolve_strategy_symbol_params(strategy)

    # ------------------------------------------------------------------ #
    # Option-3 Gate 1 prod: ContractFamily-based subscriptions
    # ------------------------------------------------------------------ #

    def set_family_resolver(self, resolver: Any | None) -> None:
        """Attach a :class:`ContractFamilyResolver`.

        Strategies declaring ``contract_families`` get their ``symbols`` set
        populated from the resolver's current snapshot, and the runner
        registers a hook so subsequent snapshot swaps rebind
        ``strategy.symbols`` atomically (no alias-propagation race).

        Calling this after construction re-applies bindings to every
        already-registered strategy.
        """
        self._family_resolver = resolver
        if resolver is None:
            return
        try:
            resolver.add_hook(self._on_family_rebind)
        except AttributeError:
            logger.warning("strategy_runner_family_resolver_missing_add_hook")
            return
        for strat in self.strategies:
            self._apply_family_bindings(strat)

    def _apply_family_bindings(self, strategy: Any) -> None:
        """Add the current concrete display for each declared family into
        ``strategy.symbols``. No-op when the strategy has no
        ``contract_families`` or the resolver is not attached.
        """
        resolver = getattr(self, "_family_resolver", None)
        if resolver is None:
            return
        families = getattr(strategy, "contract_families", None) or ()
        if not families:
            return
        syms = set(getattr(strategy, "symbols", None) or set())
        for family in families:
            ref = resolver.resolve_family(family)
            if ref is not None:
                syms.add(ref.display())
        strategy.symbols = syms

    def _on_family_rebind(self, change: Any) -> None:
        """Hook fired by the family resolver on binding change. Updates
        ``strategy.symbols`` for every registered strategy that subscribes
        to the changed family.
        """
        for strat in self.strategies:
            families = getattr(strat, "contract_families", None) or ()
            if change.family not in families:
                continue
            syms = set(getattr(strat, "symbols", None) or set())
            if change.old_ref is not None:
                syms.discard(change.old_ref.display())
            if change.new_ref is not None:
                syms.add(change.new_ref.display())
            strat.symbols = syms
            logger.info(
                "strategy_family_rebind",
                strategy_id=getattr(strat, "strategy_id", "?"),
                family=str(change.family),
                new_ref=(change.new_ref.display() if change.new_ref is not None else None),
            )

    async def run(self):
        self.running = True
        start_cursor = self._start_cursor
        # Seed _consumer_seq from start_cursor so increment-based tracking
        # correctly reflects the actual bus position (not the global write cursor).
        if start_cursor is not None:
            self._consumer_seq = start_cursor
        else:
            self._consumer_seq = self.bus.cursor
        logger.info("StrategyRunner started", start_cursor=start_cursor, consumer_seq=self._consumer_seq)
        try:
            batch_size = int(os.getenv("HFT_BUS_BATCH_SIZE", "0") or "0")
            if batch_size > 1:
                async for batch in self.bus.consume_batch(
                    batch_size, start_cursor=start_cursor, consumer_name="strategy_runner"
                ):
                    for event in batch:
                        await self.process_event(event)
                        self._consumer_seq += 1
            else:
                async for event in self.bus.consume(start_cursor=start_cursor, consumer_name="strategy_runner"):
                    await self.process_event(event)
                    self._consumer_seq += 1
        except asyncio.CancelledError:
            pass
        finally:
            self._flush_pending_strategy_metrics()

    def _deliver_risk_feedback(self, strategies: Any, feedback: RiskFeedback) -> None:
        """Hand one RiskFeedback to the strategies it names and then to the hot path.

        Every path that releases a strategy's pending slot must go through here. The
        compiled R47 keeps its own pending counters, and a feedback that reaches only
        the Python strategy leaves the kernel's counter stuck, so the shadow lockstep
        then sees "Python quotes, kernel does not" until the next reseed.
        """
        for strategy in strategies:
            strategy.on_risk_feedback(feedback)
        hotpath = getattr(self, "hotpath_assembly", None)
        if hotpath is not None:
            hotpath.on_risk_feedback(feedback)

    def _refuse_identity(self, strategy: Any, intent: Any, reason: str) -> None:
        intent_id, claimed, symbol, side = _typed_intent_identity(intent)
        logger.error(
            "strategy_intent_identity_refused",
            reason=reason,
            strategy_id=strategy.strategy_id,
            claimed_strategy_id=claimed,
            intent_id=intent_id,
            symbol=symbol,
        )
        refusal = RiskFeedback(
            intent_id=intent_id,
            strategy_id=strategy.strategy_id,
            symbol=symbol,
            reason_code=reason,
            timestamp_ns=timebase.now_ns(),
            side=_feedback_side(side),
            was_approved=False,
        )
        try:
            self._deliver_risk_feedback((strategy,), refusal)
        except Exception:
            logger.exception("identity_refusal_feedback_failed", strategy_id=strategy.strategy_id)

    async def _run_rejection_consumer(self) -> None:
        """Consume RiskFeedback from rejection queue and dispatch to strategies."""
        if self._rejection_queue is None:
            return
        while True:
            try:
                feedback = await self._rejection_queue.get()
            except asyncio.CancelledError:
                break
            try:
                indices = self._strat_index.get(feedback.strategy_id)
                if indices:
                    self._deliver_risk_feedback([self._strat_executors[idx][0] for idx in indices], feedback)
                else:
                    logger.warning("rejection_feedback_unknown_strategy", strategy_id=feedback.strategy_id)
            except Exception:
                logger.exception("rejection_feedback_dispatch_error", strategy_id=getattr(feedback, "strategy_id", "?"))
            finally:
                self._rejection_queue.task_done()

    async def drain_to_cursor(self, target_cursor: int, timeout_s: float) -> tuple[int, int]:
        """Drain bus events up to *target_cursor* within *timeout_s* seconds.

        Reads events from the bus starting at the current consumer position and
        processes them until either the target cursor is reached or the timeout
        expires.  The bus cursor is sampled once by the caller before calling
        this method; no new publishes after that snapshot are processed.

        Returns:
            (drained, skipped) where *drained* is the number of events processed
            and *skipped* is the number left unprocessed (> 0 only on timeout).
        """
        # Start from the last sequence the consumer processed (tracked during run()).
        # If _consumer_seq is -1 (never consumed), nothing to drain.
        local_seq = self._consumer_seq
        if local_seq >= target_cursor:
            return 0, 0

        deadline = asyncio.get_event_loop().time() + timeout_s
        drained = 0
        size = self.bus.size

        while local_seq < target_cursor:
            if asyncio.get_event_loop().time() >= deadline:
                skipped = target_cursor - local_seq
                return drained, skipped

            local_seq += 1
            # Read the event directly from the bus buffer (same logic as consume())
            kind = self.bus._kind_ring[local_seq % size] if self.bus._kind_ring is not None else 0
            if kind == 1 and self.bus._tick_ring is not None:
                event = self.bus._tick_ring.get(local_seq)
            elif kind == 2 and self.bus._bidask_ring is not None:
                event = self.bus._bidask_ring.get(local_seq)
            elif kind == 3 and self.bus._lobstats_ring is not None:
                event = self.bus._lobstats_ring.get(local_seq)
            else:
                buf = self.bus.buffer
                event = buf[local_seq % size] if buf is not None else None

            if event is not None:
                try:
                    await self.process_event(event)
                    drained += 1
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "drain_to_cursor: process_event error",
                        seq=local_seq,
                        error=str(exc),
                    )

            # Yield control periodically to avoid starving the event loop
            if drained % 64 == 0:
                await asyncio.sleep(0)

        return drained, 0

    def register(self, strategy: BaseStrategy):
        compat_issues = check_strategy_feature_compat(strategy, self.feature_engine)
        for issue in compat_issues:
            log_fn = logger.error if issue.level == "error" else logger.warning
            log_fn(
                "Strategy/Feature compatibility issue",
                strategy_id=issue.strategy_id,
                code=issue.code,
                message=issue.message,
                level=issue.level,
            )
            try:
                if (
                    issue.level == "error"
                    and self.metrics
                    and hasattr(self.metrics, "feature_profile_compat_failures_total")
                ):
                    self.metrics.feature_profile_compat_failures_total.labels(
                        strategy=str(issue.strategy_id),
                        code=str(issue.code),
                    ).inc()
            except (TypeError, ValueError) as exc:
                logger.debug("compat_metric_emit_failed", error=str(exc))
        if self._feature_compat_fail_fast and any(i.level == "error" for i in compat_issues):
            raise RuntimeError(
                f"Strategy '{strategy.strategy_id}' failed feature compatibility checks: "
                + "; ".join(i.code for i in compat_issues if i.level == "error")
            )
        self.strategies.append(strategy)
        self._strategies_version += 1
        self._resolve_strategy_symbols(strategy)
        # Option-3 Gate 1 prod: seed ContractFamily-declared strategies from
        # the current resolver snapshot. No-op when the strategy is purely
        # str-based (legacy) or the resolver is not yet attached.
        self._apply_family_bindings(strategy)
        self._strat_executors.append(self._build_executor_entry(strategy))
        self._executors_version = self._strategies_version
        idx = len(self._strat_executors) - 1
        sid = strategy.strategy_id
        self._strat_index.setdefault(sid, []).append(idx)
        self._strategy_metrics_seq.setdefault(sid, 0)
        self._strategy_pending_intents.setdefault(sid, 0)
        self._strategy_pending_alpha_intent.setdefault(sid, 0)
        self._strategy_pending_alpha_flat.setdefault(sid, 0)
        logger.info("Registered strategy", id=strategy.strategy_id)

    def _resolve_strategy_symbols(self, strategy: BaseStrategy) -> None:
        resolved = set()
        used_tag = False
        raw_symbols = getattr(strategy, "symbols", None) or []
        if isinstance(raw_symbols, (set, list, tuple)):
            candidates = list(raw_symbols)
        else:
            candidates = [raw_symbols]

        for item in candidates:
            if not item:
                continue
            if isinstance(item, str) and item.lower().startswith("tag:"):
                used_tag = True
                tag_str = item[4:]
                tags = [t for t in re.split(r"[|,]", tag_str) if t]
                resolved.update(self.symbol_metadata.symbols_for_tags(tags))
            else:
                resolved.add(str(item))

        raw_tags = getattr(strategy, "symbol_tags", None) or []
        if raw_tags:
            used_tag = True
            resolved.update(self.symbol_metadata.symbols_for_tags(raw_tags))

        if resolved or used_tag:
            # Resolve C0/C1/R1/R2 aliases to actual month codes so
            # strategy.symbols matches event.symbol from broker callbacks.
            if self.symbol_metadata and self.symbol_metadata.alias_to_actual:
                before = set(resolved)
                resolved = self.symbol_metadata.resolve_symbols(resolved)
                alias_keys = before & set(self.symbol_metadata.alias_to_actual)
                if alias_keys:
                    logger.info(
                        "strategy_symbols_alias_resolved",
                        strategy_id=strategy.strategy_id,
                        aliases={a: self.symbol_metadata.resolve_symbol(a) for a in alias_keys},
                    )
            strategy.symbols = set(resolved)
        # Also resolve symbol aliases in strategy params (e.g. signal_symbol, trade_symbol)
        self._resolve_strategy_symbol_params(strategy)

    def _resolve_strategy_symbol_params(self, strategy: BaseStrategy) -> None:
        """Resolve C0/C1/R1/R2 aliases in strategy's symbol-valued attributes."""
        if not self.symbol_metadata or not self.symbol_metadata.alias_to_actual:
            return
        # Known symbol-valued attributes (private convention: _<name>_symbol)
        for attr_name in dir(strategy):
            if not attr_name.endswith("_symbol"):
                continue
            val = getattr(strategy, attr_name, None)
            if not isinstance(val, str):
                continue
            resolved = self.symbol_metadata.resolve_symbol(val)
            if resolved != val:
                setattr(strategy, attr_name, resolved)
                logger.info(
                    "strategy_param_alias_resolved",
                    strategy_id=strategy.strategy_id,
                    param=attr_name,
                    alias=val,
                    actual=resolved,
                )

    def bind_committed_md_view(self, view: Any) -> None:
        """P3 (HFT_MD_WORKERS>=1): read L1/features from the loop-committed view, not worker-mutated state."""
        self._lob_snapshot_source = view.get_book_snapshot
        self._lob_l1_source = view.get_l1_scaled
        self._feature_tuple_source = view.get_feature_tuple
        self._feature_value_source = view.get_feature
        self._feature_view_source = view.get_feature_view
        self._feature_staleness_source = view.last_update_ns
        if self._strat_executors:
            self._rebuild_executors()

    def _rebuild_executors(self):
        """Rebuild executor cache when strategies are replaced externally."""
        self._strat_executors = [self._build_executor_entry(strategy) for strategy in self.strategies]
        self._strat_index = {}
        for idx, strategy in enumerate(self.strategies):
            self._strat_index.setdefault(strategy.strategy_id, []).append(idx)
        # M-2: Sync executor version to current strategy version after rebuild
        self._strategies_version += 1
        self._executors_version = self._strategies_version

    def _flush_pending_strategy_metrics(self) -> None:
        if not self.metrics:
            self._strategy_pending_intents.clear()
            self._strategy_pending_alpha_intent.clear()
            self._strategy_pending_alpha_flat.clear()
            return
        for strategy, _ctx, _lat_m, int_m, alpha_intent_m, alpha_flat_m, _alpha_last_ts_g in self._strat_executors:
            sid = strategy.strategy_id
            pending_intents = self._strategy_pending_intents.get(sid, 0)
            if pending_intents and int_m:
                int_m.inc(pending_intents)
            self._strategy_pending_intents[sid] = 0

            pending_alpha_intent = self._strategy_pending_alpha_intent.get(sid, 0)
            if pending_alpha_intent and alpha_intent_m:
                alpha_intent_m.inc(pending_alpha_intent)
            self._strategy_pending_alpha_intent[sid] = 0

            pending_alpha_flat = self._strategy_pending_alpha_flat.get(sid, 0)
            if pending_alpha_flat and alpha_flat_m:
                alpha_flat_m.inc(pending_alpha_flat)
            self._strategy_pending_alpha_flat[sid] = 0

    def _get_pending_lock(self, sid: str) -> asyncio.Lock:
        """P1-9: per-strategy lock for ``_strategy_pending_intents`` mutations.

        Lazily creates the lock on first use via ``setdefault``. CPython's
        ``setdefault`` assignment is GIL-atomic, so concurrent calls for the
        same ``sid`` may construct two ``asyncio.Lock`` objects but only one
        ends up in the dict — the loser is GC'd unused. This is acceptable
        because no coroutine has been allowed to acquire the loser yet.
        """
        lock = self._pending_intent_locks.get(sid)
        if lock is None:
            lock = self._pending_intent_locks.setdefault(sid, asyncio.Lock())
        return lock

    def _resolve_risk_submit(self, risk_queue: Any):
        if hasattr(risk_queue, "submit_nowait"):
            return risk_queue.submit_nowait
        return risk_queue.put_nowait

    def _build_executor_entry(  # noqa: E501
        self, strategy: BaseStrategy
    ) -> tuple[BaseStrategy, StrategyContext, Any, Any, Any, Any, Any]:
        # Cache metrics and a reusable StrategyContext per strategy to reduce per-event allocations.
        lat_m = self.metrics.strategy_latency_ns.labels(strategy=strategy.strategy_id) if self.metrics else None
        int_m = self.metrics.strategy_intents_total.labels(strategy=strategy.strategy_id) if self.metrics else None
        # Observability gap closure: per-strategy event dispatch counter (Bug 12).
        # Cached in self._events_received_metrics keyed by strategy_id.
        try:
            if not hasattr(self, "_events_received_metrics"):
                self._events_received_metrics = {}
            if self.metrics is not None:
                events_m = getattr(self.metrics, "strategy_events_received_total", None)
                if events_m is not None:
                    self._events_received_metrics[strategy.strategy_id] = events_m.labels(
                        strategy_id=strategy.strategy_id
                    )
        except Exception:
            pass

        alpha_intent_m = None
        alpha_flat_m = None
        alpha_last_ts_g = None
        if self.metrics:
            alpha_events_total = getattr(self.metrics, "alpha_signal_events_total", None)
            alpha_last_signal_ts = getattr(self.metrics, "alpha_last_signal_ts", None)
            try:
                if alpha_events_total is not None:
                    alpha_intent_m = alpha_events_total.labels(strategy=strategy.strategy_id, outcome="intent")
                    alpha_flat_m = alpha_events_total.labels(strategy=strategy.strategy_id, outcome="flat")
                if alpha_last_signal_ts is not None:
                    alpha_last_ts_g = alpha_last_signal_ts.labels(strategy=strategy.strategy_id)
            except (TypeError, ValueError) as exc:
                logger.debug("alpha_metrics_init_failed", strategy=strategy.strategy_id, error=str(exc))
                alpha_intent_m = None
                alpha_flat_m = None
                alpha_last_ts_g = None

        ctx = StrategyContext(
            positions={},
            strategy_id=strategy.strategy_id,
            intent_factory=self._intent_factory,
            price_scaler=self._scale_price,
            lob_source=self._lob_snapshot_source,
            lob_l1_source=self._lob_l1_source,
            feature_source=self._feature_value_source,
            feature_view_source=self._feature_view_source,
            feature_set_source=self._feature_set_source,
            feature_profile_source=self._feature_profile_source,
            feature_tuple_source=self._feature_tuple_source,
            feature_staleness_source=self._feature_staleness_source,
            staleness_counter=self._staleness_counter,
        )
        return (strategy, ctx, lat_m, int_m, alpha_intent_m, alpha_flat_m, alpha_last_ts_g)

    def _executors_match_strategy_list(self) -> bool:
        if len(self._strat_executors) != len(self.strategies):
            return False
        for idx, strategy in enumerate(self.strategies):
            if self._strat_executors[idx][0] is not strategy:
                return False
        return True

    def _intent_factory(
        self,
        strategy_id,
        symbol,
        side,
        price,
        qty,
        tif,
        intent_type,
        target_order_id=None,
        source_ts_ns: int | None = None,
        trace_id: str | None = None,
        price_type: str = "LMT",
    ) -> Any:
        self._intent_seq += 1
        if source_ts_ns is None:
            source_ts_ns = self._current_source_ts_ns
        if trace_id is None:
            trace_id = self._current_trace_id
        if not trace_id:
            # The event carried no id of its own (every tuple event on the hot
            # path). Derive one from what identifies the event -- its tag, the
            # symbol, its source timestamp, and the per-event counter -- so
            # intents born of the same event for the same symbol share an id,
            # and the fill side has something to join on. Built here, not in
            # _extract_event_trace, because that runs per event and this runs
            # per intent.
            #
            # The counter carries the uniqueness: two ticks on one symbol may
            # share an exchange timestamp, and an event with no timestamp at all
            # falls back to ``timebase.now_ns()``, which is a clock rather than
            # an identity. Without it, orders from unrelated decisions would
            # share a trace and an incident timeline would merge them. The
            # timestamp stays in the id because the counter restarts with the
            # process and ``hft.fills`` outlives it.
            trace_id = (
                f"{self._current_trace_tag or 'event'}:{symbol}:{int(source_ts_ns or 0)}:{self._current_event_seq}"
            )
        # Scale guard: reject under-scaled prices on NEW/AMEND orders. Catches
        # operator errors like `place_order(price=505)` when the symbol uses
        # price_scale=10000 and expects 5_050_000. CANCEL/FORCE_FLAT carry
        # price=0 legitimately and skip the guard.
        if int(intent_type) in (int(IntentType.NEW), int(IntentType.AMEND)):
            tick_scaled = 0
            tick_source = getattr(self.symbol_metadata, "tick_size_scaled", None)
            if callable(tick_source):
                try:
                    tick_scaled = int(tick_source(symbol))
                except (TypeError, ValueError):
                    tick_scaled = 0
            if tick_scaled > 0 and int(price) < tick_scaled:
                raise ValueError(
                    f"under-scaled price rejected: symbol={symbol!r} price={price} < "
                    f"tick_size_scaled={tick_scaled}. Platform uses scaled int "
                    f"(price * price_scale); pass Decimal for auto-scaling."
                )
        if self._typed_intent_fastpath:
            return (
                "typed_intent_v1",
                int(self._intent_seq),
                str(strategy_id),
                str(symbol),
                int(intent_type),
                int(side),
                int(price),
                int(qty),
                int(tif),
                str(target_order_id or ""),
                int(timebase.now_ns()),
                int(source_ts_ns or 0),
                "",
                str(trace_id or ""),
                "",
                self._default_intent_ttl_ns,  # ttl_ns
                0,  # decision_price — populated by StrategyRunner from LOB mid
                str(price_type or "LMT"),  # price_type (LMT/MKT) — index 17
            )
        return OrderIntent(
            intent_id=self._intent_seq,
            strategy_id=strategy_id,
            symbol=symbol,
            intent_type=intent_type,
            side=side,
            price=price,
            qty=qty,
            tif=tif,
            target_order_id=target_order_id,
            timestamp_ns=timebase.now_ns(),
            source_ts_ns=int(source_ts_ns or 0),
            trace_id=str(trace_id or ""),
            price_type=price_type,
            ttl_ns=self._default_intent_ttl_ns,
            contract=getattr(self, "_current_contract", None),
        )

    def _scale_price(self, symbol: str, price: int | Decimal) -> int:
        return self.price_codec.scale(symbol, price)

    def _build_positions_by_strategy(self):
        if not self.position_store:
            return {}
        positions_by_strategy: dict = {}
        fallback: dict = {}
        recovery_snap: dict | None = None
        # R3-3 hole (2026-04-25): prefer the atomic API that snapshots
        # positions AND recovery under one _fill_lock acquisition.
        # Two separate snapshots race with _seed_from_recovery (writer
        # pops recovery into positions atomically) and can lose entries
        # from both views.
        atomic_snap = getattr(self.position_store, "snapshot_positions_with_recovery", None)
        if atomic_snap is not None:
            raw, recovery_snap = atomic_snap()
        elif hasattr(self.position_store, "snapshot_positions"):
            raw = self.position_store.snapshot_positions()
        else:
            raw = getattr(self.position_store, "positions", None)
            if not isinstance(raw, dict):
                return {}
            _fill_lock = getattr(self.position_store, "_fill_lock", None)
            if _fill_lock is not None:
                with _fill_lock:
                    raw = dict(raw)
            else:
                raw = dict(raw)

        for key, value in raw.items():
            if hasattr(value, "strategy_id") and hasattr(value, "symbol") and hasattr(value, "net_qty"):
                positions_by_strategy.setdefault(value.strategy_id, {})[value.symbol] = value.net_qty
                continue

            # S6: Cache parsed key tuples to avoid split() on every rebuild
            if isinstance(key, str) and ":" in key:
                parsed = self._position_key_cache.get(key)
                if parsed is None:
                    parts = key.split(":")
                    if len(parts) >= 3:
                        parsed = (parts[1], parts[2])
                        self._position_key_cache[key] = parsed
                if parsed is not None:
                    strat_id, symbol = parsed
                    net_qty = value.net_qty if hasattr(value, "net_qty") else value
                    positions_by_strategy.setdefault(strat_id, {})[symbol] = net_qty
                    continue

            fallback[key] = value.net_qty if hasattr(value, "net_qty") else value

        # Merge pending recovery positions (loaded at startup but not yet merged
        # into positions via first fill).  Recovery keys use format
        # "account:strategy:symbol" or "account:symbol".  Route entries with
        # strategy_id to the correct bucket; others go to "*" wildcard.
        # recovery_snap was set above by snapshot_positions_with_recovery
        # for atomic consistency; fallback for stores without that API.
        if recovery_snap is not None:
            recovery: dict | None = recovery_snap if recovery_snap else None
        else:
            recovery_raw = getattr(self.position_store, "_recovery_positions", None)
            if recovery_raw:
                _fill_lock = getattr(self.position_store, "_fill_lock", None)
                if _fill_lock is not None:
                    with _fill_lock:
                        recovery = dict(recovery_raw)
                else:
                    recovery = dict(recovery_raw)
            else:
                recovery = None
        if recovery:
            for rkey, rdata in recovery.items():
                net_qty = rdata.get("net_qty", 0) if isinstance(rdata, dict) else 0
                if net_qty == 0:
                    continue
                parts = rkey.split(":")
                if len(parts) >= 3:
                    strat_id, sym = parts[1], parts[2]
                    bucket = positions_by_strategy.setdefault(strat_id, {})
                    bucket[sym] = bucket.get(sym, 0) + net_qty
                else:
                    sym = parts[-1] if len(parts) >= 2 else rkey
                    fallback[sym] = fallback.get(sym, 0) + net_qty

        if fallback:
            positions_by_strategy["*"] = fallback

        return positions_by_strategy

    def invalidate_positions(self):
        self._positions_dirty = True

    hotpath_assembly: Any = None

    async def process_event(self, event: Any):
        hotpath = getattr(self, "hotpath_assembly", None)
        # Dispatch by exact type (avoid isinstance MRO walk on hot path).
        et = type(event)
        # Defensive guard: skip unexpected tuple events (allow known typed ring tags)
        if et is tuple and (not event or event[0] not in _KNOWN_TUPLE_TAGS):
            logger.warning("Unexpected tuple event skipped", length=len(event), head=repr(event[0] if event else None))
            return
        source_ts_ns, trace_id = self._extract_event_trace(event)
        self._current_source_ts_ns = source_ts_ns
        self._current_trace_id = trace_id
        # Option-3 Gate 3 slice: track the event's ContractRef (Gate 2b fills
        # it in the normalizer). Intents produced by this event copy the ref
        # so downstream Risk/Order consumers can prefer it over parsing
        # ``symbol`` strings. None for events that predate the dual-write.
        self._current_contract = getattr(event, "contract", None)
        # Staleness guard: skip events older than threshold to prevent
        # strategies from acting on stale market data during event loop lag.
        if source_ts_ns > 0:
            event_age_ns = timebase.now_ns() - source_ts_ns
            if event_age_ns > self._stale_event_threshold_ns:
                self._stale_event_skip_total += 1
                if self._stale_event_metric is not None:
                    self._stale_event_metric.inc()
                if self._stale_event_skip_total % 100 == 1:
                    logger.warning(
                        "stale_event_skipped",
                        age_ms=event_age_ns / 1_000_000,
                        threshold_ms=self._stale_event_threshold_ns / 1_000_000,
                        total_skipped=self._stale_event_skip_total,
                    )
                if hotpath is not None:
                    hotpath.on_event_skipped(event)
                return
        # Invalidate on position delta events (exact-type check avoids hasattr
        # descriptor lookup on every tick).
        if et is PositionDelta:
            self._positions_dirty = True

        if self._positions_dirty:
            self._positions_cache = self._build_positions_by_strategy()
            self._positions_views = {sid: MappingProxyType(inner) for sid, inner in self._positions_cache.items()}
            self._positions_dirty = False

        hotpath_before = None
        if hotpath is not None:
            hotpath_strategy = hotpath.strategy
            hotpath_eligible = bool(hotpath_strategy.enabled) and not self._timeout_broken.get(
                hotpath_strategy.strategy_id, False
            )
            if self.strategy_governor is not None:
                hotpath_eligible = hotpath_eligible and not self.strategy_governor.is_quarantined(
                    hotpath_strategy.strategy_id
                )
            hotpath_before = hotpath.before_event(event, hotpath_eligible, self.track_gate)
        target_strat_id = getattr(event, "strategy_id", None)
        event_symbol = getattr(event, "symbol", "")

        # M-2: O(1) version-counter check replaces O(n) element-wise scan.
        # Length guard handles external monkey-patching (e.g. tests replacing .strategies list).
        if self._executors_version != self._strategies_version or len(self._strat_executors) != len(self.strategies):
            self._rebuild_executors()

        # Unit 10: Use index for O(1) targeted dispatch when target_strat_id is set
        if target_strat_id and target_strat_id in self._strat_index:
            executors_iter = [self._strat_executors[i] for i in self._strat_index[target_strat_id]]
        else:
            executors_iter = self._strat_executors

        # Use cached executors
        _event_had_drops = False
        for strategy, ctx, lat_m, int_m, alpha_intent_m, alpha_flat_m, alpha_last_ts_g in executors_iter:
            if hotpath is not None and (
                not strategy.enabled
                or (self.strategy_governor is not None and self.strategy_governor.is_quarantined(strategy.strategy_id))
                or self._timeout_broken.get(strategy.strategy_id, False)
            ):
                hotpath.on_strategy_skipped(strategy)
            if not strategy.enabled:
                # S4: Check if halted strategy is eligible for cooldown recovery
                sid = strategy.strategy_id
                if self._circuit_states.get(sid) == "halted":
                    halted_at = self._circuit_halted_at_ns.get(sid, 0)
                    if halted_at and time.monotonic_ns() - halted_at >= self._circuit_cooldown_ns:
                        self._circuit_states[sid] = "degraded"
                        self._failure_counts[sid] = self._circuit_threshold // 2
                        self._circuit_success_counts[sid] = 0
                        strategy.enabled = True
                        logger.info("Strategy circuit cooldown elapsed — re-enabling in degraded", id=sid)
                        # Fall through to process this event
                    else:
                        continue
                else:
                    continue

            if target_strat_id and strategy.strategy_id != target_strat_id:
                continue

            _governor = self.strategy_governor
            if _governor is not None and _governor.is_quarantined(strategy.strategy_id):
                self._emit_trace(
                    "strategy_quarantine_skip",
                    trace_id,
                    {
                        "strategy_id": strategy.strategy_id,
                        "event_type": type(event).__name__,
                        "symbol": getattr(event, "symbol", ""),
                    },
                )
                # DECISION-08: Do NOT record circuit breaker failures during
                # quarantine. Quarantine is the containment mechanism; recording
                # failures for skipped events causes the circuit breaker to
                # permanently disable the strategy before quarantine expires.
                continue

            # Timeout circuit breaker: skip strategies that are broken, with auto-recovery
            sid_for_timeout = strategy.strategy_id
            if self._timeout_broken.get(sid_for_timeout, False):
                broken_at = self._timeout_broken_at_ns.get(sid_for_timeout, 0)
                if broken_at and (time.monotonic_ns() - broken_at) >= self._timeout_recover_ns:
                    self._timeout_broken[sid_for_timeout] = False
                    self._timeout_consecutive[sid_for_timeout] = 0
                    if self.metrics:
                        try:
                            self.metrics.circuit_breaker_state.labels(component=f"runner:{sid_for_timeout}").set(
                                0
                            )  # normal
                        except Exception:  # noqa: BLE001
                            pass
                    logger.info("Strategy timeout circuit breaker recovered", id=sid_for_timeout)
                else:
                    continue

            # Hand strategy a read-only view over the cached per-strategy dict.
            # MappingProxyType is zero-copy and raises TypeError on mutation attempts,
            # protecting `_positions_cache` without per-event dict() allocation.
            ctx.positions = (
                self._positions_views.get(strategy.strategy_id)
                or self._positions_views.get("*")
                or _EMPTY_POSITION_VIEW
            )

            start = time.perf_counter_ns()
            if getattr(self, "_trace_sampler", None) is not None:
                self._emit_trace(
                    "strategy_dispatch_start",
                    trace_id,
                    {
                        "strategy_id": strategy.strategy_id,
                        "event_type": type(event).__name__,
                        "symbol": getattr(event, "symbol", ""),
                    },
                )
            # Observability gap closure (Bug 12): per-strategy event dispatch counter.
            # MUST fire before handle_event so a silent strategy is still visible.
            try:
                _events_cache = getattr(self, "_events_received_metrics", None)
                if _events_cache is not None:
                    _events_m = _events_cache.get(strategy.strategy_id)
                    if _events_m is not None:
                        _events_m.inc()
            except Exception:
                pass
            try:
                intents = strategy.handle_event(ctx, event)
            except Exception as e:  # noqa: BLE001 — wraps user strategy code
                logger.error("Strategy Exception", id=strategy.strategy_id, error=str(e))
                self._emit_trace(
                    "strategy_exception",
                    trace_id,
                    {
                        "strategy_id": strategy.strategy_id,
                        "event_type": type(event).__name__,
                        "error": str(e),
                    },
                )
                intents = []
                _gov = self.strategy_governor
                if _gov is not None:
                    # ``quarantine_async`` keeps the durable write off this
                    # loop; the latch that stops the strategy is still applied
                    # before the await returns.
                    transition = await _gov.quarantine_async(strategy.strategy_id, reason="strategy_exception")
                    self._emit_trace(
                        "strategy_quarantined",
                        trace_id,
                        {
                            "strategy_id": strategy.strategy_id,
                            "event_type": type(event).__name__,
                            "reason": transition.reason,
                        },
                    )
                if self.metrics:
                    exc_m = getattr(self.metrics, "strategy_exceptions_total", None)
                    if exc_m:
                        exc_m.labels(
                            strategy=strategy.strategy_id,
                            exception_type=type(e).__name__,
                            method="handle_event",
                        ).inc()
                # S4: Circuit breaker 3-state FSM (normal → degraded → halted)
                sid = strategy.strategy_id
                self._circuit_success_counts[sid] = 0
                failures = self._failure_counts.get(sid, 0) + 1
                self._failure_counts[sid] = failures
                state = self._circuit_states.get(sid, "normal")
                half_threshold = max(1, self._circuit_threshold // 2)
                if state == "normal" and failures >= half_threshold:
                    self._circuit_states[sid] = "degraded"
                    logger.warning("Strategy circuit degraded", id=sid, failures=failures)
                    try:
                        self.metrics.circuit_breaker_state.labels(component=f"runner:{sid}").set(1)
                    except Exception:  # noqa: BLE001
                        pass
                if failures >= self._circuit_threshold and state != "halted":
                    self._circuit_states[sid] = "halted"
                    strategy.enabled = False
                    self._circuit_halted_at_ns[sid] = time.monotonic_ns()
                    logger.error(
                        "Strategy circuit breaker halted",
                        id=sid,
                        failures=failures,
                        threshold=self._circuit_threshold,
                    )
                    try:
                        self.metrics.circuit_breaker_state.labels(component=f"runner:{sid}").set(2)
                    except Exception:  # noqa: BLE001
                        pass
            else:
                # S4: Gradual recovery: in degraded state, require N consecutive successes
                sid = strategy.strategy_id
                state = self._circuit_states.get(sid, "normal")
                if state == "degraded":
                    sc = self._circuit_success_counts.get(sid, 0) + 1
                    self._circuit_success_counts[sid] = sc
                    if sc >= self._circuit_recovery_threshold:
                        self._circuit_states[sid] = "normal"
                        self._failure_counts[sid] = 0
                        self._circuit_success_counts[sid] = 0
                        logger.info("Strategy circuit recovered to normal", id=sid)
                        try:
                            self.metrics.circuit_breaker_state.labels(component=f"runner:{sid}").set(0)
                        except Exception:  # noqa: BLE001
                            pass

            # TrackGate per-intent filtering (session phase enforcement)
            if hotpath is not None:
                hotpath_intents: Any = intents
            if getattr(self, "track_gate", None) is not None and intents:
                pre_filter_intents = list(intents)
                intents = StrategyRunner.filter_intents_by_phase(
                    intents,
                    self.track_gate,
                    self.position_store,
                    strategy_id=strategy.strategy_id,
                )
                # Send RiskFeedback for each filtered intent so strategy
                # can decrement pending counters (prevents permanent freeze).
                filtered_set = set(id(i) for i in intents)
                dropped = [i for i in pre_filter_intents if id(i) not in filtered_set]
                if dropped:
                    now_ns = timebase.now_ns()
                    # Count every session-phase drop. Before this existed the
                    # only trace was a debug log, so the classification below
                    # recorded these as `flat` — indistinguishable from a
                    # strategy that decided not to quote. Deliberately NOT
                    # gated on _diagnostic_metrics_enabled: a signal that says
                    # "your intents are being discarded" must not be something
                    # an observability policy can switch off. Drops are rare,
                    # so the label work is off the steady-state path.
                    _gate_metric = (
                        getattr(self.metrics, "track_gate_intents_filtered_total", None) if self.metrics else None
                    )
                    for intent in dropped:
                        iid, sid, sym, side = _typed_intent_identity(intent)
                        if _gate_metric is not None:
                            try:
                                # Re-read the phase rather than reading the
                                # stamp: _stamp_intent_session_phase only
                                # reaches OrderIntent objects, not the
                                # typed-tuple fast path.
                                _drop_phase = self.track_gate.get_phase(sym)
                                _gate_metric.labels(
                                    strategy=sid,
                                    symbol=self.metrics.cap_symbol(sym),
                                    phase=getattr(_drop_phase, "name", str(_drop_phase)),
                                ).inc()
                            except Exception:  # noqa: BLE001
                                pass
                        fb = RiskFeedback(
                            intent_id=iid,
                            strategy_id=sid,
                            symbol=sym,
                            reason_code="TRACK_GATE_SESSION_FILTERED",
                            timestamp_ns=now_ns,
                            side=_feedback_side(side),
                            was_approved=False,
                        )
                        try:
                            self._deliver_risk_feedback((strategy,), fb)
                        except Exception:  # noqa: BLE001
                            logger.warning(
                                "track_gate_feedback_error",
                                strategy_id=strategy.strategy_id,
                                intent_id=iid,
                            )

            if hotpath is not None:
                if len(hotpath_intents or ()) != len(intents or ()):
                    hotpath.policy_blocked(strategy)
                if hotpath.after_strategy(strategy, event, hotpath_intents, hotpath_before):
                    intents = []

            duration = time.perf_counter_ns() - start

            # Timeout circuit breaker: check wall-clock duration
            # GapEvent handlers do recovery work (reset state, re-request snapshots)
            # and should not count toward timeout strikes.
            _timeout_sid = strategy.strategy_id
            _is_gap = isinstance(event, GapEvent)
            if not _is_gap and duration > self._timeout_ns:
                consec = self._timeout_consecutive.get(_timeout_sid, 0) + 1
                self._timeout_consecutive[_timeout_sid] = consec
                if self.metrics:
                    _timeout_m = getattr(self.metrics, "strategy_timeout_total", None)
                    if _timeout_m is not None:
                        _timeout_m.labels(strategy_name=_timeout_sid).inc()
                logger.warning(
                    "Strategy handle_event exceeded timeout",
                    id=_timeout_sid,
                    duration_ns=duration,
                    timeout_ns=self._timeout_ns,
                    consecutive=consec,
                )
                if consec >= self._timeout_strikes_limit:
                    if hotpath is not None:
                        hotpath.on_strategy_skipped(strategy)
                    self._timeout_broken[_timeout_sid] = True
                    self._timeout_broken_at_ns[_timeout_sid] = time.monotonic_ns()
                    if self.metrics:
                        _cb_m = getattr(self.metrics, "strategy_circuit_break_total", None)
                        if _cb_m is not None:
                            _cb_m.labels(strategy_name=_timeout_sid).inc()
                        try:
                            self.metrics.circuit_breaker_state.labels(component=f"runner:{_timeout_sid}").set(
                                2
                            )  # halted
                        except Exception:  # noqa: BLE001
                            pass
                    logger.warning(
                        "Strategy timeout circuit breaker activated",
                        id=_timeout_sid,
                        strikes=consec,
                        recover_s=self._timeout_recover_ns / 1_000_000_000,
                    )
            elif not _is_gap:
                self._timeout_consecutive[_timeout_sid] = 0

            if getattr(self, "_trace_sampler", None) is not None:
                self._emit_trace(
                    "strategy_dispatch_done",
                    trace_id,
                    {
                        "strategy_id": strategy.strategy_id,
                        "event_type": type(event).__name__,
                        "duration_ns": int(duration),
                        "intent_count": len(intents or []),
                        "symbol": getattr(event, "symbol", ""),
                    },
                )

            # Direct metric use
            sid = strategy.strategy_id
            seq = self._strategy_metrics_seq.get(sid, 0) + 1
            self._strategy_metrics_seq[sid] = seq
            if lat_m and (seq % self._strategy_metrics_sample_every == 0):
                lat_m.observe(duration)
            if intents and int_m:
                if self._strategy_metrics_batch <= 1:
                    int_m.inc(len(intents))
                else:
                    # P1-9: serialise the read-modify-write so two concurrent
                    # ``process_event`` tasks for the same ``sid`` cannot
                    # lose increments. Without the lock, A reads 0, awaits
                    # in a peer call (the bus consumer is single-task today
                    # but tests/back-pressure paths can interleave), B reads
                    # 0, both write — A's increment is dropped on the floor.
                    async with self._get_pending_lock(sid):
                        self._strategy_pending_intents[sid] = self._strategy_pending_intents.get(sid, 0) + len(intents)
            # Alpha liveness: track signal outcome and last active timestamp
            if self.metrics and self._diagnostic_metrics_enabled:
                if intents:
                    if alpha_intent_m:
                        if self._strategy_metrics_batch <= 1:
                            alpha_intent_m.inc()
                        else:
                            self._strategy_pending_alpha_intent[sid] = (
                                self._strategy_pending_alpha_intent.get(sid, 0) + 1
                            )
                    if alpha_last_ts_g:
                        alpha_last_ts_g.set(timebase.now_s())
                else:
                    if alpha_flat_m:
                        if self._strategy_metrics_batch <= 1:
                            alpha_flat_m.inc()
                        else:
                            self._strategy_pending_alpha_flat[sid] = self._strategy_pending_alpha_flat.get(sid, 0) + 1
            if self._strategy_metrics_batch > 1 and (seq % self._strategy_metrics_batch == 0):
                # P1-9: read+emit+reset of ``_strategy_pending_intents[sid]``
                # must be atomic relative to the increment block above.
                # Without the lock, the increment between read and reset
                # would be wiped (A reads N, B increments to N+k, A writes
                # 0 → k intents lost from metrics).
                async with self._get_pending_lock(sid):
                    pending_intents = self._strategy_pending_intents.get(sid, 0)
                    if pending_intents and int_m:
                        int_m.inc(pending_intents)
                        self._strategy_pending_intents[sid] = 0
                pending_alpha_intent = self._strategy_pending_alpha_intent.get(sid, 0)
                if pending_alpha_intent and alpha_intent_m:
                    alpha_intent_m.inc(pending_alpha_intent)
                    self._strategy_pending_alpha_intent[sid] = 0
                pending_alpha_flat = self._strategy_pending_alpha_flat.get(sid, 0)
                if pending_alpha_flat and alpha_flat_m:
                    alpha_flat_m.inc(pending_alpha_flat)
                    self._strategy_pending_alpha_flat[sid] = 0
            if self.latency and self._diagnostic_metrics_enabled:
                self.latency.record(
                    "strategy",
                    duration,
                    trace_id=trace_id,
                    symbol=event_symbol,
                    strategy_id=strategy.strategy_id,
                )

            if intents:
                if len(intents) > self._max_intents_per_event:
                    logger.warning(
                        "strategy_intent_flood",
                        strategy_id=strategy.strategy_id,
                        intent_count=len(intents),
                        cap=self._max_intents_per_event,
                    )
                    intents = intents[: self._max_intents_per_event]
                _d7_submitted = 0
                _d7_dropped = 0
                for intent in intents:
                    identity_refusal = _identity_refusal(strategy.strategy_id, intent)
                    if identity_refusal:
                        self._refuse_identity(strategy, intent, identity_refusal)
                        continue
                    # Populate decision prices from LOB L1 data
                    if self._lob_l1_source is not None:
                        _event_symbol = (
                            getattr(intent, "symbol", None)
                            if isinstance(intent, OrderIntent)
                            else (intent[3] if isinstance(intent, tuple) and len(intent) > 3 else None)
                        )
                        if _event_symbol:
                            _l1 = self._lob_l1_source(_event_symbol)
                            if _l1 is not None:
                                _mid = _l1[3] // 2  # mid_price_x2 // 2
                                if _mid > 0:
                                    if isinstance(intent, OrderIntent):
                                        intent.decision_mid = _mid  # deprecated: use decision_price
                                        intent.decision_price = _mid
                                    elif (
                                        isinstance(intent, tuple)
                                        and len(intent) >= 17
                                        and intent[0] == "typed_intent_v1"
                                    ):
                                        # Rebuilt by the contracts helper, which
                                        # owns the frame layout. Inlining it here
                                        # as ``(*intent[:16], _mid)`` is what
                                        # dropped index 17 (price_type) and
                                        # downgraded every MKT order to LMT.
                                        intent = _typed_intent_with_decision_price(intent, _mid)

                    # L5: order-bearing — every OrderIntent gets a trace, no sampling.
                    if getattr(self._trace_sampler, "enabled", False):
                        self._emit_trace_always(
                            "strategy_intent_submit",
                            intent[13]
                            if isinstance(intent, tuple) and intent and intent[0] == "typed_intent_v1"
                            else ensure_trace_id(intent),
                            {
                                "strategy_id": strategy.strategy_id,
                                "intent_type": int(getattr(intent, "intent_type", -1))
                                if not (isinstance(intent, tuple) and intent and intent[0] == "typed_intent_v1")
                                else -2,
                                "typed": bool(isinstance(intent, tuple) and intent and intent[0] == "typed_intent_v1"),
                            },
                        )
                    try:
                        if (
                            self._typed_intent_fastpath
                            and isinstance(intent, tuple)
                            and intent
                            and intent[0] == "typed_intent_v1"
                        ):
                            self._risk_submit_typed(intent)
                        else:
                            self._risk_submit(intent)
                        _d7_submitted += 1
                        # Slice C task 3: opt-in producer hook for the
                        # ``intents`` recorder topic. MUST never block: uses
                        # put_nowait + silent QueueFull drop. Recording must
                        # never apply back-pressure to strategy emission.
                        if self._intent_recorder_enabled and self._recorder_queue is not None:
                            try:
                                self._recorder_queue.put_nowait(
                                    {
                                        "topic": "intents",
                                        "data": {
                                            "intent": intent,
                                            "ingest_ts": timebase.now_ns(),
                                        },
                                    }
                                )
                            except asyncio.QueueFull:
                                # Silent drop — observable via the counter only.
                                try:
                                    self.metrics.recorder_intent_drop_total.inc()
                                except Exception:  # noqa: BLE001
                                    pass
                    except asyncio.QueueFull:
                        _d7_dropped += 1
                        self.metrics.intent_queue_full_total.inc()
                        _fb_iid, _fb_sid, _fb_sym, _fb_side = _typed_intent_identity(intent)
                        logger.error(
                            "intent_submit_queue_full",
                            strategy_id=_fb_sid or "?",
                            symbol=_fb_sym,
                            submitted=_d7_submitted,
                            dropped=_d7_dropped,
                            batch_size=len(intents),
                        )
                        if self._rejection_sink is not None:
                            try:
                                self._rejection_sink.put_nowait(
                                    RiskFeedback(
                                        intent_id=_fb_iid,
                                        strategy_id=_fb_sid,
                                        symbol=_fb_sym,
                                        reason_code="risk_queue_full",
                                        timestamp_ns=timebase.now_ns(),
                                        side=Side(_fb_side) if _fb_side is not None else None,
                                    )
                                )
                            except asyncio.QueueFull:
                                self.metrics.rejection_sink_overflow_total.inc()
                                # DEC2-006: Direct callback fallback when sink is full.
                                # Without this, the strategy permanently leaks pending slots.
                                try:
                                    _inline_fb = RiskFeedback(
                                        intent_id=_fb_iid,
                                        strategy_id=_fb_sid,
                                        symbol=_fb_sym,
                                        reason_code="risk_queue_full_sink_overflow",
                                        timestamp_ns=timebase.now_ns(),
                                        side=Side(_fb_side) if _fb_side is not None else None,
                                    )
                                    if hasattr(strategy, "on_risk_feedback"):
                                        self._deliver_risk_feedback((strategy,), _inline_fb)
                                except Exception as _fb_exc:
                                    logger.error(
                                        "inline_risk_feedback_failed",
                                        strategy_id=_fb_sid,
                                        error=str(_fb_exc),
                                    )
                if _d7_dropped > 0:
                    # QueueFull is an infrastructure backpressure issue, not a
                    # strategy fault. Do NOT advance the circuit breaker here —
                    # that would penalise healthy strategies for a full risk
                    # queue. The intent_queue_full_total metric (incremented
                    # per drop above) already provides observability.
                    logger.warning(
                        "intent_submit_queue_full_batch",
                        strategy_id=strategy.strategy_id,
                        submitted=_d7_submitted,
                        dropped=_d7_dropped,
                    )
                    _event_had_drops = True

        # Gradual degradation: track per-event (not per-strategy) to avoid
        # non-dropping strategies resetting the counter mid-event.
        if _event_had_drops:
            self._queue_full_consecutive += 1
            if self._storm_guard is not None:
                if self._queue_full_consecutive >= self._queue_full_halt_threshold:
                    self._storm_guard.trigger_halt("risk_queue_full_persistent")
                else:
                    self._storm_guard.trigger_storm("risk_queue_full")
        else:
            self._queue_full_consecutive = 0
        if hotpath is not None:
            hotpath.after_event(event)

    async def dispatch_session_end_force_flat(self, track_name: str) -> int:
        """Slice B Task 13 — consumer-side hook for SessionPhase.FORCE_FLAT.

        For every registered strategy that exposes ``on_session_end(ctx)``
        (e.g. ``MakerStrategyBridge``), build a per-strategy context with
        residual positions populated, invoke the hook, and submit each
        returned ``IntentType.FORCE_FLAT`` intent through the standard
        risk pipeline (``self._risk_submit``).

        Returns the number of intents submitted across all strategies.

        Wiring source: SessionGovernor.transition_track triggers a
        registered phase callback when a track enters
        ``SessionPhase.FORCE_FLAT`` (see ops/session_governor.py:319-323).
        That callback dispatches into this method. ``services/system.py``
        is NOT modified by Task 13 — the producer-side transition path
        already exists.

        Intents emitted carry ``intent_type=FORCE_FLAT`` so they pass
        ``filter_intents_by_phase`` under both CLOSE_ONLY and FORCE_FLAT
        phases (runner.py:1597, 1623-1625).
        """
        track_gate = getattr(self, "track_gate", None)
        if track_gate is None:
            logger.debug("dispatch_session_end_force_flat_no_track_gate", track=track_name)
            return 0

        # Symbols on this track (read-only snapshot).
        symbol_to_tracks = track_gate.symbol_to_track
        track_symbols = {sym for sym, tracks in symbol_to_tracks.items() if track_name in tracks}
        if not track_symbols:
            logger.debug("dispatch_session_end_force_flat_no_symbols", track=track_name)
            return 0

        # Refresh per-strategy position view so on_session_end sees residuals.
        try:
            self._positions_cache = self._build_positions_by_strategy()
            self._positions_views = {sid: MappingProxyType(inner) for sid, inner in self._positions_cache.items()}
        except Exception as exc:  # noqa: BLE001
            logger.warning("dispatch_session_end_force_flat_positions_refresh_failed", error=str(exc))

        submitted = 0
        for strategy, ctx, _lat_m, _int_m, _aim, _afm, _alts in self._strat_executors:
            hook = getattr(strategy, "on_session_end", None)
            if not callable(hook):
                continue

            # Skip strategies whose subscribed symbols don't intersect this track.
            strategy_symbols = getattr(strategy, "symbols", None) or set()
            if strategy_symbols and not (strategy_symbols & track_symbols):
                continue

            # Populate ctx.positions for this strategy (mirror process_event:1140).
            ctx.positions = (
                self._positions_views.get(strategy.strategy_id)
                or self._positions_views.get("*")
                or _EMPTY_POSITION_VIEW
            )

            try:
                intents = hook(ctx) or []
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    "session_end_hook_failed",
                    strategy_id=strategy.strategy_id,
                    track=track_name,
                    error=str(exc),
                )
                continue

            for intent in intents:
                identity_refusal = _identity_refusal(strategy.strategy_id, intent)
                if identity_refusal:
                    self._refuse_identity(strategy, intent, identity_refusal)
                    continue
                # Tag decision_price for TCA (mirror process_event:1444-1465).
                if self._lob_l1_source is not None and isinstance(intent, OrderIntent):
                    sym = getattr(intent, "symbol", None)
                    if sym:
                        l1 = self._lob_l1_source(sym)
                        if l1 is not None:
                            mid = l1[3] // 2
                            if mid > 0:
                                intent.decision_mid = mid
                                intent.decision_price = mid

                try:
                    self._risk_submit(intent)
                    submitted += 1
                except asyncio.QueueFull:
                    _fb_iid, _fb_sid, _fb_sym, _fb_side = _typed_intent_identity(intent)
                    logger.error(
                        "session_end_force_flat_queue_full",
                        strategy_id=_fb_sid or strategy.strategy_id,
                        symbol=_fb_sym,
                        track=track_name,
                    )
                    if self._rejection_sink is not None:
                        try:
                            self._rejection_sink.put_nowait(
                                RiskFeedback(
                                    intent_id=_fb_iid,
                                    strategy_id=_fb_sid or strategy.strategy_id,
                                    symbol=_fb_sym,
                                    reason_code="session_end_force_flat_queue_full",
                                    timestamp_ns=timebase.now_ns(),
                                    side=_feedback_side(_fb_side),
                                    was_approved=False,
                                )
                            )
                        except asyncio.QueueFull:
                            pass

        if submitted:
            logger.info(
                "session_end_force_flat_dispatched",
                track=track_name,
                intent_count=submitted,
            )
        return submitted

    @staticmethod
    def filter_intents_by_phase(
        intents: list, track_gate: Any, position_store: Any = None, strategy_id: str | None = None
    ) -> list:
        """Filter intents based on session phase from TrackGate.

        During CLOSE_ONLY: allow CANCEL, FORCE_FLAT, and position-reducing IOC orders.
        During FORCE_FLAT: allow only CANCEL and FORCE_FLAT (position flattener handles exits).

        IOC NEW orders in CLOSE_ONLY are only permitted if they reduce existing exposure:
        - BUY is allowed only if net_qty < 0 (closing a short)
        - SELL is allowed only if net_qty > 0 (closing a long)
        If position_store is None, IOC NEW orders are conservatively blocked.
        """
        from hft_platform.ops.session_governor import SessionPhase  # noqa: PLC0415

        _CLOSE_ONLY_TYPES = (IntentType.CANCEL, IntentType.FORCE_FLAT)
        _BUY = int(Side.BUY)
        _SELL = int(Side.SELL)
        _filtered: list = []
        for _intent in intents:
            _intent_symbol = _typed_intent_symbol(_intent)
            _intent_type = _typed_intent_type(_intent)
            _phase = track_gate.get_phase(_intent_symbol)
            # §7 parity groundwork: record the emitting phase on every intent
            # the runner evaluates (observability only; does not affect the
            # filtering decision below).
            _stamp_intent_session_phase(_intent, _phase)
            if _phase == SessionPhase.OPEN:
                _filtered.append(_intent)
            elif _phase == SessionPhase.CLOSE_ONLY:
                if _intent_type in _CLOSE_ONLY_TYPES:
                    _filtered.append(_intent)
                elif _intent_type == int(IntentType.NEW) and _typed_intent_tif(_intent) == int(TIF.IOC):
                    # Position-aware check: only allow IOC if it reduces exposure
                    _side = _typed_intent_side(_intent)
                    _net_qty = _get_symbol_net_qty(position_store, _intent_symbol, strategy_id)
                    if (_side == _BUY and _net_qty < 0) or (_side == _SELL and _net_qty > 0):
                        _filtered.append(_intent)
                    else:
                        logger.debug(
                            "close_only_ioc_blocked_no_exposure",
                            symbol=_intent_symbol,
                            side=_side,
                            net_qty=_net_qty,
                        )
            elif _phase == SessionPhase.FORCE_FLAT:
                if _intent_type in _CLOSE_ONLY_TYPES:
                    _filtered.append(_intent)
        return _filtered

    def _emit_trace(self, stage: str, trace_id: str, payload: dict[str, Any]) -> None:
        sampler = getattr(self, "_trace_sampler", None)
        if sampler is None:
            return
        try:
            sampler.emit(stage=stage, trace_id=str(trace_id or ""), payload=payload)
        except (TypeError, ValueError) as exc:
            logger.debug("trace_emit_failed", error=str(exc))
            return

    def _emit_trace_always(self, stage: str, trace_id: str, payload: dict[str, Any]) -> None:
        # L5: order-bearing trace — fires once per OrderIntent emitted.
        # Bypasses sample_every so the chain (strategy_intent_submit →
        # risk_check → order_enqueue_api → order_dispatch_ok) is complete.
        sampler = getattr(self, "_trace_sampler", None)
        if sampler is None:
            return
        try:
            sampler.emit_always(stage=stage, trace_id=str(trace_id or ""), payload=payload)
        except (TypeError, ValueError) as exc:
            logger.debug("trace_emit_failed", error=str(exc))
            return

    # Tuple timestamp index by tag for _extract_event_trace
    _TUPLE_TS_INDEX: dict[str, int] = {"tick": 7, "bidask": 4, "lobstats": 2}

    def _extract_event_trace(self, event: Any) -> tuple[int, str]:
        """Resolve the event's source timestamp and, when it has one, its trace id.

        Also records ``_current_trace_tag`` for the branches that cannot produce
        a trace id here. Only the ``meta`` branch can: it has a ``seq``. The hot
        path dispatches tuples (``("tick", ...)``), which have none, so every
        intent produced from a tick used to carry ``trace_id=""`` all the way to
        the fill -- which is why ``hft.fills.trace_id`` is empty on every row
        and ``OrderExplanationAssembler`` drops every registration
        (``order/explanation.py`` treats an empty trace id as "no explanation").

        The tag is stored rather than formatted because this runs on every
        event; ``_intent_factory`` formats it, and intents are rare next to ticks.
        """
        source_ts_ns = 0
        trace_id = ""
        tag = ""
        meta = getattr(event, "meta", None)
        if meta is not None:
            source_ts_ns = int(getattr(meta, "local_ts", 0) or getattr(meta, "source_ts", 0) or 0)
            seq = getattr(meta, "seq", None)
            topic = getattr(meta, "topic", "event")
            tag = str(topic)
            if seq is not None:
                trace_id = f"{topic}:{seq}"
        elif isinstance(event, tuple) and len(event) > 2 and isinstance(event[0], str):
            tag = event[0]
            ts_idx = self._TUPLE_TS_INDEX.get(event[0])
            if ts_idx is not None and len(event) > ts_idx:
                try:
                    source_ts_ns = int(event[ts_idx] or 0)
                except (TypeError, ValueError):
                    source_ts_ns = 0
        elif hasattr(event, "local_ts"):
            tag = type(event).__name__
            try:
                source_ts_ns = int(getattr(event, "local_ts") or 0)
            except (TypeError, ValueError):
                source_ts_ns = 0
        elif hasattr(event, "ts"):
            tag = type(event).__name__
            try:
                source_ts_ns = int(getattr(event, "ts") or 0)
            except (TypeError, ValueError):
                source_ts_ns = 0
        if not source_ts_ns:
            source_ts_ns = timebase.now_ns()
        self._current_trace_tag = tag
        # One integer increment per event -- no formatting, no container. The
        # id built from it is formatted in _intent_factory, which runs per
        # intent rather than per tick.
        self._current_event_seq += 1
        return source_ts_ns, trace_id
