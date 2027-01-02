"""QuoteConnectionPool — manages multiple ShioajiClient sessions for quote subscriptions.

Each client owns an independent sj.Shioaji() session with its own watchdog,
reconnect orchestrator, and subscription tracking. All clients share the same
callback function, funneling data into a single raw_queue.
"""

from __future__ import annotations

import datetime as dt
import os
import shutil
import tempfile
import threading
import time
from typing import Any, Callable

import yaml
from structlog import get_logger

from hft_platform.config._symbols_types import DEFAULT_CONTRACT_CACHE, DEFAULT_LIST_PATH
from hft_platform.core import timebase
from hft_platform.feed_adapter.shioaji.facade_slot import FacadeSlot, FacadeState
from hft_platform.feed_adapter.shioaji.limits import DEFAULT_MAX_SUBSCRIPTIONS_PER_CONN
from hft_platform.feed_adapter.shioaji.pool_health import (
    check_facade_health,
    get_healthy_feed_gap_s,
)
from hft_platform.feed_adapter.shioaji.quote_runtime import subscription_lifecycle_lock

try:
    from prometheus_client import Counter, Gauge
except ImportError:
    Gauge = None  # type: ignore[assignment, misc]
    Counter = None  # type: ignore[assignment, misc]

try:
    from hft_platform.feed_adapter.shioaji.facade import ShioajiClientFacade
except ImportError:  # pragma: no cover
    ShioajiClientFacade = None  # type: ignore[assignment,misc]

logger = get_logger("feed_adapter.quote_connection_pool")

_METRIC_SUBSCRIBED = None
_METRIC_LOGGED_IN = None
_METRIC_LAST_DATA_AGE = None
_METRIC_CONN_STATE = None
# P1-d (2026-04-27): pool-level health rollup. Live signal showed 3 of 4
# conns at state=2 with last_data_age 14,875s while only conn 3 carried
# the entire 119-symbol load — if conn 3 dies the feed is silent. The
# per-conn metrics above told us about each conn but no single signal
# said "the pool itself is degraded" so dashboards / alerts had to roll
# up themselves. This gauge does the rollup at source.
_METRIC_POOL_DEGRADED = None
_METRIC_POOL_DEGRADED_FRACTION = None
# Every per-connection gauge above is written from update_metrics() and nowhere
# else, and its caller swallows exceptions (services/system.py). A throwing
# publisher therefore freezes all of them at their last value, and a frozen
# hft_quote_conn_last_data_age_s below the alert threshold means
# QuoteFacadeDataStalled — the only per-shard signal — silently stops firing.
# These counters make the publisher's own liveness observable.
_METRIC_PUBLISHED = None
_METRIC_PUBLISH_ERRORS = None
# Every outcome of ``roll_universe``, including the refusals. A roll that never
# fires and a roll that is refused every hour look identical from the
# subscription count alone, and only one of them is safe.
_METRIC_UNIVERSE_ROLL = None
# Which file the running universe came from (one child per source, the current
# one at 1). ``canonical`` means the hand-kept ``symbols.yaml`` -- the fallback
# that held expired month codes on 2026-11-02 -- so it is alerted on.
_METRIC_UNIVERSE_SOURCE = None
# Wall-clock seconds of the last rebuild that passed ``validate_universe``,
# whether or not it was adopted. A roll that keeps failing stops advancing it.
_METRIC_UNIVERSE_LAST_VALID = None

#: Every ``roll_universe`` result label. Pre-created at 0 so ``increase()``
#: sees the first failure (a child born at 1 has no increase).
UNIVERSE_ROLL_RESULTS = (
    "deferred_session",
    "no_contracts",
    "build_errors",
    "refused",
    "unplaceable",
    "no_change",
    "rolled",
    "fallback_last_good",
    "fallback_canonical",
)
#: Where the running universe was read from. ``list`` = rebuilt from
#: ``symbols.list`` against the contract cache and validated; ``last_good`` =
#: the last such universe, kept on disk; ``canonical`` = ``symbols.yaml``.
UNIVERSE_SOURCES = ("list", "last_good", "canonical")
# 1 / 0 / -1 per subscribed TXO expiry: does the chain span the futures price +/- 500 points (F3).
_METRIC_ATM_COVERAGE = None


def _ensure_metrics() -> None:
    global _METRIC_SUBSCRIBED, _METRIC_LOGGED_IN, _METRIC_LAST_DATA_AGE, _METRIC_CONN_STATE
    global _METRIC_POOL_DEGRADED, _METRIC_POOL_DEGRADED_FRACTION
    global _METRIC_PUBLISHED, _METRIC_PUBLISH_ERRORS, _METRIC_UNIVERSE_ROLL
    global _METRIC_UNIVERSE_SOURCE, _METRIC_UNIVERSE_LAST_VALID
    global _METRIC_ATM_COVERAGE
    if Gauge is None or _METRIC_SUBSCRIBED is not None:
        return
    if Counter is not None:
        _METRIC_UNIVERSE_ROLL = Counter(
            "hft_quote_pool_universe_roll_total",
            "QuoteConnectionPool.roll_universe outcomes",
            ["result"],
        )
        for result in UNIVERSE_ROLL_RESULTS:
            _METRIC_UNIVERSE_ROLL.labels(result=result)
        _METRIC_PUBLISHED = Counter(
            "hft_quote_pool_metrics_published_total",
            "Successful QuoteConnectionPool.update_metrics() publishes",
        )
        _METRIC_PUBLISH_ERRORS = Counter(
            "hft_quote_pool_metrics_publish_errors_total",
            "QuoteConnectionPool.update_metrics() publishes that raised",
        )
    _METRIC_SUBSCRIBED = Gauge(
        "hft_quote_conn_subscribed_count",
        "Subscribed symbol count per quote connection",
        ["conn_id"],
    )
    _METRIC_LOGGED_IN = Gauge(
        "hft_quote_conn_logged_in",
        "Login state per quote connection",
        ["conn_id"],
    )
    _METRIC_LAST_DATA_AGE = Gauge(
        "hft_quote_conn_last_data_age_s",
        "Seconds since last quote data per connection",
        ["conn_id"],
    )
    _METRIC_CONN_STATE = Gauge(
        "hft_quote_conn_state",
        "Connection state per quote connection (0=connected, 1=degraded, 2=recovering, 3=disconnected)",
        ["conn_id"],
    )
    _METRIC_POOL_DEGRADED = Gauge(
        "hft_quote_pool_degraded",
        "Quote connection pool is in degraded state (1 = >50%% of slots non-CONNECTED for >threshold)",
    )
    _METRIC_POOL_DEGRADED_FRACTION = Gauge(
        "hft_quote_pool_degraded_fraction",
        "Fraction of quote connection slots currently NOT in CONNECTED state (0.0 - 1.0)",
    )
    _METRIC_UNIVERSE_SOURCE = Gauge(
        "hft_quote_pool_universe_source",
        "Where the running subscription universe came from (1 = current): list, last_good, canonical",
        ["source"],
    )
    for source in UNIVERSE_SOURCES:
        _METRIC_UNIVERSE_SOURCE.labels(source=source).set(0)
    _METRIC_UNIVERSE_LAST_VALID = Gauge(
        "hft_quote_pool_universe_last_valid_timestamp_seconds",
        "Unix time of the last universe rebuild that passed validate_universe (0 = none yet)",
    )
    _METRIC_ATM_COVERAGE = Gauge(
        "option_chain_atm_coverage",
        "Whether the subscribed TXO chain of an expiry spans the futures price +/- 500 points: "
        "1 covered, 0 not covered, -1 unknown (no underlying price to judge by)",
        ["expiry"],
    )


_SHIOAJI_MAX_CONNECTIONS = 5
_MAX_QUOTE_CONNECTIONS = _SHIOAJI_MAX_CONNECTIONS - 1
_MAX_SUBSCRIPTIONS_PER_CONN = DEFAULT_MAX_SUBSCRIPTIONS_PER_CONN

# Default path for runtime-refreshed snapshot (TXO chain auto-rotation output).
# This MUST never collide with the canonical INPUT file pointed to by
# ``SYMBOLS_CONFIG`` — overwriting the canonical file destroys hand-curated
# metadata (product_type/tick_size/price_scale/point_value) and was the
# 2026-04-27 root cause of B2 metadata gap (``config/symbols.yaml`` truncated
# from 1868 → 370 lines, see commit log near this comment).
_DEFAULT_RUNTIME_SNAPSHOT_PATH = "data/live_with_options.yaml"

# The last universe that was rebuilt from ``symbols.list`` and passed
# ``validate_universe``, with the delivery date of every code in it. A boot whose
# own roll fails starts from this instead of the canonical ``symbols.yaml``,
# which nothing keeps current (2026-11-02: it still listed the April months).
_DEFAULT_LAST_GOOD_UNIVERSE_PATH = "data/universe_last_good.yaml"


def _paths_collide(a: str, b: str) -> bool:
    """Return True iff ``a`` and ``b`` resolve to the same on-disk file.

    Uses ``realpath`` so symlinks / ``..`` segments / different but
    equivalent relative paths all collapse to the canonical form before
    comparison. Returns False if either path cannot be resolved (treated
    as non-colliding so the caller can proceed; the surrounding writer
    still validates the path before writing).
    """
    try:
        return os.path.realpath(a) == os.path.realpath(b)
    except OSError:
        return False


def _derive_sidecar_path(input_path: str) -> str:
    """Build a sidecar snapshot path from ``input_path``.

    Convention: ``<input_dir>/<input_stem>.runtime.yaml``. Lives next to
    the canonical file so operators can find it, and the ``.runtime``
    infix makes its transient nature obvious.
    """
    head, tail = os.path.split(input_path)
    stem, ext = os.path.splitext(tail)
    if not ext:
        ext = ".yaml"
    sidecar_name = f"{stem}.runtime{ext}"
    return os.path.join(head, sidecar_name) if head else sidecar_name


def _resolve_runtime_snapshot_path(symbols_input_path: str | None = None) -> str:
    """Return the output path for QuoteConnectionPool's auto-refreshed snapshot.

    Precedence:
      1. ``HFT_SYMBOLS_RUNTIME_SNAPSHOT`` env var (explicit operator override)
      2. ``_DEFAULT_RUNTIME_SNAPSHOT_PATH`` (``data/live_with_options.yaml``)

    NEVER falls back to ``SYMBOLS_CONFIG`` — that variable points to the
    INPUT file (canonical, hand-curated). Conflating input + output paths
    caused B2 in 2026-04-27 (canonical ``config/symbols.yaml`` overwritten
    with a 370-line transient snapshot lacking ``product_type`` etc.).

    Self-clobber protection (codex round-4 P2 #9):

    If ``symbols_input_path`` is provided and the resolved output path
    points at the same file, the function tries — in order — to find a
    path that is **guaranteed distinct** from the input:

      1. Default ``_DEFAULT_RUNTIME_SNAPSHOT_PATH``.
      2. Sidecar derived from the input path itself
         (``<input_dir>/<input_stem>.runtime.yaml``).
      3. ``RuntimeError`` — operator must set
         ``HFT_SYMBOLS_RUNTIME_SNAPSHOT`` to a different path.

    The previous implementation always returned the default on collision,
    which silently re-clobbered the input when the operator pointed
    ``SYMBOLS_CONFIG`` at ``data/live_with_options.yaml`` (i.e. used the
    generated snapshot AS the canonical input).
    """
    snapshot = os.getenv("HFT_SYMBOLS_RUNTIME_SNAPSHOT", "").strip()
    if not snapshot:
        snapshot = _DEFAULT_RUNTIME_SNAPSHOT_PATH

    if not symbols_input_path or not _paths_collide(symbols_input_path, snapshot):
        return snapshot

    # Stage 1: try the default sidecar.
    if snapshot != _DEFAULT_RUNTIME_SNAPSHOT_PATH and not _paths_collide(
        symbols_input_path, _DEFAULT_RUNTIME_SNAPSHOT_PATH
    ):
        logger.error(
            "runtime_snapshot_path_collision",
            requested=snapshot,
            canonical_input=symbols_input_path,
            fallback=_DEFAULT_RUNTIME_SNAPSHOT_PATH,
            stage="env_override_to_default",
        )
        return _DEFAULT_RUNTIME_SNAPSHOT_PATH

    # Stage 2: derive a sidecar adjacent to the input itself.
    sidecar = _derive_sidecar_path(symbols_input_path)
    if not _paths_collide(symbols_input_path, sidecar):
        logger.error(
            "runtime_snapshot_path_collision",
            requested=snapshot,
            canonical_input=symbols_input_path,
            fallback=sidecar,
            stage="default_to_sidecar",
        )
        return sidecar

    # Stage 3: refuse — every candidate collides with the input. This is
    # only reachable if the operator's canonical file is literally named
    # ``<x>.runtime.yaml`` AND ``HFT_SYMBOLS_RUNTIME_SNAPSHOT`` points at
    # the same file. Demand explicit operator action rather than
    # silently overwriting hand-curated metadata.
    raise RuntimeError(
        "Symbols input path collides with every snapshot output candidate "
        f"(input={symbols_input_path!r}, requested={snapshot!r}, "
        f"sidecar={sidecar!r}). Set HFT_SYMBOLS_RUNTIME_SNAPSHOT to a "
        "path that does not equal the canonical symbols file."
    )


