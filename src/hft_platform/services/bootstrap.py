from __future__ import annotations

import asyncio
import os
import socket
import threading
import time
from datetime import date
from typing import TYPE_CHECKING, Any, Callable, Dict, Optional

if TYPE_CHECKING:
    from hft_platform.feed_adapter.protocol import BrokerOrderCodec

from structlog import get_logger

from hft_platform.core import timebase
from hft_platform.core.background_tasks import spawn_retained
from hft_platform.core.pricing import SymbolMetadataPriceScaleProvider
from hft_platform.engine.event_bus import RingBufferBus
from hft_platform.execution.field_map import get_field_map
from hft_platform.execution.gateway import ExecutionGateway
from hft_platform.execution.positions import PositionStore
from hft_platform.execution.reconciliation import ReconciliationService
from hft_platform.execution.router import ExecutionRouter
from hft_platform.feature.engine import FeatureEngine
from hft_platform.feature.profile import load_feature_profile_registry
from hft_platform.feature.rollout import load_feature_rollout_controller
from hft_platform.feed_adapter.normalizer import SymbolMetadata
from hft_platform.hotpath.assembly import MODE_OFF as HOTPATH_OFF
from hft_platform.hotpath.assembly import load_hotpath_config
from hft_platform.observability.latency import LatencyRecorder
from hft_platform.ops.manual_rearm import ManualRearmGate
from hft_platform.ops.platform_inputs import PlatformDegradeInputs
from hft_platform.ops.strategy_governor import parse_persisted_quarantines
from hft_platform.order.adapter import OrderAdapter
from hft_platform.recorder.worker import RecorderService
from hft_platform.risk.admission import MODE_ENFORCE, bind_risk_engine, pending_ledger_mode, refuse_multiple_accounts
from hft_platform.risk.admission_journal import AdmissionJournal
from hft_platform.risk.engine import RiskEngine
from hft_platform.risk.storm_guard import StormGuard
from hft_platform.services._md_sharded import md_workers_from_env
from hft_platform.services.market_data import MarketDataService
from hft_platform.services.registry import ServiceRegistry
from hft_platform.strategy.runner import StrategyRunner

logger = get_logger("bootstrap")

_VALID_BROKERS = frozenset({"shioaji", "fubon"})
_VALID_RUNTIME_ROLES = frozenset({"engine", "maintenance", "monitor", "wal_loader"})
_FEED_ALLOWED_ROLES = frozenset({"engine"})
_ORDER_MODE_ALIASES = {
    "sim": "sim",
    "simulation": "sim",
    "paper": "sim",
    "live": "live",
    "real": "live",
    "disabled": "disabled",
}
_LEGACY_SIM_TRUE = frozenset({"1", "true", "yes", "on", "sim"})
_LEGACY_SIM_FALSE = frozenset({"0", "false", "no", "off", "live", "real"})


def _env_float(name: str, default: float, min_value: float) -> float:
    try:
        value = float(os.getenv(name, str(default)))
    except Exception as exc:
        logger.debug("operation_fallback", error=str(exc))
        value = default
    return max(min_value, value)


