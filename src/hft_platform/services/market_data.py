"""MarketDataService — orchestrates ingestion, normalization, LOB, feature, and recording.

Delegates to private helper modules:
- ``_md_ingestion``     — payload parsing, constants, ``FeedState``
- ``_md_observability``  — metrics, tracing, feature-shadow parity
- ``_md_reconnect``      — reconnection, rollover, watchdog, trading-hours
"""

from __future__ import annotations

import asyncio
import datetime as dt
import math
import os
import threading
import time
from collections.abc import Callable
from typing import Any, cast
from zoneinfo import ZoneInfo

from structlog import get_logger

from hft_platform.core import timebase
from hft_platform.engine.event_bus import RingBufferBus
from hft_platform.events import BidAskEvent, FeatureUpdateEvent, LOBStatsEvent, TickEvent
from hft_platform.feature.engine import FeatureEngine
from hft_platform.feed_adapter.lob_engine import LOBEngine
from hft_platform.feed_adapter.normalizer import (
    MarketDataNormalizer,
    SymbolMetadata,
    clear_pending_tap_seq,
    pending_tap_seq,
    set_pending_tap_seq,
)

# TODO: replace with BrokerClientProtocol once WU-1 merges
from hft_platform.feed_adapter.shioaji.signatures import detect_crash_signature
from hft_platform.ipc.shm_snapshot import ShmSnapshotWriter, _symbol_hash
from hft_platform.observability.latency import LatencyRecorder
from hft_platform.observability.metrics import MetricsRegistry

from ._md_ingestion import (
    _FEATURE_QUALITY_FLAG_LABELS,
    _MD_CODE_FIELDS,
    _MD_NESTED_FIELDS,
    _MD_PRICE_FIELDS,
    _MD_TIME_FIELDS,
    FeedState,
    env_int,
    get_trace_sampler,
    looks_like_md,
    obs_policy,
    summarize_md,
    try_fast_extract_callback_payload,
    unwrap_md,
)
from ._md_observability import MarketDataObservabilityMixin
from ._md_reconnect import _WATCHDOG_EXCLUDE_PREFIXES, MarketDataReconnectMixin
from ._md_sharded import MarketDataShardingMixin, ShardedMDPipeline, md_workers_from_env

logger = get_logger("service.market_data")

# Re-export so ``from hft_platform.services.market_data import FeedState`` keeps working.
__all__ = ["FeedState", "MarketDataService"]


def _subscription_code(entry: Any) -> str:
    """Return the symbol code of a subscription entry, or "" if there is none.

    ``client.symbols`` entries are mappings loaded from ``symbols.yaml``
    (``{"code": "TMFJ6", "exchange": "TAIFEX", ...}``), while
    ``subscribed_symbols``, where a broker provides it, is a plain list of
    codes. Both have to key the same table as ``_publish_to_shm``, which is
    called with a bare symbol string.
    """
    if isinstance(entry, dict):
        code = entry.get("code")
        return str(code) if code else ""
    code = getattr(entry, "code", None)
    if code:
        return str(code)
    return str(entry) if entry else ""


def _parse_symbol_gap_overrides(raw: str) -> dict[str, float]:
    """Bug #36: parse 'SYM=secs,SYM=secs' into a per-symbol threshold map.

    Silently skips malformed entries with a debug log so a typo in one
    pair never disables overrides for the other (well-formed) pairs.
    """
    overrides: dict[str, float] = {}
    if not raw:
        return overrides
    for token in raw.split(","):
        token = token.strip()
        if not token:
            continue
        if "=" not in token:
            logger.debug("symbol_gap_override_skipped_malformed", token=token)
            continue
        sym, _, val = token.partition("=")
        sym = sym.strip()
        try:
            secs = float(val.strip())
            if secs <= 0:
                raise ValueError("must be positive")
            overrides[sym] = secs
        except (TypeError, ValueError) as exc:
            logger.debug("symbol_gap_override_skipped_invalid_seconds", token=token, error=str(exc))
    return overrides


def _parse_feed_gap_roots(raw: str | None, default: tuple[str, ...]) -> tuple[str, ...]:
    """Parse 'TXF,MXF,TMF' into the product roots the reduce-only feed gap watches.

    Unset or blank means the default, never "every root": an empty set read as a
    wildcard would put the illiquid roots straight back into the health signal.
    A token that cannot be a product root ('TXF;MXF', 'TX F') is dropped with a
    warning: kept, it would match no code and silently turn the signal off.
    """
    if raw is None:
        return default
    tokens = dict.fromkeys(token.strip().upper() for token in raw.split(",") if token.strip())
    invalid = [t for t in tokens if not (2 <= len(t) <= 4 and t.isascii() and t.isalnum())]
    if invalid:
        logger.warning("feed_gap_health_roots_invalid_tokens_dropped", tokens=",".join(invalid))
    roots = tuple(t for t in tokens if t not in invalid)
    if not roots:
        logger.warning("feed_gap_health_roots_blank_using_default", default=",".join(default))
        return default
    return roots


def _get_trace_sampler():
    try:
        from hft_platform.diagnostics.trace import get_trace_sampler

        return get_trace_sampler()
    except Exception as exc:
        logger.debug("operation_fallback", error=str(exc))
        return None


def _looks_like_md(obj: object) -> bool:
    if obj is None:
        return False
    if isinstance(obj, dict):
        keys = obj.keys()
        if "code" in keys or "symbol" in keys:
            return True
        if (
            "bid_price" in keys
            or "ask_price" in keys
            or "close" in keys
            or "price" in keys
            or "bid_volume" in keys
            or "ask_volume" in keys
            or "buy_price" in keys
            or "sell_price" in keys
        ):
            return True
        return "ts" in keys or "datetime" in keys
    has_code = getattr(obj, "code", None) is not None or getattr(obj, "symbol", None) is not None
    has_price = (
        hasattr(obj, "bid_price")
        or hasattr(obj, "ask_price")
        or hasattr(obj, "close")
        or hasattr(obj, "price")
        or hasattr(obj, "bid_volume")
        or hasattr(obj, "ask_volume")
    )
    has_time = hasattr(obj, "ts") or hasattr(obj, "datetime")
    return bool(has_price or (has_code and (has_price or has_time)))


def _unwrap_md(obj: object) -> object:
    if obj is None:
        return obj
    if isinstance(obj, dict):
        tick = obj.get("tick")
        if _looks_like_md(tick):
            return tick
        bidask = obj.get("bidask")
        if _looks_like_md(bidask):
            return bidask
        return obj
    tick = getattr(obj, "tick", None)
    if _looks_like_md(tick):
        return tick
    bidask = getattr(obj, "bidask", None)
    if _looks_like_md(bidask):
        return bidask
    return obj


def _summarize_md(obj: object) -> dict[str, Any]:
    if obj is None:
        return {}
    nested: dict[str, str]
    if isinstance(obj, dict):
        keys = list(obj.keys())
        present = [k for k in (*_MD_CODE_FIELDS, *_MD_PRICE_FIELDS, *_MD_TIME_FIELDS) if k in obj]
        nested = {k: type(obj.get(k)).__name__ for k in _MD_NESTED_FIELDS if k in obj}
        return {"keys": keys[:20], "present": present, "nested": nested}
    present = [k for k in (*_MD_CODE_FIELDS, *_MD_PRICE_FIELDS, *_MD_TIME_FIELDS) if hasattr(obj, k)]
    nested = {}
    for k in _MD_NESTED_FIELDS:
        if hasattr(obj, k):
            nested[k] = type(getattr(obj, k)).__name__
    return {"attrs": present, "nested": nested}


def _try_fast_extract_callback_payload(*args: Any, **kwargs: Any) -> tuple[object | None, object | None]:
    exchange = kwargs.get("exchange")

    for key in ("quote", "tick", "bidask", "data", "msg"):
        if key not in kwargs:
            continue
        candidate = _unwrap_md(kwargs[key])
        if _looks_like_md(candidate):
            return exchange, candidate

    argc = len(args)
    if argc == 2:
        a0, a1 = args
        # Common Shioaji shape: (exchange/topic, msg)
        msg = _unwrap_md(a1)
        if _looks_like_md(msg):
            if exchange is None and (isinstance(a0, str) or hasattr(a0, "name")):
                exchange = a0
            return exchange, msg
        # Alternate order fallback
        msg = _unwrap_md(a0)
        if _looks_like_md(msg):
            if exchange is None and (isinstance(a1, str) or hasattr(a1, "name")):
                exchange = a1
            return exchange, msg
    elif argc == 1:
        msg = _unwrap_md(args[0])
        if _looks_like_md(msg):
            return exchange, msg
    elif argc >= 3:
        # Another common shape: (topic, quote, event) — pick the last MD-like payload quickly.
        for candidate in (args[-1], args[-2], args[0]):
            msg = _unwrap_md(candidate)
            if _looks_like_md(msg):
                if exchange is None and argc > 0 and (isinstance(args[0], str) or hasattr(args[0], "name")):
                    exchange = args[0]
                return exchange, msg

    return exchange, None


def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, str(default))))
    except Exception as exc:
        logger.debug("operation_fallback", error=str(exc))
        return max(1, int(default))


def _obs_policy() -> str:
    policy = os.getenv("HFT_OBS_POLICY", "balanced").strip().lower()
    if policy not in {"minimal", "balanced", "debug"}:
        return "balanced"
    return policy


# FeedState imported from ._md_ingestion


# The broker-thread callback logs an error per failed message; under a burst of malformed packets that is one
# line per message. Counters already count every drop, so the log is summarised instead (N80).
_CALLBACK_LOG_INTERVAL_S = 10.0