def _clamp_max_subscriptions(config: dict[str, Any]) -> int:
    raw = config.get("max_subscriptions", _MAX_SUBSCRIPTIONS_PER_CONN)
    try:
        return max(1, min(int(raw), _MAX_SUBSCRIPTIONS_PER_CONN))
    except (TypeError, ValueError):
        return _MAX_SUBSCRIPTIONS_PER_CONN


class QuoteConnectionPool:
    """Manages multiple ShioajiClientFacade instances for quote subscriptions.

    Duck-types as a single ShioajiClientFacade for MarketDataService compatibility.
    """

    __slots__ = (
        "_clients",
        "_hotpath_ingress",
        "_reset_router",
        "_shard_dir",
        "_shard_paths",
        "_num_conns",
        "_config",
        "_all_symbols",
        "_login_interval_s",
        "_options_expiry",
        "_chain_coverage_last",
        "_options_refresh_running",
        "_refresh_lock",
        "_refresh_thread",
        "_refresh_stop_event",
        "_slots",
        "_lob",
        "_feature_engine",
        "_degraded_threshold_s",
        "_reconnect_trigger_s",
        "_reconnect_pre_open_lead_s",
        "_per_facade_timeout_s",
        "_user_callback",
        "_symbols_input_path",
        # Universe roll: the listener that keeps metadata in step, and whether
        # this pool has adopted a universe other than the canonical file's.
        "_universe_listener",
        "_universe_rolled",
        "_universe_source",
        "_degraded_option_roots",
        # P1-d: pool-degraded alert state
        "_pool_degraded_since_mono",
        "_pool_degraded_alerted",
        "_metrics_publish_failed",
        "_pool_degraded_alert_after_s",
    )

    def __init__(self, symbols_path: str, shioaji_cfg: dict[str, Any], num_conns: int) -> None:
        if num_conns + 1 > _SHIOAJI_MAX_CONNECTIONS:
            raise ValueError(
                f"Total connections {num_conns + 1} (quote={num_conns} + order=1) "
                f"exceeds Shioaji limit of {_SHIOAJI_MAX_CONNECTIONS}"
            )
        if num_conns > _MAX_QUOTE_CONNECTIONS:
            raise ValueError(f"num_conns={num_conns} exceeds max quote connections {_MAX_QUOTE_CONNECTIONS}")

        self._num_conns = num_conns
        self._config = shioaji_cfg
        self._login_interval_s = float(os.getenv("HFT_QUOTE_LOGIN_INTERVAL_S", "2"))
        self._options_expiry: str | None = None
        self._chain_coverage_last: dict[str, int] = {}  # expiry -> last published gauge value
        self._options_refresh_running: bool = False
        self._refresh_lock: threading.Lock = threading.Lock()
        self._refresh_thread: threading.Thread | None = None
        self._refresh_stop_event: threading.Event = threading.Event()
        self._slots: list[FacadeSlot] = []
        self._lob: Any = None
        self._feature_engine: Any = None
        # Set by MarketDataService when HFT_MD_WORKERS>=1: resets go to the owning MD worker threads.
        self._reset_router: Any = None
        self._degraded_threshold_s = float(os.getenv("HFT_FACADE_DEGRADED_THRESHOLD_S", "10"))
        self._reconnect_trigger_s = float(os.getenv("HFT_FACADE_RECONNECT_TRIGGER_S", "10"))
        # Pre-open lead for facade reconnects — see ``reconnect_allowed``.
        # Default 15 min matches the lead the old HFT_RECONNECT_HOURS day window
        # provided (08:30 for an 08:45 open).
        self._reconnect_pre_open_lead_s = float(os.getenv("HFT_FACADE_RECONNECT_PRE_OPEN_LEAD_S", "900"))
        self._user_callback: Callable[..., Any] | None = None
        # Fired with the adopted universe after a roll — see set_universe_listener.
        self._universe_listener: Callable[[list[dict[str, Any]]], None] | None = None
        self._universe_rolled: bool = False
        # See UNIVERSE_SOURCES. Boot reads the canonical file; a successful
        # roll (or a last-good fallback) replaces it.
        self._universe_source: str = "canonical"
        # The symbols.list option rule roots (e.g. "TXO", "TXO_WEEKLY") the running universe is short of: a window a
        # rebuild could not price (no underlying reference, held) or a family with nothing listed. Such a universe is
        # incomplete, so it is never written as last-good, and a rebuild that has any of these chains again is
        # adopted even inside a session (see roll_universe). Tracked per root so one still-missing chain does not
        # block the repair of another.
        self._degraded_option_roots: frozenset[str] = frozenset()
        self._per_facade_timeout_s = float(os.getenv("HFT_PER_FACADE_TIMEOUT_S", "15"))
        # P1-d: alert when >50%% of conns have been non-CONNECTED for >Ns.
        # Default 5min so a brief reconnect storm does not trigger;
        # configurable via HFT_QUOTE_POOL_DEGRADED_ALERT_AFTER_S.
        self._pool_degraded_since_mono: float = 0.0
        self._pool_degraded_alerted: bool = False
        self._metrics_publish_failed: bool = False
        self._pool_degraded_alert_after_s = float(os.getenv("HFT_QUOTE_POOL_DEGRADED_ALERT_AFTER_S", "300"))
        # Remember the canonical input path so the auto-refresh writer can
        # detect (and refuse) self-clobber when an operator misconfigures
        # ``HFT_SYMBOLS_RUNTIME_SNAPSHOT`` (or legacy callers still expect
        # the writer to honour ``SYMBOLS_CONFIG``).
        self._symbols_input_path: str = str(symbols_path)

        with open(symbols_path, "r") as f:
            data = yaml.safe_load(f) or {}
        self._all_symbols: list[dict[str, Any]] = data.get("symbols", [])

        groups: dict[int, list[dict[str, Any]]] = {i: [] for i in range(num_conns)}
        unassigned: list[dict[str, Any]] = []
        for sym in self._all_symbols:
            g = sym.get("group")
            if g is None:
                unassigned.append(sym)
                continue
            if not isinstance(g, int) or g < 0 or g >= num_conns:
                raise ValueError(
                    f"Symbol {sym.get('code', '?')} has group={g} "
                    f"but only {num_conns} connections configured (valid: 0..{num_conns - 1})"
                )
            groups[g].append(sym)

        if unassigned:
            unassigned.sort(key=lambda s: (str(s.get("product_type") or ""), str(s.get("code") or "")))
            for i, sym in enumerate(unassigned):
                # Record the assignment on the entry itself: ``roll_universe``
                # reads placement back off ``_all_symbols`` to keep a code on
                # the connection it is already subscribed on.
                sym["group"] = i % num_conns
                groups[i % num_conns].append(sym)
            logger.info(
                "auto_assigned_symbols_round_robin",
                count=len(unassigned),
                num_conns=num_conns,
                per_group={g: len(s) for g, s in groups.items()},
            )

        for g, syms in groups.items():
            if len(syms) > _MAX_SUBSCRIPTIONS_PER_CONN:
                raise ValueError(f"Group {g} has {len(syms)} symbols, exceeds {_MAX_SUBSCRIPTIONS_PER_CONN} limit")
            if not syms:
                logger.warning("Empty symbol group", group=g, num_conns=num_conns)

        self._shard_dir = tempfile.mkdtemp(prefix="hft_quote_pool_")
        self._shard_paths: list[str] = []
        self._clients: list[Any] = []
        self._hotpath_ingress: Any = None

        for group_id in range(num_conns):
            shard_path = os.path.join(self._shard_dir, f"symbols_group_{group_id}.yaml")
            with open(shard_path, "w") as f:
                yaml.safe_dump({"symbols": groups[group_id]}, f, sort_keys=False)
            self._shard_paths.append(shard_path)

        logger.info(
            "QuoteConnectionPool initialized",
            num_conns=num_conns,
            groups={g: len(s) for g, s in groups.items()},
            shard_dir=self._shard_dir,
        )

    @property
    def num_conns(self) -> int:
        return self._num_conns

    def set_hotpath_ingress(self, ingress: Any) -> None:
        self._hotpath_ingress = ingress
        for facade in self._clients:
            facade.set_hotpath_ingress(ingress)

    def cleanup_shards(self) -> None:
        if self._shard_dir and os.path.isdir(self._shard_dir):
            shutil.rmtree(self._shard_dir, ignore_errors=True)
            self._shard_dir = ""

    def create_facades(self) -> None:
        """Create a ShioajiClientFacade and FacadeSlot for each connection group.

        Every facade loads contracts because Shioaji resolves subscriptions
        against the Contracts registry owned by that authenticated session.
        """
        self._clients = []
        self._slots = []
        for group_id in range(self._num_conns):
            per_conn_cfg = dict(self._config)
            per_conn_cfg["activate_ca"] = False
            # Shioaji 1.5.6 resolves quote subscriptions through each session's
            # own Contracts registry; skipping it produced a 90/0/0/0 pool.
            per_conn_cfg["fetch_contract"] = "1"
            per_conn_cfg["session_lock_suffix"] = f"_conn{group_id}"
            per_conn_cfg["max_subscriptions"] = _clamp_max_subscriptions(per_conn_cfg)
            facade = ShioajiClientFacade(
                config_path=self._shard_paths[group_id],
                shioaji_config=per_conn_cfg,
            )
            if self._hotpath_ingress is not None:
                facade.set_hotpath_ingress(self._hotpath_ingress)
            # Inject conn_id onto the inner client so subscription_manager log
            # emitters can bind it without reaching back into the pool.
            try:
                facade._client.conn_id = str(group_id)  # type: ignore[attr-defined]
            except Exception:  # pragma: no cover — facade shape guarded by tests
                pass
            self._clients.append(facade)

            # Read shard YAML to extract symbol codes for the slot
            shard_path = self._shard_paths[group_id]
            symbol_codes: set[str] = set()
            try:
                with open(shard_path, "r") as f:
                    shard_data = yaml.safe_load(f) or {}
                for sym in shard_data.get("symbols", []):
                    code = sym.get("code")
                    if code:
                        symbol_codes.add(str(code))
            except Exception as exc:
                logger.warning("facade_slot_symbol_read_failed", conn_id=group_id, error=str(exc))

            slot = FacadeSlot(conn_id=str(group_id), facade=facade)
            slot.symbols = symbol_codes
            self._slots.append(slot)
            logger.info("Created facade for group", conn_id=group_id, symbols=len(symbol_codes))

    def login_all(self) -> None:
        """Sequentially login each connection with a configurable interval."""
        for i, facade in enumerate(self._clients):
            log = logger.bind(conn_id=i)
            try:
                ok = facade.login()
                if ok:
                    log.info("Connection logged in")
                else:
                    log.error("Connection login failed")
            except Exception as exc:
                log.error("Connection login exception", error=str(exc))
            if i < len(self._clients) - 1 and self._login_interval_s > 0:
                time.sleep(self._login_interval_s)

    def login(self, *args: Any, **kwargs: Any) -> bool:
        self.login_all()
        return self.logged_in

    @staticmethod
    def _make_callback_wrapper(slot: FacadeSlot, original_cb: Callable[..., Any]) -> Callable[..., Any]:
        """Wrap a market data callback to update the slot's last_data_mono timestamp."""

        def wrapper(*args: Any, **kwargs: Any) -> Any:
            slot.last_data_mono = time.monotonic()
            return original_cb(*args, **kwargs)

        return wrapper

    def subscribe_all(self, cb: Callable[..., Any]) -> None:
        """Subscribe each logged-in connection's symbol basket.

        Wraps the callback to update each slot's ``last_data_mono`` timestamp
        on every market data event, enabling per-facade feed-gap detection.
        After successful subscription, transitions slot from RECOVERING to CONNECTED.
        """
        self._user_callback = cb
        for i, facade in enumerate(self._clients):
            log = logger.bind(conn_id=i)
            if not facade.logged_in:
                log.warning("Skipping subscribe for unconnected facade")
                continue
            slot = self._slots[i] if i < len(self._slots) else None

            try:
                wrapped_cb = self._make_callback_wrapper(slot, cb) if slot is not None else cb
                facade.subscribe_basket(wrapped_cb)
                if slot is not None:
                    slot.state = FacadeState.CONNECTED
                    slot.last_data_mono = time.monotonic()
                log.info("Subscribed", count=facade.subscribed_count)
            except Exception as exc:
                log.error("Subscribe failed", error=str(exc))

        # Auto-start options expiry refresh if enabled
        if os.getenv("HFT_OPTIONS_AUTO_REFRESH", "1").lower() not in {"0", "false", "no", "off"}:
            self.start_options_refresh_thread(cb=cb)

    def subscribe_basket(self, cb: Callable[..., Any]) -> None:
        """Duck-type alias for MarketDataService compatibility."""
        self.subscribe_all(cb)

    def reconnect(self, reason: str = "", force: bool = False) -> bool:
        """Reconnect non-CONNECTED facades. Duck-type for MarketDataService compatibility.

        When ``force=True``, all facades are reconnected regardless of state.
        Otherwise, only facades not in CONNECTED state are targeted.
        Returns True if at least one facade reconnected successfully.

        Note: warmup resets are deferred via ``_pending_warmup_reset`` and applied
        on the event loop thread by ``_apply_pending_resets()`` to avoid thread-safety
        issues with LOBEngine.books and FeatureEngine dicts (C2 fix).
        """
        targets = [s for s in self._slots if force or s.state != FacadeState.CONNECTED]
        if not targets:
            return True
        any_ok = False
        for slot in targets:
            slot.state = FacadeState.RECOVERING
            slot.last_reconnect_mono = time.monotonic()
            log = logger.bind(conn_id=slot.conn_id)
            try:
                ok = slot.facade.reconnect(reason=reason, force=force)
                if ok:
                    slot.state = FacadeState.CONNECTED
                    slot.reconnect_failures = 0
                    slot.last_data_mono = time.monotonic()
                    slot._pending_warmup_reset = True
                    any_ok = True
                    log.info("facade_reconnected")
                else:
                    slot.reconnect_failures += 1
                    slot.state = FacadeState.DISCONNECTED
                    # Extract error detail from underlying client
                    _client = getattr(slot.facade, "_client", None)
                    _err = getattr(_client, "_last_reconnect_error", None) or getattr(
                        _client, "_last_login_error", None
                    )
                    log.warning(
                        "facade_reconnect_failed",
                        error=str(_err) if _err else "unknown (backoff guard or silent failure)",
                        consecutive_failures=slot.reconnect_failures,
                    )
                    # Alert on sustained failures (first alert at threshold, then every N)
                    _alert_every = int(os.environ.get("HFT_RECONNECT_ALERT_EVERY", "5"))
                    if slot.reconnect_failures == _alert_every or (
                        slot.reconnect_failures > _alert_every and slot.reconnect_failures % _alert_every == 0
                    ):
                        _self = self  # noqa: F841 — keep reference for structlog
                        logger.critical(
                            "reconnect_sustained_failure_alert",
                            conn_id=slot.conn_id,
                            consecutive_failures=slot.reconnect_failures,
                            last_error=str(_err) if _err else "unknown",
                            hint="Consider manual restart if this persists",
                        )
            except Exception as exc:
                slot.reconnect_failures += 1
                slot.state = FacadeState.DISCONNECTED
                log.error("facade_reconnect_exception", error=str(exc))
        return any_ok

    def set_reset_targets(self, lob: Any, feature_engine: Any) -> None:
        """Register LOB and FeatureEngine instances for per-facade warmup resets."""
        self._lob = lob
        self._feature_engine = feature_engine

    def set_reset_router(self, router: Any) -> None:
        """Route warmup resets through ``router(symbols)`` instead of mutating LOB/FE from this thread."""
        self._reset_router = router

    def get_healthy_feed_gap_s(self) -> float:
        """Return the maximum feed gap across all CONNECTED facades."""
        return get_healthy_feed_gap_s(self._slots)

    def check_facade_health(self) -> None:
        """Evaluate per-facade health and drive FSM state transitions.

        Also applies any pending warmup resets from background reconnect threads.
        This method runs on the event loop thread (called from supervisor), so
        LOB/FE mutations are safe here.
        """
        self._apply_pending_resets()
        # Two gates with different evidence behind them. A feed gap only proves
        # a broken connection while the session is open, so the gap-driven
        # trigger is held to the session proper; a DISCONNECTED slot is proof
        # on its own and keeps the pre-open lead. ``or`` short-circuits so an
        # open session costs the same single calendar lookup as before.
        session_open = self.session_open_now()
        check_facade_health(
            self._slots,
            degraded_threshold_s=self._degraded_threshold_s,
            reconnect_trigger_s=self._reconnect_trigger_s,
            schedule_fn=self._schedule_reconnect,
            suppress_reconnect=not (session_open or self.reconnect_allowed()),
            suppress_gap_reconnect=not session_open,
        )

    def session_open_now(self) -> bool:
        """Return True when the TAIFEX session is open *right now*.

        Split out of :meth:`reconnect_allowed` (this is exactly its first
        branch) so callers can tell "the market is trading" apart from "a
        reconnect is worth attempting", which also covers the pre-open lead.

        Fail-open for the same reason :meth:`reconnect_allowed` is: a calendar
        that cannot answer must not strand a dead facade mid-session.
        """
        try:
            from hft_platform.core.market_calendar import get_calendar

            calendar = get_calendar()
            now_dt = dt.datetime.fromtimestamp(timebase.now_s(), tz=calendar._tz)
            return bool(calendar.is_trading_hours(now_dt, product_type="future"))
        except Exception as exc:
            logger.debug("operation_fallback", error=str(exc))
            return True

    def reconnect_allowed(self) -> bool:
        """Return True when a facade reconnect could plausibly succeed.

        A facade reconnect is driven by *absence of market data*, so outside a
        session it can never succeed: the feed gap that triggered it does not
        close, the slot re-degrades, and the loop reschedules until something
        external stops it. On 2026-07-31 that cost 23 relogins and 4 broker
        ``451`` rejections in the five minutes after the 05:00 night close.

        The window is ``[next_open - lead, close)``, derived from
        ``MarketCalendar`` rather than a wall-clock env range, expressed as
        "open now, or open ``lead`` seconds from now". The lead preserves the
        pre-open warmup that ``HFT_RECONNECT_HOURS`` used to provide by starting
        early (08:30 for an 08:45 open), while the calendar's exclusive close
        stops the window from running past the bell.

        Fail-open: if the calendar cannot answer, allow the reconnect. Leaving a
        genuinely dead facade unrecovered during a live session is far worse
        than a futile relogin outside one.

        Note this covers the lead as well as the session, so it answers "may a
        DISCONNECTED slot be revived?". Feed-gap-driven reconnects ask
        :meth:`session_open_now` instead — see :func:`check_facade_health`.
        """
        try:
            from hft_platform.core.market_calendar import get_calendar

            if self.session_open_now():
                return True
            calendar = get_calendar()
            now_dt = dt.datetime.fromtimestamp(timebase.now_s(), tz=calendar._tz)
            ahead = now_dt + dt.timedelta(seconds=self._reconnect_pre_open_lead_s)
            return bool(calendar.is_trading_hours(ahead, product_type="future"))
        except Exception as exc:
            logger.debug("operation_fallback", error=str(exc))
            return True

    def _apply_pending_resets(self) -> None:
        """Apply deferred warmup resets on the event loop thread.

        Must be called from the event loop thread to ensure thread-safe
        mutation of LOBEngine.books and FeatureEngine state dicts.
        """
        for slot in self._slots:
            if slot._pending_warmup_reset:
                slot._pending_warmup_reset = False
                self._notify_warmup_reset(slot.conn_id)

    def _schedule_reconnect(self, conn_id: str) -> None:
        """Schedule a reconnect for the given connection slot.

        Spawns a daemon thread that performs the actual reconnect for this
        single facade. On success, marks the slot for pending warmup reset
        (applied on the event loop by ``_apply_pending_resets``).

        Thread safety (P1, 2026-04-24): the slot's ``begin_reconnect`` /
        ``record_reconnect_success`` / ``record_reconnect_failure`` helpers
        guard compound state transitions under the slot's per-instance lock
        so the daemon thread and the event-loop supervisor never race on
        ``state`` + ``reconnect_failures``.
        """
        slot: FacadeSlot | None = None
        for s in self._slots:
            if s.conn_id == conn_id:
                slot = s
                break
        if slot is None:
            logger.warning("schedule_reconnect_unknown_conn_id", conn_id=conn_id)
            return
        if not slot.begin_reconnect():
            # Another thread already owns the reconnect slot.
            return
        logger.warning("facade_reconnect_scheduled", conn_id=conn_id)

        def _do_reconnect() -> None:
            log = logger.bind(conn_id=conn_id)
            try:
                ok = slot.facade.reconnect(reason="health_check", force=False)
                if ok:
                    slot.record_reconnect_success()
                    log.info("facade_reconnected_via_health_check")
                else:
                    slot.record_reconnect_failure()
                    log.warning("facade_health_reconnect_failed")
            except Exception as exc:
                slot.record_reconnect_failure()
                log.error("facade_health_reconnect_exception", error=str(exc))

        t = threading.Thread(
            target=_do_reconnect,
            name=f"facade-reconnect-{conn_id}",
            daemon=True,
        )
        t.start()

    def _notify_warmup_reset(self, conn_id: str) -> None:
        """Reset LOB books and feature engine state for symbols on a reconnected facade."""
        slot: FacadeSlot | None = None
        for s in self._slots:
            if s.conn_id == conn_id:
                slot = s
                break
        if slot is None:
            return
        symbols = slot.symbols
        router = getattr(self, "_reset_router", None)
        if router is not None:
            # MD workers own the books: queue the reset on them, ordered with their events.
            routed = router(set(symbols))
            logger.info("facade_warmup_reset_routed", conn_id=conn_id, symbols=len(symbols), ok=bool(routed))
            return
        if self._lob is not None and hasattr(self._lob, "reset_books_for_symbols"):
            self._lob.reset_books_for_symbols(symbols)
        if self._feature_engine is not None and hasattr(self._feature_engine, "reset_symbols"):
            self._feature_engine.reset_symbols(symbols)
        logger.info("facade_warmup_reset", conn_id=conn_id, symbols=len(symbols))

    def resubscribe(self) -> bool:
        """Resubscribe all connections. Duck-type for MarketDataService compatibility."""
        success = True
        for i, facade in enumerate(self._clients):
            log = logger.bind(conn_id=i)
            if not facade.logged_in:
                log.warning("Skipping resubscribe for unconnected facade")
                continue
            try:
                ok = facade.resubscribe()
                if ok:
                    log.info("Connection resubscribed")
                else:
                    log.warning("Connection resubscribe returned False")
                    success = False
            except Exception as exc:
                log.error("Connection resubscribe failed", error=str(exc))
                success = False
        return success

    def fetch_snapshots(self) -> list[Any]:
        """Fetch snapshots from all connections. Duck-type for MarketDataService compatibility."""
        result: list[Any] = []
        for i, facade in enumerate(self._clients):
            if not facade.logged_in:
                continue
            try:
                result.extend(facade.fetch_snapshots())
            except Exception as exc:
                logger.bind(conn_id=i).error("Fetch snapshots failed", error=str(exc))
        return result

    def reload_symbols(self) -> None:
        """Reload symbols on all connections. Duck-type for MarketDataService compatibility."""
        for i, facade in enumerate(self._clients):
            try:
                facade.reload_symbols()
            except Exception as exc:
                logger.bind(conn_id=i).error("Reload symbols failed", error=str(exc))

    def validate_symbols(self) -> list[str]:
        """Return merged list of invalid symbols across all logged-in connections.

        Duck-type for MarketDataService compatibility (mirrors ShioajiClientFacade).
        """
        result: list[str] = []
        for i, facade in enumerate(self._clients):
            if not facade.logged_in:
                continue
            try:
                result.extend(facade.validate_symbols())
            except Exception as exc:
                logger.bind(conn_id=i).error("Validate symbols failed", error=str(exc))
        return result

    def logout(self) -> None:
        """Logout and close all connections, each on its own thread so that a stuck one does not hold up the rest.

        The start is logged: a logout that never returns leaves no other trace of which connection it was.
        """

        def _close(conn_id: int, facade: Any) -> None:
            log = logger.bind(conn_id=conn_id)
            log.info("Connection logout started")
            try:
                facade.close(logout=True)
                log.info("Connection closed")
            except Exception as exc:
                log.error("Close failed", error=str(exc))

        threads = [
            threading.Thread(target=_close, args=(i, facade), name=f"quote-logout-{i}", daemon=True)
            for i, facade in enumerate(self._clients)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.cleanup_shards()

    def close(self, logout: bool = False) -> None:
        self.stop_options_refresh()
        if logout:
            self.logout()
        else:
            for facade in self._clients:
                try:
                    facade.close(logout=False)
                except Exception:
                    pass
            self.cleanup_shards()

    def shutdown(self, logout: bool = False) -> None:
        self.close(logout=logout)

    def get_client(self, group: int) -> Any:
        if 0 <= group < len(self._clients):
            return self._clients[group]
        raise ValueError(f"Invalid group {group}, valid: 0..{len(self._clients) - 1}")

    @property
    def logged_in(self) -> bool:
        return bool(self._clients) and all(c.logged_in for c in self._clients)

    @property
    def partial_login(self) -> bool:
        return any(c.logged_in for c in self._clients)

    @property
    def api(self) -> Any:
        """Raw SDK handle of the first logged-in facade, or ``None``.

        The pool duck-types as a single facade for ``MarketDataService``, but
        several post-connect consumers reach past that interface for the SDK
        object itself — the contract-family populator reads ``api.Contracts``
        to rebuild family bindings. ``ShioajiClientFacade`` exposes ``.api``;
        the pool did not, so under ``HFT_QUOTE_CONNECTIONS > 1`` every one of
        those consumers received ``None`` and no-oped.

        Every facade logs into the same account and loads the same contract
        table, so the first logged-in one is representative. Returns ``None``
        rather than raising when nothing is up: callers run on the post-connect
        path and must degrade, not abort the connect sequence.
        """
        for client in self._clients:
            if getattr(client, "logged_in", False):
                api = getattr(client, "api", None)
                if api is not None:
                    return api
        return None

    def _get_contract(
        self,
        exchange: str,
        code: str,
        product_type: str | None = None,
        allow_synthetic: bool = False,
    ) -> Any:
        """Contract lookup delegated to the first logged-in facade.

        Same gap as ``api`` above, found the same way: the stale-instrument
        gate resolves subscribed codes through ``md_client._get_contract``, and
        under a pooled client that attribute did not exist — so the gate took
        its "no lookup available" branch and returned without checking
        anything. Every facade loads the same contract table, so the first
        logged-in one answers for all of them.

        Returns ``None`` when no facade is up, which callers already treat as
        "cannot judge this code" rather than "this code is fine".

        Note the two different depths on the same object: ``api`` is a facade
        attribute, ``_get_contract`` lives on the inner ``ShioajiClient`` and
        the facade does not proxy it (no ``__getattr__``). Reading it off the
        facade — by analogy with ``api`` — returns ``None`` for every code, so
        the gate above checked 296 symbols and verified none of them while
        logging that it had passed. ``symbols`` reaches through the same way.
        """
        for client in self._clients:
            if not getattr(client, "logged_in", False):
                continue
            for holder in (client, getattr(client, "_client", None)):
                lookup = getattr(holder, "_get_contract", None) if holder is not None else None
                if lookup is not None:
                    return lookup(
                        exchange,
                        code,
                        product_type=product_type,
                        allow_synthetic=allow_synthetic,
                    )
        return None

    @property
    def subscribed_count(self) -> int:
        return sum(getattr(c, "subscribed_count", 0) for c in self._clients)

    @property
    def subscriptions_complete(self) -> bool:
        """Return true only when every configured symbol is subscribed."""
        expected_codes = {str(sym["code"]) for sym in self._all_symbols if sym.get("code")}
        return self.logged_in and expected_codes.issubset(self.subscribed_codes)

    @property
    def mode(self) -> str:
        if self._clients:
            return self._clients[0]._client.mode
        return "unknown"

    @property
    def symbols(self) -> list[dict[str, Any]]:
        with self._refresh_lock:
            result: list[dict[str, Any]] = []
            for c in self._clients:
                result.extend(c._client.symbols)
            return result

    @property
    def subscribed_codes(self) -> set[str]:
        """Aggregate subscribed-codes set across all underlying clients.

        ``MarketDataService.get_active_feed_gap_s`` reads
        ``client.subscribed_codes`` to separate "expired contract" (latched
        but unsubscribed → safe to de-latch) from "partial outage" (still
        subscribed but silent → must surface).  When ``HFT_QUOTE_CONNECTIONS
        > 1`` the platform's ``client`` handle is this pool rather than a
        single facade; without this aggregation the de-latch path silently
        falls back to ``subscription_set=None`` and never engages.

        Snapshot semantics: each underlying client may mutate its own set
        concurrently (rollover refresh, contracts_runtime updates).  We
        materialise into a fresh ``set`` so callers (which iterate or
        membership-test) cannot tear with a concurrent writer.
        """
        result: set[str] = set()
        # Snapshot the client list once: the pool's reconnect path can
        # rebuild ``self._clients`` mid-iteration.
        clients_snapshot = list(self._clients)
        for client in clients_snapshot:
            codes = getattr(client, "subscribed_codes", None)
            if isinstance(codes, (set, frozenset)):
                # Snapshot each per-client set too, so a concurrent writer
                # on the underlying facade cannot mutate while we copy.
                try:
                    result.update(set(codes))
                except RuntimeError:
                    # set changed size during iteration on the underlying
                    # facade — skip this slice; the partial union still
                    # over-approximates "subscribed" which is the safer
                    # direction (false-positive subscription preserves the
                    # outage signal; false-negative would mask it).
                    continue
        return result

    @property
    def alias_to_actual(self) -> dict[str, str]:
        """Aggregate alias→resolved-code map across all underlying clients.

        Mirrors :pyattr:`subscribed_codes` for the rollover-alias bridge
        consumed by ``MarketDataService.get_active_feed_gap_s``.  Per-client
        maps are populated by ``ContractsRuntime.resolve_symbol_aliases``;
        when distinct clients carry the same alias key, the later client
        in the snapshot wins (deterministic, last-writer-wins; the resolved
        code is identical across clients in normal operation because the
        rollover machinery is single-source).
        """
        result: dict[str, str] = {}
        clients_snapshot = list(self._clients)
        for client in clients_snapshot:
            mapping = getattr(client, "alias_to_actual", None)
            if isinstance(mapping, dict):
                try:
                    result.update(dict(mapping))
                except RuntimeError:
                    # dict changed size during iteration on the underlying
                    # facade — skip this slice; the partial union is safe
                    # because every present mapping is itself authoritative.
                    continue
        return result

    def health(self) -> dict[int, dict[str, Any]]:
        return {
            i: {
                "logged_in": c.logged_in,
                "subscribed_count": getattr(c, "subscribed_count", 0),
                "last_quote_ts": getattr(c._client, "_last_quote_data_ts", 0.0),
            }
            for i, c in enumerate(self._clients)
        }

    def update_metrics(self) -> None:
        """Publish per-connection metrics, counting our own success/failure.

        The caller (``services/system.py``) treats this as best-effort and
        swallows exceptions, so without these counters a publisher that throws
        every tick would freeze every per-connection gauge at its last value
        with nothing to show for it — including the gauge
        ``QuoteFacadeDataStalled`` reads.
        """
        try:
            self._publish_metrics()
        except Exception as exc:
            if _METRIC_PUBLISH_ERRORS is not None:
                _METRIC_PUBLISH_ERRORS.inc()
            if not self._metrics_publish_failed:
                # Log the transition only; this runs on every metrics tick.
                self._metrics_publish_failed = True
                logger.error("quote_pool_metrics_publish_failed", error=str(exc))
            return
        if self._metrics_publish_failed:
            self._metrics_publish_failed = False
            logger.info("quote_pool_metrics_publish_recovered")
        if _METRIC_PUBLISHED is not None:
            _METRIC_PUBLISHED.inc()

    def _publish_metrics(self) -> None:
        """Push per-connection metrics to Prometheus gauges.

        Also computes the P1-d pool-degraded rollup: if >50% of slots are
        unhealthy for ``_pool_degraded_alert_after_s`` seconds, set
        ``hft_quote_pool_degraded`` and emit a CRITICAL log once. The alert
        clears as soon as the pool returns to majority-healthy so dashboards
        can correlate alert windows with recovery.

        What counts as unhealthy depends on whether the market is open. During
        a session any non-CONNECTED slot counts. Outside one, a slot that is
        merely DEGRADED is just a feed that has nothing to carry, so only
        RECOVERING/DISCONNECTED slots count -- see the gate below.
        """
        _ensure_metrics()
        now = time.monotonic()
        n_slots = len(self._slots)
        n_unhealthy = 0
        n_hard_down = 0
        for slot in self._slots:
            cid = str(slot.conn_id)
            if _METRIC_SUBSCRIBED is not None:
                _METRIC_SUBSCRIBED.labels(conn_id=cid).set(getattr(slot.facade, "subscribed_count", 0))
            if _METRIC_LOGGED_IN is not None:
                _METRIC_LOGGED_IN.labels(conn_id=cid).set(1 if slot.facade.logged_in else 0)
            if _METRIC_LAST_DATA_AGE is not None:
                _METRIC_LAST_DATA_AGE.labels(conn_id=cid).set(now - slot.last_data_mono)
            if _METRIC_CONN_STATE is not None:
                _METRIC_CONN_STATE.labels(conn_id=cid).set(int(slot.state))
            if slot.state != FacadeState.CONNECTED:
                n_unhealthy += 1
                # DEGRADED is the pure staleness state; RECOVERING and
                # DISCONNECTED both mean the connection itself is in
                # trouble. FacadeState is ordered by severity, so one
                # comparison separates "no data arrived" from "the link
                # is down" -- see the alert gate below for why that
                # distinction decides whether this is evidence at all.
                if slot.state >= FacadeState.RECOVERING:
                    n_hard_down += 1
        # P1-d: pool-level rollup
        fraction = (n_unhealthy / n_slots) if n_slots > 0 else 0.0
        if _METRIC_POOL_DEGRADED_FRACTION is not None:
            _METRIC_POOL_DEGRADED_FRACTION.set(fraction)
        # A stale feed is only evidence of a fault while the market is open.
        # This is the same split ``check_facade_health`` already applies to the
        # gap-driven reconnect trigger ("a feed gap only proves a broken
        # connection while the session is open; a DISCONNECTED slot is proof on
        # its own"), which this rollup never applied to its own alert.
        #
        # Every TAIFEX close therefore read as a pool outage: all four slots
        # aged into DEGRADED with no ticks to refresh them, and 300s later the
        # CRITICAL fired. Measured 2026-08-31..2026-09-07 -- 20 of 20 firings
        # were closes, at 05:50Z (day close 13:45 CST), 06:39Z (odd-lot close)
        # and 21:05Z (night close 05:00 CST) to the second, and Prometheus
        # ``hft_quote_conn_state`` shows every slot at 1/DEGRADED and none ever
        # at 3/DISCONNECTED across those windows. A detector that fires on the
        # ordinary end of every session cannot report the outage that hides in
        # it.
        #
        # Outside a session only a slot that is actually down counts, so a real
        # pool failure at 05:05 CST still alerts. ``session_open_now`` covers
        # both TAIFEX sessions (day 08:45-13:45, night 15:00-05:00) and is
        # evaluated only once a majority is already unhealthy, so the healthy
        # tick costs no calendar lookup.
        majority_unhealthy = n_slots > 0 and (2 * n_unhealthy) > n_slots
        if majority_unhealthy and not self.session_open_now():
            majority_unhealthy = (2 * n_hard_down) > n_slots
        if majority_unhealthy:
            if self._pool_degraded_since_mono == 0.0:
                # First tick of the degradation window — start the timer.
                self._pool_degraded_since_mono = now
            elif (
                not self._pool_degraded_alerted
                and (now - self._pool_degraded_since_mono) >= self._pool_degraded_alert_after_s
            ):
                # We have been majority-degraded for long enough — fire
                # the CRITICAL log exactly once until we recover. Keep the
                # gauge raised for the entire window.
                self._pool_degraded_alerted = True
                logger.critical(
                    "quote_pool_degraded",
                    n_slots=n_slots,
                    n_unhealthy=n_unhealthy,
                    n_hard_down=n_hard_down,
                    fraction=fraction,
                    duration_s=now - self._pool_degraded_since_mono,
                    threshold_s=self._pool_degraded_alert_after_s,
                    hint="Quote pool has lost majority connectivity; check Shioaji broker session / reconnect logs",
                )
            if _METRIC_POOL_DEGRADED is not None:
                _METRIC_POOL_DEGRADED.set(1.0 if self._pool_degraded_alerted else 0.0)
        else:
            # Recovery: clear timer + alert state, drop the gauge.
            if self._pool_degraded_alerted:
                logger.warning(
                    "quote_pool_degraded_cleared",
                    n_slots=n_slots,
                    n_unhealthy=n_unhealthy,
                    n_hard_down=n_hard_down,
                )
            self._pool_degraded_since_mono = 0.0
            self._pool_degraded_alerted = False
            if _METRIC_POOL_DEGRADED is not None:
                _METRIC_POOL_DEGRADED.set(0.0)

    # ── Options auto-refresh ─────────────────────────────────────────────

    def _load_options_from_cache(self) -> list[dict[str, Any]]:
        """Load TXO option contracts from the local contract cache.

        Falls back to live Shioaji API if cache is empty or stale.
        """
        cache_path = os.getenv("HFT_CONTRACT_CACHE_PATH", "config/contracts.json")
        try:
            import json

            with open(cache_path) as f:
                data = json.load(f)
            contracts = data.get("contracts", [])
            opts = [c for c in contracts if c.get("type") == "option" and c.get("root") == "TXO"]
            if opts:
                logger.debug("options_loaded_from_cache", count=len(opts))
                return opts
        except (FileNotFoundError, json.JSONDecodeError, KeyError):
            pass

        # Fallback: query Shioaji API directly
        for c in self._clients:
            if not c.logged_in or not getattr(c._client, "api", None):
                continue
            try:
                raw = list(c._client.api.Contracts.Options.TXO)
                return [
                    {
                        "code": getattr(o, "code", ""),
                        "delivery_date": getattr(o, "delivery_date", ""),
                        "strike": getattr(o, "strike_price", None),
                        "right": getattr(o.option_right, "value", None),
                        "reference": getattr(o, "reference", None),
                    }
                    for o in raw
                ]
            except Exception as exc:
                logger.warning("options_api_fallback_failed", error=str(exc))
        return []

    def _option_target_groups(self) -> list[int]:
        groups = list(range(1, self._num_conns))
        return groups or [0]

    def _build_option_symbols(
        self,
        base_symbols: list[dict[str, Any]],
        calls: list[dict[str, Any]],
        puts: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], int]:
        symbols: list[dict[str, Any]] = []
        for s in base_symbols:
            entry = dict(s)
            entry["group"] = 0
            symbols.append(entry)

        group_capacity = {g: _MAX_SUBSCRIPTIONS_PER_CONN for g in range(self._num_conns)}
        if 0 in group_capacity:
            group_capacity[0] -= len(base_symbols)
            if group_capacity[0] < 0:
                raise ValueError(
                    f"Group 0 has {len(base_symbols)} symbols, exceeds {_MAX_SUBSCRIPTIONS_PER_CONN} limit"
                )

        calls_by_strike = {float(c.get("strike", 0)): c for c in calls if c.get("strike") is not None}
        puts_by_strike = {float(c.get("strike", 0)): c for c in puts if c.get("strike") is not None}
        strikes = sorted(set(calls_by_strike) | set(puts_by_strike))
        target_groups = self._option_target_groups()
        trimmed = 0

        for idx, strike in enumerate(strikes):
            target_group = target_groups[idx % len(target_groups)]
            entries: list[dict[str, Any]] = []
            call = calls_by_strike.get(strike)
            put = puts_by_strike.get(strike)
            if call is not None:
                entries.append({"code": call["code"], "exchange": "OPT", "group": target_group})
            if put is not None:
                entries.append({"code": put["code"], "exchange": "OPT", "group": target_group})
            if not entries:
                continue
            if group_capacity[target_group] < len(entries):
                trimmed += len(entries)
                continue
            symbols.extend(entries)
            group_capacity[target_group] -= len(entries)

        return symbols, trimmed

    def refresh_options_symbols(self, cb: Callable[..., Any] | None = None) -> bool:
        """Regenerate the options YAML if the nearest TXO expiry has changed.

        Uses ``self._user_callback`` (set by ``subscribe_all``) for resubscription.
        The ``cb`` parameter is accepted for backward compatibility but ignored
        in favor of the instance-level callback to avoid stale closure captures.

        Reads from contract cache first (no API call needed), falls back
        to live API.  Uses ``reference`` price to compute ATM and filters
        strikes to ATM ± ``HFT_OPTIONS_STRIKE_RANGE`` (default: all).

        Returns True if symbols were updated and resubscribed.
        """
        if not self._clients:
            return False

        with self._refresh_lock:
            opts = self._load_options_from_cache()
            if not opts:
                logger.warning("options_refresh_no_contracts")
                return False

            # Find nearest non-expired expiry. Drop dates < today so a stale
            # broker contract cache (containing already-expired chains) cannot
            # bait the auto-refresh into mass-subscribing dead options.
            # Cache uses 'YYYY/MM/DD' or 'YYYY-MM-DD'; parse before comparing.
            from datetime import date as _date

            today = _date.today()

            def _parse_delivery(value: str) -> _date | None:
                value = value.strip().replace("/", "-")
                if len(value) != 10:
                    return None
                try:
                    return _date.fromisoformat(value)
                except ValueError:
                    return None

            active: dict[str, _date] = {}
            for c in opts:
                raw = str(c.get("delivery_date", ""))
                parsed = _parse_delivery(raw)
                if parsed is not None and parsed >= today:
                    active[raw] = parsed
            if not active:
                logger.warning("options_refresh_no_active_expiry", cache_dates_seen=len(opts))
                return False
            dates = sorted(active.keys(), key=lambda k: active[k])
            nearest_date = dates[0]

            if self._options_expiry == nearest_date:
                logger.debug("options_refresh_no_change", expiry=nearest_date)
                return False

            logger.info(
                "options_expiry_changed",
                old_expiry=self._options_expiry,
                new_expiry=nearest_date,
            )

            nearest = [c for c in opts if str(c.get("delivery_date", "")) == nearest_date]

            # Optional ATM filtering via HFT_OPTIONS_STRIKE_RANGE
            strike_range = int(os.getenv("HFT_OPTIONS_STRIKE_RANGE", "0"))  # 0 = all
            if strike_range > 0:
                # Centre on the underlying future, never on option premiums: an option contract's
                # ``reference`` is its own premium. No underlying price -> keep the current chain.
                from hft_platform.config._symbols_expansion import pick_underlying_price, underlying_on_chain_scale

                atm, atm_source = pick_underlying_price("TXO", nearest, self._contract_index())
                if atm is None:
                    logger.error("options_refresh_no_underlying", expiry=nearest_date, strike_range=strike_range)
                    return False
                strikes = sorted(set(float(c["strike"]) for c in nearest if c.get("strike")))
                if strikes and not underlying_on_chain_scale(atm, strikes):
                    # A unit slip would centre the window on the wrong strikes AND mark this expiry as done, so a
                    # corrected reference could never retry. Keep the current chain and leave _options_expiry alone.
                    logger.error(
                        "options_refresh_underlying_scale_mismatch",
                        expiry=nearest_date,
                        atm=atm,
                        atm_source=atm_source,
                        strike_low=strikes[0],
                        strike_high=strikes[-1],
                    )
                    return False
                if strikes:
                    atm_idx = min(range(len(strikes)), key=lambda i: abs(strikes[i] - atm))
                    lo = max(atm_idx - strike_range, 0)
                    hi = min(atm_idx + strike_range, len(strikes) - 1)
                    allowed = set(strikes[lo : hi + 1])
                    nearest = [c for c in nearest if c.get("strike") is not None and float(c["strike"]) in allowed]
                    logger.info(
                        "options_strike_filter",
                        atm=atm,
                        atm_source=atm_source,
                        range=strike_range,
                        strikes_before=len(strikes),
                        strikes_after=len(allowed),
                    )

            calls = sorted(
                [c for c in nearest if c.get("right") == "C"],
                key=lambda c: float(c.get("strike", 0)),
            )
            puts = sorted(
                [c for c in nearest if c.get("right") == "P"],
                key=lambda c: float(c.get("strike", 0)),
            )

            # Preserve group 0 (non-option symbols) and spread option strike pairs
            # across the remaining quote connections. Each strike keeps its call/put
            # pair on the same group so individual groups stay mixed and balanced.
            base_symbols = [s for s in self._all_symbols if s.get("group", 0) == 0]
            try:
                symbols, trimmed = self._build_option_symbols(base_symbols, calls, puts)
            except ValueError as exc:
                logger.error("options_refresh_group_overflow", error=str(exc))
                return False

            # Validate connection limits
            for g in range(self._num_conns):
                count = sum(1 for s in symbols if s.get("group") == g)
                if count > _MAX_SUBSCRIPTIONS_PER_CONN:
                    logger.error(
                        "options_refresh_group_overflow",
                        group=g,
                        count=count,
                        limit=_MAX_SUBSCRIPTIONS_PER_CONN,
                    )
                    return False

            # Write the auto-refreshed snapshot to a sidecar path — never to
            # the canonical input file. ``_resolve_runtime_snapshot_path`` honours
            # ``HFT_SYMBOLS_RUNTIME_SNAPSHOT`` and refuses to clobber the
            # canonical INPUT (``self._symbols_input_path``) even if an operator
            # accidentally points it there. See module-level docstring on
            # ``_DEFAULT_RUNTIME_SNAPSHOT_PATH`` for the 2026-04-27 incident
            # context (B2 metadata gap).
            out_path = _resolve_runtime_snapshot_path(self._symbols_input_path)
            try:
                # Ensure parent dir exists (default sidecar lives under
                # gitignored ``data/`` which may not exist on a fresh clone).
                parent = os.path.dirname(out_path)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                with open(out_path, "w") as f:
                    f.write("# Auto-refreshed by QuoteConnectionPool\n")
                    f.write(f"# Source canonical: {self._symbols_input_path}\n")
                    f.write(f"# TXO nearest expiry: {nearest_date}\n")
                    f.write(f"# Group 0: Base ({len(base_symbols)})\n")
                    option_groups = self._option_target_groups()
                    f.write(f"# Option groups: {option_groups}\n")
                    f.write(f"# Trimmed options: {trimmed}\n\n")
                    yaml.dump({"symbols": symbols}, f, default_flow_style=False, allow_unicode=True)
            except Exception as exc:
                logger.error("options_refresh_write_failed", error=str(exc), out_path=out_path)
                return False

            self._options_expiry = nearest_date
            self._all_symbols = symbols

            # Rebuild shard files and reload each connection's config
            groups: dict[int, list[dict[str, Any]]] = {i: [] for i in range(self._num_conns)}
            for sym in symbols:
                g = sym.get("group", 0)
                if 0 <= g < self._num_conns:
                    groups[g].append(sym)

            for group_id in range(self._num_conns):
                shard_path = self._shard_paths[group_id] if group_id < len(self._shard_paths) else None
                if shard_path:
                    with open(shard_path, "w") as f:
                        yaml.safe_dump({"symbols": groups[group_id]}, f, sort_keys=False)

            # Update FacadeSlot symbol sets to reflect new option symbols
            for group_id in range(self._num_conns):
                if group_id < len(self._slots):
                    new_codes = {str(s.get("code", "")) for s in groups.get(group_id, []) if s.get("code")}
                    self._slots[group_id].symbols = new_codes

            # Reload config and resubscribe each connection (with callback wrapper).
            # Unsubscribe old symbols first to prevent broker-side subscription leak.
            active_cb = self._user_callback
            resubscribed = 0
            for i, facade in enumerate(self._clients):
                try:
                    # Unsubscribe old symbols before reloading config
                    if facade.logged_in:
                        sub_mgr = facade._client._subscriptions()
                        old_codes = set(facade._client.subscribed_codes)
                        for sym in facade._client.symbols:
                            code = sym.get("code")
                            if code and code in old_codes:
                                try:
                                    sub_mgr._unsubscribe_symbol(sym)
                                except Exception:
                                    pass
                    facade._client._load_config()
                    # Reset local subscription counters so subscribe_basket() doesn't
                    # immediately hit the MAX_SUBSCRIPTIONS guard on the second call.
                    # Mirrors what _resubscribe_all() does in subscription_manager.py.
                    # D2: in-place clear preserves object identity for peer readers.
                    facade._client.subscribed_codes.clear()
                    facade._client.subscribed_count = 0
                    if facade.logged_in and active_cb is not None:
                        slot = self._slots[i] if i < len(self._slots) else None
                        wrapped_cb = self._make_callback_wrapper(slot, active_cb) if slot is not None else active_cb
                        facade.subscribe_basket(wrapped_cb)
                        if slot is not None:
                            slot.last_data_mono = time.monotonic()
                        resubscribed += 1
                except Exception as exc:
                    logger.error("options_refresh_reload_failed", conn_id=i, error=str(exc))

            logger.info(
                "options_refresh_complete",
                expiry=nearest_date,
                total_symbols=len(symbols),
                calls=len(calls),
                puts=len(puts),
                trimmed=trimmed,
                resubscribed=resubscribed,
            )
            return True

    # ------------------------------------------------------------------ #
    # Universe roll: follow ``symbols.list`` when a contract settles
    # ------------------------------------------------------------------ #

    @property
    def universe_rolled(self) -> bool:
        """True once this pool has adopted a universe other than the file's."""
        return self._universe_rolled

    def set_universe_listener(self, listener: Callable[[list[dict[str, Any]]], None] | None) -> None:
        """Register a callback fired with the new universe after every roll.

        ``services/bootstrap`` uses it to keep ``SymbolMetadata`` in step, so a
        code that was subscribed a second ago is priced by the same metadata the
        subscription came from.
        """
        self._universe_listener = listener

    def _symbols_list_path(self) -> str:
        """Return the ``symbols.list`` that produced the canonical universe."""
        candidate = os.path.join(os.path.dirname(self._symbols_input_path), "symbols.list")
        if os.path.isfile(candidate):
            return candidate
        return DEFAULT_LIST_PATH

    def report_option_chain_coverage(self) -> list[Any]:
        """Publish ``option_chain_atm_coverage{expiry}`` for the subscribed TXO chain, monthly and weekly (F3).

        1 = the expiry's strikes reach both F-500 and F+500, 0 = they do not, -1 = no underlying price to judge by.
        A chain that stops below the money cannot give an implied volatility; the research audit found that on most
        recorded days, a night later. This says so when the subscription is made. Reads the contract cache the hourly
        refresh already writes (no SDK call), so it is safe on the refresh thread. Returns the per-expiry coverage.
        """
        from hft_platform.config._symbols_expansion import TXO_WEEKLY_ROOTS, pick_underlying_price
        from hft_platform.config.option_chain_coverage import chain_coverage
        from hft_platform.core.market_calendar import taifex_delivery_cutoff

        index = self._contract_index()
        # After 13:30 on a delivery day the settled TXF must not be the reference; see roll_universe.
        index.as_of = taifex_delivery_cutoff(timebase.now_ns())
        # What the broker accepted, not what was configured: a failed subscribe leaves the chain short.
        codes = sorted(self.subscribed_codes)
        # The monthly TXO and its weeklies share one underlying (the nearest TXF); each expiry is judged on its own.
        roots = ("TXO", *TXO_WEEKLY_ROOTS)
        chain_rows = [
            row for code in codes if (row := index.by_code.get(code)) and str(row.get("root") or "").upper() in roots
        ]
        reference, source = pick_underlying_price("TXO", chain_rows, index)
        coverage = chain_coverage(codes, index.by_code, reference, root=roots)
        self._publish_chain_coverage(coverage, source)
        return coverage

    def _publish_chain_coverage(self, coverage: list[Any], reference_source: str) -> None:
        _ensure_metrics()
        current = {item.expiry: item.gauge_value for item in coverage}
        gauge = _METRIC_ATM_COVERAGE
        if gauge is not None:
            for expiry, value in current.items():
                gauge.labels(expiry=expiry).set(value)
            for expiry in self._chain_coverage_last.keys() - current.keys():
                try:
                    gauge.remove(expiry)  # an expiry that rolled off must not keep reporting its last value
                except KeyError:
                    pass
        if current == self._chain_coverage_last:
            return
        self._chain_coverage_last = current
        detail = [
            {
                "expiry": item.expiry,
                "contracts": item.contracts,
                "min_strike": item.min_strike,
                "max_strike": item.max_strike,
                "gauge": item.gauge_value,
            }
            for item in coverage
        ]
        reference = coverage[0].reference if coverage else None
        if any(value == 0 for value in current.values()):
            logger.warning(
                "option_chain_atm_coverage_missing", reference=reference, source=reference_source, expiries=detail
            )
        else:
            logger.info("option_chain_atm_coverage", reference=reference, source=reference_source, expiries=detail)

    def _contract_index(self) -> Any:
        """Build a ``ContractIndex`` from the broker contract cache on disk.

        The cache is what the hourly contract refresh already writes, so a roll
        needs no SDK call of its own — and cannot collide with the SDK's
        single-borrow contract store.
        """
        import json

        from hft_platform.config._symbols_types import ContractIndex

        cache_path = os.getenv("HFT_CONTRACT_CACHE_PATH", DEFAULT_CONTRACT_CACHE)
        with open(cache_path) as fh:
            data = json.load(fh)
        contracts = data.get("contracts", []) if isinstance(data, dict) else []
        index = ContractIndex(contracts=list(contracts))
        # A rebuild with no underlying price must fail (the roll then keeps the running universe) rather than
        # centre the option window on a median-strike guess.
        index.require_underlying = True
        return index

    @staticmethod
    def _delivery_lookup(index: Any) -> Callable[[str], dt.date | None]:
        """Map a code to its delivery date using the broker's own contract row."""
        by_code = getattr(index, "by_code", {}) or {}

        def delivery_of(code: str) -> dt.date | None:
            row = by_code.get(code)
            if not isinstance(row, dict):
                return None
            for key in ("delivery_date", "expiry", "due_date", "maturity_date"):
                raw = str(row.get(key) or "").strip().replace("/", "-")
                if len(raw) != 10:
                    continue
                try:
                    return dt.date.fromisoformat(raw)
                except ValueError:
                    continue
            return None

        return delivery_of

    @classmethod
    def _front_month_disagreements(cls, symbols: list[dict[str, Any]], index: Any, *, now_ns: int) -> list[str]:
        """Cross-check each futures root in ``symbols`` against the exchange rule.

        The rebuild trusts the contract cache for "which month is front". The
        cache has been wrong before (2026-11-02: every TXF row missing), so the
        broker's front delivery date for every futures root the universe uses
        must equal the one the TAIFEX rule derives. A disagreement refuses the
        roll; see ``core.front_month.front_month_disagreement``.
        """
        from hft_platform.config._symbols_types import derive_root
        from hft_platform.core.front_month import front_month_disagreement

        futures_by_root = getattr(index, "futures_by_root", {}) or {}
        by_code = getattr(index, "by_code", {}) or {}
        roots: set[str] = set()
        for entry in symbols:
            code = str(entry.get("code") or "").strip()
            row = by_code.get(code)
            if not isinstance(row, dict):
                continue
            kind = str(row.get("type") or row.get("security_type") or "").lower()
            if kind not in {"future", "fut", "futures"}:
                continue
            roots.add(str(row.get("root") or derive_root(code)).upper())

        delivery_of = cls._delivery_lookup(index)
        reasons: list[str] = []
        for root in sorted(roots):
            pairs = [
                (str(row.get("code") or ""), delivery_of(str(row.get("code") or "")))
                for row in futures_by_root.get(root, [])
                if isinstance(row, dict)
            ]
            if len({delivery for _code, delivery in pairs if delivery is not None}) < 2:
                # A weekly series (``MX1``, ``MX2``...) lists one delivery date
                # under its own root; the monthly rule does not describe it.
                continue
            reason = front_month_disagreement(root, pairs, now_ns=now_ns)
            if reason is not None:
                reasons.append(f"front month disagrees with the TAIFEX rule: {reason}")
        return reasons

    def _current_groups(self) -> dict[int, list[dict[str, Any]]]:
        groups: dict[int, list[dict[str, Any]]] = {i: [] for i in range(self._num_conns)}
        for sym in self._all_symbols:
            group_id = sym.get("group", 0)
            if isinstance(group_id, int) and 0 <= group_id < self._num_conns:
                groups[group_id].append(sym)
        return groups

    def roll_universe(self, *, live: bool | None = None, now_ns: int | None = None) -> bool:
        """Rebuild the universe from ``symbols.list`` and adopt it if it changed.

        Returns True when a new universe was adopted. Refuses — leaving the
        running universe untouched — when the rebuild errors, when the result
        fails :func:`validate_universe`, or when it cannot be placed on the
        connections. Every refusal keeps today's working subscriptions, which is
        the fail-closed direction for a feed.

        At boot (``live=False``) "today's subscriptions" do not exist yet: the
        pool holds the canonical ``symbols.yaml``, which nothing keeps current.
        So a refused boot roll falls back to the last universe that did pass
        validation (:meth:`_adopt_last_good_universe`) and only keeps the
        canonical file when that is missing or itself settled.

        ``live`` decides whether the broker is touched. The default infers it:
        with facades logged in, the roll unsubscribes settled codes and
        subscribes new ones; before login (boot) it only rewrites the shards the
        facades are about to read.

        While a session is open the rebuild still runs and is validated (so
        ``hft_quote_pool_universe_last_valid_timestamp_seconds`` keeps moving),
        but a change is applied only if the running universe is the canonical
        fallback: then the feed is already wrong and repairing it beats waiting
        for the close.
        """
        from hft_platform.config.symbols import build_symbols
        from hft_platform.config.universe_plan import (
            UniversePlanError,
            plan_shards,
            validate_universe,
        )
        from hft_platform.core.market_calendar import taifex_delivery_cutoff

        if live is None:
            live = any(getattr(facade, "logged_in", False) for facade in self._clients)

        # A live roll changes subscriptions on four facades at once. Outside a
        # session (and outside the pre-open lead) that costs nothing; inside
        # one it would churn the book mid-trade. ``reconnect_allowed`` covers
        # both windows and fails open, so an unanswerable calendar defers the
        # roll rather than running it at a bad time.
        in_session = bool(live and self.reconnect_allowed())
        roll_now_ns = now_ns if now_ns is not None else timebase.now_ns()
        cutoff = taifex_delivery_cutoff(roll_now_ns)

        with self._refresh_lock:
            try:
                index = self._contract_index()
            except Exception as exc:  # noqa: BLE001 — cache missing/corrupt must not kill the caller
                logger.warning("universe_roll_contract_cache_unreadable", error=str(exc))
                return self._roll_failed("no_contracts", live=live, in_session=in_session, cutoff=cutoff)
            # ``@front`` must mean what ``validate_universe`` means by
            # "still trading" (core/front_month.py), or every delivery day
            # from 13:30 to midnight builds a universe it then refuses.
            index.as_of = cutoff

            list_path = self._symbols_list_path()
            build_result = build_symbols(list_path, index)
            delivery_of = self._delivery_lookup(index)
            degraded: set[str] = set()
            if build_result.errors and self._hold_unpriced_option_windows(build_result, index, delivery_of, cutoff):
                degraded.update(build_result.unpriced_option_roots)
            # Short of a requested option chain, held or not listed: degraded, see _degraded_option_roots.
            degraded.update(getattr(build_result, "missing_option_roots", None) or ())
            if build_result.errors:
                logger.warning(
                    "universe_roll_build_failed",
                    list_path=list_path,
                    errors=build_result.errors[:5],
                )
                return self._roll_failed("build_errors", live=live, in_session=in_session, cutoff=cutoff)

            errors = validate_universe(
                build_result.symbols,
                delivery_of=delivery_of,
                cutoff=cutoff,
                num_conns=self._num_conns,
                per_conn_cap=_MAX_SUBSCRIPTIONS_PER_CONN,
            )
            errors.extend(self._front_month_disagreements(build_result.symbols, index, now_ns=roll_now_ns))
            if errors:
                logger.error(
                    "universe_roll_refused",
                    reasons=errors[:5],
                    rebuilt_count=len(build_result.symbols),
                    delivery_cutoff=cutoff.isoformat(),
                )
                return self._roll_failed("refused", live=live, in_session=in_session, cutoff=cutoff)

            try:
                plan = plan_shards(
                    self._current_groups(),
                    build_result.symbols,
                    num_conns=self._num_conns,
                    per_conn_cap=_MAX_SUBSCRIPTIONS_PER_CONN,
                )
            except UniversePlanError as exc:
                logger.error("universe_roll_unplaceable", error=str(exc))
                return self._roll_failed("unplaceable", live=live, in_session=in_session, cutoff=cutoff)

            self._set_universe_last_valid()
            deliveries = self._deliveries_for(build_result.symbols, delivery_of)

            if not plan.changed:
                logger.debug("universe_roll_no_change", symbols=len(build_result.symbols))
                if self._universe_source != "list":
                    # The running universe equals a validated rebuild: it is
                    # current, whatever file it was read from.
                    self._set_universe_source("list")
                if not degraded:
                    self._write_last_good_universe(build_result.symbols, deliveries, cutoff=cutoff)
                self._degraded_option_roots = frozenset(degraded)
                self._bump_universe_roll_metric("no_change")
                return False

            # A held or missing option chain that this rebuild now has in full is a degraded feed being repaired,
            # like a canonical fallback: waiting for the close would leave the options out for the whole session.
            repaired_roots = sorted(self._degraded_option_roots - degraded)
            if in_session and self._universe_source != "canonical" and not repaired_roots:
                logger.debug("universe_roll_deferred_session_open", pending_added=len(plan.added_codes))
                self._bump_universe_roll_metric("deferred_session")
                return False
            if in_session:
                logger.warning(
                    "universe_roll_repair_in_session",
                    reason=(
                        f"option chain(s) {', '.join(repaired_roots)} available again"
                        if repaired_roots
                        else "running universe is the canonical fallback"
                    ),
                    added_count=len(plan.added_codes),
                    removed_count=len(plan.removed_codes),
                )

            self._apply_universe(plan, live=live, cutoff=cutoff)
            self._set_universe_source("list")
            if not degraded:
                # An incomplete (degraded) universe must not replace a complete last-good one.
                self._write_last_good_universe(build_result.symbols, deliveries, cutoff=cutoff)
            self._degraded_option_roots = frozenset(degraded)
            return True

    def _hold_unpriced_option_windows(
        self,
        build_result: Any,
        index: Any,
        delivery_of: Callable[[str], dt.date | None],
        cutoff: dt.date,
    ) -> bool:
        """Keep the running option window for a chain that has no underlying price, so the rest still rolls.

        ``require_underlying`` refuses to centre an option window on a guess. If that refusal failed the whole
        build, a missing or mis-scaled TXF reference (the cache holds none until the first contract refresh after
        a deploy) would also block the futures roll every 10 minutes. When every build error is such a refusal,
        the running codes of the affected roots that the cache still lists with an unpassed delivery date are carried
        into the rebuild and the errors are cleared; any other error leaves the build failed. Mutates ``build_result``.
        Returns True when the errors were cleared this way: the rebuilt universe is then incomplete, even when nothing
        could be held.
        """
        from hft_platform.config._symbols_expansion import OPTION_ROOT_FAMILIES

        unpriced = set(build_result.unpriced_option_errors)
        if not unpriced or any(error not in unpriced for error in build_result.errors):
            return False
        roots: set[str] = set()
        for rule_root in build_result.unpriced_option_roots:
            roots.update(OPTION_ROOT_FAMILIES.get(rule_root, (rule_root,)))
        by_code = getattr(index, "by_code", {}) or {}
        rebuilt = {str(entry.get("code") or "") for entry in build_result.symbols}
        held: list[dict[str, Any]] = []
        dropped_settled = 0
        dropped_unverified = 0
        for sym in self._all_symbols:
            code = str(sym.get("code") or "").strip()
            if not code or code in rebuilt:
                continue
            row = by_code.get(code)
            row_root = str(row.get("root") or "").upper() if isinstance(row, dict) else ""
            if not (row_root in roots if row_root else any(code.startswith(r) for r in roots)):
                continue
            # Only a code the broker still lists, with a delivery date that has not passed, is held. A code missing
            # from the cache (the broker delists a settled option) or without a date cannot be shown to be live,
            # and validate_universe, reading the same cache, would not catch it either.
            delivery = delivery_of(code) if isinstance(row, dict) else None
            if delivery is None:
                dropped_unverified += 1
                continue
            if delivery < cutoff:
                dropped_settled += 1
                continue
            entry = dict(sym)
            entry.pop("group", None)
            held.append(entry)
            rebuilt.add(code)
        build_result.symbols.extend(held)
        build_result.errors.clear()
        logger.error(
            "universe_roll_option_window_held",
            reason="no underlying price for the option window",
            roots=sorted(roots),
            held_count=len(held),
            dropped_settled=dropped_settled,
            dropped_unverified=dropped_unverified,
            errors=sorted(unpriced)[:5],
        )
        return True

    def _roll_failed(self, result: str, *, live: bool, in_session: bool, cutoff: dt.date) -> bool:
        """Record a refused roll; at boot, fall back to the last good universe.

        Caller holds ``_refresh_lock``. A live refusal keeps the running
        universe (fail-closed for a feed). A boot refusal has no running
        universe to keep, only the canonical file, so it tries the last good
        one first.
        """
        del in_session  # a refusal is counted the same inside a session or outside it
        self._bump_universe_roll_metric(result)
        if live:
            return False
        return self._adopt_last_good_universe(cutoff=cutoff, reason=result)

    def _adopt_last_good_universe(self, *, cutoff: dt.date, reason: str) -> bool:
        """Boot from the last validated universe instead of the canonical file.

        Codes that have settled since the snapshot was written are dropped
        first, judged by the delivery dates recorded beside it (the contract
        cache is exactly what just failed). Refuses — staying on the canonical
        file, loudly — when the snapshot is missing, unreadable, or what is
        left fails ``validate_universe`` (e.g. nothing is left).
        """
        from hft_platform.config.universe_plan import (
            UniversePlanError,
            plan_shards,
            validate_universe,
        )

        path = self._last_good_universe_path()
        try:
            with open(path) as fh:
                data = yaml.safe_load(fh) or {}
            symbols = data.get("symbols") or []
            raw_deliveries = data.get("deliveries") or {}
            if not isinstance(symbols, list) or not isinstance(raw_deliveries, dict):
                raise ValueError("snapshot has no symbols list / deliveries map")
            deliveries: dict[str, dt.date] = {}
            for code, raw in raw_deliveries.items():
                deliveries[str(code)] = dt.date.fromisoformat(str(raw))
        except FileNotFoundError:
            return self._stay_on_canonical(reason=reason, why="no last-good universe on disk", path=path)
        except Exception as exc:  # noqa: BLE001 — a corrupt snapshot must not kill boot
            return self._stay_on_canonical(reason=reason, why=f"last-good universe unreadable: {exc}", path=path)

        # A weekly option series settles every few days, so a snapshot only a
        # day old already holds settled codes. Drop those (they are what
        # validate_universe would refuse) and keep the rest: a front month that
        # settled is replaced by the ``@next`` entry the same snapshot holds.
        live_symbols = [
            entry
            for entry in symbols
            if isinstance(entry, dict)
            and not (
                (delivery := deliveries.get(str(entry.get("code") or "").strip())) is not None and delivery < cutoff
            )
        ]
        dropped = len(symbols) - len(live_symbols)
        symbols = live_symbols
        errors = validate_universe(
            symbols,
            delivery_of=deliveries.get,
            cutoff=cutoff,
            num_conns=self._num_conns,
            per_conn_cap=_MAX_SUBSCRIPTIONS_PER_CONN,
        )
        if errors:
            return self._stay_on_canonical(
                reason=reason, why=f"last-good universe refused: {'; '.join(errors[:3])}", path=path
            )
        try:
            plan = plan_shards(
                self._current_groups(),
                symbols,
                num_conns=self._num_conns,
                per_conn_cap=_MAX_SUBSCRIPTIONS_PER_CONN,
            )
        except UniversePlanError as exc:
            return self._stay_on_canonical(reason=reason, why=f"last-good universe unplaceable: {exc}", path=path)

        if plan.changed:
            self._apply_universe(plan, live=False, cutoff=cutoff, result="fallback_last_good")
        self._set_universe_source("last_good")
        logger.error(
            "universe_boot_on_last_good",
            reason=reason,
            path=path,
            written_at=str(data.get("written_at") or ""),
            symbols=len(symbols),
            settled_dropped=dropped,
            added_count=len(plan.added_codes),
            removed_count=len(plan.removed_codes),
        )
        self._bump_universe_roll_metric("fallback_last_good")
        return plan.changed

    def _stay_on_canonical(self, *, reason: str, why: str, path: str) -> bool:
        self._set_universe_source("canonical")
        logger.error(
            "universe_boot_on_canonical",
            reason=reason,
            why=why,
            last_good_path=path,
            canonical=self._symbols_input_path,
        )
        self._bump_universe_roll_metric("fallback_canonical")
        return False

    @staticmethod
    def _deliveries_for(
        symbols: list[dict[str, Any]], delivery_of: Callable[[str], dt.date | None]
    ) -> dict[str, dt.date]:
        out: dict[str, dt.date] = {}
        for entry in symbols:
            code = str(entry.get("code") or "").strip()
            if not code:
                continue
            delivery = delivery_of(code)
            if delivery is not None:
                out[code] = delivery
        return out

    def _last_good_universe_path(self) -> str:
        path = os.getenv("HFT_UNIVERSE_LAST_GOOD_PATH", _DEFAULT_LAST_GOOD_UNIVERSE_PATH)
        if _paths_collide(path, self._symbols_input_path):
            # Never write over the canonical input (2026-04-27 B2).
            stem, _ext = os.path.splitext(self._symbols_input_path)
            path = f"{stem}.last_good.yaml"
        return path

    def _write_last_good_universe(
        self, symbols: list[dict[str, Any]], deliveries: dict[str, dt.date], *, cutoff: dt.date
    ) -> None:
        """Persist a validated universe atomically; a failure only logs."""
        path = self._last_good_universe_path()
        tmp = f"{path}.tmp"
        try:
            parent = os.path.dirname(path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            payload = {
                "written_at": dt.datetime.fromtimestamp(timebase.now_s(), tz=dt.UTC).isoformat(),
                "delivery_cutoff": cutoff.isoformat(),
                "source_list": self._symbols_list_path(),
                "deliveries": {code: day.isoformat() for code, day in sorted(deliveries.items())},
                "symbols": [{k: v for k, v in entry.items() if k != "group"} for entry in symbols],
            }
            with open(tmp, "w") as fh:
                yaml.safe_dump(payload, fh, sort_keys=False, allow_unicode=True)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        except Exception as exc:  # noqa: BLE001 — the snapshot is a fallback, not the state
            logger.warning("universe_last_good_write_failed", path=path, error=str(exc))
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def _set_universe_source(self, source: str) -> None:
        self._universe_source = source
        _ensure_metrics()
        gauge = _METRIC_UNIVERSE_SOURCE
        if gauge is None:
            return
        try:
            for name in UNIVERSE_SOURCES:
                gauge.labels(source=name).set(1 if name == source else 0)
        except Exception as exc:  # noqa: BLE001
            logger.debug("operation_fallback", error=str(exc))

    @staticmethod
    def _set_universe_last_valid() -> None:
        _ensure_metrics()
        gauge = _METRIC_UNIVERSE_LAST_VALID
        if gauge is None:
            return
        try:
            gauge.set(timebase.now_s())
        except Exception as exc:  # noqa: BLE001
            logger.debug("operation_fallback", error=str(exc))

    @property
    def universe_source(self) -> str:
        """Where the running universe came from; see ``UNIVERSE_SOURCES``."""
        return self._universe_source

    def _apply_universe(self, plan: Any, *, live: bool, cutoff: dt.date, result: str = "rolled") -> None:
        """Write the planned universe to shards, facades and listeners."""
        new_symbols = [entry for group_id in range(self._num_conns) for entry in plan.groups[group_id]]

        for group_id in range(self._num_conns):
            shard_path = self._shard_paths[group_id] if group_id < len(self._shard_paths) else None
            if not shard_path:
                continue
            with open(shard_path, "w") as fh:
                yaml.safe_dump({"symbols": plan.groups[group_id]}, fh, sort_keys=False)
            if group_id < len(self._slots):
                self._slots[group_id].symbols = {
                    str(sym.get("code")) for sym in plan.groups[group_id] if sym.get("code")
                }

        self._all_symbols = new_symbols
        self._universe_rolled = True
        self._write_universe_snapshot(new_symbols, cutoff=cutoff)

        listener = getattr(self, "_universe_listener", None)
        if listener is not None:
            try:
                listener(list(new_symbols))
            except Exception as exc:  # noqa: BLE001 — a listener must not fail the roll
                logger.warning("universe_roll_listener_failed", error=str(exc))

        resubscribed = 0
        if live:
            for conn_id, facade in enumerate(self._clients):
                try:
                    resubscribed += self._apply_universe_to_facade(conn_id, facade, plan)
                except Exception as exc:  # noqa: BLE001 — one facade must not abort the roll
                    logger.error("universe_roll_facade_failed", conn_id=conn_id, error=str(exc))

        logger.info(
            "universe_rolled",
            symbols=len(new_symbols),
            added=sorted(plan.added_codes)[:10],
            added_count=len(plan.added_codes),
            removed=sorted(plan.removed_codes)[:10],
            removed_count=len(plan.removed_codes),
            per_group={group_id: len(plan.groups[group_id]) for group_id in range(self._num_conns)},
            delivery_cutoff=cutoff.isoformat(),
            live=live,
            facades_updated=resubscribed,
            result=result,
        )
        self._clear_permanent_failure_series(plan.removed_codes)
        if result == "rolled":
            self._bump_universe_roll_metric("rolled")

    @staticmethod
    def _clear_permanent_failure_series(codes: set[str]) -> None:
        """Drop ``feed_subscription_permanent_failures_total{symbol}`` for codes the roll removed.

        The counter only ever grows, so before this a settled code that failed
        to subscribe kept ``FeedSubscriptionPermanentlyFailed`` firing until the
        next restart, long after the roll had replaced it. Removing the series
        is what lets the alert resolve. A code that was capped to ``_other``
        has no series of its own and is skipped.
        """
        if not codes:
            return
        from hft_platform.observability.metrics import MetricsRegistry

        # Never construct the registry here: its __init__ unregisters every
        # custom collector.
        registry = getattr(MetricsRegistry, "_instance", None)
        counter = getattr(registry, "feed_subscription_permanent_failures_total", None)
        if counter is None:
            return
        for code in codes:
            try:
                counter.remove(code)
            except KeyError:
                continue
            except Exception as exc:  # noqa: BLE001 — metrics must not fail a roll
                logger.debug("operation_fallback", error=str(exc))

    def _apply_universe_to_facade(self, conn_id: int, facade: Any, plan: Any) -> int:
        """Unsubscribe this facade's settled codes, subscribe its new ones.

        Codes on both sides of the roll are never touched: re-subscribing a live
        contract to adopt an unrelated month is exactly the churn this avoids.
        """
        if not getattr(facade, "logged_in", False):
            # Its shard file is already rewritten; the reconnect path reads it.
            return 0

        client = facade._client
        # The retry worker must not subscribe a code this roll is removing, nor check membership mid-swap.
        with subscription_lifecycle_lock(client):
            sub_mgr = client._subscriptions()
            removed = set(plan.removed.get(conn_id, ()))
            added = set(plan.added.get(conn_id, ()))

            for sym in list(getattr(client, "symbols", ()) or ()):
                code = str(sym.get("code") or "")
                if code in removed and code in client.subscribed_codes:
                    try:
                        sub_mgr._unsubscribe_symbol(sym)
                    except Exception as exc:  # noqa: BLE001 — a delisted code often refuses
                        logger.debug("universe_roll_unsubscribe_failed", conn_id=conn_id, code=code, error=str(exc))
                    client.subscribed_codes.discard(code)
            client.subscribed_count = len(client.subscribed_codes)
            # A removed code still queued for retry would compete with its replacement for the connection's last slots.
            # Drain-and-re-append keeps the same deque the retry worker reads (each op is GIL-atomic).
            queue = getattr(client, "_failed_sub_symbols", None)
            if removed and queue is not None:
                for _ in range(len(queue)):
                    try:
                        queued = queue.popleft()
                    except (IndexError, AttributeError):
                        break
                    if str(queued.get("code") or "") not in removed:
                        queue.append(queued)

            client._load_config()

            callback = self._user_callback
            slot = self._slots[conn_id] if conn_id < len(self._slots) else None
            wrapped_cb = self._make_callback_wrapper(slot, callback) if (slot is not None and callback) else callback
            subscribed = 0
            failed = 0
            if wrapped_cb is not None:
                for sym in list(getattr(client, "symbols", ()) or ()):
                    code = str(sym.get("code") or "")
                    if code not in added or code in client.subscribed_codes:
                        continue
                    if sub_mgr._subscribe_symbol(sym, wrapped_cb):
                        client.subscribed_codes.add(code)
                        subscribed += 1
                    else:
                        client._failed_sub_symbols.append(sym)
                        failed += 1
            client.subscribed_count = len(client.subscribed_codes)
        if failed and wrapped_cb is not None:
            # The boot-time retry worker exits once its queue drains, so a code refused by a later roll would sit in
            # the queue with nobody to retry it (and the next roll sees no change). Start (or keep) the worker.
            start_retry = getattr(client, "_start_sub_retry_thread", None)
            if callable(start_retry):
                try:
                    start_retry(wrapped_cb)
                except Exception as exc:  # noqa: BLE001 — the queue is kept; the next reconnect retries it too
                    logger.warning("universe_roll_retry_start_failed", conn_id=conn_id, error=str(exc))
        try:
            client._refresh_quote_routes()
        except Exception as exc:  # noqa: BLE001 — routing refresh is best effort
            logger.debug("universe_roll_route_refresh_failed", conn_id=conn_id, error=str(exc))

        logger.info(
            "universe_roll_facade_applied",
            conn_id=conn_id,
            unsubscribed=len(removed),
            subscribed=subscribed,
            subscriptions=client.subscribed_count,
        )
        return 1

    async def run_universe_roll_clock(self, *, interval_s: float = 600.0) -> None:
        """Check for a due universe roll forever, on the engine loop.

        The check itself is a file read plus a rebuild (~2 ms at production
        size), and it runs in a worker thread so neither the read nor the
        broker calls a roll makes can sit on the loop. ``roll_universe``
        defers itself while a session is open, so this clock can tick through
        the trading day without touching a subscription.
        """
        import asyncio

        while True:
            await asyncio.sleep(interval_s)
            try:
                await asyncio.to_thread(self.roll_universe)
            except Exception as exc:  # noqa: BLE001 — the clock outlives any single failure
                logger.warning("universe_roll_clock_failed", error=str(exc))
            # The options refresh thread is off in production (HFT_OPTIONS_REFRESH_S=0), so the coverage gauge
            # is published here, after each roll check, from the subscriptions the roll left in place.
            await asyncio.to_thread(self._report_chain_coverage_safely)

    def _write_universe_snapshot(self, symbols: list[dict[str, Any]], *, cutoff: dt.date) -> None:
        """Write the adopted universe beside the canonical file, never over it."""
        try:
            out_path = _resolve_runtime_snapshot_path(self._symbols_input_path)
            parent = os.path.dirname(out_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(out_path, "w") as fh:
                fh.write("# Auto-rolled by QuoteConnectionPool.roll_universe\n")
                fh.write(f"# Source canonical: {self._symbols_input_path}\n")
                fh.write(f"# Source list: {self._symbols_list_path()}\n")
                fh.write(f"# Delivery cutoff: {cutoff.isoformat()}\n\n")
                yaml.safe_dump({"symbols": symbols}, fh, sort_keys=False, allow_unicode=True)
        except Exception as exc:  # noqa: BLE001 — the snapshot is a record, not the state
            logger.warning("universe_roll_snapshot_write_failed", error=str(exc))

    @staticmethod
    def _bump_universe_roll_metric(result: str) -> None:
        _ensure_metrics()
        counter = _METRIC_UNIVERSE_ROLL
        if counter is None:
            return
        try:
            counter.labels(result=result).inc()
        except Exception as exc:  # noqa: BLE001
            logger.debug("operation_fallback", error=str(exc))

    def _report_chain_coverage_safely(self) -> None:
        """The coverage gauge is a diagnostic: its failure must not end the refresh thread."""
        try:
            self.report_option_chain_coverage()
        except Exception as exc:
            logger.warning("option_chain_coverage_failed", error=str(exc))

    def start_options_refresh_thread(
        self,
        cb: Callable[..., Any] | None = None,
        interval_s: float | None = None,
    ) -> None:
        """Start a background thread that checks for TXO expiry changes.

        Default interval: HFT_OPTIONS_REFRESH_S env var, else 0 (disabled). The universe roll
        (``run_universe_roll_clock``) owns the option subscriptions; this legacy refresh rebuilds them as the
        nearest monthly TXO chain only, so leaving it on by default would drop the weekly chain ``symbols.list``
        asks for. Set HFT_OPTIONS_REFRESH_S > 0 to opt back in.
        """
        if getattr(self, "_options_refresh_running", False):
            return
        if interval_s is None:
            interval_s = float(os.getenv("HFT_OPTIONS_REFRESH_S", "0"))

        if interval_s <= 0:
            logger.info("options_refresh_thread_disabled", interval_s=interval_s)
            return

        self._options_refresh_running = True
        self._refresh_stop_event.clear()

        def _loop() -> None:
            """Refresh the options chain every interval_s; one bad pass must not end the thread (HFT-T001).

            The inner handler keeps a failed refresh from skipping the coverage report; the outer one catches
            whatever else escapes, and the pass is retried on the next wake-up because next_check was not
            advanced.
            """
            # Initial refresh on startup — wait for login to complete
            if self._refresh_stop_event.wait(timeout=30):
                return  # stop requested during initial wait
            try:
                self.refresh_options_symbols()
            except Exception as exc:
                logger.warning("options_refresh_initial_failed", error=str(exc))
            self._report_chain_coverage_safely()

            next_check = time.monotonic() + interval_s
            while not self._refresh_stop_event.is_set():
                # Sleep in short increments via event wait for responsive shutdown
                self._refresh_stop_event.wait(timeout=60)
                try:
                    if self._refresh_stop_event.is_set():
                        break
                    if time.monotonic() >= next_check:
                        try:
                            self.refresh_options_symbols()
                        except Exception as exc:
                            logger.warning("options_refresh_failed", error=str(exc))
                        self._report_chain_coverage_safely()
                        next_check = time.monotonic() + interval_s
                except Exception as exc:
                    logger.warning("options_refresh_loop_failed", error=str(exc), exc_info=True)

        t = threading.Thread(target=_loop, name="options-expiry-refresh", daemon=True)
        t.start()
        self._refresh_thread = t
        logger.info("options_refresh_thread_started", interval_s=interval_s)

    def stop_options_refresh(self) -> None:
        self._options_refresh_running = False
        self._refresh_stop_event.set()
        t = self._refresh_thread
        if t is not None:
            t.join(timeout=10)
            self._refresh_thread = None