def _env_int(name: str, default: int, min_value: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except Exception as exc:
        logger.debug("operation_fallback", error=str(exc))
        value = default
    return max(min_value, value)


def _encode_resp(*parts: str) -> bytes:
    """Encode a RESP command for Redis."""
    payload = [f"*{len(parts)}\r\n".encode("utf-8")]
    for part in parts:
        raw = str(part).encode("utf-8")
        payload.append(f"${len(raw)}\r\n".encode("utf-8"))
        payload.append(raw + b"\r\n")
    return b"".join(payload)


def _read_resp(stream) -> str | int | None:
    """Read a single RESP response from a binary stream."""
    prefix = stream.read(1)
    if not prefix:
        raise RuntimeError("empty redis response")
    if prefix == b"+":
        return stream.readline().rstrip(b"\r\n").decode("utf-8", errors="replace")
    if prefix == b":":
        return int(stream.readline().rstrip(b"\r\n").decode("utf-8", errors="replace"))
    if prefix == b"$":
        size = int(stream.readline().rstrip(b"\r\n").decode("utf-8", errors="replace"))
        if size < 0:
            return None
        payload = stream.read(size)
        stream.read(2)
        return payload.decode("utf-8", errors="replace")
    if prefix == b"-":
        err = stream.readline().rstrip(b"\r\n").decode("utf-8", errors="replace")
        raise RuntimeError(f"redis error: {err}")
    raise RuntimeError(f"unsupported redis response prefix: {prefix!r}")


class _RoleGuardedNoopClient:
    """Non-trading broker client used for non-engine runtime roles."""

    __slots__ = ("runtime_role", "api", "logged_in", "tick_callback")

    def __init__(self, runtime_role: str) -> None:
        self.runtime_role = runtime_role
        self.api = None
        self.logged_in = False
        self.tick_callback = None

    def login(self, *args, **kwargs) -> bool:
        logger.warning("Broker login blocked by runtime role guard", role=self.runtime_role)
        self.logged_in = False
        return False

    def reconnect(self, *args, **kwargs) -> bool:
        logger.warning("Broker reconnect blocked by runtime role guard", role=self.runtime_role)
        return False

    def subscribe_basket(self, cb) -> None:
        self.tick_callback = cb
        logger.warning("Feed subscription blocked by runtime role guard", role=self.runtime_role)

    def fetch_snapshots(self) -> list[Any]:
        return []

    def reload_symbols(self) -> None:
        return None

    def get_exchange(self, symbol: str) -> str:
        return ""

    def resubscribe(self) -> bool:
        return False

    def set_execution_callbacks(self, on_order, on_deal) -> None:
        return None

    def place_order(self, *args, **kwargs) -> dict[str, Any]:
        logger.warning("Order placement blocked by runtime role guard", role=self.runtime_role)
        return {"status": "blocked", "reason": f"runtime_role:{self.runtime_role}"}

    def cancel_order(self, trade: Any) -> dict[str, Any]:
        logger.warning("Order cancel blocked by runtime role guard", role=self.runtime_role)
        return {"status": "blocked", "reason": f"runtime_role:{self.runtime_role}"}

    def update_order(self, trade: Any, price: float | None = None, qty: int | None = None) -> dict[str, Any]:
        logger.warning("Order update blocked by runtime role guard", role=self.runtime_role)
        return {"status": "blocked", "reason": f"runtime_role:{self.runtime_role}"}

    def get_positions(self) -> list[Any]:
        return []

    def get_account_balance(self, account: Any = None) -> dict[str, Any]:
        return {"status": "blocked", "reason": f"runtime_role:{self.runtime_role}"}

    def get_margin(self, account: Any = None) -> dict[str, Any]:
        return {"status": "blocked", "reason": f"runtime_role:{self.runtime_role}"}

    def list_position_detail(self, account: Any = None) -> list[Any]:
        return []

    def list_profit_loss(
        self,
        account: Any = None,
        begin_date: str | None = None,
        end_date: str | None = None,
    ) -> list[Any]:
        return []

    def validate_symbols(self) -> list[str]:
        return []

    def get_contract_refresh_status(self) -> dict[str, Any]:
        return {"status": "blocked", "reason": f"runtime_role:{self.runtime_role}"}

    def close(self, logout: bool = False) -> None:
        self.logged_in = False

    def shutdown(self, logout: bool = False) -> None:
        self.close(logout=logout)


def resolve_order_mode() -> str:
    """Return the canonical order mode or refuse an ambiguous configuration."""
    configured_mode = os.getenv("HFT_ORDER_MODE")
    if configured_mode is None:
        legacy_simulation = os.getenv("HFT_ORDER_SIMULATION")
        if legacy_simulation is None:
            raw = "sim"
        else:
            legacy_value = legacy_simulation.strip().lower()
            if legacy_value in _LEGACY_SIM_TRUE:
                raw = "sim"
            elif legacy_value in _LEGACY_SIM_FALSE:
                raw = "live"
            else:
                raise SystemExit(
                    f"Unsupported HFT_ORDER_SIMULATION={legacy_simulation!r}; expected an explicit boolean"
                )
            os.environ["HFT_ORDER_MODE"] = raw
            logger.warning(
                "normalized_legacy_order_simulation",
                legacy_value=legacy_simulation,
                normalized=raw,
            )
    else:
        raw = configured_mode.strip().lower()
    mode = _ORDER_MODE_ALIASES.get(raw)
    if mode is None:
        raise SystemExit(f"Unsupported HFT_ORDER_MODE={raw!r}; expected sim, live, or disabled")
    if raw != mode:
        os.environ["HFT_ORDER_MODE"] = mode
        logger.warning("normalized_order_mode", original=raw, normalized=mode)
    return mode


def validate_order_mode_safety() -> None:
    """Reject dangerous mode combinations and log warnings for live trading."""
    hft_mode = os.getenv("HFT_MODE", "sim").strip().lower()
    # Normalize "real" → "live" (legacy alias)
    if hft_mode == "real":
        hft_mode = "live"
        os.environ["HFT_MODE"] = "live"
        logger.warning("normalized_mode", original="real", normalized="live")
    order_mode = resolve_order_mode()

    if order_mode == "live":
        if hft_mode not in {"real", "live"}:
            logger.critical(
                "FATAL: HFT_ORDER_MODE=live requires HFT_MODE=real or live",
                hft_mode=hft_mode,
                order_mode=order_mode,
            )
            raise SystemExit(
                "HFT_ORDER_MODE=live with HFT_MODE=sim is invalid. Set HFT_MODE=real to enable live orders."
            )
        confirm = os.getenv("HFT_LIVE_CONFIRM", "").strip().lower()
        if confirm != "yes-i-know":
            logger.critical(
                "LIVE_MODE_BLOCKED: Set HFT_LIVE_CONFIRM=yes-i-know to confirm live trading",
                order_mode=order_mode,
            )
            raise SystemExit(1)
        logger.warning("live_mode_confirmed", order_mode=order_mode)
        logger.critical(
            "LIVE ORDER MODE ACTIVE — real money orders will be placed",
            hft_mode=hft_mode,
            order_mode=order_mode,
        )


def publish_strategy_binding_liveness(strategies: Any, subscribed: set[str]) -> dict[str, int]:
    """Publish ``strategy_bound_live_symbols`` per strategy; return the counts.

    ``subscribed`` is the set of codes the feed actually carries (subscribed
    codes plus resolved alias targets). The overlap with a strategy's own
    ``symbols`` is the only number that answers "can this strategy see anything
    at all" — a strategy pinned to an expired expiry reads 0 here while its
    event counters, its heartbeat and every facade gauge stay green.

    Kept module-level so the invariant is testable without standing up a full
    bootstrap.
    """
    from hft_platform.observability.metrics import get_metrics

    metrics = get_metrics()
    gauge = getattr(metrics, "strategy_bound_live_symbols", None) if metrics is not None else None
    counts: dict[str, int] = {}
    for strategy in strategies:
        strategy_id = str(getattr(strategy, "strategy_id", "UNKNOWN"))
        strat_symbols = set(getattr(strategy, "symbols", set()) or set())
        live = len(strat_symbols & subscribed)
        counts[strategy_id] = live
        if gauge is not None:
            try:
                gauge.labels(strategy_id=strategy_id).set(live)
            except Exception as exc:  # noqa: BLE001
                logger.warning("bound_live_symbols_gauge_failed", strategy_id=strategy_id, error=str(exc))
    return counts


def _is_shadow_enabled_by_config(settings: dict[str, Any] | None = None) -> bool:
    """Check if shadow mode is enabled via YAML config (shadow.enabled: true)."""
    if settings is not None:
        return bool(settings.get("shadow", {}).get("enabled", False))
    return False


def validate_shadow_lock(settings: dict[str, Any] | None = None) -> None:
    """Dual-lock: refuse startup if shadow mode + live order mode are both active.

    Shadow mode can be enabled by EITHER:
    - HFT_ORDER_SHADOW_MODE=1 env var
    - shadow.enabled: true in YAML config (e.g. config/env/shadow/main.yaml)

    Combining shadow with HFT_ORDER_MODE=live/real is contradictory and dangerous.
    """
    shadow = os.getenv("HFT_ORDER_SHADOW_MODE", "0") == "1" or _is_shadow_enabled_by_config(settings)
    order_mode = os.getenv("HFT_ORDER_MODE", "sim").strip().lower()
    if shadow and order_mode in {"live", "real"}:
        logger.critical(
            "FATAL: shadow mode cannot be combined with HFT_ORDER_MODE=live/real",
            order_mode=order_mode,
            shadow_env=os.getenv("HFT_ORDER_SHADOW_MODE", "0"),
            shadow_yaml=_is_shadow_enabled_by_config(settings),
        )
        raise SystemExit(1)


def log_shadow_config_summary(settings: dict[str, Any] | None = None) -> None:
    """Log all shadow-relevant config at startup for debugging."""
    shadow_yaml = _is_shadow_enabled_by_config(settings)
    shadow_env = os.getenv("HFT_ORDER_SHADOW_MODE", "0")
    shadow_effective = shadow_env == "1" or shadow_yaml
    logger.info(
        "shadow_config_summary",
        shadow_mode=shadow_env,
        shadow_yaml_enabled=shadow_yaml,
        shadow_effective=shadow_effective,
        gateway_enabled=os.getenv("HFT_GATEWAY_ENABLED", "0"),
        order_mode=os.getenv("HFT_ORDER_MODE", "sim"),
        auto_recovery_enabled=os.getenv("HFT_PLATFORM_AUTO_RECOVERY_ENABLED", "1"),
    )


class SystemBootstrapper:
    def __init__(self, settings: Optional[Dict[str, Any]] = None):
        self.settings = settings if settings is not None else {}
        self._lease_refresh_running: bool = False
        self._lease_refresh_thread: Any | None = None
        self._lease_refresh_lost: bool = False
        self._on_lease_lost: Any | None = None  # callback: storm_guard.trigger_halt
        self._last_role: str = "engine"
        self.hotpath_assembly: Any | None = None

    def _get_runtime_role(self) -> str:
        raw = os.getenv("HFT_RUNTIME_ROLE", "engine").strip().lower().replace("-", "_")
        if raw not in _VALID_RUNTIME_ROLES:
            logger.warning("Unknown HFT_RUNTIME_ROLE; defaulting to 'engine'", role=raw)
            return "engine"
        return raw

    def build_platform_degrade_inputs(
        self,
        *,
        md_service: Any,
        recorder: Any,
        raw_queue: asyncio.Queue[Any],
        raw_exec_queue: asyncio.Queue[Any],
        recorder_queue: asyncio.Queue[Any],
        risk_queue: asyncio.Queue[Any],
        order_queue: asyncio.Queue[Any],
        intent_channel: Any | None = None,
        api_queue: Any | None = None,
        reconciliation: Any | None = None,
    ) -> PlatformDegradeInputs:
        metrics = None
        try:
            from hft_platform.observability.metrics import MetricsRegistry

            metrics = MetricsRegistry.get()
        except Exception as exc:
            logger.debug("operation_fallback", error=str(exc))

        inputs = PlatformDegradeInputs(
            md_service=md_service,
            recorder=recorder,
            raw_queue=raw_queue,
            raw_exec_queue=raw_exec_queue,
            recorder_queue=recorder_queue,
            risk_queue=risk_queue,
            order_queue=order_queue,
            intent_channel=intent_channel,
            api_queue=api_queue,
            reconciliation=reconciliation,
            metrics=metrics,
        )
        inputs.configure_thresholds(
            feed_gap_threshold_s=_env_float("HFT_PLATFORM_REDUCE_ONLY_FEED_GAP_S", 600.0, min_value=1.0),
            reconnect_pending_threshold_s=_env_float(
                "HFT_PLATFORM_REDUCE_ONLY_RECONNECT_PENDING_S",
                60.0,
                min_value=1.0,
            ),
            reconnect_flap_budget=_env_int("HFT_PLATFORM_REDUCE_ONLY_RECONNECT_FLAP_BUDGET", 5, min_value=0),
            queue_depth_threshold=_env_int("HFT_PLATFORM_REDUCE_ONLY_QUEUE_DEPTH", 5000, min_value=1),
            rss_threshold_mb=_env_int("HFT_PLATFORM_REDUCE_ONLY_RSS_MB", 3072, min_value=1),
            wal_backlog_files_threshold=_env_int("HFT_PLATFORM_REDUCE_ONLY_WAL_BACKLOG_FILES", 200, min_value=1),
            recorder_data_loss_boot_grace_s=_env_float("HFT_RECORDER_DATA_LOSS_BOOT_GRACE_S", 60.0, min_value=0.0),
        )
        return inputs

    def _get_redis_lease_params(self) -> dict:
        """Return Redis session lease connection parameters from environment."""
        port_raw = os.getenv("HFT_REDIS_PORT")
        if port_raw is None:
            port_raw = os.getenv("REDIS_PORT", "6379")
        return {
            "host": os.getenv("HFT_REDIS_HOST") or os.getenv("REDIS_HOST", "redis"),
            "port": int(port_raw),
            "password": os.getenv("HFT_REDIS_PASSWORD") or os.getenv("REDIS_PASSWORD") or os.getenv("REDIS_PASS") or "",
            "key": os.getenv("HFT_FEED_SESSION_OWNER_KEY", "feed:session:owner"),
            "owner_id": os.getenv("HFT_RUNTIME_INSTANCE_ID") or f"{os.getenv('HOSTNAME', 'unknown')}:{os.getpid()}",
            "ttl_s": max(30, int(os.getenv("HFT_FEED_SESSION_OWNER_TTL_S", "300"))),
            "timeout_s": float(os.getenv("HFT_FEED_SESSION_PREFLIGHT_TIMEOUT_S", "0.5")),
        }

    @staticmethod
    def _read_int_resp(value: str | int | None, default: int = -2) -> int:
        try:
            return int(value)  # type: ignore[arg-type]
        except Exception as exc:
            logger.debug("operation_fallback", error=str(exc))
            return int(default)

    @staticmethod
    def _lease_is_stale(ttl_s: int, takeover_ttl_s: int) -> bool:
        # Redis TTL semantics:
        # -2 = key missing, -1 = key exists without expire.
        if ttl_s in (-2, -1):
            return True
        return takeover_ttl_s > 0 and ttl_s <= takeover_ttl_s

    @staticmethod
    def _record_lease_metric(op: str, result: str) -> None:
        try:
            from hft_platform.observability.metrics import MetricsRegistry

            m = MetricsRegistry.get()
            if hasattr(m, "feed_session_lease_ops_total"):
                m.feed_session_lease_ops_total.labels(op=op, result=result).inc()
        except Exception as exc:
            logger.debug("operation_fallback", error=str(exc))
            return

    def _wire_pending_admission(self, risk_engine: RiskEngine, order_client: Any) -> None:
        """Bind one SharedAdmission to the risk engine when HFT_PENDING_LEDGER=enforce.

        off (default) builds nothing, so the assembly is the pre-ledger one. enforce
        refuses startup when more than one trading account is configured; the
        gateway, when enabled, receives the same object via risk_engine.admission.
        The account is read from get_default_account_id() at each admission,
        because the broker session is not authenticated yet at boot.
        """
        if pending_ledger_mode() != MODE_ENFORCE:
            return
        refuse_multiple_accounts(self.settings)
        account_provider = getattr(order_client, "get_default_account_id", None)
        if not callable(account_provider):
            raise RuntimeError("HFT_PENDING_LEDGER=enforce needs a broker with get_default_account_id()")
        bind_risk_engine(risk_engine, account_provider, journal=AdmissionJournal())
        logger.info("pending_admission_enforced")

    def _wire_hotpath(
        self,
        strategy_runner: Any,
        family_resolver: Any,
        price_scale_provider: Any,
        order_client: Any,
    ) -> Any | None:
        """Build the compiled hot-path assembly when hotpath.mode is shadow or enforce.

        off (default) returns before anything is built or imported, so the service graph is the
        pre-switch one. enforce raises HotpathBootRefused (startup refused) when a precondition fails.
        The engine itself is built later, on the assembly thread, once R47's contract is resolved.
        """
        config = load_hotpath_config()
        if config.mode == HOTPATH_OFF:
            return None
        md_workers = md_workers_from_env()
        if md_workers >= 1:
            if config.mode == "enforce":
                from hft_platform.hotpath.assembly import HotpathBootRefused

                raise HotpathBootRefused(
                    "hotpath.mode=enforce refuses sharded market data (HFT_MD_WORKERS>=1): "
                    "the tap sequence is not carried through MD shards"
                )
            logger.error("hotpath_refused_sharded_md", workers=md_workers)
            return None
        if self._resolve_broker_id() == "fubon" and config.mode == "enforce":
            from hft_platform.hotpath.assembly import HotpathBootRefused

            raise HotpathBootRefused("hotpath.mode=enforce refuses Fubon: compiled order dispatch is not ported")
        self._refuse_unpaired_hotpath(config.mode, strategy_runner)
        from hft_platform.hotpath.assembly import build_hotpath_assembly

        return build_hotpath_assembly(
            settings=self.settings,
            strategies=list(getattr(strategy_runner, "strategies", None) or ()),
            family_resolver=family_resolver,
            price_scale=price_scale_provider.price_scale,
            order_client=order_client,
            config=config,
        )

    def _refuse_unpaired_hotpath(self, mode: str, strategy_runner: Any) -> None:
        """Refuse boot when no running Python R47 strategy can pair with the kernel's lockstep decisions.

        Covers HFT_ORDER_MODE=disabled (the quote-only plane never starts the StrategyRunner) and a runner
        that holds no R47_MAKER_TMF; see hft_platform.hotpath.profile_guard.
        """
        from hft_platform.hotpath.assembly import HotpathBootRefused
        from hft_platform.hotpath.profile_guard import hotpath_profile_problems

        strategies = list(getattr(strategy_runner, "strategies", None) or ())
        problems = hotpath_profile_problems(
            hotpath_mode=mode,
            order_mode=resolve_order_mode(),
            strategy_ids=[
                str(getattr(s, "strategy_id", ""))
                for s in strategies
                if getattr(s, "strategy_id", None) != "R47_MAKER_TMF" or getattr(s, "contract_families", None)
            ],
        )
        if problems:
            logger.critical("hotpath_unpaired_refused", mode=mode, problems=problems)
            raise HotpathBootRefused(f"hotpath.mode={mode} refused: " + "; ".join(problems))

    def _wire_hotpath_ingress(self, md_client: Any, md_service: Any, broker_id: str) -> None:
        if self.hotpath_assembly is not None:
            ingress = self.hotpath_assembly.ingest_callback
            setter = getattr(md_client, "set_hotpath_ingress", None)
            if setter is not None:
                setter(ingress)
            else:
                from hft_platform.hotpath._intrinsics import read_tsc

                read_tsc()
                md_service._hotpath_fault = self.hotpath_assembly._latch_current_ingress_fault
                md_service._hotpath_read_tsc = read_tsc
                md_service._hotpath_ingress = ingress

    def _check_session_ownership(self, role: str) -> bool:
        """Non-blocking preflight: warn if another runtime already holds the feed session.

        Checks Redis key ``feed:session:owner``. If set to a different instance
        identifier, logs CRITICAL and increments ``feed_session_conflict_total``.
        Failure to reach Redis is swallowed so a Redis outage never blocks startup.
        """
        if role not in _FEED_ALLOWED_ROLES:
            return False
        params = self._get_redis_lease_params()
        host = params["host"]
        port = params["port"]
        password = params["password"]
        key = params["key"]
        owner_id = params["owner_id"]
        timeout_s = params["timeout_s"]
        ttl_s = params["ttl_s"]
        stale_takeover_ttl_s = max(0, int(os.getenv("HFT_FEED_SESSION_STALE_TAKEOVER_TTL_S", "0")))

        try:
            with socket.create_connection((host, port), timeout=timeout_s) as sock:
                sock.settimeout(timeout_s)
                stream = sock.makefile("rb")

                def _command(*parts: str) -> str | int | None:
                    sock.sendall(_encode_resp(*parts))
                    return _read_resp(stream)

                if password:
                    _command("AUTH", password)

                owner = _command("GET", key)
                owner_str = str(owner or "").strip()
                if not owner_str or owner_str == owner_id:
                    _command("SETEX", key, str(ttl_s), owner_id)
                    self._record_lease_metric("preflight", "acquired" if not owner_str else "refreshed")
                    return True

                ttl_remaining = self._read_int_resp(_command("TTL", key), default=-2)
                if self._lease_is_stale(ttl_remaining, stale_takeover_ttl_s):
                    current_owner = str(_command("GET", key) or "").strip()
                    if current_owner == owner_str:
                        _command("DEL", key)
                        owner_after_cleanup = str(_command("GET", key) or "").strip()
                        if not owner_after_cleanup:
                            _command("SETEX", key, str(ttl_s), owner_id)
                            logger.warning(
                                "feed_session_stale_owner_cleaned",
                                role=role,
                                stale_owner=owner_str,
                                my_id=owner_id,
                                ttl_remaining_s=ttl_remaining,
                            )
                            self._record_lease_metric("stale_cleanup", "ok")
                            self._record_lease_metric("preflight", "acquired")
                            return True
                    self._record_lease_metric("stale_cleanup", "failed")

                logger.critical(
                    "feed_session_conflict: another runtime already holds the broker session",
                    role=role,
                    owner=owner_str,
                    my_id=owner_id,
                    ttl_remaining_s=ttl_remaining,
                )
                try:
                    from hft_platform.observability.metrics import MetricsRegistry

                    m = MetricsRegistry.get()
                    if hasattr(m, "feed_session_conflict_total"):
                        m.feed_session_conflict_total.labels(role=role).inc()
                except ImportError:
                    pass
                self._record_lease_metric("preflight", "conflict")
                return False
        except Exception as exc:
            logger.debug("session_ownership_preflight_skipped", role=role, reason=str(exc))
            self._record_lease_metric("preflight", "error")
            return False

    def _start_lease_refresh_thread(
        self,
        host: str,
        port: int,
        password: str,
        key: str,
        owner_id: str,
        ttl_s: int,
        timeout_s: float,
    ) -> None:
        """Daemon thread: refresh lease only when key is still owned by this runtime."""
        interval_s = max(15, ttl_s // 2)

        def _refresh_loop() -> None:
            remaining = float(interval_s)
            while self._lease_refresh_running:
                time.sleep(0.1)
                remaining -= 0.1
                if remaining > 0:
                    continue
                remaining = float(interval_s)
                try:
                    with socket.create_connection((host, port), timeout=timeout_s) as sock:
                        sock.settimeout(timeout_s)
                        stream = sock.makefile("rb")

                        def _command(*parts: str) -> str | int | None:
                            sock.sendall(_encode_resp(*parts))
                            return _read_resp(stream)

                        if password:
                            _command("AUTH", password)
                        owner = str(_command("GET", key) or "").strip()
                        if owner and owner != owner_id:
                            ttl_remaining = self._read_int_resp(_command("TTL", key), default=-2)
                            logger.critical(
                                "session_lease_lost_triggering_halt",
                                key=key,
                                owner=owner,
                                my_id=owner_id,
                                ttl_remaining_s=ttl_remaining,
                            )
                            self._record_lease_metric("refresh", "lost_owner")
                            self._lease_refresh_lost = True
                            cb = self._on_lease_lost
                            if cb is not None:
                                try:
                                    cb(f"SESSION_LEASE_LOST(owner={owner})")
                                except Exception:
                                    pass
                            return  # stop refresh — lease is gone

                        if not owner:
                            logger.warning("session_lease_reacquire", key=key, my_id=owner_id)
                            self._record_lease_metric("refresh", "reacquired")

                        _command("SETEX", key, str(ttl_s), owner_id)
                        logger.debug("session_lease_refreshed", key=key, ttl_s=ttl_s)
                        self._record_lease_metric("refresh", "ok")
                except Exception as exc:
                    logger.warning("session_lease_refresh_failed", reason=str(exc))
                    self._record_lease_metric("refresh", "error")

        self._lease_refresh_running = True
        self._lease_refresh_thread = threading.Thread(
            target=_refresh_loop,
            name="bootstrap-lease-refresh",
            daemon=True,
        )
        self._lease_refresh_thread.start()

    def _stop_lease_refresh_thread(self) -> None:
        self._lease_refresh_running = False
        thread = self._lease_refresh_thread
        if thread and thread.is_alive():
            thread.join(timeout=1.0)
            if thread.is_alive():
                logger.warning("session_lease_refresh_thread_still_alive")
        self._lease_refresh_thread = None

    def teardown(self) -> None:
        """Stop lease refresh thread and release Redis session lease on clean shutdown."""
        self._stop_lease_refresh_thread()
        if self._last_role not in _FEED_ALLOWED_ROLES:
            return
        params = self._get_redis_lease_params()
        try:
            with socket.create_connection((params["host"], params["port"]), timeout=params["timeout_s"]) as sock:
                sock.settimeout(params["timeout_s"])
                stream = sock.makefile("rb")

                def _command(*parts: str) -> str | int | None:
                    sock.sendall(_encode_resp(*parts))
                    return _read_resp(stream)

                if params["password"]:
                    _command("AUTH", params["password"])
                owner = _command("GET", params["key"])
                owner_str = str(owner or "").strip()
                if owner_str and owner_str != params["owner_id"]:
                    logger.warning(
                        "session_lease_release_skipped_not_owner",
                        key=params["key"],
                        owner=owner_str,
                        my_id=params["owner_id"],
                    )
                    self._record_lease_metric("teardown", "skip_not_owner")
                    return
                _command("DEL", params["key"])
                logger.info("session_lease_released", key=params["key"])
                self._record_lease_metric("teardown", "released")
        except Exception as exc:
            logger.debug("session_lease_release_skipped", reason=str(exc))
            self._record_lease_metric("teardown", "error")

    # Default bounded queue sizes to prevent unbounded memory growth
    # These can be overridden via environment variables
    DEFAULT_RAW_QUEUE_SIZE = 65536  # Market data ingestion
    DEFAULT_RAW_EXEC_QUEUE_SIZE = 8192  # Execution events
    DEFAULT_RISK_QUEUE_SIZE = 4096  # Risk engine queue
    DEFAULT_ORDER_QUEUE_SIZE = 2048  # Order dispatch queue
    DEFAULT_RECORDER_QUEUE_SIZE = 16384  # Recorder/persistence queue

    @staticmethod
    def _resolve_broker_id() -> str:
        """Read HFT_BROKER env var and validate against known broker IDs."""
        broker_id = os.environ.get("HFT_BROKER", "shioaji").strip().lower()
        if broker_id not in _VALID_BROKERS:
            raise ValueError(f"Unknown HFT_BROKER={broker_id!r}; valid options: {sorted(_VALID_BROKERS)}")
        return broker_id

    def _build_broker_clients(
        self,
        role: str,
        symbols_path: str,
        base_shioaji_cfg: dict[str, Any],
        broker_id: str,
    ) -> tuple[Any, Any]:
        order_mode = resolve_order_mode()
        quote_cfg = dict(base_shioaji_cfg)
        quote_cfg["activate_ca"] = False
        order_cfg = dict(base_shioaji_cfg)
        order_no_ca = os.getenv("HFT_ORDER_NO_CA", "0").lower() in {"1", "true", "yes", "on"}
        order_cfg["simulation"] = order_mode == "sim"
        if order_no_ca or order_cfg.get("simulation") is True:
            order_cfg["activate_ca"] = False

        if role not in _FEED_ALLOWED_ROLES:
            logger.warning("Using role-guarded no-op broker clients", role=role)
            return _RoleGuardedNoopClient(role), _RoleGuardedNoopClient(role)

        if broker_id == "fubon":
            from hft_platform.feed_adapter.fubon.facade import FubonClientFacade  # lazy import

            logger.info("Instantiating Fubon broker clients", broker_id=broker_id)
            fubon_md_client = FubonClientFacade(symbols_path, quote_cfg)
            if order_mode == "disabled":
                return fubon_md_client, _RoleGuardedNoopClient("order_disabled")
            return fubon_md_client, FubonClientFacade(symbols_path, order_cfg)

        # Default: shioaji
        from hft_platform.feed_adapter.shioaji.facade import ShioajiClientFacade  # lazy import

        num_conns = int(os.getenv("HFT_QUOTE_CONNECTIONS", "1"))
        if num_conns > 1:
            from hft_platform.feed_adapter.shioaji.quote_connection_pool import QuoteConnectionPool

            pool = QuoteConnectionPool(symbols_path, quote_cfg, num_conns)
            # Roll before the facades exist: a settled code must never reach a
            # subscribe call, not even to fail there. Nothing is subscribed yet,
            # so this only rewrites the shards the facades are about to read.
            try:
                pool.roll_universe(live=False)
            except Exception as exc:  # noqa: BLE001 — boot must survive an unrollable universe
                logger.warning("universe_boot_roll_failed", error=str(exc))
            pool.create_facades()
            if order_mode == "disabled":
                return pool, _RoleGuardedNoopClient("order_disabled")
            # Order client needs the full symbol list for contract resolution
            # but does NOT subscribe to quotes, so the per-connection subscription
            # limit does not apply.  Temporarily raise it for the order facade
            # to platform-total (num_conns × per-conn cap from limits.py).
            from hft_platform.feed_adapter.shioaji.limits import DEFAULT_MAX_SUBSCRIPTIONS_PER_CONN

            order_cfg = dict(order_cfg)
            order_cfg["max_subscriptions"] = num_conns * DEFAULT_MAX_SUBSCRIPTIONS_PER_CONN
            return pool, ShioajiClientFacade(symbols_path, order_cfg)
        shioaji_md_client = ShioajiClientFacade(symbols_path, quote_cfg)
        if order_mode == "disabled":
            return shioaji_md_client, _RoleGuardedNoopClient("order_disabled")
        return shioaji_md_client, ShioajiClientFacade(symbols_path, order_cfg)

    def build(self) -> ServiceRegistry:
        role = self._get_runtime_role()
        self.settings.setdefault("runtime_role", role)
        if role == "maintenance":
            logger.warning("Runtime role maintenance: broker feed creation is disabled", role=role)
        elif role not in _FEED_ALLOWED_ROLES:
            logger.warning("Runtime role does not create feed client", role=role)

        # Fail fast on unsafe live/sim combinations before wiring broker-facing services.
        validate_order_mode_safety()

        # Read the persisted strategy safety latches HERE -- before the Redis
        # session lease is taken and its refresh thread started, and before any
        # service exists. This read is fail-closed (see
        # ``restore_persisted_quarantines``), and a fail-closed read placed
        # after startup side effects is a crash loop: with ``restart: always``
        # the engine would take the lease, raise, and leave the refresh thread
        # and the lease behind on every attempt. Nothing has been acquired yet
        # at this point, so raising here is an ordinary refusal to start.
        # Applied to the governor further down, once it exists.
        persisted_safety_state = ManualRearmGate().snapshot()
        # Validate every *entry*, not just the section container. The container
        # check lives in the strict read; the malformed shapes that actually
        # occur live one level down, in the per-strategy records. Until this
        # line existed they raised at the apply call ~400 lines later -- after
        # the lease and its refresh thread -- so a single damaged record became
        # a restart loop that leaked a lease on every pass. The return value is
        # discarded on purpose: this call is here to raise, and the governor
        # re-parses when it applies.
        parse_persisted_quarantines(persisted_safety_state)

        # B-OPS-03: Non-blocking preflight — warn if another runtime owns the session.
        lease_owned = self._check_session_ownership(role)
        self._last_role = role
        if role in _FEED_ALLOWED_ROLES and lease_owned:
            params = self._get_redis_lease_params()
            self._start_lease_refresh_thread(**params)
        elif role in _FEED_ALLOWED_ROLES:
            logger.warning("session_lease_refresh_not_started", role=role, reason="lease_not_owned")

        # Preflight safety checks
        validate_shadow_lock(self.settings)
        log_shadow_config_summary(self.settings)

        # 1. Infrastructure
        # Note: StormGuard is created below, so we set it after creation
        try:
            from hft_platform.observability.event_bus_telemetry import PrometheusEventBusTelemetry
            from hft_platform.observability.metrics import MetricsRegistry

            bus_telemetry = PrometheusEventBusTelemetry(MetricsRegistry.get())
        except (ImportError, OSError, RuntimeError, ValueError) as exc:
            # The bus falls back to a no-op sink rather than refusing to start:
            # losing observability must not stop the hot path from carrying ticks.
            logger.warning("event_bus_telemetry_unavailable", error=str(exc))
            bus_telemetry = None

        bus = RingBufferBus(telemetry=bus_telemetry)

        # Bounded queues with sensible defaults (prevents OOM under load)
        # CRITICAL: Always enforce minimum bounds to prevent unbounded memory growth
        # Setting size=0 via env var is blocked - use defaults instead
        MIN_QUEUE_SIZE = 1024  # Minimum enforced size for safety

        def get_queue_size(env_key: str, default: int) -> int:
            """Get bounded queue size from env, enforcing minimum."""
            return max(MIN_QUEUE_SIZE, int(os.getenv(env_key, str(default))))

        # Scale raw and recorder queues with number of quote connections
        num_quote_conns = max(1, int(os.getenv("HFT_QUOTE_CONNECTIONS", "1")))
        raw_queue_size = get_queue_size("HFT_RAW_QUEUE_SIZE", self.DEFAULT_RAW_QUEUE_SIZE * num_quote_conns)
        raw_exec_queue_size = get_queue_size("HFT_RAW_EXEC_QUEUE_SIZE", self.DEFAULT_RAW_EXEC_QUEUE_SIZE)
        risk_queue_size = get_queue_size("HFT_RISK_QUEUE_SIZE", self.DEFAULT_RISK_QUEUE_SIZE)
        order_queue_size = get_queue_size("HFT_ORDER_QUEUE_SIZE", self.DEFAULT_ORDER_QUEUE_SIZE)
        recorder_queue_size = get_queue_size(
            "HFT_RECORDER_QUEUE_SIZE", self.DEFAULT_RECORDER_QUEUE_SIZE * num_quote_conns
        )

        # All queues are now guaranteed to be bounded
        raw_queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=raw_queue_size)
        raw_exec_queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=raw_exec_queue_size)
        risk_queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=risk_queue_size)
        order_queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=order_queue_size)
        recorder_queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=recorder_queue_size)

        LatencyRecorder.get().configure(recorder_queue)

        # 2. Shared State
        position_store = PositionStore()
        order_id_map: Dict[str, str] = {}
        # Shared map for e2e order-to-fill latency tracking (SLO-2): order_key -> created_ns
        cmd_created_ns_map: Dict[str, int] = {}
        # TCA: shared map for decision/arrival price enrichment: order_key -> (decision_price, arrival_price)
        cmd_tca_map: Dict[str, tuple[int, int]] = {}
        # L8 (loop_v1): shared trace_id map (order_key -> OrderIntent.trace_id) so
        # ExecutionRouter can enrich FillEvent.trace_id for OrderExplanationAssembler.
        cmd_trace_id_map: Dict[str, str] = {}
        # DriftBurst detector for StormGuard (opt-in via env var)
        drift_burst_detector = None
        if os.getenv("HFT_STORMGUARD_DRIFT_BURST_ENABLED", "0").strip().lower() in {"1", "true", "yes", "on"}:
            from hft_platform.risk.drift_burst_detector import DriftBurstDetector

            db_threshold = float(os.getenv("HFT_STORMGUARD_DRIFT_BURST_THRESHOLD", "3.0"))
            db_window = int(os.getenv("HFT_STORMGUARD_DRIFT_BURST_WINDOW", "100"))
            drift_burst_detector = DriftBurstDetector(
                window_size=db_window,
                burst_threshold=db_threshold,
            )
            logger.info(
                "DriftBurstDetector enabled for StormGuard",
                window_size=db_window,
                burst_threshold=db_threshold,
            )

        storm_guard = StormGuard(drift_burst_detector=drift_burst_detector)

        # Wire session lease loss to StormGuard HALT (fencing guard)
        self._on_lease_lost = storm_guard.trigger_halt

        # Wire StormGuard to EventBus for overflow HALT triggering
        bus.set_storm_guard(storm_guard)

        # 3. Config Paths
        paths = self.settings.get("paths", {})
        from hft_platform.config.symbols_path import (
            propagate_env as _propagate_symbols_env,
        )
        from hft_platform.config.symbols_path import (
            resolve_symbols_config_path,
        )

        symbols_path = resolve_symbols_config_path(paths_setting=paths.get("symbols"))
        _propagate_symbols_env(symbols_path)
        risk_path = paths.get("strategy_limits", "config/base/strategy_limits.yaml")
        adapter_path = paths.get("order_adapter", "config/base/order_adapter.yaml")

        symbol_metadata = SymbolMetadata(symbols_path)
        price_scale_provider = SymbolMetadataPriceScaleProvider(symbol_metadata)

        broker_id = self._resolve_broker_id()
        base_shioaji_cfg = dict(self.settings.get("shioaji", {}))
        md_client, order_client = self._build_broker_clients(role, symbols_path, base_shioaji_cfg, broker_id)

        # Keep pricing metadata on the universe actually subscribed. The pool
        # rolls contracts at runtime while ``symbols.yaml`` stays the operator's
        # file, so without this a rolled-in contract would be priced off a file
        # that predates it.
        if hasattr(md_client, "set_universe_listener"):
            if getattr(md_client, "universe_rolled", False):
                symbol_metadata.apply_runtime_overlay(list(md_client.symbols))
            md_client.set_universe_listener(symbol_metadata.apply_runtime_overlay)

        # Position checkpoint writer (periodic serialization)
        from hft_platform.execution.checkpoint import (
            DEFAULT_POSITION_CHECKPOINT_PATH,
            PositionCheckpointWriter,
        )

        checkpoint_writer = PositionCheckpointWriter(store=position_store)

        # Startup position verifier (dual-source recovery)
        from hft_platform.execution.startup_recon import StartupPositionVerifier

        startup_verifier = StartupPositionVerifier(
            client=order_client,
            position_store=position_store,
            checkpoint_path=os.getenv("HFT_POSITION_CHECKPOINT_PATH", DEFAULT_POSITION_CHECKPOINT_PATH),
            # Already normalized to a canonical alias by ``resolve_order_mode``.
            order_mode=os.getenv("HFT_ORDER_MODE", ""),
        )
        startup_fill_reconciler = None
        try:
            from hft_platform.observability.metrics import MetricsRegistry
            from hft_platform.services.startup_reconciler import (
                ClickHouseFillsQueryClient,
                StartupReconciler,
            )

            startup_fill_reconciler = StartupReconciler(
                broker_account_query=order_client,
                ch_fills_query=ClickHouseFillsQueryClient(),
                metrics=MetricsRegistry.get(),
                today=date.today(),
                broker_account=getattr(order_client, "account", None),
            )
        except Exception as exc:
            logger.warning("startup_fill_reconciler_init_failed", error=str(exc))

        # 4. Services
        feature_engine = None
        feature_profile_registry = None
        feature_profile = None
        feature_rollout_controller = None
        feature_rollout_assignment = None
        if os.getenv("HFT_FEATURE_ENGINE_ENABLED", "1").lower() in {"1", "true", "yes", "on"}:
            try:
                feature_profile_registry = load_feature_profile_registry()
            except Exception as exc:
                logger.debug("operation_fallback", error=str(exc))
                feature_profile_registry = None
            try:
                feature_rollout_controller = load_feature_rollout_controller()
            except Exception as exc:
                logger.debug("operation_fallback", error=str(exc))
                feature_rollout_controller = None
            feature_engine = FeatureEngine()
            if feature_profile_registry is not None:
                try:
                    if feature_rollout_controller is not None:
                        feature_rollout_assignment = feature_rollout_controller.get(feature_engine.feature_set_id())
                    override_profile_id = (
                        feature_rollout_controller.resolve_profile_id(feature_engine.feature_set_id())
                        if feature_rollout_controller is not None
                        else None
                    )
                    if feature_rollout_assignment is not None and str(feature_rollout_assignment.state) == "disabled":
                        feature_profile = None
                    elif override_profile_id:
                        try:
                            feature_profile = feature_profile_registry.get(override_profile_id)
                        except Exception as exc:
                            logger.debug("operation_fallback", error=str(exc))
                            feature_profile = None
                    else:
                        feature_profile = feature_profile_registry.get_active_for_set(feature_engine.feature_set_id())
                    if feature_profile is not None:
                        feature_engine.apply_profile(feature_profile)
                        try:
                            from hft_platform.observability.metrics import MetricsRegistry

                            m = MetricsRegistry.get()
                            if hasattr(m, "feature_profile_activations_total"):
                                action = "shadow" if feature_profile.state == "shadow" else "activate"
                                m.feature_profile_activations_total.labels(
                                    feature_set=feature_profile.feature_set_id,
                                    profile_id=feature_profile.profile_id,
                                    action=action,
                                ).inc()
                            if hasattr(m, "feature_profile_rollout_state"):
                                state_map = {"disabled": 0, "shadow": 1, "active": 2}
                                rollout_state = (
                                    feature_rollout_assignment.state
                                    if feature_rollout_assignment is not None
                                    else feature_profile.state
                                )
                                m.feature_profile_rollout_state.labels(
                                    feature_set=feature_profile.feature_set_id,
                                    profile_id=feature_profile.profile_id,
                                ).set(float(state_map.get(str(rollout_state), 0)))
                        except Exception as exc:
                            logger.debug("operation_fallback", error=str(exc))
                            pass
                    elif feature_rollout_assignment is not None:
                        try:
                            from hft_platform.observability.metrics import MetricsRegistry

                            m = MetricsRegistry.get()
                            if hasattr(m, "feature_profile_rollout_state"):
                                state_map = {"disabled": 0, "shadow": 1, "active": 2}
                                m.feature_profile_rollout_state.labels(
                                    feature_set=feature_rollout_assignment.feature_set_id,
                                    profile_id=str(feature_rollout_assignment.active_profile_id or ""),
                                ).set(float(state_map.get(str(feature_rollout_assignment.state), 0)))
                        except Exception as exc:
                            logger.debug("operation_fallback", error=str(exc))
                            pass
                except Exception as exc:
                    logger.debug("operation_fallback", error=str(exc))
                    feature_profile = None

        # WAL fallback for market data events dropped by full recorder queue
        _md_wal_writer = None
        _md_wal_dir = os.getenv("HFT_MD_WAL_DIR", os.getenv("HFT_WAL_DIR", ".wal"))
        try:
            from hft_platform.recorder.wal import WALWriter as _WALWriter

            _md_wal_writer = _WALWriter(_md_wal_dir)
            logger.info("md_wal_fallback_enabled", wal_dir=_md_wal_dir)
        except Exception as exc:
            logger.warning("md_wal_fallback_init_failed", error=str(exc))

        md_service = MarketDataService(
            bus,
            raw_queue,
            md_client,
            symbol_metadata=symbol_metadata,
            recorder_queue=recorder_queue,
            feature_engine=feature_engine,
            storm_guard=storm_guard,
            wal_writer=_md_wal_writer,
        )
        _broker_codec: BrokerOrderCodec
        if broker_id == "fubon":
            from hft_platform.feed_adapter.fubon.order_codec import FubonOrderCodec

            _broker_codec = FubonOrderCodec()
        else:
            from hft_platform.feed_adapter.shioaji.order_codec import ShioajiOrderCodec

            _broker_codec = ShioajiOrderCodec()

        # TCA: mid-price lookup function for arrival_price stamping
        def _get_mid_price(symbol: str) -> int:
            committed = md_service.committed_view
            if committed is not None:
                # HFT_MD_WORKERS>=1: never read worker-mutated books from the loop.
                return committed.get_mid_price_x2(symbol) // 2
            book = md_service.lob.books.get(symbol)
            if book is not None and book.mid_price_x2 > 0:
                return book.mid_price_x2 // 2
            return 0

        order_adapter = OrderAdapter(
            adapter_path,
            order_queue,
            order_client,
            order_id_map,
            broker_codec=_broker_codec,
            cmd_created_ns_map=cmd_created_ns_map,
            cmd_tca_map=cmd_tca_map,
            cmd_trace_id_map=cmd_trace_id_map,
            mid_price_fn=_get_mid_price,
        )
        # Inject shared SymbolMetadata so OrderAdapter resolves exchange/price_scale
        # for alias-resolved codes (e.g. TMFE6 → exchange=FUT, not default TSE).
        order_adapter.metadata = symbol_metadata

        # Wire shadow mode from YAML config (shadow.enabled: true) into ShadowOrderSink.
        # Previously only HFT_ORDER_SHADOW_MODE env var was checked, causing a config disconnect
        # where shadow.enabled in YAML was silently ignored.
        if _is_shadow_enabled_by_config(self.settings) and not order_adapter.shadow_sink.enabled:
            order_adapter.shadow_sink.enabled = True
            logger.info("shadow_mode_enabled_via_yaml_config")

        execution_gateway = ExecutionGateway(order_adapter)
        # TCA: FeeCalculator injection into ExecutionNormalizer
        _fee_calculator = None
        try:
            from hft_platform.tca.fee_calculator import FeeCalculator

            _fee_yaml = os.path.join(
                os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(__file__)))),
                "config",
                "base",
                "fees",
                "futures.yaml",
            )
            if os.path.isfile(_fee_yaml):
                _fee_calculator = FeeCalculator.from_yaml(_fee_yaml)
                logger.info("fee_calculator_loaded", path=_fee_yaml)
            else:
                logger.warning("fee_calculator_yaml_not_found", path=_fee_yaml)
                # X2-H1: Missing fee config → PnL tracking excludes fees/tax
                try:
                    from hft_platform.observability.metrics import MetricsRegistry

                    _m = MetricsRegistry.get()
                    if hasattr(_m, "startup_warnings_total"):
                        _m.startup_warnings_total.labels(component="fee_calculator").inc()
                except Exception:
                    pass
        except Exception as exc:
            logger.warning("fee_calculator_init_failed", error=str(exc))

        # WAL fallback for execution events dropped by full recorder queue
        _exec_wal_writer = None
        _exec_wal_dir = os.getenv("HFT_WAL_DIR", ".wal")
        try:
            from hft_platform.recorder.wal import WALWriter as _WALWriter

            _exec_wal_writer = _WALWriter(_exec_wal_dir)
            logger.info("exec_wal_fallback_enabled", wal_dir=_exec_wal_dir)
        except Exception as exc:
            logger.warning("exec_wal_fallback_init_failed", error=str(exc))

        exec_service = ExecutionRouter(
            bus,
            raw_exec_queue,
            order_id_map,
            position_store,
            execution_gateway.on_terminal_state,
            cmd_created_ns_map=cmd_created_ns_map,
            cmd_tca_map=cmd_tca_map,
            cmd_trace_id_map=cmd_trace_id_map,
            recorder_queue=recorder_queue,
            symbol_metadata=symbol_metadata,
            price_scale_provider=price_scale_provider,
            wal_writer=_exec_wal_writer,
            # Step 3 of the normalizer's account-id chain. Passed as a callable,
            # not a value: the broker session is not authenticated yet here and
            # get_default_account_id() would answer "".
            default_account_id_provider=getattr(order_client, "get_default_account_id", None),
            # broker_id was validated by _resolve_broker_id above (unknown names raise there), so the
            # selected broker's report keys reach the normalizer instead of the Shioaji default.
            field_map=get_field_map(broker_id),
        )
        if _fee_calculator is not None:
            exec_service.normalizer._fee_calculator = _fee_calculator
        # P0-E1: share OrderAdapter's threading.Lock with the normalizer's
        # resolver so ExecutionRouter._backfill_order_id_map and the broker
        # thread (_on_exec) use the same mutex when reading/writing the
        # shared order_id_map dict. Without this, router backfill and
        # adapter writes would be serialised by different locks.
        exec_service.normalizer.order_id_resolver.lock = order_adapter._order_id_map_lock
        # A recycled broker id (seqno / id) may only claim an order that is still live.
        exec_service.normalizer.order_id_resolver.is_live = order_adapter.is_order_live
        risk_engine = RiskEngine(
            risk_path,
            risk_queue,
            order_queue,
            price_scale_provider,
            position_provider=position_store,
            storm_guard=storm_guard,
        )
        self._wire_pending_admission(risk_engine, order_client)
        # Late-bind risk_engine to router (created after router due to dependency order)
        exec_service.set_risk_engine(risk_engine)
        # Late-bind phantom resolver for orphaned fill auto-reconciliation.
        # When a fill arrives with UNKNOWN strategy_id, the router checks phantom
        # order candidates (dispatch-failed orders that may have reached broker).
        exec_service.set_phantom_resolver(order_adapter.resolve_phantom_fill)
        # Fills finish orders: Shioaji's order topic carries no fill quantity.
        exec_service.set_fill_tracker(order_adapter)
        # ``symbol_source=md_client`` is load-bearing, not tidiness: the
        # platform symbol universe is read from ``subscribed_codes`` /
        # ``alias_to_actual``, which are QUOTE-side attributes. Handed only the
        # order client, ReconciliationService fell back to the configured list
        # -- under loop_v1 the continuous front-month aliases {TMFR1, TXFR1} --
        # and so treated every resolved contract it actually trades as an
        # externally placed phantom.
        recon_service = ReconciliationService(
            order_client,
            position_store,
            self.settings,
            storm_guard,
            symbol_source=md_client,
            order_mode=resolve_order_mode(),
        )

        # CE-M2: GatewayService wiring
        gateway_service = None
        intent_channel = None
        _gateway_enabled = os.getenv("HFT_GATEWAY_ENABLED", "0").lower() in {"1", "true", "yes", "on"}
        if _gateway_enabled:
            from hft_platform.gateway.channel import LocalIntentChannel
            from hft_platform.gateway.dedup import IdempotencyStore
            from hft_platform.gateway.exposure import ExposureStore
            from hft_platform.gateway.policy import GatewayPolicy
            from hft_platform.gateway.service import GatewayService

            intent_channel = LocalIntentChannel(maxsize=risk_queue_size)
            exposure_store = ExposureStore()
            dedup_store = IdempotencyStore()
            dedup_store.load(start_session=True)
            # Bug 22: wire position_provider so GatewayPolicy can allow
            # reducing orders through HALT/DEGRADE (prevents R47 cover deadlock).
            gateway_policy = GatewayPolicy(
                storm_guard=storm_guard,
                position_provider=risk_engine._current_strategy_symbol_net_position,
            )
            gateway_service = GatewayService(
                channel=intent_channel,
                risk_engine=risk_engine,
                order_adapter=order_adapter,
                exposure_store=exposure_store,
                dedup_store=dedup_store,
                storm_guard=storm_guard,
                policy=gateway_policy,
                admission=risk_engine.admission,
            )

        # StrategyRunner: use intent_channel when gateway enabled, else risk_queue
        _runner_queue = intent_channel if _gateway_enabled and intent_channel is not None else risk_queue
        strategy_runner = StrategyRunner(
            bus=bus,
            risk_queue=_runner_queue,
            lob_engine=md_service.lob,
            feature_engine=feature_engine,
            position_store=position_store,
            symbol_metadata=symbol_metadata,
            # Slice C task 3: pass the same recorder_queue used by
            # MarketDataService so the opt-in OrderIntent producer hook can
            # publish to the existing recorder. Drained by RecorderService.run().
            recorder_queue=recorder_queue,
        )
        if md_service.committed_view is not None:
            strategy_runner.bind_committed_md_view(md_service.committed_view)
        # A strategy quarantine is a money-path safety latch, and until this call
        # existed a restart silently released every one of them: the governor's
        # dict starts empty, so ``manual_rearm_required{scope="strategy"}`` read
        # 0 and ``ManualRearmRequired`` *resolved itself* while the persisted
        # document still said the latch was set (observed in production
        # 2026-08-25). Restored here at the composition root rather than in
        # ``StrategyRunner.__init__`` so constructing a runner stays free of
        # filesystem IO. The document was read and validated at the top of
        # ``build()``, entries included, so no shape defect can raise here.
        # It does re-read the file once, to pick up anything written since that
        # read; the re-read cannot raise either. Note the ownership preflight
        # above is advisory -- it does not stop ``build()`` -- so this narrows
        # the overlapping-restart window rather than closing it. See
        # ``restore_persisted_quarantines``.
        strategy_runner.strategy_governor.restore_persisted_quarantines(snapshot=persisted_safety_state)
        # Phase 3: rejection feedback queue.
        # P2 (2026-04-25): the former ``_publish_queue`` was wired into
        # ``strategy_runner.set_publish_sink`` but nothing ever consumed it —
        # ``BaseStrategy.publish``/``StrategyContext.publish_state`` lookups
        # never reached this dict because the runner did not propagate its
        # ``_publish_sink`` to per-strategy ``StrategyContext`` instances.
        # The dead path silently drops messages after 64 events
        # (``QueueFull``) and consumed memory for nothing. Removed.
        _rejection_queue: asyncio.Queue | None = None
        try:
            _rejection_queue = asyncio.Queue(maxsize=max(1, int(os.getenv("HFT_REJECTION_QUEUE_SIZE", "2048"))))
        except Exception as exc:
            logger.warning("phase3_queue_init_failed", error=str(exc))

        if _rejection_queue is not None:
            risk_engine._rejection_sink = _rejection_queue
            strategy_runner.set_rejection_sink(_rejection_queue)
            strategy_runner.set_rejection_queue(_rejection_queue)
            order_adapter.set_rejection_sink(_rejection_queue)
            if _gateway_enabled and gateway_service is not None:
                gateway_service.set_rejection_sink(_rejection_queue)

        strategy_runner.set_storm_guard(storm_guard)

        # Option-3 Gate 1 prod: instantiate ContractFamilyResolver and wire it
        # into the runner. Strategies that declare ``contract_families`` get
        # ``strategy.symbols`` populated from the resolver on snapshot swap
        # — no dependence on the ``alias_to_actual`` propagation path.
        from hft_platform.contracts.family_resolver import ContractFamilyResolver

        family_resolver = ContractFamilyResolver()
        strategy_runner.set_family_resolver(family_resolver)
        # Option-3 Gate 3: OrderAdapter consults the resolver to prefer
        # ``intent.contract.display()`` over ``_actual_to_config`` when the
        # resolver knows the ref — decouples the order-out path from the
        # fragile alias-dict propagation that was the Bug 12 root cause.
        if hasattr(order_adapter, "set_contract_resolver"):
            order_adapter.set_contract_resolver(family_resolver)
        self.hotpath_assembly = self._wire_hotpath(strategy_runner, family_resolver, price_scale_provider, order_client)
        self._wire_hotpath_ingress(md_client, md_service, broker_id)
        if self.hotpath_assembly is not None:
            md_service.publish_full_events = True
            self.hotpath_assembly.bind_runtime(risk_engine, position_store, order_adapter)
            strategy_runner.hotpath_assembly = self.hotpath_assembly
            exec_service.hotpath_assembly = self.hotpath_assembly

        # After broker login+subscription, re-resolve strategy/governor symbols with alias map
        md_service._post_connect_hooks.append(strategy_runner.resolve_symbol_aliases)

        # Preflight: validate symbol consistency after alias resolution
        def _preflight_symbol_consistency() -> None:
            """Warn if strategy symbols are not in the subscribed set, and
            publish the resulting overlap as ``strategy_bound_live_symbols``.

            This hook is the only place that sees both halves — what the
            strategy thinks it trades and what the feed actually carries — so
            it is where trading liveness becomes measurable. A strategy bound
            entirely to expired contracts logs ``preflight_symbol_mismatch``
            here today, but a single ERROR line at connect is not something an
            operator can alert on months later; the gauge is.
            """
            subscribed: set[str] = set(getattr(md_client, "subscribed_codes", set()))
            # Also include actual codes from alias map
            alias_map = getattr(md_client, "alias_to_actual", {})
            all_subscribed = set(subscribed) | set(alias_map.values())
            publish_strategy_binding_liveness(strategy_runner.strategies, all_subscribed)
            for strategy in strategy_runner.strategies:
                strat_symbols = getattr(strategy, "symbols", set()) or set()
                missing = set(strat_symbols) - all_subscribed
                live = set(strat_symbols) & all_subscribed
                if missing:
                    logger.error(
                        "preflight_symbol_mismatch",
                        strategy_id=strategy.strategy_id,
                        strategy_symbols=sorted(strat_symbols),
                        missing_from_feed=sorted(missing),
                        live_symbols=sorted(live),
                        subscribed=sorted(all_subscribed),
                    )
                else:
                    logger.debug(
                        "preflight_symbol_ok",
                        strategy_id=strategy.strategy_id,
                        symbols=sorted(strat_symbols),
                    )

        # NOTE: registered *after* the contract-family populators below, not
        # here. Hooks run in registration order, and this one measures the
        # binding the populators are about to correct — registered here it
        # published `strategy_bound_live_symbols=0` for a strategy that was
        # rebound onto the front month microseconds later, every single connect.

        # Propagate alias map to OrderAdapter for reverse resolution (TMFE6 → TMFR1)
        def _propagate_alias_to_order_adapter() -> None:
            alias_map = getattr(md_client, "alias_to_actual", None)
            if alias_map:
                order_adapter.set_alias_map(alias_map)

        md_service._post_connect_hooks.append(_propagate_alias_to_order_adapter)

        # Option-3 Gate 1 prod: post-connect populator for the ContractFamily
        # resolver. Reads the broker contract table (available after login)
        # and swaps the resolver snapshot. Registered *after* the legacy
        # hooks so the family rebind does not interfere with their ordering.
        # Set for Shioaji only: its roll clock is scheduled with the other
        # deferred tasks below, once the engine loop exists.
        shioaji_family_populator: Any = None
        if broker_id == "shioaji":
            from hft_platform.feed_adapter.shioaji.family_populator import (
                ShioajiFamilyPopulator,
            )

            shioaji_family_populator = ShioajiFamilyPopulator(family_resolver)

            def _populate_families_from_shioaji() -> None:
                try:
                    shioaji_family_populator.populate(getattr(md_client, "api", None))
                except Exception as exc:  # noqa: BLE001
                    logger.warning("family_populator_failed", broker="shioaji", error=str(exc))

            md_service._post_connect_hooks.append(_populate_families_from_shioaji)
        elif broker_id == "fubon":
            # The Fubon family_populator module isn't shipped yet (the Fubon
            # adapter is in scaffold state). Import defensively so a Fubon-broker
            # bootstrap doesn't ModuleNotFoundError at startup; instead it
            # falls back to the legacy non-family rebind path with a clear
            # warning.
            try:
                from hft_platform.feed_adapter.fubon.family_populator import (
                    populate_resolver_from_fubon,
                )
            except ImportError as exc:
                logger.warning(
                    "family_populator_unavailable",
                    broker="fubon",
                    error=str(exc),
                    note="Fubon contract-family populator not yet implemented; legacy rebind path active.",
                )
            else:

                def _populate_families_from_fubon() -> None:
                    try:
                        populate_resolver_from_fubon(family_resolver, md_client)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("family_populator_failed", broker="fubon", error=str(exc))

                md_service._post_connect_hooks.append(_populate_families_from_fubon)

        # Trading-liveness measurement runs last, so it judges the settled
        # post-rebind state rather than the stale config it was loaded with.
        md_service._post_connect_hooks.append(_preflight_symbol_consistency)

        # Loop_v1 L2: refuse to start if any subscribed contract has
        # delivery_date < today. Same-day expiry (rollover day) is permitted.
        # Shioaji-only for now; Fubon hook to follow when its contract lookup
        # interface lands. The structlog ``stale_instrument_subscription_blocked``
        # event + raised StaleInstrumentError fail the bootstrap closed.
        if broker_id == "shioaji":
            from datetime import date as _today_date

            from hft_platform.feed_adapter.shioaji.contracts_runtime import (
                assert_no_stale_subscriptions,
            )

            def _stale_instrument_gate() -> None:
                api_lookup = getattr(md_client, "_get_contract", None)
                if api_lookup is None:
                    # Not "nothing to check" — "cannot check". This branch is
                    # how the gate spent its whole life doing nothing under a
                    # pooled client, which had no `_get_contract`, while
                    # reporting success by saying nothing at all.
                    logger.error(
                        "stale_instrument_gate_unavailable",
                        reason="md_client exposes no _get_contract",
                        client_type=type(md_client).__name__,
                    )
                    return
                symbols = list(getattr(md_client, "symbols", []) or [])

                def _lookup(exch: str, code: str, ptype: Any) -> Any:
                    return api_lookup(
                        exch,
                        code,
                        product_type=ptype,
                        allow_synthetic=False,
                    )

                assert_no_stale_subscriptions(
                    symbols,
                    _lookup,
                    today=_today_date.today(),
                    log=logger,
                )

            # Registered as a *gate*, not a hook. On ``_post_connect_hooks`` the
            # runner's ``except Exception`` caught ``StaleInstrumentError`` and
            # downgraded a fail-closed refusal to a warning line, so the one
            # check that exists to stop the platform trading an expired contract
            # could never actually stop it.
            md_service._post_connect_gates.append(_stale_instrument_gate)

        # P2 (2026-04-25): ``set_publish_sink`` wiring removed — the runner
        # never propagated the sink to ``StrategyContext`` instances, so the
        # queue was unconsumed and would silently drop after 64 events.

        recorder = RecorderService(recorder_queue)
        _gw_api_queue = getattr(order_adapter, "_api_queue", None) if _gateway_enabled else None
        platform_degrade_inputs = self.build_platform_degrade_inputs(
            md_service=md_service,
            recorder=recorder,
            raw_queue=raw_queue,
            raw_exec_queue=raw_exec_queue,
            recorder_queue=recorder_queue,
            risk_queue=risk_queue,
            order_queue=order_queue,
            intent_channel=intent_channel if _gateway_enabled else None,
            api_queue=_gw_api_queue,
            reconciliation=recon_service,
        )

        # Opt-in: SessionGovernor (disabled by default)
        session_governor = None
        if os.environ.get("HFT_SESSION_GOVERNOR_ENABLED", "0") == "1":
            try:
                from hft_platform.ops.evidence import get_shared_autonomy_evidence_writer
                from hft_platform.ops.position_flattener import PositionFlattener
                from hft_platform.ops.session_governor import SessionGovernor

                position_flattener = PositionFlattener(position_store=position_store, order_adapter=order_adapter)
                session_governor = SessionGovernor(
                    evidence_writer=get_shared_autonomy_evidence_writer(),
                    position_flattener=position_flattener,
                )
                # Wire TrackGate into StrategyRunner for per-symbol session filtering
                strategy_runner.track_gate = session_governor.track_gate
                # Register alias resolution hook for session governor
                _gov = session_governor  # capture for closure
                md_service._post_connect_hooks.append(
                    lambda: _gov.resolve_symbol_aliases(getattr(symbol_metadata, "alias_to_actual", None))
                )

                # Punch-list (2026-05-29): wire SessionGovernor FORCE_FLAT
                # phase callback into StrategyRunner.dispatch_session_end_force_flat
                # so the consumer-side hook actually fires on phase transition.
                # Without this wiring, transition_track(..., FORCE_FLAT) only
                # closes broker-side positions via PositionFlattener; the
                # strategies' ``on_session_end(ctx)`` hooks are never invoked
                # and no FORCE_FLAT intent reaches the risk queue.
                from hft_platform.ops.session_governor import SessionPhase

                def _force_flat_phase_callback(
                    track_name: str,
                    _old: SessionPhase,
                    new_phase: SessionPhase,
                ) -> None:
                    if new_phase != SessionPhase.FORCE_FLAT:
                        return
                    try:
                        loop = asyncio.get_running_loop()
                    except RuntimeError:
                        logger.warning(
                            "force_flat_dispatch_no_loop",
                            track=track_name,
                        )
                        return
                    spawn_retained(
                        strategy_runner.dispatch_session_end_force_flat(track_name),
                        name="force_flat_dispatch",
                        loop=loop,
                        track=track_name,
                    )

                session_governor.register_phase_callback(_force_flat_phase_callback)
                logger.info(
                    "SessionGovernor created and TrackGate wired into StrategyRunner; "
                    "FORCE_FLAT phase callback registered"
                )
            except Exception as exc:
                logger.warning("SessionGovernor creation failed", error=str(exc))
                session_governor = None

        # Opt-in: AutonomyMonitor (disabled by default)
        autonomy_monitor = None
        if os.environ.get("HFT_AUTONOMY_MONITOR_ENABLED", "0") == "1":
            try:
                from hft_platform.ops.autonomy_monitor import AutonomyMonitor
                from hft_platform.ops.platform_degrade import get_shared_platform_degrade_controller

                autonomy_monitor = AutonomyMonitor(
                    storm_guard=storm_guard,
                    platform_degrade=get_shared_platform_degrade_controller(),
                    platform_inputs=platform_degrade_inputs,
                    recon_service=recon_service,
                    broker_client=order_client,
                )
                logger.info("AutonomyMonitor created")
            except Exception as exc:
                logger.warning("AutonomyMonitor creation failed", error=str(exc))
                autonomy_monitor = None

        # Opt-in: DailyReportService (disabled by default)
        daily_report_service = None
        if os.environ.get("HFT_DAILY_REPORT_ENABLED", "0") == "1":
            try:
                from hft_platform.services.daily_report import DailyReportService

                # Get CH client from recorder writer if available
                ch_client = None
                writer = getattr(recorder, "writer", None)
                if writer is not None:
                    ch_client = getattr(writer, "ch_client", None)

                # Get or create notification dispatcher
                notification_dispatcher = None
                if session_governor is not None:
                    notification_dispatcher = getattr(session_governor, "_notification_dispatcher", None)
                if notification_dispatcher is None:
                    try:
                        from hft_platform.notifications.dispatcher import (
                            NotificationDispatcher,
                        )
                        from hft_platform.notifications.telegram import TelegramSender

                        sender = TelegramSender(enabled=True)
                        notification_dispatcher = NotificationDispatcher(sender=sender)
                    except Exception:  # noqa: BLE001
                        pass

                evidence_writer = get_shared_autonomy_evidence_writer()

                if notification_dispatcher is not None:
                    # X-H1: Late-bind dispatcher to RiskEngine so daily-loss HALT alerts fire
                    if hasattr(risk_engine, "_notification_dispatcher"):
                        risk_engine._notification_dispatcher = notification_dispatcher
                        logger.info("RiskEngine notification_dispatcher wired")

                    # R11-C1+C2: Wire StormGuard halt callback + state transition notifications.
                    # H2 (2026-04-25): the original implementation called
                    # ``asyncio.get_event_loop()`` from a daemon thread (StormGuard
                    # ``trigger_halt`` is invoked by lease-refresh / supervisor /
                    # ChannelGap threads). On Python 3.12 this raises ``RuntimeError``
                    # because no current loop is bound to the calling thread, so the
                    # bare ``except: pass`` silently dropped every Telegram alert.
                    # Production evidence: 168h of logs with zero ``halt_callback_*``
                    # entries despite multiple HALT events.
                    storm_guard._on_halt_callback = _make_halt_notification_callback(
                        storm_guard, notification_dispatcher
                    )
                    logger.info("StormGuard on_halt_callback wired to NotificationDispatcher")

                    # R11-C3: Late-bind dispatcher + flattener into AutonomyMonitor
                    if autonomy_monitor is not None:
                        autonomy_monitor._notification_dispatcher = notification_dispatcher
                        if hasattr(self, "_position_flattener"):
                            autonomy_monitor._position_flattener = self._position_flattener
                        logger.info("AutonomyMonitor notification_dispatcher wired")

                    daily_report_service = DailyReportService(
                        ch_client=ch_client,
                        notification_dispatcher=notification_dispatcher,
                        evidence_writer=evidence_writer,
                        position_store=position_store,
                        storm_guard=storm_guard,
                    )
                    # Register phase callback on SessionGovernor
                    if session_governor is not None:
                        session_governor.register_phase_callback(daily_report_service.on_phase_transition)
                    logger.info("DailyReportService created and wired")
                else:
                    logger.warning("DailyReportService skipped: no notification dispatcher available")
            except Exception as exc:
                logger.warning("DailyReportService creation failed", error=str(exc))
                daily_report_service = None

        # Bug 27 (2026-04-17): PositionStuckMonitor for deadlock observability.
        # Enabled by default; disable with HFT_POSITION_STUCK_ENABLED=0. Alert-only;
        # does not place orders. Threshold: HFT_POSITION_STUCK_ALERT_S (default 300s).
        position_stuck_monitor = None
        if os.environ.get("HFT_POSITION_STUCK_ENABLED", "1").strip().lower() in {"1", "true", "yes", "on"}:
            try:
                from hft_platform.ops.position_stuck_monitor import PositionStuckMonitor

                position_stuck_monitor = PositionStuckMonitor(
                    position_store=position_store,
                    dispatcher=notification_dispatcher if "notification_dispatcher" in dir() else None,
                    # Until 2026-09-08 neither of the next two arguments was
                    # passed, so ``_estimate_unrealized_ntd`` returned ``None``
                    # on every alert in every environment: the warning that
                    # exists to tell an operator a position is stuck could not
                    # say how much money was on it. Measured on THESHOW that
                    # day -- ``position_stuck_alert ... net_qty=1 age_s=300
                    # unrealized_ntd=null``. The unit test covering the field
                    # passed throughout, because it supplied the mid-price
                    # function that production never did.
                    mid_price_fn=_get_mid_price,
                    contract_multiplier_fn=getattr(symbol_metadata, "contract_multiplier", None),
                )
                logger.info("PositionStuckMonitor created")
            except Exception as exc:  # noqa: BLE001
                logger.warning("PositionStuckMonitor creation failed", error=str(exc))
                position_stuck_monitor = None

        # Startup config snapshot (non-blocking)
        # NOTE: build() runs inside HFTSystem.__init__ BEFORE the engine loop starts.
        # Python 3.12 deprecates asyncio.get_event_loop() without a running loop, and
        # scheduling tasks on an orphan loop silently fails. Collect coroutines into
        # ``deferred_tasks`` and let HFTSystem.run() create the tasks on the engine loop.
        from hft_platform.ops.config_snapshot import build_snapshot, write_snapshot_to_clickhouse

        # HFT_GIT_SHA names the image; src/ is a bind mount in production, so it
        # does not name the running code. Put both on one boot line.
        try:
            from hft_platform.observability.code_identity import log_code_identity

            log_code_identity()
        except Exception:  # noqa: BLE001 - audit convenience must never block boot
            logger.warning("code_identity_log_failed", exc_info=True)

        deferred_tasks: list[Any] = []

        # ch_client is only set when HFT_DAILY_REPORT_ENABLED=1; fall back to recorder writer
        if "ch_client" not in dir():
            _writer = getattr(recorder, "writer", None) if recorder is not None else None
            ch_client = getattr(_writer, "ch_client", None) if _writer is not None else None

        try:
            _yaml_paths = [
                "config/base/main.yaml",
                str(self.settings.get("paths", {}).get("symbols", "config/symbols.yaml")),
                str(self.settings.get("paths", {}).get("strategy_limits", "config/base/strategy_limits.yaml")),
            ]
            _snapshot = build_snapshot(yaml_paths=_yaml_paths)
            if ch_client is not None:
                deferred_tasks.append(write_snapshot_to_clickhouse(ch_client, _snapshot))
            else:
                logger.info("config_snapshot_fallback", **_snapshot)
        except Exception:  # noqa: BLE001
            logger.warning("config_snapshot_build_failed", exc_info=True)

        # A contract settling is not a connect: without this clock the family
        # binding is decided once per connect and a strategy stays on a settled
        # contract until the next one (THESHOW, 2026-09-16 onwards).
        if shioaji_family_populator is not None:
            deferred_tasks.append(shioaji_family_populator.run_roll_clock())

        # The subscription universe has the same problem one layer down: the
        # codes were resolved when ``symbols.yaml`` was last built by hand, so a
        # settled month stays subscribed (and pages hourly) until an operator
        # rebuilds it. This clock rebuilds from ``symbols.list`` and adopts the
        # result in the next closed window.
        if hasattr(md_client, "run_universe_roll_clock"):
            deferred_tasks.append(md_client.run_universe_roll_clock())

        # Both clocks above can be wrong in ways neither reports (a partial
        # contract cache, a binding that never moved). This one checks their
        # result against the exchange rule once a minute and publishes it.
        from hft_platform.ops.front_month_watch import run_front_month_watch

        deferred_tasks.append(run_front_month_watch(strategy_runner, md_client))

        # The order facade is idle between sessions, so its transport session
        # lapses and the first order of the day pays the handshake (27 s on
        # 2026-09-16) against a 30 ms retry budget. Warm it ahead of the open
        # instead; a warm-up that fails changes nothing about how orders go out.
        order_session_warmup = None
        if hasattr(order_client, "warm_order_session"):
            from hft_platform.services.order_session_warmup import OrderSessionWarmup

            order_session_warmup = OrderSessionWarmup(order_client)
            deferred_tasks.append(order_session_warmup.run())

        # Read-only telemetry on the order session: has the SDK seen a gap in order/deal reports? The probe runs in a
        # worker thread once a minute and takes no action; a client without it (Fubon, the no-op client) is skipped.
        if hasattr(order_client, "check_trade_cache_health"):
            from hft_platform.ops.trade_cache_health_watch import run_trade_cache_health_watch

            deferred_tasks.append(run_trade_cache_health_watch(order_client))

        # The Alertmanager -> Telegram bridge runs in hft-bot since 2026-11-13, so
        # alerts (HFTEngineDown above all) survive an engine stop. Alertmanager's
        # webhook url must point at hft-bot:8081, not hft-engine.

        # Inject LOB + FeatureEngine into Pool for targeted warmup reset
        if hasattr(md_client, "set_reset_targets"):
            md_client.set_reset_targets(
                lob=md_service.lob,
                feature_engine=feature_engine,
            )

        # The checkpoint says whose book it is; recovery refuses one that is not
        # this engine's (another account, broker, or the paper/live venue).
        # Provisional: no broker has logged in yet, so the account is usually
        # unknown here. HFTSystem._bind_checkpoint_identity replaces it after
        # the login, before recovery reads the checkpoint.
        account_id = getattr(order_client, "get_default_account_id", lambda: broker_id)()
        from hft_platform.execution.checkpoint import checkpoint_identity

        _ckpt_identity = checkpoint_identity(
            broker_id=broker_id,
            account_id=account_id or broker_id,
            order_mode=os.getenv("HFT_ORDER_MODE", ""),
        )
        checkpoint_writer.identity = _ckpt_identity
        startup_verifier.identity = _ckpt_identity

        return ServiceRegistry(
            settings=self.settings,
            bus=bus,
            raw_queue=raw_queue,
            raw_exec_queue=raw_exec_queue,
            risk_queue=risk_queue,
            order_queue=order_queue,
            recorder_queue=recorder_queue,
            position_store=position_store,
            order_id_map=order_id_map,
            storm_guard=storm_guard,
            symbol_metadata=symbol_metadata,
            price_scale_provider=price_scale_provider,
            broker_id=broker_id,
            account_id=account_id,
            md_client=md_client,
            order_client=order_client,
            client=order_client,
            md_service=md_service,
            feature_engine=feature_engine,
            feature_profile_registry=feature_profile_registry,
            feature_profile=feature_profile,
            feature_rollout_controller=feature_rollout_controller,
            feature_rollout_assignment=feature_rollout_assignment,
            order_adapter=order_adapter,
            execution_gateway=execution_gateway,
            exec_service=exec_service,
            risk_engine=risk_engine,
            recon_service=recon_service,
            strategy_runner=strategy_runner,
            recorder=recorder,
            platform_degrade_inputs=platform_degrade_inputs,
            gateway_service=gateway_service,
            intent_channel=intent_channel,
            session_governor=session_governor,
            autonomy_monitor=autonomy_monitor,
            daily_report_service=daily_report_service,
            position_stuck_monitor=position_stuck_monitor,
            checkpoint_writer=checkpoint_writer,
            startup_verifier=startup_verifier,
            startup_fill_reconciler=startup_fill_reconciler,
            order_session_warmup=order_session_warmup,
            deferred_tasks=deferred_tasks,
        )


