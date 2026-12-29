import os
import threading
from collections import deque
from typing import Any

import structlog

from hft_platform.core import timebase
from hft_platform.observability.metrics import MetricsRegistry

logger = structlog.get_logger("observability.latency")

_VALID_STAGES: frozenset[str] = frozenset(
    {
        "normalize",
        "lob",
        "lob_only",
        "lob_process",
        "feature",
        "strategy",
        "risk",
        "order",
        "order_queue",
        "execution",
        "gateway",
        "record",
        "bus_publish",
        "api_place_order",
        # The real duration of a place_order that outlived the HFT_API_TIMEOUT_S
        # wrapper (recorded when its late answer arrives). api_place_order stops
        # at the timeout, so without this the tail above 3 s is invisible.
        "api_place_order_late",
        "api_cancel_order",
        "api_update_order",
        "e2e_order",
    }
)


def _bool_env(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _obs_policy() -> str:
    value = str(os.getenv("HFT_OBS_POLICY", "")).strip().lower()
    if value in {"minimal", "balanced", "debug"}:
        return value
    return ""


class LatencyRecorder:
    _instance: "LatencyRecorder | None" = None

    def __init__(self) -> None:
        policy = _obs_policy()
        self.enabled = _bool_env(os.getenv("HFT_LATENCY_TRACE", "0"))
        self.metrics_enabled = _bool_env(os.getenv("HFT_LATENCY_METRICS", "1"))
        if policy == "minimal" and "HFT_LATENCY_TRACE" not in os.environ:
            self.enabled = False
        if policy == "minimal" and "HFT_LATENCY_METRICS" not in os.environ:
            self.metrics_enabled = True
        try:
            sample_every = int(
                os.getenv(
                    "HFT_LATENCY_SAMPLE_EVERY",
                    "100" if policy != "minimal" else "1000",
                )
            )
        except ValueError:
            sample_every = 100
        self._sample_every = max(1, sample_every)
        try:
            metrics_sample_every = int(
                os.getenv(
                    "HFT_LATENCY_METRICS_SAMPLE_EVERY",
                    "1" if policy in {"", "debug"} else ("4" if policy == "balanced" else "16"),
                )
            )
        except ValueError:
            metrics_sample_every = 1
        self._metrics_sample_every = max(1, metrics_sample_every)
        self._counter = 0
        self._metrics_counter = 0
        self._queue: Any | None = None
        self.metrics = MetricsRegistry.get()
        self._stage_metric_cache: dict[str, Any] = {}
        self._observers: dict[str, Any] = {}
        self._observers_of: Any = None
        self._stage_metric_cache_owner_id: int | None = id(self.metrics) if self.metrics is not None else None

        # Retry buffer for overflow handling (B2)
        try:
            retry_buffer_size = int(os.getenv("HFT_LATENCY_RETRY_BUFFER_SIZE", "1000"))
        except ValueError:
            retry_buffer_size = 1000
        self._retry_buffer_size = max(1, retry_buffer_size)
        self._retry_buffer: deque[dict] = deque(maxlen=self._retry_buffer_size)
        self._dropped_total = 0

    _instance_lock: threading.Lock = threading.Lock()

    @classmethod
    def get(cls) -> "LatencyRecorder":
        if cls._instance is None:
            with cls._instance_lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    @classmethod
    def reset_for_tests(cls) -> None:
        cls._instance = None

    def configure(self, queue: Any | None) -> None:
        self._queue = queue

    def _should_sample(self) -> bool:
        if not self.enabled:
            return False
        if self._sample_every <= 1:
            return True
        self._counter = (self._counter + 1) % self._sample_every
        return self._counter == 0

    def record(
        self,
        stage: str,
        latency_ns: int,
        *,
        trace_id: str = "",
        symbol: str = "",
        strategy_id: str = "",
        ts_ns: int | None = None,
    ) -> None:
        if latency_ns < 0:
            return
        if self.metrics is self._observers_of and not self.enabled:
            observe = self._observers.get(stage)
            if observe is not None and self.metrics_enabled and self._metrics_sample_every == 1:
                try:
                    observe(latency_ns)
                except Exception as _exc:  # noqa: BLE001 - a metric failure must not stop the event
                    logger.warning("latency_metric_observe_failed", error=str(_exc), stage=stage)
                return
        if stage not in _VALID_STAGES:
            return
        if self.metrics_enabled and self.metrics:
            try:
                if self._metrics_sample_every > 1:
                    self._metrics_counter = (self._metrics_counter + 1) % self._metrics_sample_every
                if self._metrics_counter == 0:
                    metrics_owner_id = id(self.metrics)
                    if self._stage_metric_cache_owner_id != metrics_owner_id:
                        self._stage_metric_cache.clear()
                        self._stage_metric_cache_owner_id = metrics_owner_id
                    stage_metric = self._stage_metric_cache.get(stage)
                    if stage_metric is None:
                        stage_metric = self.metrics.pipeline_latency_ns.labels(stage=stage)
                        self._stage_metric_cache[stage] = stage_metric
                    stage_metric.observe(latency_ns)
                    self._remember_observer(stage, stage_metric)
            except Exception as _exc:  # noqa: BLE001
                logger.warning("latency_metric_observe_failed", error=str(_exc), stage=stage)

        if not self.enabled or not self._should_sample():
            return

        if not self._queue:
            return

        if ts_ns is None:
            ts_ns = timebase.now_ns()

        payload = {
            "ingest_ts": int(ts_ns),
            "stage": stage,
            "latency_us": latency_ns // 1000,
            "trace_id": trace_id,
            "symbol": symbol or "",
            "strategy_id": strategy_id or "",
        }

        # Drain retry buffer first
        self._drain_retry_buffer()

        try:
            self._queue.put_nowait({"topic": "latency_spans", "data": payload})
        except Exception as _exc:  # noqa: BLE001
            # Queue full, add to retry buffer
            if len(self._retry_buffer) >= self._retry_buffer_size:
                # Buffer also full, increment dropped counter
                self._dropped_total += 1
                if self._dropped_total % 100 == 0 and self.metrics:
                    try:
                        if hasattr(self.metrics, "latency_spans_dropped_total"):
                            self.metrics.latency_spans_dropped_total.inc(100)
                    except Exception as _exc:  # noqa: BLE001
                        logger.warning("latency_drop_counter_failed", error=str(_exc))
            else:
                self._retry_buffer.append({"topic": "latency_spans", "data": payload})

    def _remember_observer(self, stage: str, stage_metric: Any) -> None:
        """Keep the observe method of a stage, so that the next record of it needs only this lookup."""
        if self._observers_of is not self.metrics:
            self._observers = {}
            self._observers_of = self.metrics
        self._observers[stage] = stage_metric.observe

    def _drain_retry_buffer(self) -> None:
        """Try to flush pending items from retry buffer to queue."""
        if not self._queue or not self._retry_buffer:
            return
        while self._retry_buffer:
            try:
                item = self._retry_buffer[0]
                self._queue.put_nowait(item)
                self._retry_buffer.popleft()
            except Exception as _exc:  # noqa: BLE001
                logger.debug("latency_retry_drain_queue_full")
                # Queue still full, stop draining
                break