class MarketDataService(MarketDataObservabilityMixin, MarketDataReconnectMixin, MarketDataShardingMixin):
    def __init__(
        self,
        bus: RingBufferBus,
        raw_queue: asyncio.Queue,
        client: Any,  # BrokerClient (ShioajiClient | FubonClientFacade)
        publish_full_events: bool = True,
        symbol_metadata: SymbolMetadata | None = None,
        recorder_queue: asyncio.Queue | None = None,
        feature_engine: FeatureEngine | None = None,
        storm_guard: Any | None = None,
        wal_writer: Any | None = None,
    ):
        self._hotpath_ingress: Any = None
        self._hotpath_fault: Any = None
        self._hotpath_read_tsc: Any = None
        self.bus = bus
        # Cache bus method refs to avoid per-tick getattr (DEC-10)
        self._bus_publish_nowait = getattr(bus, "publish_nowait", None)
        self._bus_publish_many_nowait = getattr(bus, "publish_many_nowait", None)
        self.raw_queue = raw_queue
        self.client = client
        self.publish_full_events = publish_full_events
        self.recorder_queue = recorder_queue
        self._storm_guard = storm_guard
        self._wal_writer = wal_writer
        self._wal_fallback_count: int = 0
        self._wal_fallback_sample_rate: int = max(1, int(os.getenv("HFT_MD_WAL_FALLBACK_SAMPLE_RATE", "10")))

        self.lob = LOBEngine()
        feature_enabled = os.getenv("HFT_FEATURE_ENGINE_ENABLED", "1").lower() in {"1", "true", "yes", "on"}
        self.feature_engine: FeatureEngine | None = None
        if feature_engine is not None:
            self.feature_engine = feature_engine
        elif feature_enabled:
            try:
                self.feature_engine = FeatureEngine()
            except Exception:
                logger.error("feature_engine_init_failed", exc_info=True)
                self.feature_engine = None
        else:
            self.feature_engine = None
        try:
            setattr(self.lob, "feature_engine", self.feature_engine)
        except Exception as exc:
            logger.debug("operation_fallback", error=str(exc))
            pass
        # Cache feature engine method ref to avoid per-tick getattr (DATA-09)
        self._fe_process_lob_update = (
            getattr(self.feature_engine, "process_lob_update", None) if self.feature_engine else None
        )
        # H12: propagate tick-dispatcher drops to FeatureEngine so downstream
        # quality_flags carry QUALITY_FLAG_GAP; strategies can distinguish
        # 'no new info' from 'lost N ticks'.
        if self.feature_engine is not None:
            dispatcher = getattr(self.client, "_tick_dispatcher", None)
            if dispatcher is not None and hasattr(dispatcher, "set_on_drop_callback"):
                try:
                    dispatcher.set_on_drop_callback(self.feature_engine.mark_gap_all)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("tick_drop_gap_wiring_failed", error=str(exc))
        self._feature_shadow_engine: FeatureEngine | None = None
        self._shm_publisher: ShmSnapshotWriter | None = None
        self._shm_symbol_index: dict[str, int] = {}
        self._shm_symbol_hashes: dict[str, int] = {}
        self._redis_publisher: Any | None = None
        self._redis_pub_error_count: int = 0
        self._redis_payload_cache: dict[str, dict] = {}
        self._shm_lob_cache: dict[str, list[int]] = {}
        self._shm_feat_cache: dict[str, list[int]] = {}
        self.symbol_metadata = symbol_metadata or SymbolMetadata()
        self.normalizer = MarketDataNormalizer(metadata=self.symbol_metadata)
        # Wire metadata into LOBEngine for the ingress invariant (Hemorrhage #5)
        try:
            self.lob.set_symbol_metadata(self.symbol_metadata)
        except AttributeError:
            pass

        self._post_connect_hooks: list[Callable[[], None]] = []  # called after subscribe_basket + alias resolution
        # Safety gates, run once per connect *before* subscribe_basket — see
        # ``_run_connect_gates``. Unlike hooks, a gate raising is the point: it
        # aborts the connect before any subscription exists, so an expired
        # contract is never streamed in the first place. Registering a
        # fail-closed check on ``_post_connect_hooks`` instead makes it
        # advisory, because that runner catches every exception.
        self._post_connect_gates: list[Callable[[], None]] = []
        self.state = FeedState.INIT
        self.running = False
        self.last_event_ts = timebase.now_s()
        self.last_event_mono = time.monotonic()
        self.heartbeat_threshold_s = 5.0
        self.resubscribe_gap_s = float(os.getenv("HFT_MD_RESUBSCRIBE_GAP_S", "15"))
        self.resubscribe_cooldown_s = float(os.getenv("HFT_MD_RESUBSCRIBE_COOLDOWN_S", "15"))
        self.reconnect_gap_s = float(os.getenv("HFT_MD_RECONNECT_GAP_S", "60"))
        self.force_reconnect_gap_s = float(os.getenv("HFT_MD_FORCE_RECONNECT_GAP_S", "300"))
        self.reconnect_cooldown_s = float(os.getenv("HFT_MD_RECONNECT_COOLDOWN_S", "60"))
        # Backstop for a reconnect that never returns -- deliberately larger
        # than every budget the broker client enforces inside it, because this
        # wrapper cannot stop the work: ``asyncio.wait_for`` around
        # ``asyncio.to_thread`` abandons the future, it does not cancel the
        # thread. Expiring early therefore does not end the reconnect; it only
        # makes the platform believe a reconnect that is still running has
        # failed, mark the feed DISCONNECTED, and schedule a competing one.
        #
        # At 30s it did exactly that, every trading day. The shioaji client's
        # own stage budgets (all defaults, none overridden in production) add up
        # to 195s:
        #
        #     logout     HFT_SHIOAJI_RECONNECT_TIMEOUT_S            45
        #     login      max(LOGIN_TIMEOUT_S 20, LOGIN_CONTRACT_TIMEOUT_S 60)
        #                x (1 + LOGIN_RETRY_MAX 1) attempts        120
        #     subscribe  HFT_SHIOAJI_RECONNECT_SUBSCRIBE_TIMEOUT_S  30
        #
        # so the wrapper used to expire before the logout stage alone could.
        # Measured 2026-08-31..2026-09-07: of 68 logins, median 0.26s and p90
        # 7.73s, but the five pre-open reconnects at 08:30:0x CST took 44-60s
        # -- every one of them over the old bound and none over this one. Each
        # logged "Reconnect timed out", dropped to DISCONNECTED, and was then
        # overtaken by its own login succeeding ~30s later.
        #
        # A long backstop is safe here: the feed sits in RECOVERING meanwhile,
        # which already holds the platform in PLATFORM_REDUCE_ONLY, and a stage
        # that genuinely wedges is caught by its own tighter inner timeout long
        # before this fires. ``test_md_reconnect_timeout_budget.py`` pins the
        # ordering against those inner defaults so it cannot silently invert
        # again.
        self.reconnect_timeout_s = float(os.getenv("HFT_MD_RECONNECT_TIMEOUT_S", "240"))
        self._heartbeat_gap_metric_cooldown_s = float(os.getenv("HFT_MD_GAP_METRIC_COOLDOWN_S", "30"))
        self._last_heartbeat_gap_metric_ts = 0.0
        self.reconnect_days = {d.strip().lower() for d in os.getenv("HFT_RECONNECT_DAYS", "").split(",") if d.strip()}
        self.reconnect_hours = os.getenv("HFT_RECONNECT_HOURS", "")
        self.reconnect_hours_2 = os.getenv("HFT_RECONNECT_HOURS_2", "")
        self.reconnect_tz = os.getenv("HFT_RECONNECT_TZ") or timebase.TZ_NAME or "Asia/Taipei"
        try:
            self._reconnect_tzinfo: dt.tzinfo = ZoneInfo(self.reconnect_tz)
        except Exception:
            logger.warning("Invalid reconnect tz, defaulting to UTC", tz=self.reconnect_tz)
            self._reconnect_tzinfo = dt.UTC
        self._last_reconnect_ts = 0.0
        self._last_resubscribe_ts = 0.0
        self._resubscribe_attempts = 0
        self._last_rollover_reconnect_date: dt.date | None = None
        self._last_rollover_seen_date: dt.date | None = None
        self._pending_reconnect_reason: str | None = None
        self._pending_reconnect_gap: float = 0.0
        self._pending_reconnect_since: float | None = None
        self.metrics: dict[str, Any] = {"count": 0, "start_ts": timebase.now_s()}
        self.metrics_registry = MetricsRegistry.get()
        self.latency = LatencyRecorder.get()
        self._trace_sampler = get_trace_sampler()
        self._feed_last_event_metric_child = None
        self._feed_reconnect_gap_metric_child = None
        self._feed_events_tick_child = (
            self.metrics_registry.feed_events_total.labels(type="tick") if self.metrics_registry else None
        )
        self._feed_events_bidask_child = (
            self.metrics_registry.feed_events_total.labels(type="bidask") if self.metrics_registry else None
        )
        self._md_callback_parse_metric_children: dict[str, Any] = {}
        # Pre-resolve broker-thread drop counter children (thread-safe .inc())
        _mr = self.metrics_registry
        self._cb_drop_parse_miss = (
            _mr.md_callback_drop_total.labels(reason="parse_miss")
            if _mr and hasattr(_mr, "md_callback_drop_total")
            else None
        )
        self._cb_drop_loop_missing = (
            _mr.md_callback_drop_total.labels(reason="loop_missing")
            if _mr and hasattr(_mr, "md_callback_drop_total")
            else None
        )
        self._cb_drop_callback_error = (
            _mr.md_callback_drop_total.labels(reason="callback_error")
            if _mr and hasattr(_mr, "md_callback_drop_total")
            else None
        )
        self._cb_log_lock = threading.Lock()  # the callback runs on broker threads
        self._cb_log_last: dict[str, float] = {}  # event -> monotonic time of its last error log
        self._cb_log_suppressed: dict[str, int] = {}  # event -> errors skipped since that log
        self._feature_update_metric_children: dict[tuple[str, str], Any] = {}
        self._feature_quality_flag_metric_children: dict[str, Any] = {}
        self._feature_latency_metric_child: Any = None
        self._lob_only_latency_metric_child: Any = None
        self._feature_shadow_checks_metric_children: dict[tuple[str, str], Any] = {}
        self._feature_shadow_mismatch_metric_children: dict[tuple[str, str], Any] = {}
        self._feature_set_id_cached = (
            str(self.feature_engine.feature_set_id())
            if self.feature_engine and hasattr(self.feature_engine, "feature_set_id")
            else "unknown"
        )
        self.log_raw = os.getenv("HFT_MD_LOG_RAW", "0") == "1"
        self.log_raw_every = int(os.getenv("HFT_MD_LOG_EVERY", "1000"))
        self._raw_log_counter = 0
        self.log_normalized = os.getenv("HFT_MD_LOG_NORMALIZED", "0") == "1"
        self.log_normalized_every = int(os.getenv("HFT_MD_LOG_NORMALIZED_EVERY", "1000"))
        self._normalized_log_counter = 0
        self._raw_first_seen = False
        self._raw_first_parsed = False
        self._first_tick_event = False
        self._first_bidask_event = False
        self._record_direct = self.recorder_queue is not None and os.getenv(
            "HFT_MD_RECORD_DIRECT", "1"
        ).lower() not in {"0", "false", "no", "off"}
        # Eagerly resolve recorder mapper to avoid per-tick import (INFRA-01)
        self._map_event_to_record = None
        if self._record_direct:
            try:
                from hft_platform.recorder.mapper import map_event_to_record

                self._map_event_to_record = map_event_to_record
            except Exception:
                pass
        drop_default = os.getenv("HFT_RECORDER_DROP_ON_FULL", "1")
        self._record_drop_on_full = os.getenv("HFT_MD_RECORD_DROP_ON_FULL", drop_default).lower() not in {
            "0",
            "false",
            "no",
            "off",
        }

        # EC-3: Recorder queue overflow graceful degradation
        self._record_degrade_threshold = int(os.getenv("HFT_RECORD_DEGRADE_THRESHOLD", "500"))
        self._record_degraded = False
        self._record_degraded_since: float = 0.0
        self._record_degraded_drops = 0
        self._record_degrade_check_s = 10.0
        self._record_degrade_last_check: float = 0.0
        self._recorder_degraded_gauge = self.metrics_registry.recorder_degraded_mode if self.metrics_registry else None
        self._recorder_degraded_counter = (
            self.metrics_registry.recorder_degraded_total if self.metrics_registry else None
        )

        # Per-symbol feed gap monitoring (bounded by subscribed symbol count)
        self._symbol_last_tick: dict[str, float] = {}
        # Per-symbol lifetime event count, used to gate entry into the
        # ``_ever_active_symbols`` latched set.  The 5-event baseline
        # (``_ACTIVE_BASELINE_EVENT_COUNT``) distinguishes a single
        # subscription-handshake print from a symbol that is genuinely
        # trading.  Once a symbol crosses the baseline it joins the
        # latched set and stays there for the lifetime of the session,
        # so subsequent silence on that symbol is treated as a real
        # feed signal (not a structural illiquid quirk).
        self._event_counts: dict[str, int] = {}
        self._ever_active_symbols: set[str] = set()
        # Guards the RARE read-modify-write paths shared by several MD worker threads: the pre-latch
        # event count (<= _ACTIVE_BASELINE_EVENT_COUNT events per symbol per session) and the
        # post-normalisation error counter. The per-tick path never takes it (a latched symbol
        # is one lock-free set lookup).
        self._shared_state_lock = threading.Lock()
        # Product roots whose latched symbols feed the reduce-only feed gap
        # (``get_active_feed_gap_s``); see ``_FEED_GAP_HEALTH_ROOTS_DEFAULT``.
        self._feed_gap_health_roots: tuple[str, ...] = _parse_feed_gap_roots(
            os.getenv("HFT_PLATFORM_REDUCE_ONLY_FEED_GAP_ROOTS"), self._FEED_GAP_HEALTH_ROOTS_DEFAULT
        )
        self._symbol_gap_threshold_s = float(os.getenv("HFT_SYMBOL_GAP_THRESHOLD_S", "6.0"))
        # Bug #36: per-symbol overrides for the watchdog gap threshold.
        # Format: HFT_SYMBOL_GAP_THRESHOLD_OVERRIDES="TXFG6=60,2207=120,..."
        # Far-month futures and illiquid stocks naturally trade slowly; using
        # the global 6s threshold for them produces noisy false-positive
        # warnings that mask real STORM-eligible gaps on front-month contracts.
        self._symbol_gap_threshold_overrides: dict[str, float] = _parse_symbol_gap_overrides(
            os.getenv("HFT_SYMBOL_GAP_THRESHOLD_OVERRIDES", "")
        )
        # Product-root defaults, applied when no exact override matches. Unlike
        # the exact map these survive the quarterly roll, which is why the
        # EXFH6 noise (~2700 warnings/day at a 6.1-6.4 s gap against a 6 s
        # threshold) kept coming back. Only structurally slow *roots* belong
        # here: the index futures TXF/MXF/TMF stay on the strict global
        # threshold at every month, front or far, so a real front-month gap is
        # still caught. Options are excluded from the watchdog entirely
        # (``_WATCHDOG_EXCLUDE_PREFIXES``) and need no entry.
        self._symbol_gap_threshold_prefix_defaults: dict[str, float] = {
            "EXF": 30.0,  # TAIFEX electronics sector futures
            "FXF": 30.0,  # TAIFEX finance sector futures
        }
        # TSE equities are numeric codes, so they have no "root" the prefix map
        # can key on, and they were left on the 6 s global threshold. Measured
        # 2026-08-10 over 1,036,551 inter-arrivals across 50 subscribed stocks:
        # p50 0.14 s, p90 1.83 s, p99 8.45 s, p99.9 24.02 s — 6 s sits *below*
        # p99, so the watchdog flagged 5-9 stocks continuously and produced
        # 1,224 of the engine's ~1,224 warnings in a 4 h window, drowning every
        # other signal. Time-weighted expected simultaneously-stale count:
        # 6 s -> 6.33 (matches the observed 5-9), 30 s -> 1.05, 60 s -> 0.46.
        # 60 s keeps normal illiquidity clear of the 5-symbol escalation floor
        # while still catching a genuinely dead equity feed within a minute.
        # Index futures keep the strict global threshold at every month.
        self._symbol_gap_equity_threshold_s = float(os.getenv("HFT_SYMBOL_GAP_EQUITY_THRESHOLD_S", "60.0"))
        self._watchdog_interval_s = float(os.getenv("HFT_WATCHDOG_INTERVAL_S", "1.0"))
        self._symbol_gap_min_stale_count = max(1, int(os.getenv("HFT_SYMBOL_GAP_MIN_STALE_COUNT", "5")))
        self._symbol_gap_min_active_symbols = max(1, int(os.getenv("HFT_SYMBOL_GAP_MIN_ACTIVE_SYMBOLS", "24")))
        self._symbol_gap_active_lookback_s = max(0.0, float(os.getenv("HFT_SYMBOL_GAP_ACTIVE_LOOKBACK_S", "90.0")))
        self._symbol_gap_stale_ratio_threshold = min(
            1.0,
            max(0.0, float(os.getenv("HFT_SYMBOL_GAP_STALE_RATIO_THRESHOLD", "0.85"))),
        )
        self._symbol_gap_severe_gap_s = max(0.0, float(os.getenv("HFT_SYMBOL_GAP_SEVERE_GAP_S", "30.0")))
        self._symbol_gap_consecutive_cycles = max(1, int(os.getenv("HFT_SYMBOL_GAP_CONSECUTIVE_CYCLES", "5")))
        self._symbol_gap_consecutive_hits = 0
        self._symbol_gap_resubscribe_cooldown_s = float(os.getenv("HFT_SYMBOL_GAP_RESUBSCRIBE_COOLDOWN_S", "120"))
        self._last_symbol_gap_resubscribe_ts = 0.0
        self._symbol_gap_metric_cooldown_s = float(os.getenv("HFT_SYMBOL_GAP_METRIC_COOLDOWN_S", "30"))
        self._last_symbol_gap_metric_ts = 0.0
        self._symbol_gap_skip_off_hours = os.getenv("HFT_SYMBOL_GAP_SKIP_OFF_HOURS", "1").lower() not in {
            "0",
            "false",
            "no",
            "off",
        }
        self._symbol_gap_off_hours_log_interval_s = float(os.getenv("HFT_SYMBOL_GAP_OFF_HOURS_LOG_INTERVAL_S", "300"))
        self._last_symbol_gap_off_hours_log_ts = 0.0
        self._symbol_tick_inline = os.getenv("HFT_SYMBOL_TICK_INLINE", "1").lower() not in {
            "0",
            "false",
            "no",
            "off",
        }

        # Per-message error counter for post-normalization processing
        self._process_raw_error_count = 0

        # Normalization failure escalation circuit breaker
        self._norm_consecutive_failures = 0
        self._NORM_FAILURE_ESCALATE = int(os.getenv("HFT_NORM_FAILURE_ESCALATE", "50"))

        # P0-1: raw_queue backpressure tracking
        raw_queue_maxsize = getattr(self.raw_queue, "maxsize", 0) or 0
        self._raw_queue_size = (
            raw_queue_maxsize if raw_queue_maxsize > 0 else int(os.getenv("HFT_RAW_QUEUE_SIZE", "10000"))
        )
        self._raw_queue_high_watermark = float(os.getenv("HFT_RAW_QUEUE_HIGH_WATERMARK", "0.8"))
        self._raw_dropped_count = 0
        self._raw_consecutive_drops: int = 0
        self._raw_drop_degrade_threshold: int = int(os.getenv("HFT_RAW_DROP_DEGRADE_THRESHOLD", "50"))
        self._raw_drop_halt_threshold: int = int(os.getenv("HFT_RAW_DROP_HALT_THRESHOLD", "200"))
        # Sliding window drop rate: exponentially-decaying counter (leaky bucket).
        # Catches intermittent bursts that reset _raw_consecutive_drops.
        self._raw_drop_window_count: float = 0.0
        self._raw_drop_window_last_ns: int = 0
        self._raw_drop_window_threshold: int = int(os.getenv("HFT_RAW_DROP_WINDOW_THRESHOLD", "60"))
        self._raw_drop_window_s: float = float(os.getenv("HFT_RAW_DROP_WINDOW_S", "5.0"))
        self._recorder_dropped_count = 0
        self._record_pending_puts = 0
        self._record_pending_puts_max = int(os.getenv("HFT_RECORD_PENDING_PUTS_MAX", "100"))
        self._high_watermark_warned = False

        # Market open grace period (C4)
        self._market_open_grace_s = float(os.getenv("HFT_MARKET_OPEN_GRACE_S", "60"))
        self._market_open_grace_gap_threshold_s = float(os.getenv("HFT_MARKET_OPEN_GRACE_GAP_S", "30"))

        # Observability sampling
        policy = obs_policy()
        md_metrics_default = 16 if policy == "minimal" else (4 if policy == "balanced" else 1)
        md_latency_default = 16 if policy == "minimal" else (4 if policy == "balanced" else 1)
        cb_parse_metrics_default = 64 if policy != "debug" else 1
        feature_metrics_default = 16 if policy == "minimal" else (4 if policy == "balanced" else 1)
        feature_latency_default = 16 if policy == "minimal" else (4 if policy == "balanced" else 1)
        self._md_metrics_sample_every = env_int("HFT_MD_METRICS_SAMPLE_EVERY", md_metrics_default)
        # ``asyncio.Queue.get()`` does not suspend while the queue is non-empty,
        # so without this the consumer drains a whole burst in one loop step.
        # Measured on THESHOW 2026-10-21 (day session): event_loop_probe_lag_ms
        # p99 40-80 ms, 1,747 probe overshoots >25 ms/hour, per-minute count
        # correlated 0.90 with tick volume; execution reports waited behind it
        # (execution_router_lag_ns p99 46-77 ms, ExecutionLagHigh x40).
        #
        # Default 1, not 8: 8 left one step at ~8 x 600 us of CPU per message
        # (engine CPU = 0.17 core + 597 us per feed event, R^2 0.95, THESHOW
        # 10/30), and with GIL handoffs to the broker threads that was still
        # 400-1,300 probe overshoots >10 ms per hour in the day session, rising
        # with tick volume -- ExecutionLagHigh x6 after the 10/28 deploy.
        # Replaying recorded ticks at 600 us/msg: >10 ms per hour 1,740 (8),
        # 540 (4), 60 (2), 0 (1). One yield costs ~2.4 us.
        self._md_yield_every = env_int("HFT_MD_YIELD_EVERY", 1)
        self._md_burst_run = 0
        self._md_latency_sample_every = env_int("HFT_MD_LATENCY_SAMPLE_EVERY", md_latency_default)
        self._md_callback_parse_metrics_every = env_int("HFT_MD_CALLBACK_PARSE_METRICS_EVERY", cb_parse_metrics_default)
        self._feature_metrics_sample_every = env_int("HFT_FEATURE_METRICS_SAMPLE_EVERY", feature_metrics_default)
        self._feature_latency_sample_every = env_int("HFT_FEATURE_LATENCY_SAMPLE_EVERY", feature_latency_default)
        self._feature_shadow_sample_every = env_int("HFT_FEATURE_SHADOW_SAMPLE_EVERY", 64 if policy != "debug" else 1)
        self._feature_shadow_warn_every = env_int("HFT_FEATURE_SHADOW_WARN_EVERY", 100)
        self._feature_shadow_abs_tolerance = float(os.getenv("HFT_FEATURE_SHADOW_ABS_TOL", "0"))
        self._md_metrics_counter = 0
        self._md_latency_counter = 0
        self._md_callback_parse_counter = 0
        self._feature_metrics_counter = 0
        self._feature_latency_counter = 0
        self._feature_shadow_counter = 0
        self._feature_shadow_mismatch_counter = 0
        self._feature_consecutive_failures = 0
        self._FEATURE_FAILURE_ESCALATE = int(os.getenv("HFT_FEATURE_FAILURE_ESCALATE", "10"))

        self._init_feature_shadow_engine()
        self._init_shm_publisher()
        self._init_redis_publisher()

        # Prevent GC of fire-and-forget asyncio tasks
        self._background_tasks: set[asyncio.Task] = set()

        # P3: symbol-sharded MD worker threads. 0 (default) keeps the single-loop path unchanged.
        self._init_md_shards(md_workers_from_env())

    def _anchor_task(self, coro: Any) -> asyncio.Task:
        """Create an asyncio task and anchor it to prevent GC before completion."""
        task = asyncio.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    def _init_shm_publisher(self) -> None:
        """Initialise optional SHM publisher for monitor snapshots.

        The pre-built index has to be keyed by the same string
        ``_publish_to_shm`` looks up: the symbol code. ``client.symbols`` is a
        ``list[dict]`` straight out of ``symbols.yaml``, so ``str(sym)`` is the
        repr of the whole mapping -- ``{'code': '2330', 'name': '...', ...}`` --
        which no lookup can ever match, and which would sit in the table
        consuming one of ``max_symbols`` slots apiece.

        It was also what broke the publisher outright: those reprs carry the
        contract's Chinese ``name``, ``_symbol_hash`` encoded as ASCII, and the
        resulting ``UnicodeEncodeError`` was caught below and disabled the
        publisher for the life of the process. Two defects, the second hiding
        the first -- the ASCII encode is fixed in ``ipc/shm_snapshot.py``, and
        the key is fixed here.
        """
        try:
            shm_name = os.getenv("HFT_MONITOR_SHM_NAME", "hft_monitor_snapshot")
            max_symbols = int(os.getenv("HFT_MONITOR_SHM_MAX_SYMBOLS", "64"))
            self._shm_publisher = ShmSnapshotWriter(shm_name, max_symbols=max_symbols)
            logger.info("shm_publisher_enabled", shm_name=shm_name, max_symbols=max_symbols)
            # Pre-build symbol->index mapping from client subscriptions
            symbols = getattr(self.client, "subscribed_symbols", None)
            if symbols is None:
                symbols = getattr(self.client, "symbols", None)
            for sym in symbols or ():
                code = _subscription_code(sym)
                if not code or code in self._shm_symbol_index:
                    continue
                idx = len(self._shm_symbol_index)
                if idx >= max_symbols:
                    break
                self._shm_symbol_index[code] = idx
                self._shm_symbol_hashes[code] = _symbol_hash(code)
            logger.info(
                "shm_publisher_index_built",
                symbols=len(self._shm_symbol_index),
                max_symbols=max_symbols,
            )
        except Exception as exc:
            logger.warning("shm_publisher_init_failed", error=str(exc))
            self._shm_publisher = None

    def _init_redis_publisher(self) -> None:
        """Initialise optional Redis publisher for remote monitor access."""
        if os.getenv("HFT_MONITOR_LIVE_ENABLED", "0") != "1":
            return
        try:
            from hft_platform.monitor._redis_publish import MonitorLivePublisher

            host = os.getenv("HFT_MONITOR_REDIS_HOST", "redis")
            port = int(os.getenv("HFT_MONITOR_REDIS_PORT", "6379"))
            password = (
                os.getenv("HFT_MONITOR_REDIS_PASSWORD")
                or os.getenv("HFT_REDIS_PASSWORD")
                or os.getenv("REDIS_PASSWORD")
                or ""
            )
            raw_min_interval = os.getenv("HFT_MONITOR_REDIS_MIN_INTERVAL_MS", "0")
            try:
                min_interval_ms = max(0, int(raw_min_interval))
            except ValueError:
                logger.warning("redis_publisher_min_interval_invalid", value=raw_min_interval)
                min_interval_ms = 0
            self._redis_publisher = MonitorLivePublisher(
                host=host,
                port=port,
                password=password,
                min_interval_ms=min_interval_ms,
            )
            self._redis_publisher.start()
            logger.info("redis_publisher_enabled", host=host, port=port, min_interval_ms=min_interval_ms)
        except Exception as exc:
            logger.warning("redis_publisher_init_failed", error=str(exc))
            self._redis_publisher = None

    def _publish_to_redis(self, event: object, stats: object) -> None:
        """Publish market data snapshot to Redis for remote monitor. Fire-and-forget."""
        pub = self._redis_publisher
        if pub is None:
            return
        try:
            symbol = getattr(event, "symbol", "")
            meta = getattr(event, "meta", None)
            ingest_ts = getattr(meta, "local_ts", 0) if meta else 0
            if not ingest_ts:
                ingest_ts = getattr(event, "local_ts", 0) or int(time.time_ns())

            # Get or create cached payload dict for this symbol (DATA-03)
            payload = self._redis_payload_cache.get(symbol)
            if payload is None:
                payload = {
                    "symbol": symbol,
                    "ingest_ts": 0,
                    "bids_price": [0] * 5,
                    "bids_vol": [0] * 5,
                    "asks_price": [0] * 5,
                    "asks_vol": [0] * 5,
                    "price_scaled": 0,
                    "volume": 0,
                }
                self._redis_payload_cache[symbol] = payload
            payload["ingest_ts"] = ingest_ts

            # BidAsk data — mutate cached lists in-place
            bids = getattr(event, "bids", None)
            asks = getattr(event, "asks", None)
            if bids is not None and len(bids) > 0:
                bp = payload["bids_price"]
                bv = payload["bids_vol"]
                n = min(len(bids), 5)
                for i in range(n):
                    bp[i] = int(bids[i][0])
                    bv[i] = int(bids[i][1])
                for i in range(n, 5):
                    bp[i] = 0
                    bv[i] = 0
            if asks is not None and len(asks) > 0:
                ap = payload["asks_price"]
                av = payload["asks_vol"]
                n = min(len(asks), 5)
                for i in range(n):
                    ap[i] = int(asks[i][0])
                    av[i] = int(asks[i][1])
                for i in range(n, 5):
                    ap[i] = 0
                    av[i] = 0
            # Tick data
            price = getattr(event, "price", None)
            if price is not None:
                payload["price_scaled"] = int(price)
                payload["volume"] = int(getattr(event, "volume", 0) or 0)
            pub.publish_market_data(payload)
        except Exception:
            # fire-and-forget — never block hot path, but track errors
            self._redis_pub_error_count += 1
            if self._redis_pub_error_count % 1000 == 1:
                logger.warning(
                    "redis_publish_error",
                    total_errors=self._redis_pub_error_count,
                )

    # -- main loop -----------------------------------------------------------

    def _publish_to_shm(self, symbol: str, stats: object, feature_tuple: tuple | None) -> None:
        """Publish LOB stats + features to the SHM snapshot table."""
        publisher = self._shm_publisher
        if publisher is None:
            return
        idx = self._shm_symbol_index.get(symbol)
        if idx is None:
            # Lazily assign next available slot
            from hft_platform.ipc.shm_snapshot import _symbol_hash

            next_idx = len(self._shm_symbol_index)
            if next_idx >= publisher.max_symbols:
                return
            self._shm_symbol_index[symbol] = next_idx
            self._shm_symbol_hashes[symbol] = _symbol_hash(symbol)
            idx = next_idx

        sym_hash = self._shm_symbol_hashes[symbol]
        ts_ns = int(getattr(stats, "local_ts", 0) or 0) or time.time_ns()

        # Get or create cached LOB + feature buffers for this symbol (DATA-04)
        lob_fields = self._shm_lob_cache.get(symbol)
        if lob_fields is None:
            lob_fields = [0] * 9
            self._shm_lob_cache[symbol] = lob_fields
        features = self._shm_feat_cache.get(symbol)
        if features is None:
            features = [0] * 16
            self._shm_feat_cache[symbol] = features

        # Mutate 9 LOB fields in-place
        lob_fields[0] = int(getattr(stats, "best_bid", 0) or 0)
        lob_fields[1] = int(getattr(stats, "best_ask", 0) or 0)
        lob_fields[2] = int(getattr(stats, "mid_price_x2", 0) or 0)
        lob_fields[3] = int(getattr(stats, "spread_scaled", 0) or 0)
        lob_fields[4] = int(getattr(stats, "bid_depth", 0) or 0)
        lob_fields[5] = int(getattr(stats, "ask_depth", 0) or 0)
        lob_fields[6] = int(getattr(stats, "l1_bid_qty", 0) or 0)
        lob_fields[7] = int(getattr(stats, "l1_ask_qty", 0) or 0)
        lob_fields[8] = int(getattr(stats, "microprice_x2", 0) or 0)

        # Mutate 16 features in-place
        if feature_tuple is not None and len(feature_tuple) >= 16:
            for i in range(16):
                features[i] = int(feature_tuple[i])
        else:
            for i in range(16):
                features[i] = 0

        try:
            publisher.publish(idx, ts_ns, sym_hash, lob_fields, features)
        except Exception as exc:
            logger.debug("operation_fallback", error=str(exc))
            pass  # fire-and-forget — never block hot path

    def _init_feature_shadow_engine(self) -> None:
        from hft_platform.services._md_feature_shadow import init_feature_shadow_engine

        init_feature_shadow_engine(self)

    async def run(self):
        self.running = True
        self.loop = asyncio.get_running_loop()
        if isinstance(getattr(self, "_md_shards", None), ShardedMDPipeline):
            await self._run_sharded()
            return
        logger.info("MarketDataService started")
        self.lob.start_metrics_worker(self.loop)

        monitor_task = asyncio.create_task(self._monitor_loop())
        watchdog_task = asyncio.create_task(self._watchdog_loop())

        await self._connect_sequence()

        try:
            while self.running:
                msg = await self.raw_queue.get()
                tap_seq = 0
                if isinstance(msg, tuple) and len(msg) in (2, 3):
                    _exchange, raw = msg[0], msg[1]
                    if len(msg) == 3:
                        tap_seq = int(msg[2])
                else:
                    raw = msg
                self.last_event_ts = timebase.now_s()
                self.last_event_mono = time.monotonic()
                self._md_metrics_counter += 1
                if self._md_metrics_counter % self._md_metrics_sample_every == 0:
                    if self._feed_last_event_metric_child is None:
                        self._feed_last_event_metric_child = self.metrics_registry.feed_last_event_ts.labels(
                            source="market_data"
                        )
                    self._feed_last_event_metric_child.set(self.last_event_ts)
                self.metrics["count"] += 1

                # P0-1: Track queue depth and high watermark
                qsize = self.raw_queue.qsize()
                if self.metrics_registry and self._md_metrics_counter % self._md_metrics_sample_every == 0:
                    self.metrics_registry.raw_queue_depth.set(qsize)
                if self._raw_queue_size > 0:
                    utilization = qsize / self._raw_queue_size
                    if utilization >= self._raw_queue_high_watermark and not self._high_watermark_warned:
                        self._high_watermark_warned = True
                        logger.warning(
                            "raw_queue high watermark",
                            utilization=round(utilization, 2),
                            qsize=qsize,
                            limit=self._raw_queue_size,
                        )
                    elif utilization < self._raw_queue_high_watermark * 0.8:
                        self._high_watermark_warned = False

                if self.log_raw:
                    self._raw_log_counter += 1
                    if self._raw_log_counter % self.log_raw_every == 0:
                        raw_type = type(raw).__name__
                        if isinstance(raw, dict):
                            sample: Any = {
                                k: raw.get(k) for k in ("code", "close", "bid_price", "ask_price", "ts") if k in raw
                            }
                        else:
                            sample = getattr(raw, "code", None) or raw_type
                        logger.info("MD Raw Recv", type=raw_type, sample=str(sample)[:200])

                set_pending_tap_seq(tap_seq)
                try:
                    self._process_raw(raw)
                finally:
                    clear_pending_tap_seq()
                self.raw_queue.task_done()
                if self.raw_queue.empty():
                    # The next get() suspends on its own.
                    self._md_burst_run = 0
                else:
                    self._md_burst_run += 1
                    if self._md_burst_run >= self._md_yield_every:
                        self._md_burst_run = 0
                        await asyncio.sleep(0)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error("MD Error", error=str(e))
        finally:
            monitor_task.cancel()
            watchdog_task.cancel()
            # LF-1: Cancel LOBEngine metrics worker to prevent resource leak
            if hasattr(self.lob, "stop"):
                self.lob.stop()

    def _process_raw(self, raw: Any) -> None:
        """Normalize, update LOB/features, publish, and record a single raw message."""
        event: TickEvent | BidAskEvent | None = None
        try:
            norm_start_ns = time.perf_counter_ns()
            if isinstance(raw, dict):
                is_bid = "bid_price" in raw or "bid_volume" in raw or "ask_price" in raw
                is_tick = "close" in raw or "price" in raw
            else:
                is_bid = hasattr(raw, "bid_price") or hasattr(raw, "bid_volume") or hasattr(raw, "ask_price")
                is_tick = hasattr(raw, "close") or hasattr(raw, "price")

            normalized: TickEvent | BidAskEvent | tuple[Any, ...] | None = None
            if is_bid:
                normalized = self.normalizer.normalize_bidask(raw)
            elif is_tick:
                normalized = self.normalizer.normalize_tick(raw)
            if isinstance(normalized, (TickEvent, BidAskEvent)):
                event = normalized
                if self._norm_consecutive_failures >= self._NORM_FAILURE_ESCALATE and self._storm_guard is not None:
                    try:
                        self._storm_guard.report_norm_recovery()
                    except Exception as sg_exc:  # noqa: BLE001
                        logger.debug("storm_guard_norm_recovery_failed", error=str(sg_exc))
                self._norm_consecutive_failures = 0
                if isinstance(event, TickEvent):
                    if self._feed_events_tick_child is not None:
                        self._feed_events_tick_child.inc()
                elif self._feed_events_bidask_child is not None:
                    self._feed_events_bidask_child.inc()
            norm_duration = time.perf_counter_ns() - norm_start_ns
        except Exception as ne:
            logger.error("Normalization check failed", error=str(ne), raw_type=str(type(raw)))
            self._emit_trace("md_normalize_error", "", {"raw_type": str(type(raw)), "error": str(ne)})
            norm_duration = 0
            self._norm_consecutive_failures += 1
            if self.metrics_registry:
                self.metrics_registry.normalize_error_total.inc()
            if self._norm_consecutive_failures >= self._NORM_FAILURE_ESCALATE and self._storm_guard is not None:
                try:
                    self._storm_guard.report_norm_failure(self._norm_consecutive_failures)
                except Exception as sg_exc:  # noqa: BLE001
                    logger.debug("storm_guard_norm_escalation_failed", error=str(sg_exc))

        if not event:
            return

        self._log_first_event(event)
        self._update_symbol_tick_inline(event)

        trace_id = self._build_trace_id(event)
        self._md_latency_counter += 1
        if norm_duration and self.latency and self._md_latency_counter % self._md_latency_sample_every == 0:
            self.latency.record(
                "normalize",
                norm_duration,
                trace_id=trace_id,
                symbol=getattr(event, "symbol", ""),
            )
        if self.log_normalized:
            self._normalized_log_counter += 1
            if self._normalized_log_counter % self.log_normalized_every == 0:
                logger.info("MD Normalized", type=str(type(event)), symbol=event.symbol)

        try:
            lob_start_ns = time.perf_counter_ns()
            stats = self.lob.process_event(event)
            lob_only_duration = time.perf_counter_ns() - lob_start_ns
            feature_update = self._maybe_update_features(event, stats)
            lob_duration = time.perf_counter_ns() - lob_start_ns
            if self.latency and self._md_latency_counter % self._md_latency_sample_every == 0:
                self.latency.record(
                    "lob_process",
                    lob_duration,
                    trace_id=trace_id,
                    symbol=getattr(event, "symbol", ""),
                )
                self.latency.record(
                    "lob_only",
                    lob_only_duration,
                    trace_id=trace_id,
                    symbol=getattr(event, "symbol", ""),
                )
            if self.metrics_registry and self._md_latency_counter % self._md_latency_sample_every == 0:
                try:
                    if self._lob_only_latency_metric_child is None and hasattr(
                        self.metrics_registry, "lob_only_latency_ns"
                    ):
                        self._lob_only_latency_metric_child = self.metrics_registry.lob_only_latency_ns
                    if self._lob_only_latency_metric_child is not None:
                        self._lob_only_latency_metric_child.observe(lob_only_duration)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("lob_only_latency_observe_failed", error=str(exc))
            if getattr(self, "_trace_sampler", None) is not None:
                self._emit_trace(
                    "md_event",
                    trace_id,
                    {
                        "symbol": getattr(event, "symbol", ""),
                        "event_type": type(event).__name__,
                        "norm_ns": int(norm_duration or 0),
                        "lob_ns": int(lob_duration or 0),
                        "has_stats": bool(stats is not None),
                        "has_feature_update": bool(feature_update is not None),
                    },
                )
                if feature_update is not None:
                    self._emit_trace(
                        "feature_update",
                        trace_id,
                        {
                            "symbol": getattr(feature_update, "symbol", getattr(event, "symbol", "")),
                            "feature_set_id": getattr(feature_update, "feature_set_id", self._feature_set_id_cached),
                            "quality_flags": int(getattr(feature_update, "quality_flags", 0) or 0),
                            "changed_mask": int(getattr(feature_update, "changed_mask", 0) or 0),
                        },
                    )
            if self._record_direct and isinstance(event, (TickEvent, BidAskEvent)):
                self._record_direct_event(event)

            self._publish_events(event, stats, feature_update)
            self._publish_to_redis(event, stats)
        except Exception as exc:
            with self._shared_state_lock:
                self._process_raw_error_count += 1
            if self.metrics_registry:
                self.metrics_registry.process_raw_error_total.inc()
            logger.error(
                "process_raw_post_norm_error",
                symbol=event.symbol,
                error=str(exc),
                event_type=type(event).__name__,
                exc_info=True,
            )
            return

    # -- helpers for _process_raw -------------------------------------------

    def _log_first_event(self, event: TickEvent | BidAskEvent) -> None:
        if isinstance(event, TickEvent) and not self._first_tick_event:
            self._first_tick_event = True
            logger.info("First Tick event", symbol=event.symbol, price=event.price, volume=event.volume)
        elif isinstance(event, BidAskEvent) and not self._first_bidask_event:
            self._first_bidask_event = True
            bids_len = len(event.bids) if event.bids is not None else 0
            asks_len = len(event.asks) if event.asks is not None else 0
            logger.info(
                "First BidAsk event",
                symbol=event.symbol,
                snapshot=event.is_snapshot,
                bids_len=bids_len,
                asks_len=asks_len,
            )

    # Number of lifetime events a symbol must accumulate before it qualifies
    # as "ever active" and joins the latched ``_ever_active_symbols`` set.
    # 5 is chosen as a small but meaningful threshold:
    #   * Distinguishes a one-shot subscription-handshake print (which often
    #     fires once on subscribe and never again for chronically idle
    #     options/far-month futures) from a symbol that is genuinely
    #     trading.
    #   * Small enough that any liquid front-month future or ETF crosses it
    #     within milliseconds of the open, so the latched set populates
    #     quickly after startup and feed-gap monitoring becomes accurate.
    _ACTIVE_BASELINE_EVENT_COUNT: int = 5

    def _update_symbol_tick_inline(self, event: TickEvent | BidAskEvent) -> None:
        symbol = getattr(event, "symbol", None)
        if not symbol:
            return
        # Track lifetime event count only until the symbol joins the
        # latched ``_ever_active_symbols`` set.  After latch the counter
        # is reclaimed and subsequent events skip the counter ops
        # entirely — this keeps the hot path Allocator-Law-compliant
        # (no fresh ``int`` object allocated per event for symbols that
        # have already qualified).
        if symbol not in self._ever_active_symbols:
            # Pre-latch only: the count is a read-modify-write, so two workers delivering the same
            # symbol would lose an increment. Re-check under the lock: another worker may have
            # latched the symbol while this one waited.
            with self._shared_state_lock:
                if symbol not in self._ever_active_symbols:
                    count = self._event_counts.get(symbol, 0) + 1
                    if count >= self._ACTIVE_BASELINE_EVENT_COUNT:
                        self._ever_active_symbols.add(symbol)
                        self._event_counts.pop(symbol, None)
                    else:
                        self._event_counts[symbol] = count
        if self._symbol_tick_inline:
            self._symbol_last_tick[symbol] = time.monotonic()
        else:
            self._anchor_task(self._update_symbol_tick(symbol))

    @staticmethod
    def _build_trace_id(event: TickEvent | BidAskEvent) -> str:
        meta = getattr(event, "meta", None)
        if meta is not None:
            seq = getattr(meta, "seq", None)
            topic = getattr(meta, "topic", "event")
            if seq is not None:
                return f"{topic}:{seq}"
        return ""

    def _publish_events(
        self,
        event: TickEvent | BidAskEvent,
        stats: object | None,
        feature_update: FeatureUpdateEvent | None,
    ) -> None:
        if self.publish_full_events:
            if stats and feature_update:
                self._publish_many_nowait((event, stats, feature_update))
            elif stats:
                self._publish_many_nowait((event, stats))
            elif feature_update:
                self._publish_many_nowait((event, feature_update))
            else:
                self._publish_nowait(event)
        elif stats and feature_update:
            self._publish_many_nowait((stats, feature_update))
        elif stats:
            self._publish_many_nowait((stats,))
        elif feature_update:
            self._publish_many_nowait((feature_update,))

    # -- connect sequence ----------------------------------------------------

    def _propagate_alias_map(self, *, trigger: str = "connect", force_hooks: bool = False) -> int:
        """Propagate alias_to_actual from broker client to SymbolMetadata and
        fire post-connect hooks (strategy/risk re-resolution).

        Idempotent: safe to call repeatedly. Each call picks up any new entries
        added to ``client.alias_to_actual`` since the last propagation so that
        late subscriptions (Bug 12: background retry thread) refresh strategy
        symbols instead of being orphaned.

        ``force_hooks`` runs the hook chain regardless of whether the alias map
        changed; the connect sequence sets it once subscriptions are in place so
        every connect gets at least one hook pass.

        Returns the size of the alias map after propagation.
        """
        alias_map = getattr(self.client, "alias_to_actual", None) or {}
        prev_size = 0
        if self.symbol_metadata is not None:
            prev_size = len(getattr(self.symbol_metadata, "alias_to_actual", {}) or {})
            if alias_map:
                self.symbol_metadata.set_alias_map(alias_map)
        new_size = len(getattr(self.symbol_metadata, "alias_to_actual", {}) or {}) if self.symbol_metadata else 0
        if alias_map and new_size != prev_size:
            logger.info(
                "symbol_aliases_propagated",
                count=len(alias_map),
                aliases=dict(alias_map),
                trigger=trigger,
            )
        if force_hooks or new_size != prev_size:
            # Hooks (e.g. StrategyRunner.resolve_symbol_aliases) must re-run
            # whenever new aliases appear so strategy.symbols is re-resolved.
            #
            # ``force_hooks`` exists because keying the whole chain on an alias
            # *size change* silently disabled it: a symbol universe carrying no
            # R1/R2/C0/C1 aliases leaves the map permanently empty, so
            # ``new_size == prev_size == 0`` on every connect and no hook ever
            # ran. The contract-family populator — the thing that keeps
            # ``strategy.symbols`` on the front month across rollovers — is one
            # of those hooks, so strategies stayed pinned to whatever expiry the
            # config file happened to name when it was written.
            ran = 0
            for hook in self._post_connect_hooks:
                try:
                    hook()
                    ran += 1
                except Exception as exc:
                    logger.warning("post_connect_hook_failed", hook=str(hook), error=str(exc))
            logger.info(
                "post_connect_hooks_ran",
                trigger=trigger,
                forced=force_hooks,
                succeeded=ran,
                registered=len(self._post_connect_hooks),
                alias_map_size=new_size,
            )
        # Observability gap closure (Bug 12): alias resolution coverage ratio.
        # configured = broker client's resolved alias map size (source of truth)
        # resolved   = entries actually landed in SymbolMetadata after propagation
        try:
            from hft_platform.observability.metrics import get_metrics

            _m = get_metrics()
            if _m is not None:
                configured = len(alias_map)
                _size_gauge = getattr(_m, "alias_map_size", None)
                if _size_gauge is not None:
                    # Unambiguous, alertable companion to the ratio: how many
                    # aliases the broker client actually resolved.
                    _size_gauge.set(configured)
                _gauge = getattr(_m, "alias_resolution_coverage_ratio", None)
                if _gauge is not None:
                    if configured <= 0:
                        # 0/0 is undefined, not "trivially fully covered".
                        # Reporting 1.0 here made the healthiest-looking number
                        # on the dashboard the direct evidence of an empty alias
                        # map — alert on ``alias_map_size`` instead.
                        _gauge.set(float("nan"))
                    else:
                        _gauge.set(min(1.0, new_size / configured))
        except Exception:
            pass
        return new_size

    def _resolve_aliases_eager(self) -> None:
        """Eagerly populate client.alias_to_actual via ContractsRuntime, before
        subscribe_basket races.

        Bug 12: on `docker compose restart` the subscribe loop can be
        short-circuited by callback-not-ready guards, pushing work to the
        background retry thread. Without pre-resolution the alias map stays
        empty until that retry, and no downstream propagation fires. Calling
        ContractsRuntime.resolve_symbol_aliases() here derives the mapping
        directly from contract.delivery_month, independent of subscribe timing.
        """
        runtime = getattr(self.client, "contracts_runtime", None) or getattr(self.client, "_contracts_runtime", None)
        if runtime is None:
            return
        try:
            resolved = runtime.resolve_symbol_aliases()
            if resolved:
                logger.info(
                    "alias_eager_resolve",
                    count=len(resolved),
                    aliases=dict(resolved),
                )
        except Exception as exc:
            logger.warning("alias_eager_resolve_failed", error=str(exc))

    def _run_connect_gates(self) -> None:
        """Run every registered safety gate. A refusal aborts the connect.

        Called *before* ``subscribe_basket`` on purpose. A gate whose job is to
        refuse a bad subscription has to run while refusing still prevents
        something: run after the subscribe call and the broker is already
        streaming the very contract the gate rejects, so the refusal changes
        nothing except the log. Every gate's inputs (the client's configured
        ``symbols`` list and its login-populated contract lookup) are ready as
        soon as login returns, so there is nothing to wait for.

        The raised exception is left to propagate into ``_connect_sequence``'s
        handler, which leaves the feed DISCONNECTED with no subscription — no
        data flows, so the existing feed-gap and SLO alerts fire on their own.
        The counter below is what names the *reason*, rather than leaving an
        operator to infer a deliberate refusal from a silent feed.
        """
        for gate in self._post_connect_gates:
            try:
                gate()
            except Exception as exc:
                gate_name = getattr(gate, "__name__", str(gate))
                logger.error(
                    "connect_gate_blocked",
                    gate=gate_name,
                    error_type=type(exc).__name__,
                    error=str(exc),
                )
                counter = getattr(self.metrics_registry, "feed_connect_gate_blocked_total", None)
                if counter is not None:
                    try:
                        counter.labels(gate=gate_name).inc()
                    except Exception as metric_exc:  # noqa: BLE001
                        logger.warning("connect_gate_metric_failed", error=str(metric_exc))
                raise

    async def _connect_sequence(self) -> None:
        try:
            self._set_state(FeedState.CONNECTING)
            login_ok = await self._call_client(self.client.login)
            if login_ok is not True:
                raise RuntimeError("broker login returned false")
            await self._call_client(self.client.validate_symbols)

            self._set_state(FeedState.SNAPSHOTTING)
            try:
                snapshots = await self._call_client(self.client.fetch_snapshots)
            except Exception as exc:
                logger.warning("Snapshot fetch failed; continuing", error=str(exc))
                snapshots = []

            for snap in snapshots:
                try:
                    normalize_fn = getattr(self.normalizer, "normalize_snapshot", None)
                    if normalize_fn is None:
                        logger.warning("Normalizer does not implement normalize_snapshot; skipping snapshot")
                        break
                    event = normalize_fn(snap)
                    if not event:
                        continue
                    stats = self.lob.process_event(event)
                    feature_update = self._maybe_update_features(event, stats)
                    self._publish_events(event, stats, feature_update)
                except Exception as exc:
                    logger.warning("Snapshot normalize failed; skipping", error=str(exc))

            # Bug 12 root-cause fix: eagerly resolve aliases BEFORE subscribe so
            # ``alias_to_actual`` is populated even when subscribe defers work
            # to the background retry thread.
            self._resolve_aliases_eager()
            self._propagate_alias_map(trigger="pre_subscribe")

            # Register a callback so late subscriptions (retry thread) re-fire
            # propagation and strategy re-resolution.
            try:
                self.client.on_alias_map_updated = lambda: self._propagate_alias_map(trigger="retry")
            except Exception:
                pass

            # Gates before subscribe: a refusal must stop the subscription from
            # happening at all, not annotate one already in flight.
            self._run_connect_gates()

            await self._call_client(self.client.subscribe_basket, self._on_shioaji_event)

            # Post-subscribe propagation picks up any aliases learned during the
            # inline subscribe loop; also idempotent if eager path already fired.
            # ``force_hooks`` guarantees one hook pass per connect even when the
            # alias map never changes (an alias-free symbol universe is the
            # normal case for a futures-only book, not an anomaly).
            self._propagate_alias_map(trigger="post_subscribe", force_hooks=True)

            self._set_state(FeedState.CONNECTED)

        except Exception as e:
            logger.error("Connect failed", error=str(e), error_type=type(e).__name__)
            self._set_state(FeedState.DISCONNECTED)

    # -- broker callback -----------------------------------------------------

    def _on_shioaji_event(self, *args: Any, **kwargs: Any) -> None:
        """Unified callback for Shioaji events.

        The tap sequence of this callback is taken from the direct tap when one runs here, else from the
        pending value a dispatcher worker set. It is carried through the raw queue to the normalizer,
        which runs later on the loop thread, so it is passed explicitly rather than read from a thread-local.
        """
        tap_seq = pending_tap_seq()
        ingress = getattr(self, "_hotpath_ingress", None)
        if ingress is not None:
            tap_seq = 0
            try:
                cb_tsc = self._hotpath_read_tsc()
                tap_seq = int(ingress(args, kwargs, cb_tsc) or 0)
            except Exception:
                if self._hotpath_fault is not None:
                    try:
                        self._hotpath_fault()
                    except Exception:
                        logger.exception("hotpath_direct_fault_latch_failed")
                logger.exception("hotpath_direct_ingress_failed")
        try:
            if not self._raw_first_seen:
                self._raw_first_seen = True
                logger.info(
                    "First quote callback",
                    args_types=[type(a).__name__ for a in args],
                    kwargs_keys=list(kwargs.keys()),
                )
            if self.log_raw:
                logger.debug("Callback hit", args_len=len(args))

            exchange, msg = try_fast_extract_callback_payload(*args, **kwargs)
            parse_result = "fast" if msg is not None else "fallback"

            if msg is None:
                if exchange is None and "exchange" in kwargs:
                    exchange = kwargs["exchange"]
                for arg in args:
                    candidate = unwrap_md(arg)
                    is_md = looks_like_md(candidate)
                    if exchange is None and not is_md and (hasattr(arg, "name") or isinstance(arg, str)):
                        exchange = arg
                    if is_md:
                        msg = candidate
                if msg is None:
                    if len(args) >= 2:
                        msg = unwrap_md(args[-1])
                    elif len(args) == 1:
                        msg = unwrap_md(args[0])
                if msg is not None:
                    msg = unwrap_md(msg)
                parse_result = "fallback" if msg is not None else "miss"

            if self.metrics_registry:
                self._md_callback_parse_counter += 1
                if self._md_callback_parse_counter % self._md_callback_parse_metrics_every == 0:
                    try:
                        if hasattr(self.metrics_registry, "market_data_callback_parse_total"):
                            child = self._md_callback_parse_metric_children.get(parse_result)
                            if child is None:
                                child = self.metrics_registry.market_data_callback_parse_total.labels(
                                    result=parse_result
                                )
                                self._md_callback_parse_metric_children[parse_result] = child
                            child.inc()
                    except Exception as exc:
                        logger.debug("operation_fallback", error=str(exc))
                        pass

            if not self.log_raw and msg is not None and not self._raw_first_parsed:
                self._raw_first_parsed = True
                logger.info(
                    "Quote callback parsed",
                    msg_type=type(msg).__name__,
                    msg_code=getattr(msg, "code", None),
                    exchange=str(exchange) if exchange is not None else None,
                    msg_fields=summarize_md(msg),
                )

            if hasattr(self, "loop"):
                if msg is not None:
                    shards = getattr(self, "_md_shards", None)
                    if isinstance(shards, ShardedMDPipeline):
                        shards.offer(msg, tap_seq)
                    else:
                        if tap_seq:
                            self.loop.call_soon_threadsafe(self._enqueue_raw, exchange, msg, tap_seq)
                        else:
                            self.loop.call_soon_threadsafe(self._enqueue_raw, exchange, msg)
                else:
                    if self._cb_drop_parse_miss:
                        self._cb_drop_parse_miss.inc()
                    if self.log_raw:
                        logger.warning(
                            "Could not parse msg from callback args",
                            args_types=[type(a).__name__ for a in args],
                        )
            else:
                if self._cb_drop_loop_missing:
                    self._cb_drop_loop_missing.inc()
                self._log_callback_error("Callback loop missing")

        except Exception as e:
            if self._cb_drop_callback_error:
                self._cb_drop_callback_error.inc()
            self._record_shioaji_crash_signature(str(e), context="md_callback")
            self._log_callback_error("shioaji_callback_error", error=str(e))

    def _log_callback_error(self, event: str, **fields: Any) -> None:
        """``logger.error`` from the broker-thread callback, at most once per interval per event (N80).

        Every dropped message is already counted (``md_callback_drop_total``) and crash-signature
        matched, so the log only has to say that it is happening and how much it skipped.
        """
        now = time.monotonic()
        with self._cb_log_lock:
            last = self._cb_log_last.get(event)
            if last is not None and now - last < _CALLBACK_LOG_INTERVAL_S:
                self._cb_log_suppressed[event] = self._cb_log_suppressed.get(event, 0) + 1
                return
            self._cb_log_last[event] = now
            suppressed = self._cb_log_suppressed.pop(event, 0)
        logger.error(event, suppressed_since_last=suppressed, **fields)

    # -- monitor loop -------------------------------------------------------

    async def _monitor_loop(self) -> None:
        while self.running:
            await asyncio.sleep(5.0)

            now = timebase.now_s()
            elapsed = now - self.metrics["start_ts"]
            count = self.metrics["count"]
            eps = count / elapsed if elapsed > 0 else 0

            self.metrics["count"] = 0
            self.metrics["start_ts"] = now

            raw_q = self.raw_queue.qsize()
            logger.info("Metrics", eps=round(eps, 2), raw_queue=raw_q, state=self.state)

            gap = time.monotonic() - self.last_event_mono
            await self._run_monitor_reconnect_checks(gap)

            if self.symbol_metadata.reload_if_changed():
                logger.info("Symbols config reloaded", count=len(self.symbol_metadata.meta))
                try:
                    await asyncio.to_thread(self.client.reload_symbols)
                except Exception as exc:
                    # Q3-fix (2026-04-27): symbol-reload failure used to be
                    # invisible (logger.error only, no metric, no alert).
                    # ``ShioajiClient._load_config`` now bumps the
                    # ``feed_symbol_config_reload_total{result}`` Counter at
                    # every exit branch, and AlertManager rule
                    # ``SymbolConfigReloadFailed`` pages on it. The optional
                    # ``_notification_dispatcher`` attribute (wired by
                    # ``services/bootstrap.py``) lets us also fan out a
                    # Telegram alert.
                    logger.error(
                        "Symbol reload failed",
                        error=str(exc),
                        severity="critical",
                    )
                    dispatcher = getattr(self, "_notification_dispatcher", None)
                    if dispatcher is not None and hasattr(dispatcher, "notify_symbol_reload_failed"):
                        try:
                            symbols = getattr(self.client, "symbols", None) or []
                            limit = int(
                                getattr(self.client, "MAX_SUBSCRIPTIONS_PER_CLIENT", 0)
                                or getattr(self.client, "MAX_SUBSCRIPTIONS", 0)
                            )
                            reason = "exceeds_limit" if "exceeds limit" in str(exc).lower() else "other"
                            await dispatcher.notify_symbol_reload_failed(
                                reason=reason,
                                count=len(symbols),
                                limit=limit,
                            )
                        except Exception as notify_exc:  # noqa: BLE001
                            logger.warning(
                                "symbol_reload_alert_dispatch_failed",
                                error=str(notify_exc),
                            )

    # -- symbol tick (legacy async path) ------------------------------------

    async def _update_symbol_tick(self, symbol: str) -> None:
        self._symbol_last_tick[symbol] = time.monotonic()

    # -- bus publish helpers -------------------------------------------------

    async def _publish(self, event: Any) -> None:
        publish_fn = getattr(self.bus, "publish", None)
        if not publish_fn:
            return
        result = publish_fn(event)
        if asyncio.iscoroutine(result):
            await result

    def _publish_nowait(self, event: Any) -> None:
        fn = self._bus_publish_nowait
        if fn is not None:
            fn(event)
            return
        self._anchor_task(self._publish(event))

    def _publish_many_nowait(self, events: list[Any] | tuple[Any, ...]) -> None:
        fn = self._bus_publish_many_nowait
        if fn is not None:
            fn(events)
            return
        for event in events:
            self._publish_nowait(event)

    def _emit_trace(self, stage: str, trace_id: str, payload: dict[str, Any]) -> None:
        sampler = getattr(self, "_trace_sampler", None)
        if sampler is None:
            return
        try:
            sampler.emit(stage=stage, trace_id=str(trace_id or ""), payload=payload)
        except Exception as exc:
            logger.debug("operation_fallback", error=str(exc))
            return

    def _record_shioaji_crash_signature(self, text: str | None, *, context: str) -> None:
        if not self.metrics_registry or not hasattr(self.metrics_registry, "shioaji_crash_signature_total"):
            return
        signature = detect_crash_signature(text)
        if not signature:
            return
        try:
            self.metrics_registry.shioaji_crash_signature_total.labels(signature=signature, context=context).inc()
        except Exception as exc:
            logger.debug("operation_fallback", error=str(exc))
            return

    def _maybe_update_features(
        self,
        event: TickEvent | BidAskEvent,
        stats: object | None,
    ) -> FeatureUpdateEvent | None:
        if self.feature_engine is None:
            return None
        # D2-C1: Forward classified tick data BEFORE stats check (stats=None for ticks)
        if isinstance(event, TickEvent) and event.trade_direction != 0:
            self.feature_engine.on_tick(
                event.symbol,
                event.price,
                event.volume,
                event.trade_direction,
                event.trade_confidence,
            )
        if stats is None or not isinstance(stats, (LOBStatsEvent, tuple)):
            return None
        meta = event.meta
        local_ts_ns = int(getattr(meta, "local_ts", 0) or 0) if meta is not None else 0
        start_ns = time.perf_counter_ns()
        try:
            process_fn = self._fe_process_lob_update
            if process_fn is not None:
                feature_update = process_fn(event, stats, local_ts_ns=local_ts_ns)
            else:
                feature_update = self.feature_engine.process_lob_stats(
                    cast(LOBStatsEvent, stats), local_ts_ns=local_ts_ns
                )
            self._maybe_run_feature_shadow_parity(event, stats, local_ts_ns, feature_update)
            self._feature_latency_counter += 1
            self._feature_metrics_counter += 1
            if self.metrics_registry:
                if self._md_latency_counter % self._md_latency_sample_every == 0:
                    try:
                        if self._feature_latency_metric_child is None and hasattr(
                            self.metrics_registry, "feature_plane_latency_ns"
                        ):
                            self._feature_latency_metric_child = self.metrics_registry.feature_plane_latency_ns
                        if self._feature_latency_metric_child is not None:
                            self._feature_latency_metric_child.observe(time.perf_counter_ns() - start_ns)
                    except Exception as exc:
                        logger.debug("operation_fallback", error=str(exc))
                        pass
                if self._feature_metrics_counter % self._feature_metrics_sample_every == 0:
                    try:
                        if feature_update is not None:
                            feature_set_id = str(getattr(feature_update, "feature_set_id", self._feature_set_id_cached))
                            self._feature_set_id_cached = feature_set_id
                            result = "emitted"
                            qflags = int(getattr(feature_update, "quality_flags", 0) or 0)
                        else:
                            feature_set_id = self._feature_set_id_cached
                            result = "updated"
                            state_view = None
                            qflags = 0
                            try:
                                if hasattr(self.feature_engine, "get_feature_view"):
                                    state_view = self.feature_engine.get_feature_view(getattr(event, "symbol", ""))
                            except Exception as exc:
                                logger.debug("operation_fallback", error=str(exc))
                                state_view = None
                            if isinstance(state_view, dict):
                                qflags = int(state_view.get("quality_flags", 0) or 0)
                        if hasattr(self.metrics_registry, "feature_plane_updates_total"):
                            key = (result, feature_set_id)
                            child = self._feature_update_metric_children.get(key)
                            if child is None:
                                child = self.metrics_registry.feature_plane_updates_total.labels(
                                    result=result,
                                    feature_set=feature_set_id,
                                )
                                self._feature_update_metric_children[key] = child
                            child.inc()
                        if qflags and hasattr(self.metrics_registry, "feature_quality_flags_total"):
                            for bit, label in _FEATURE_QUALITY_FLAG_LABELS:
                                if qflags & bit:
                                    qchild = self._feature_quality_flag_metric_children.get(label)
                                    if qchild is None:
                                        qchild = self.metrics_registry.feature_quality_flags_total.labels(flag=label)
                                        self._feature_quality_flag_metric_children[label] = qchild
                                    qchild.inc()
                    except Exception as exc:
                        logger.debug("operation_fallback", error=str(exc))
                        pass
            if self._feature_consecutive_failures > 0:
                self._feature_consecutive_failures = 0
                if self._storm_guard is not None:
                    try:
                        self._storm_guard.report_feature_recovery()
                    except Exception as sg_exc:
                        logger.debug("storm_guard_feature_recovery_failed", error=str(sg_exc))
            return feature_update
        except Exception as exc:
            self._emit_trace(
                "feature_update_error",
                "",
                {"symbol": getattr(event, "symbol", ""), "reason": str(exc)},
            )
            self._feature_metrics_counter += 1
            # Error counter is always incremented — errors are rare and must never
            # be under-counted due to sampling.  Success metrics stay sampled for
            # performance (high-frequency, cheap to lose occasional sample).
            if self.metrics_registry:
                try:
                    if hasattr(self.metrics_registry, "feature_plane_updates_total"):
                        key = ("error", self._feature_set_id_cached)
                        child = self._feature_update_metric_children.get(key)
                        if child is None:
                            child = self.metrics_registry.feature_plane_updates_total.labels(
                                result="error",
                                feature_set=self._feature_set_id_cached,
                            )
                            self._feature_update_metric_children[key] = child
                        child.inc()
                except Exception as metric_exc:
                    logger.debug("operation_fallback", error=str(metric_exc))
                    pass
            self._feature_consecutive_failures += 1
            if self._feature_consecutive_failures >= self._FEATURE_FAILURE_ESCALATE:
                logger.error(
                    "feature_engine_update_failed",
                    reason=str(exc),
                    consecutive_failures=self._feature_consecutive_failures,
                )
                if self._storm_guard is not None:
                    try:
                        self._storm_guard.report_feature_failure(self._feature_consecutive_failures)
                    except Exception as sg_exc:
                        logger.debug("storm_guard_feature_escalation_failed", error=str(sg_exc))
            else:
                logger.warning("feature_engine_update_failed", reason=str(exc))
            return None

    def _maybe_run_feature_shadow_parity(
        self,
        event: TickEvent | BidAskEvent,
        stats: object,
        local_ts_ns: int,
        primary_update: FeatureUpdateEvent | None,
    ) -> None:
        shadow = self._feature_shadow_engine
        if shadow is None:
            return
        self._feature_shadow_counter += 1
        compare_now = self._feature_shadow_counter % self._feature_shadow_sample_every == 0
        try:
            process_lob_update = getattr(shadow, "process_lob_update", None)
            if callable(process_lob_update):
                shadow_update = process_lob_update(event, stats, local_ts_ns=local_ts_ns)
            else:
                shadow_update = shadow.process_lob_stats(cast(LOBStatsEvent, stats), local_ts_ns=local_ts_ns)
        except Exception as exc:
            logger.warning("feature_shadow_engine_update_failed", reason=str(exc))
            self._emit_feature_shadow_check_metric("skipped")
            return

        if not compare_now:
            return
        self._emit_feature_shadow_check_metric("checked")
        primary_feature_set = str(getattr(primary_update, "feature_set_id", self._feature_set_id_cached))
        primary_values = None
        primary_ids = None
        if primary_update is not None:
            primary_values = tuple(primary_update.values)
            primary_ids = tuple(primary_update.feature_ids)
        else:
            try:
                view = (
                    self.feature_engine.get_feature_view(getattr(event, "symbol", "")) if self.feature_engine else None
                )
            except Exception as exc:
                logger.debug("operation_fallback", error=str(exc))
                view = None
            if isinstance(view, dict):
                primary_values = tuple(view.get("values", ()))
                primary_ids = tuple(view.get("feature_ids", ()))
                primary_feature_set = str(view.get("feature_set_id", primary_feature_set))

        shadow_values = None
        shadow_ids = None
        if shadow_update is not None:
            shadow_values = tuple(shadow_update.values)
            shadow_ids = tuple(shadow_update.feature_ids)
        else:
            try:
                sview = shadow.get_feature_view(getattr(event, "symbol", ""))
            except Exception as exc:
                logger.debug("operation_fallback", error=str(exc))
                sview = None
            if isinstance(sview, dict):
                shadow_values = tuple(sview.get("values", ()))
                shadow_ids = tuple(sview.get("feature_ids", ()))

        if primary_values is None or shadow_values is None or primary_ids is None or shadow_ids is None:
            return
        if primary_ids != shadow_ids or len(primary_values) != len(shadow_values):
            for fid in primary_ids:
                self._emit_feature_shadow_mismatch_metric(primary_feature_set, str(fid))
            return
        mismatched: list[str] = []
        tol = float(self._feature_shadow_abs_tolerance)
        for fid, pv, sv in zip(primary_ids, primary_values, shadow_values):
            if isinstance(pv, float) or isinstance(sv, float):
                if abs(float(pv) - float(sv)) > tol:
                    mismatched.append(str(fid))
            else:
                if int(pv) != int(sv):
                    mismatched.append(str(fid))
        if mismatched:
            self._feature_shadow_mismatch_counter += 1
            for fid in mismatched:
                self._emit_feature_shadow_mismatch_metric(primary_feature_set, fid)
            self._emit_trace(
                "feature_shadow_mismatch",
                "",
                {
                    "symbol": getattr(event, "symbol", ""),
                    "feature_set_id": primary_feature_set,
                    "mismatch_count": len(mismatched),
                    "mismatched_features": mismatched[:16],
                },
            )
            if self._feature_shadow_mismatch_counter % self._feature_shadow_warn_every == 1:
                logger.warning(
                    "feature_shadow_parity_mismatch",
                    symbol=getattr(event, "symbol", ""),
                    feature_set=primary_feature_set,
                    mismatch_count=len(mismatched),
                    mismatched_features=mismatched[:8],
                )

    def _emit_feature_shadow_check_metric(self, result: str) -> None:
        if not self.metrics_registry or not hasattr(self.metrics_registry, "feature_shadow_parity_checks_total"):
            return
        feature_set_id = self._feature_set_id_cached
        key = (feature_set_id, str(result))
        try:
            child = self._feature_shadow_checks_metric_children.get(key)
            if child is None:
                child = self.metrics_registry.feature_shadow_parity_checks_total.labels(
                    feature_set=feature_set_id,
                    result=str(result),
                )
                self._feature_shadow_checks_metric_children[key] = child
            child.inc()
        except Exception as exc:
            logger.debug("operation_fallback", error=str(exc))
            pass

    def _emit_feature_shadow_mismatch_metric(self, feature_set_id: str, feature_id: str) -> None:
        if not self.metrics_registry or not hasattr(self.metrics_registry, "feature_shadow_parity_mismatch_total"):
            return
        key = (str(feature_set_id), str(feature_id))
        try:
            child = self._feature_shadow_mismatch_metric_children.get(key)
            if child is None:
                child = self.metrics_registry.feature_shadow_parity_mismatch_total.labels(
                    feature_set=str(feature_set_id),
                    feature_id=str(feature_id),
                )
                self._feature_shadow_mismatch_metric_children[key] = child
            child.inc()
        except Exception as exc:
            logger.debug("operation_fallback", error=str(exc))
            pass

    def _md_wal_fallback_write(self, topic: str, payload: Any) -> None:
        """Rate-limited WAL fallback when recorder queue is full.

        Writes 1-in-N events to WAL to preserve time-series continuity without
        overwhelming WAL disk during sustained queue pressure.
        """
        if self._wal_writer is None:
            return
        self._wal_fallback_count += 1
        if self._wal_fallback_count % self._wal_fallback_sample_rate != 0:
            return
        try:
            fut = asyncio.ensure_future(self._wal_writer.write(topic, [payload]))
            # CF-5: Track the future so disk errors are logged, not silently swallowed.
            fut.add_done_callback(self._on_wal_fallback_done)
            if self.metrics_registry:
                _metric = getattr(self.metrics_registry, "recorder_md_wal_fallback_total", None)
                if _metric is not None:
                    _metric.inc()
        except Exception as exc:
            logger.warning("md_wal_fallback_failed", error=str(exc), topic=topic)

    @staticmethod
    def _on_wal_fallback_done(fut: "asyncio.Future[None]") -> None:
        """CF-5: Log WAL fallback write errors instead of silently swallowing."""
        exc = fut.exception()
        if exc is not None:
            logger.warning("md_wal_fallback_write_error", error=str(exc), exc_type=type(exc).__name__)

    def _record_direct_event(self, event: TickEvent | BidAskEvent) -> None:
        if self.recorder_queue is None:
            return

        # EC-3: Skip recording entirely in degraded mode
        if self._record_degraded:
            now = time.monotonic()
            if now - self._record_degrade_last_check >= self._record_degrade_check_s:
                self._record_degrade_last_check = now
                qsize = self.recorder_queue.qsize()
                maxsize = getattr(self.recorder_queue, "maxsize", 0) or 0
                if maxsize > 0 and qsize < maxsize * 0.5:
                    logger.info(
                        "Recorder queue recovered, exiting degraded mode",
                        drops_during_degraded=self._record_degraded_drops,
                        degraded_duration_s=round(now - self._record_degraded_since, 1),
                    )
                    self._record_degraded = False
                    self._record_degraded_drops = 0
                    self._recorder_dropped_count = 0
                    if self._recorder_degraded_gauge:
                        self._recorder_degraded_gauge.set(0)
                else:
                    self._record_degraded_drops += 1
                    return
            else:
                self._record_degraded_drops += 1
                return

        try:
            map_fn = self._map_event_to_record
            if map_fn is None:
                from hft_platform.recorder.mapper import map_event_to_record

                self._map_event_to_record = map_event_to_record
                map_fn = map_event_to_record
            mapped = map_fn(event, self.symbol_metadata, self.normalizer.price_codec)
        except Exception as exc:
            logger.warning("Direct record mapping failed", error=str(exc), event_type=type(event).__name__)
            return
        if not mapped:
            return
        topic, payload = mapped
        if self._record_drop_on_full:
            try:
                self.recorder_queue.put_nowait({"topic": topic, "data": payload})
            except asyncio.QueueFull:
                self._recorder_dropped_count += 1
                if self.metrics_registry:
                    self.metrics_registry.recorder_direct_drops_total.inc()
                self._md_wal_fallback_write(topic, payload)
                if self._recorder_dropped_count >= self._record_degrade_threshold and not self._record_degraded:
                    self._record_degraded = True
                    self._record_degraded_since = time.monotonic()
                    self._record_degrade_last_check = self._record_degraded_since
                    self._record_degraded_drops = 0
                    if self._recorder_degraded_gauge:
                        self._recorder_degraded_gauge.set(1)
                    if self._recorder_degraded_counter:
                        self._recorder_degraded_counter.inc()
                    logger.warning(
                        "Recorder queue overflow: entering degraded mode",
                        consecutive_drops=self._recorder_dropped_count,
                        threshold=self._record_degrade_threshold,
                    )
        else:
            if self._record_pending_puts >= self._record_pending_puts_max:
                self._recorder_dropped_count += 1
                if self.metrics_registry:
                    self.metrics_registry.recorder_direct_drops_total.inc()
                return
            self._record_pending_puts += 1
            self._anchor_task(self._record_put_with_tracking(topic, payload))

    async def _record_put_with_tracking(self, topic: str, payload: Any) -> None:
        """Await recorder queue put with pending counter tracking."""
        queue = self.recorder_queue
        if queue is None:
            self._record_pending_puts -= 1
            return
        try:
            await queue.put({"topic": topic, "data": payload})
        finally:
            self._record_pending_puts -= 1

    def _enqueue_raw(self, exchange: Any, msg: Any, tap_seq: int = 0) -> None:
        """Enqueue raw quote messages with backpressure handling.

        A positive tap_seq makes the item a 3-tuple so the consumer can set it pending for the normalizer.
        """
        try:
            item = (exchange, msg, tap_seq) if tap_seq else (exchange, msg)
            self.raw_queue.put_nowait(item)
            self._raw_consecutive_drops = 0
        except asyncio.QueueFull:
            self._raw_dropped_count += 1
            self._raw_consecutive_drops += 1
            self._escalate_raw_drop()

    def _escalate_raw_drop(self, n: int = 1) -> None:
        """Metric, log, leaky-bucket window and StormGuard escalation for ``n`` raw drops (loop thread)."""
        if self.metrics_registry:
            if n == 1:
                self.metrics_registry.raw_queue_dropped_total.inc()
            else:
                self.metrics_registry.raw_queue_dropped_total.inc(n)
        # Log on every 100th drop (1, 101, ...); a batch of n logs if it crossed one.
        if (self._raw_dropped_count - 1) // 100 != (self._raw_dropped_count - 1 - n) // 100:
            logger.warning(
                "raw_queue full, dropping tick",
                dropped=self._raw_dropped_count,
                consecutive_drops=self._raw_consecutive_drops,
                queue_size=self._raw_queue_size,
            )
        # Sliding window drop rate (leaky bucket): catches intermittent bursts
        # that reset _raw_consecutive_drops.  O(1) time/memory, no allocations.
        now_ns = timebase.now_ns()
        if self._raw_drop_window_last_ns > 0:
            dt_s = (now_ns - self._raw_drop_window_last_ns) / 1_000_000_000.0
            decay = math.exp(-dt_s / self._raw_drop_window_s) if dt_s < self._raw_drop_window_s * 5 else 0.0
            self._raw_drop_window_count = self._raw_drop_window_count * decay + float(n)
        else:
            self._raw_drop_window_count = float(n)
        self._raw_drop_window_last_ns = now_ns

        # Escalate to StormGuard on sustained drops
        sg = self._storm_guard
        if sg is not None:
            if self._raw_consecutive_drops >= self._raw_drop_halt_threshold:
                try:
                    sg.trigger_halt(f"raw_queue_sustained_drops: {self._raw_consecutive_drops} consecutive")
                except Exception:  # noqa: BLE001
                    pass
            elif self._raw_consecutive_drops >= self._raw_drop_degrade_threshold:
                try:
                    sg.trigger_storm(f"raw_queue_drops: {self._raw_consecutive_drops} consecutive")
                except Exception:  # noqa: BLE001
                    pass
            elif self._raw_drop_window_count >= self._raw_drop_window_threshold:
                try:
                    msg = (
                        f"raw_queue_drop_window: {self._raw_drop_window_count:.0f}"
                        f" drops in {self._raw_drop_window_s}s window"
                    )
                    sg.trigger_storm(msg)
                except Exception:  # noqa: BLE001
                    pass
        # Signal FeatureEngine that data gaps occurred so downstream
        # quality_flags include GAP (strategies can detect missing data).
        fe = self.feature_engine
        if fe is not None and self._raw_consecutive_drops >= self._raw_drop_degrade_threshold:
            try:
                fe.mark_gap_all()
            except Exception:  # noqa: BLE001
                pass

    def _set_state(self, new_state: FeedState) -> None:
        if self.state != new_state:
            logger.info("State change", old=self.state, new=new_state)
            self.state = new_state

    async def _attempt_resubscribe(self, gap: float, reason: str = "heartbeat_gap") -> None:
        if not self._within_reconnect_window():
            return
        now = timebase.now_s()
        if now - self._last_resubscribe_ts < self.resubscribe_cooldown_s:
            return
        if self.metrics_registry:
            if reason == "heartbeat_gap":
                if self._feed_reconnect_gap_metric_child is None:
                    self._feed_reconnect_gap_metric_child = self.metrics_registry.feed_reconnect_total.labels(
                        result="gap"
                    )
                gap_metric_child = self._feed_reconnect_gap_metric_child
                if gap_metric_child is not None:
                    gap_metric_child.inc()
            elif reason == "symbol_gap":
                self.metrics_registry.feed_reconnect_total.labels(result="symbol_gap").inc()
        self._last_resubscribe_ts = now
        ok = await asyncio.to_thread(self.client.resubscribe)
        if ok:
            self._resubscribe_attempts = 0
        else:
            self._resubscribe_attempts += 1
        logger.info("Resubscribe attempt", gap=gap, reason=reason, ok=ok, attempts=self._resubscribe_attempts)

    async def _request_reconnect(self, gap: float, reason: str | None = None) -> None:
        if self._within_reconnect_window():
            await self._trigger_reconnect(gap, reason=reason)
            return
        self._mark_pending_reconnect(gap, reason=reason)

    async def _trigger_reconnect(self, gap: float, reason: str | None = None) -> bool:
        now = timebase.now_s()
        if now - self._last_reconnect_ts < self.reconnect_cooldown_s:
            return False
        if not self._within_reconnect_window():
            return False
        self._last_reconnect_ts = now
        reason_label = reason or "heartbeat_gap"
        logger.warning("Triggering reconnect", gap=gap, reason=reason_label)
        self._set_state(FeedState.RECOVERING)
        force_login = reason_label == "session_rollover"
        try:
            ok = await asyncio.wait_for(
                asyncio.to_thread(self.client.reconnect, f"{reason_label} {gap:.1f}s", force_login),
                timeout=max(0.1, float(self.reconnect_timeout_s)),
            )
        except TimeoutError:
            logger.error("Reconnect timed out", reason=reason_label, timeout_s=self.reconnect_timeout_s)
            if self.metrics_registry and hasattr(self.metrics_registry, "feed_reconnect_timeout_total"):
                self.metrics_registry.feed_reconnect_timeout_total.labels(reason=reason_label).inc()
            self._set_state(FeedState.DISCONNECTED)
            return False
        except Exception as exc:
            logger.error("Reconnect raised exception", reason=reason_label, error=str(exc))
            if self.metrics_registry and hasattr(self.metrics_registry, "feed_reconnect_exception_total"):
                from hft_platform.observability.metrics import cap_exception_type  # noqa: PLC0415

                self.metrics_registry.feed_reconnect_exception_total.labels(
                    reason=reason_label,
                    exception_type=cap_exception_type(exc),
                ).inc()
            self._set_state(FeedState.DISCONNECTED)
            return False
        if isinstance(getattr(self, "_md_shards", None), ShardedMDPipeline):
            # P3: workers own LOB/feature state; the reset is queued on each owning worker, ordered
            # with its events. If it cannot be applied the books are stale: do not report CONNECTED.
            if not self._md_shards_reconnect_reset(drain_inputs=ok):
                logger.error("md_shard_reconnect_reset_failed", reason=reason_label)
                ok = False
        # Per-facade LOB/Feature reset via deferred _pending_warmup_reset.
        elif hasattr(self.client, "_apply_pending_resets"):
            self.client._apply_pending_resets()
        else:
            # Single-client mode: global reset on event loop (thread-safe).
            if self.lob is not None and hasattr(self.lob, "reset_books"):
                self.lob.reset_books()
            fe = getattr(self, "feature_engine", None)
            if fe is not None and hasattr(fe, "reset_all"):
                fe.reset_all()
        if ok:
            # Drain stale pre-reconnect messages from raw_queue to prevent
            # contaminating the freshly reset LOB/Feature state (DATA-010).
            _drained_stale = 0
            while not self.raw_queue.empty():
                try:
                    self.raw_queue.get_nowait()
                    self.raw_queue.task_done()
                    _drained_stale += 1
                except asyncio.QueueEmpty:
                    break
            if _drained_stale > 0:
                logger.info("Drained stale raw_queue after reconnect", count=_drained_stale)

            self._set_state(FeedState.CONNECTED)
            self.last_event_ts = timebase.now_s()
            self.last_event_mono = time.monotonic()
            self._resubscribe_attempts = 0
            # Clear stale per-symbol timestamps so symbols that fail to
            # re-subscribe don't permanently inflate feed gap metrics.
            # Also reset the lifetime event counters and the latched
            # ever-active set so a fresh post-reconnect cold-start window
            # is observed before treating silence as a real feed signal.
            self._symbol_last_tick = {}
            self._event_counts = {}
            self._ever_active_symbols = set()
            # Fire post-reconnect callbacks (e.g. invalidate stale live orders)
            for cb in getattr(self, "_on_reconnect_callbacks", []):
                try:
                    result = cb(reason_label)
                    if asyncio.iscoroutine(result):
                        await result
                except Exception as cb_exc:
                    logger.warning("on_reconnect_callback_error", error=str(cb_exc))
        else:
            self._set_state(FeedState.DISCONNECTED)
        return ok

    def _should_rollover_reconnect(self) -> bool:
        now_dt = dt.datetime.fromtimestamp(timebase.now_s(), tz=self._reconnect_tzinfo)
        last_event_dt = dt.datetime.fromtimestamp(self.last_event_ts, tz=self._reconnect_tzinfo)
        if last_event_dt.date() == now_dt.date():
            return False
        if self._last_rollover_seen_date == now_dt.date():
            return False
        self._last_rollover_seen_date = now_dt.date()
        return True

    # ``_within_reconnect_window`` intentionally lives only in
    # ``MarketDataReconnectMixin`` (``_md_reconnect.py``). A byte-equivalent copy
    # used to shadow it here; a duplicate is where a fix goes to be silently
    # ignored, so the mixin is now the single implementation.

    def _mark_pending_reconnect(self, gap: float, reason: str | None = None) -> None:
        reason_label = reason or "heartbeat_gap"
        if self._pending_reconnect_reason != reason_label:
            logger.warning("Reconnect pending (outside window)", gap=gap, reason=reason_label)
        self._pending_reconnect_reason = reason_label
        self._pending_reconnect_gap = gap
        if self._pending_reconnect_since is None:
            self._pending_reconnect_since = timebase.now_s()

    async def _call_client(self, func, *args):
        if os.getenv("HFT_MD_SYNC_CONNECT") == "1":
            result = func(*args)
            # LF-3: If func returns a coroutine (e.g., AsyncMock), await it.
            if asyncio.iscoroutine(result):
                return await result
            return result
        if hasattr(func, "assert_called") or getattr(func, "_mock_name", None):
            result = func(*args)
            if asyncio.iscoroutine(result):
                return await result
            return result
        return await asyncio.to_thread(func, *args)

    # -- public API ----------------------------------------------------------

    # Option symbol prefixes excluded from feed-gap calculation.
    # These instruments are often illiquid (especially far-OTM contracts
    # during night sessions) and can go minutes without a tick, which
    # would falsely trigger StormGuard STORM if included.
    # The weekly TXO roots (TX1.., TXU..) are included; see ``_md_reconnect``.
    _FEED_GAP_EXCLUDE_PREFIXES: tuple[str, ...] = _WATCHDOG_EXCLUDE_PREFIXES

    # Product roots whose latched symbols decide the reduce-only feed gap
    # (``get_active_feed_gap_s``). Override: HFT_PLATFORM_REDUCE_ONLY_FEED_GAP_ROOTS.
    # 2026-10-30 20:20Z: EXFK6 had crossed the 5-event latch, then sat silent
    # 600 s at 04:10 Taipei while the feed carried ~3,500 events/min, and put the
    # whole platform in reduce-only. Over 2026-10-05..30 EXF alone went quiet
    # >= 300 s inside a session 9 times (3 of them >= 600 s); every such gap on
    # TXF/MXF/TMF, any month, hit all of them at once -- a real outage, which
    # these roots still see.
    _FEED_GAP_HEALTH_ROOTS_DEFAULT: tuple[str, ...] = ("TXF", "MXF", "TMF")

    @staticmethod
    def _is_futures_symbol(symbol: str) -> bool:
        """Return True if the symbol looks like a TAIFEX futures contract.

        TAIFEX futures codes start with alphabetic prefixes (TMF, TXF, MXF …).
        TWSE/OTC stock codes are purely numeric (e.g. 2330, 00878).
        """
        return len(symbol) > 0 and symbol[0].isalpha()

    def get_max_feed_gap_s(self) -> float:
        """Return the maximum feed gap across *futures* symbols only.

        Options (TXO, MXO, etc.) and equities (numeric codes) are excluded
        because they may not trade during night sessions, producing large
        gaps that would falsely trigger StormGuard or platform reduce-only.

        The raw per-symbol gaps are available via :meth:`get_feed_gaps_by_symbol`.
        """
        try:
            snapshot = dict(self._symbol_last_tick)
        except RuntimeError:
            return 0.0

        if not snapshot:
            return float(os.getenv("HFT_FEED_GAP_NO_DATA_S", "0.0"))

        now = time.monotonic()
        max_gap = 0.0
        core_count = 0
        for symbol, last_ts in snapshot.items():
            if any(symbol.startswith(p) for p in self._FEED_GAP_EXCLUDE_PREFIXES):
                continue
            # Exclude non-futures (stocks): they don't trade during night sessions
            if not self._is_futures_symbol(symbol):
                continue
            core_count += 1
            gap = now - last_ts
            if gap > max_gap:
                max_gap = gap

        if core_count == 0:
            # No futures symbols seen — fall back to global max
            return max(now - ts for ts in snapshot.values())
        return max_gap

    # Deprecated kwarg sentinel — the previous lookback-based design is
    # retained as a deprecated parameter for callers that still pass it,
    # but the value is ignored under the latched ever-active design.
    _ACTIVE_FEED_GAP_LOOKBACK_S_DEFAULT: float = 300.0

    def get_active_feed_gap_s(self, active_threshold_s: float | None = None) -> float:
        """Return the max feed gap across *latched ever-active* futures symbols.

        Latched-set semantics with **subscription-membership de-latch**
        (revises commit ``877f6766`` and the RC-2 v1 recency-window patch):

        * A symbol enters ``_ever_active_symbols`` once it has accumulated
          ``_ACTIVE_BASELINE_EVENT_COUNT`` (default 5) lifetime events.
        * Once latched, the symbol is monitored for the rest of the
          session — silence on a latched symbol is a candidate feed-gap
          signal, NOT structural illiquidity.
        * **Subscription-membership de-latch**: ``client.subscribed_codes``
          (a ``set[str]`` updated by ``contracts_runtime`` whenever the
          symbols.yaml manifest changes) is the canonical "should be
          active right now" set.  A latched symbol that is no longer
          present in ``subscribed_codes`` (typical case: contract
          expired and was discarded by the rollover routine in
          ``contracts_runtime.py``) is removed from
          ``_ever_active_symbols`` and no longer contributes to
          ``max_gap``.  The
          ``feed_gap_latched_silent_symbols_total{action="unsubscribed"}``
          counter is bumped per de-latch so operators can see *which*
          symbol structurally exited.

        Why this design (vs. RC-2 v1 recency-window):

        * RC-2 v1 (``HFT_FEED_GAP_LATCH_RECENCY_S=300``) silently dropped
          any latched symbol whose silence exceeded the recency window
          from ``max_gap``.  When other latched symbols were fresh, a
          single symbol going dark for 2000s never surfaced — exactly
          the partial-outage masking bug that ``877f6766`` originally
          tried (and failed) to address.
        * Subscription membership cleanly separates the two cases:
          - **Expired contract** (TMFI6 dropped from
            ``subscribed_codes`` by contract-rollover machinery) →
            de-latch, do not contribute to ``max_gap``.
          - **Partial outage** (TMFE6 still in ``subscribed_codes`` but
            silent for 2000s) → contributes its full silence age to
            ``max_gap``, which trips ``feed_gap_threshold_s`` (default
            600s) and surfaces the outage to PlatformDegrade.

        * When ``client.subscribed_codes`` is unavailable (test fixtures
          using ``MagicMock``, brokers without a subscription set, or
          pre-registry cold-start), every latched symbol contributes —
          equivalent to the legacy "all latched" behaviour.  This
          preserves the partial-outage signal in any environment that
          cannot answer the membership question authoritatively.

        * **Health roots**: only latched symbols under
          ``_feed_gap_health_roots`` (default TXF/MXF/TMF,
          ``HFT_PLATFORM_REDUCE_ONLY_FEED_GAP_ROOTS``) contribute.  A
          latched illiquid root (EXFK6, 2026-10-30) can sit silent past the
          threshold in a healthy feed; the liquid roots cannot, so their
          silence is the outage signal.

        Falls back to :meth:`get_max_feed_gap_s` when no latched
        health-root symbol is left after de-latching (legitimate cold start
        before any symbol has crossed the 5-event baseline, or every latched
        symbol just got de-subscribed) -- only while membership is unknown;
        with a subscription set the answer is ``0.0`` (see below).

        Args:
            active_threshold_s: deprecated; ignored.  Retained for
                backwards compatibility with callers from the
                lookback-based design.  The latched ever-active set
                replaces the upper-bound filter.
        """
        del active_threshold_s  # deprecated, intentionally unused
        try:
            snapshot = dict(self._symbol_last_tick)
            ever_active = frozenset(self._ever_active_symbols)
        except RuntimeError:
            return 0.0

        if not snapshot:
            return float(os.getenv("HFT_FEED_GAP_NO_DATA_S", "0.0"))

        # Resolve the authoritative subscription set.  We accept any
        # ``set``/``frozenset`` exposed via ``client.subscribed_codes``
        # (Shioaji + Fubon both expose this).  When the attribute is
        # missing or is not a real set (e.g. ``MagicMock`` test
        # fixtures), ``subscription_set`` stays ``None`` and we fall
        # back to "every latched symbol contributes" — which preserves
        # the partial-outage signal even when membership is unknown.
        #
        # Alias-resolved membership: ``subscribed_codes`` records
        # config-time codes, which for rollover aliases (e.g. "TMFR1",
        # "TXFR1") differ from the resolved month code that the broker
        # callback actually delivers (e.g. "TMFE6").  Quote callbacks
        # populate ``_ever_active_symbols`` with the resolved code, so
        # comparing the latched set directly against ``subscribed_codes``
        # would treat every alias-resolved future as "unsubscribed" and
        # de-latch it — silently masking partial outages on the very
        # contracts the platform is actively trading.  We therefore
        # union the alias map (``client.alias_to_actual`` →
        # config_code → resolved_code, populated by
        # ``ContractsRuntime.resolve_symbol_aliases()``) into the set
        # so resolved codes count as subscribed.  If the alias-map
        # read raises, we drop back to ``subscription_set = None`` and
        # let every latched symbol contribute (defense-in-depth: a
        # broken resolver must never silently de-latch every resolved
        # future and mask a partial outage).
        subscription_set: frozenset[str] | None = None
        client = getattr(self, "client", None)
        if client is not None:
            raw = getattr(client, "subscribed_codes", None)
            if isinstance(raw, (set, frozenset)):
                # Snapshot to a frozenset so concurrent rollover writes
                # cannot mutate the membership view mid-iteration.
                alias_codes = frozenset(raw)
                resolved: set[str] = set(alias_codes)
                try:
                    raw_alias_map = getattr(client, "alias_to_actual", None)
                    if isinstance(raw_alias_map, dict):
                        # Snapshot to avoid concurrent-mutation tearing
                        # while the rollover thread updates the map.
                        alias_snapshot = dict(raw_alias_map)
                        for cfg_code, actual_code in alias_snapshot.items():
                            # Only union when both sides are non-empty
                            # strings AND the alias is one we actually
                            # subscribed to, so we don't claim
                            # subscription to symbols we never asked for.
                            if (
                                isinstance(cfg_code, str)
                                and isinstance(actual_code, str)
                                and actual_code
                                and cfg_code in alias_codes
                            ):
                                resolved.add(actual_code)
                    subscription_set = frozenset(resolved)
                except Exception:
                    # Alias-resolver failure: leaving ``subscription_set``
                    # at ``None`` reuses the existing fix-rc2-v2 fallback
                    # (every latched symbol contributes to ``max_gap``).
                    # That is strictly safer than acting on an alias-only
                    # set, which would de-latch every alias-resolved
                    # future the moment the alias map is unreadable.
                    subscription_set = None

        latched_silent_counter = None
        if self.metrics_registry is not None:
            latched_silent_counter = getattr(
                self.metrics_registry,
                "feed_gap_latched_silent_symbols_total",
                None,
            )

        now = time.monotonic()
        max_active_gap = 0.0
        active_count = 0

        for symbol in ever_active:
            last_ts = snapshot.get(symbol)
            if last_ts is None:
                continue
            if any(symbol.startswith(p) for p in self._FEED_GAP_EXCLUDE_PREFIXES):
                continue
            if not self._is_futures_symbol(symbol):
                continue
            # Subscription-membership de-latch.  Only enforced when we
            # have a real subscription set to compare against; otherwise
            # we cannot tell "expired" from "outage" and must err on the
            # side of surfacing the outage (Defense-in-Depth: missing
            # signal must not silently mask a partial failure).
            if subscription_set is not None and symbol not in subscription_set:
                # Set discard is GIL-atomic in CPython, safe alongside
                # _update_symbol_tick_inline's add() on the producer
                # thread (we never tear the set).
                self._ever_active_symbols.discard(symbol)
                if latched_silent_counter is not None:
                    try:
                        capped = self.metrics_registry.cap_symbol(symbol)
                        latched_silent_counter.labels(symbol=capped, action="unsubscribed").inc()
                    except Exception:
                        pass
                continue
            # After the de-latch, so an expired contract of any root is still
            # pruned from the latched set.
            if not symbol.startswith(self._feed_gap_health_roots):
                continue
            age_s = now - last_ts
            active_count += 1
            if age_s > max_active_gap:
                max_active_gap = age_s

        if active_count == 0:
            # Two distinct cases collapse here; we MUST distinguish them
            # to avoid resurrecting stale gaps that the de-latch path
            # just discarded.
            #
            # Case A — ``subscription_set is None`` (membership unknown:
            # MagicMock test fixtures, brokers without a subscription
            # set, pre-registry cold-start).  No symbol was de-latched
            # in the loop above (the membership check short-circuits),
            # so ``active_count == 0`` means there is genuinely no
            # latched futures symbol.  Falling back to
            # :meth:`get_max_feed_gap_s` surfaces cold-start dead feeds
            # in any environment that cannot answer membership.
            #
            # Case B — ``subscription_set is not None`` and every
            # latched symbol was de-latched (rollover window: new
            # front-month subscribed but no tick has crossed the
            # 5-event baseline yet; old contract was just unsubscribed
            # by ``contracts_runtime`` and pruned from the latched set
            # in the loop above).  Falling back to
            # :meth:`get_max_feed_gap_s` would re-scan
            # ``_symbol_last_tick`` — which still contains the
            # just-de-latched expired contract's stale gap — and
            # falsely report it as the active feed gap, recreating
            # exactly the rollover-window false-reduce-only that the
            # subscription-membership de-latch was added to fix.
            # Return ``0.0`` so the rollover window honestly reports
            # "no active latched contract right now" instead.
            if subscription_set is None:
                return self.get_max_feed_gap_s()
            return 0.0
        return max_active_gap

    def get_feed_gaps_by_symbol(self) -> dict[str, float]:
        """Return feed gap for each symbol in seconds."""
        try:
            tick_snapshot = dict(self._symbol_last_tick)
        except RuntimeError:
            return {}
        if not tick_snapshot:
            return {}
        now = time.monotonic()
        return {symbol: now - last_ts for symbol, last_ts in tick_snapshot.items()}

    def _is_trading_hours(self) -> bool:
        # Use the broadest product-type session window so the symbol-gap watchdog
        # stays active during futures/options hours (08:45–13:45 + night session).
        # Configurable via HFT_WATCHDOG_PRODUCT_TYPE (default: "future").
        product_type = os.getenv("HFT_WATCHDOG_PRODUCT_TYPE", "future")
        try:
            from hft_platform.core.market_calendar import get_calendar

            calendar = get_calendar()
            now_dt = dt.datetime.now(calendar._tz)
            in_hours = calendar.is_trading_hours(now_dt, product_type=product_type)
        except Exception as exc:
            logger.debug("operation_fallback", error=str(exc))
            now_dt = dt.datetime.now(dt.timezone(dt.timedelta(hours=8)))
            if now_dt.weekday() >= 5:
                in_hours = False
            else:
                minute = now_dt.hour * 60 + now_dt.minute
                # Fallback: futures day session 08:45–13:45
                in_hours = (8 * 60 + 45) <= minute <= (13 * 60 + 45)
        if self.metrics_registry and hasattr(self.metrics_registry, "market_trading_hours_active"):
            self.metrics_registry.market_trading_hours_active.set(1 if in_hours else 0)
        return in_hours

    def _is_market_open_grace_period(self) -> bool:
        """Check if within grace period after market open (C4).

        Returns:
            True if within grace period
        """
        if self._market_open_grace_s <= 0:
            return False

        try:
            from hft_platform.core.market_calendar import get_calendar

            calendar = get_calendar()
        except ImportError:
            return False

        try:
            now = dt.datetime.now(calendar._tz)

            if not calendar.is_trading_day(now.date()):
                return False

            open_time = calendar.get_session_open(now.date())
            if open_time is None:
                return False

            # Check if we're within grace period after open
            elapsed = (now - open_time).total_seconds()
            in_grace = 0 <= elapsed <= self._market_open_grace_s

            # Update gauge
            if self.metrics_registry and hasattr(self.metrics_registry, "market_open_grace_active"):
                self.metrics_registry.market_open_grace_active.set(1 if in_grace else 0)

            return in_grace
        except Exception as exc:
            logger.debug("operation_fallback", error=str(exc))
            return False