def _make_halt_notification_callback(storm_guard: Any, dispatcher: Any) -> Callable[[], Any]:
    """H2 (2026-04-25): build a thread-safe HALT notification callback.

    The returned callable is registered as ``StormGuard._on_halt_callback`` and
    may be fired from ANY thread (engine loop, broker callback thread,
    bootstrap lease-refresh daemon, supervisor). The previous inline
    implementation used ``asyncio.get_event_loop()`` which raises
    ``RuntimeError`` on Python 3.12+ when called from a non-loop thread, and
    the wrapping ``except: pass`` silently swallowed every drop.

    The new contract:
    1. Look up the engine loop reference via ``storm_guard.get_loop()`` —
       lazy-resolved on every fire because at construction time (build())
       ``HFTSystem.run()`` has not yet called ``bind_loop``.
    2. If no loop is bound or the loop is closed, increment
       ``halt_callback_no_loop_total`` and log a structured warning. Returning
       a coroutine to StormGuard would cause it to be closed unawaited, but
       since this wrapper itself is synchronous (returns None), no coroutine
       leaks — the dispatcher coroutine is created lazily inside the
       cross-thread scheduler call below.
    3. Otherwise, schedule the dispatcher coroutine via
       ``asyncio.run_coroutine_threadsafe`` (safe from any thread) and let it
       run fire-and-forget. Increment ``halt_callback_dispatched_total{path}``
       on success — ``path="threadsafe"`` for cross-thread, ``path="direct"``
       when the caller is already on the engine loop.

    Returns a synchronous ``() -> None`` callable so StormGuard does not
    need to await it. The dispatcher coroutine is scheduled but never
    awaited from this callback — that is intentional fire-and-forget.
    """
    from hft_platform.observability.metrics import MetricsRegistry

    def _on_halt_cb() -> None:
        loop = storm_guard.get_loop()
        if loop is None or loop.is_closed():
            logger.warning(
                "halt_callback_no_loop_bound",
                msg="HALT notification dropped — engine loop not bound or already closed",
            )
            try:
                MetricsRegistry.get().halt_callback_no_loop_total.inc()
            except Exception:  # noqa: BLE001
                pass
            return
        # Detect whether we are running on the engine loop thread itself: if so,
        # ``asyncio.run_coroutine_threadsafe`` still works but is unnecessary —
        # ``loop.create_task`` is the cheaper path. In practice HALT fires from
        # daemon threads so ``threadsafe`` will be the dominant code path; we
        # record the label so operators can see both.
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        path = "direct" if running is loop else "threadsafe"
        try:
            coro = dispatcher.notify_halt("StormGuard HALT triggered")
            if path == "direct":
                spawn_retained(coro, name="notify_halt", loop=loop)
            else:
                # run_coroutine_threadsafe takes a coroutine and schedules it on
                # the target loop; the returned Future is intentionally not
                # awaited here (fire-and-forget — StormGuard already logs
                # callback errors via _halt_callback_done).
                asyncio.run_coroutine_threadsafe(coro, loop)
            try:
                MetricsRegistry.get().halt_callback_dispatched_total.labels(path=path).inc()
            except Exception:  # noqa: BLE001
                pass
            logger.info("halt_callback_dispatched", path=path)
        except RuntimeError as exc:
            # Loop closed between is_closed() check and schedule, or other
            # transient scheduling error. Log and bump metric so operators
            # see the failure instead of a silent drop.
            logger.warning("halt_callback_schedule_failed", error=str(exc), path=path)
            try:
                MetricsRegistry.get().halt_callback_schedule_failed_total.inc()
            except Exception:  # noqa: BLE001
                pass

    return _on_halt_cb


async def wait_for_readiness(system: Any, *, timeout_s: float = 30.0) -> None:
    """Block until the system reports ready, or raise on timeout.

    This prevents the system from processing market data before all
    subsystems (risk, order, recorder) are operational.

    Parameters
    ----------
    system : HFTSystem
        The running system instance whose health is probed.
    timeout_s : float
        Maximum seconds to wait before raising ``RuntimeError``.
    """
    from hft_platform.observability.health import HealthServer

    health = HealthServer(system=system)
    deadline = time.monotonic() + timeout_s
    checks: dict[str, Any] = {}

    while time.monotonic() < deadline:
        is_ready, checks = health._check_readiness()
        if is_ready:
            logger.info(
                "startup_readiness_ok",
                checks=checks,
                elapsed_ms=round((timeout_s - (deadline - time.monotonic())) * 1000, 1),
                timestamp_ns=timebase.now_ns(),
            )
            return
        await asyncio.sleep(0.1)

    logger.error(
        "startup_readiness_timeout",
        timeout_s=timeout_s,
        checks=checks,
        timestamp_ns=timebase.now_ns(),
    )
    raise RuntimeError(f"System not ready within {timeout_s}s: {checks}")
