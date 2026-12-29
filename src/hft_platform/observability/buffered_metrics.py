"""Prometheus metric types whose hot-path writes take no Python-level lock.

``HFT_METRICS_BUFFERED=1`` selects them for every metric of ``MetricsRegistry``.
The default is off, which keeps the ``prometheus_client`` classes. Names, labels,
types, buckets, zero initialisation, monotonicity and reset are inherited, so a
scrape shows the same series either way.

A write is one C call that is atomic under the GIL, so concurrent writers lose
nothing and need no lock:

* Counter: ``inc()`` advances an ``itertools.count``. Any other amount goes to the
  original locked value. The exported total is the sum of both, exact for whole
  amounts; fractional ones are added in a different order.
* Histogram: ``observe`` appends the value to an array of doubles. A scrape, a
  direct read or the drain thread folds the array into the buckets and the sum.
* Gauge: ``set`` of a gauge in ``LAST_VALUE_GAUGES`` replaces the only element of a
  deque. Every other gauge keeps the original locked value.
* ``labels``: a child that exists is found without the parent's lock.

``UNIT_COUNTERS`` and ``LAST_VALUE_GAUGES`` name the metrics written for every
market event or order. Their write method is the C call itself. It therefore
rejects what those call sites never use: an amount for these counters and an
exemplar for any histogram. A label value must be a plain ``str`` there. A gauge
in the second set must not mix ``set`` with ``inc`` or ``dec`` on different threads.

The scheme relies on the GIL and on in-process values. A free-threaded
interpreter or multiprocess mode therefore keeps the original classes.
"""

from __future__ import annotations

import os
import sys
import threading
import weakref
from array import array
from collections import deque
from collections.abc import Callable, Iterable
from itertools import count
from typing import Any

import numpy as np
from prometheus_client import Counter, Gauge, Histogram
from prometheus_client import metrics as client_metrics
from prometheus_client.samples import Sample
from prometheus_client.utils import floatToGoString
from prometheus_client.values import MutexValue
from structlog import get_logger

logger = get_logger("observability.buffered_metrics")

DRAIN_INTERVAL_S = 1.0
DRAIN_THRESHOLD = 4096
UNIT_COUNTERS = frozenset(
    (
        "feed_events_total",
        "feature_plane_updates_total",
        "market_data_callback_parse_total",
        "strategy_events_received_total",
        "order_actions_total",
        "order_contract_code_resolution_total",
        "execution_events_total",
        "fills_total",
    )
)
LAST_VALUE_GAUGES = frozenset(
    (
        "feed_last_event_ts",
        "feed_time_skew_ns",
        "raw_queue_depth",
        "alpha_last_signal_ts",
        "circuit_breaker_state",
        "order_broker_inflight",
        "execution_router_heartbeat_ts",
        "position_pnl_realized",
        "portfolio_total_pnl",
        "portfolio_drawdown_pct",
        "gateway_intent_channel_depth",
        "gateway_dlq_size",
        "gateway_exposure_global_notional_scaled",
    )
)
_PREFIX = os.getenv("HFT_METRICS_PREFIX", "")


def buffering_enabled() -> bool:
    """Whether the switch is on and this process can rely on the GIL and in-process values."""
    if os.getenv("HFT_METRICS_BUFFERED", "0").strip().lower() not in {"1", "true", "yes", "on"}:
        return False
    gil_enabled = getattr(sys, "_is_gil_enabled", None)
    if gil_enabled is not None and not gil_enabled():
        logger.warning("buffered_metrics_refused", reason="free-threaded interpreter")
        return False
    if "PROMETHEUS_MULTIPROC_DIR" in os.environ or "prometheus_multiproc_dir" in os.environ:
        logger.warning("buffered_metrics_refused", reason="multiprocess mode")
        return False
    return True


class _FastLabels:
    """Find an existing child without the parent's lock; anything unusual takes the original path."""

    _labelnames: Any
    _labelvalues: Any
    _metrics: Any = {}
    _original_name: str

    def labels(self, *values: Any, **named: Any) -> Any:
        key = values
        if named and not values and tuple(named) == self._labelnames:
            key = tuple(named.values())
        for value in key:
            if value.__class__ is not str:
                break
        else:
            child = self._metrics.get(key)
            if child is not None:
                return child
        return super().labels(*values, **named)  # type: ignore[misc] - the mixin sits before a prometheus class

    def _bind_lookup(self) -> None:
        """Give a hot parent of one or two labels a ``labels`` that is one dict lookup and names the labels itself."""
        table: dict[Any, Any] = {}
        find = super().labels  # type: ignore[misc] - the mixin sits before a prometheus class

        def miss(key: Any, *values: Any) -> Any:
            child = find(*values)
            if all(value.__class__ is str for value in values):
                table[key] = child
            return child

        def lookup_one(first: Any) -> Any:
            try:
                return table[first]
            except KeyError:
                return miss(first, first)

        def lookup_two(first: Any, second: Any) -> Any:
            try:
                return table[first, second]
            except KeyError:
                return miss((first, second), first, second)

        lookup = lookup_one if len(self._labelnames) == 1 else lookup_two
        lookup.__code__ = lookup.__code__.replace(co_varnames=tuple(self._labelnames))
        self._table = table
        self.labels = lookup  # type: ignore[method-assign] - the closure replaces the method on purpose

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if (
            len(self._labelnames) in (1, 2)
            and not self._labelvalues
            and self._listed(UNIT_COUNTERS | LAST_VALUE_GAUGES)
        ):
            self._bind_lookup()

    def _forget(self) -> None:
        table = getattr(self, "_table", None)
        if table is not None:
            table.clear()

    def remove(self, *labelvalues: Any) -> None:
        super().remove(*labelvalues)  # type: ignore[misc] - the mixin sits before a prometheus class
        self._forget()

    def remove_by_labels(self, labels: dict[str, str]) -> None:
        super().remove_by_labels(labels)  # type: ignore[misc] - the mixin sits before a prometheus class
        self._forget()

    def clear(self) -> None:
        super().clear()  # type: ignore[misc] - the mixin sits before a prometheus class
        self._forget()

    def _listed(self, names: frozenset[str]) -> bool:
        return self._original_name.removeprefix(_PREFIX) in names


class _TickedValue(MutexValue):
    """A locked float plus the number of unit increments counted by ``tick``."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._restart()

    def _restart(self) -> None:
        self._ticks = count()
        self.tick: Callable[[], int] = self._ticks.__next__

    def get(self) -> float:
        with self._lock:
            return float(self._value + int(repr(self._ticks)[6:-1]))


class BufferedCounter(_FastLabels, Counter):
    """Unit increments advance a C counter; ``reset`` and other amounts use the locked value."""

    _tick: Callable[[], int] | None = None

    def _metric_init(self) -> None:
        super()._metric_init()
        value = _TickedValue(
            self._type, self._name, self._name + "_total", self._labelnames, self._labelvalues, self._documentation
        )
        self._value = value
        self._tick = value.tick
        if self._listed(UNIT_COUNTERS):
            self.inc = value.tick  # type: ignore[method-assign, assignment] - the C call replaces the method on purpose

    def inc(self, amount: float = 1, exemplar: dict[str, str] | None = None) -> None:
        tick = self._tick
        if amount == 1 and exemplar is None and tick is not None:
            tick()
            return
        super().inc(amount, exemplar)

    def reset(self) -> None:
        """Return to zero. Increments counted so far are subtracted, so none in flight is lost twice."""
        with self._value._lock:
            self._value._value = -float(int(repr(self._value._ticks)[6:-1]))
        self._created = client_metrics.time.time()


class _LastValue(MutexValue):
    """The newest element of a one-element deque; ``put`` is the whole of ``Gauge.set``."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._slot: deque[float] = deque((0.0,), maxlen=1)
        self.put: Callable[[float], None] = self._slot.append

    def get(self) -> float:
        return float(self._slot[-1])

    def set(self, value: float, timestamp: float | None = None) -> None:
        self._slot.append(value)

    def inc(self, amount: float) -> None:
        with self._lock:
            self._slot.append(self._slot[-1] + amount)


class BufferedGauge(_FastLabels, Gauge):
    """A gauge written for every event keeps only its last value; the others are unchanged."""

    def _metric_init(self) -> None:
        super()._metric_init()
        if self._listed(LAST_VALUE_GAUGES):
            value = _LastValue(
                self._type, self._name, self._name, self._labelnames, self._labelvalues, self._documentation
            )
            self._value = value
            self.set = value.put  # type: ignore[method-assign, assignment] - the C call replaces the method on purpose


class _FoldedValue(MutexValue):
    """A sum or bucket that folds the pending observations of its histogram before it is read."""

    fold: Callable[[], None]

    def get(self) -> float:
        self.fold()
        return super().get()


class BufferedHistogram(_FastLabels, Histogram):
    """Observations wait in an array of doubles until a reader or the drain thread folds them."""

    def _metric_init(self) -> None:
        super()._metric_init()
        self._pending = array("d")
        self._fold_lock = threading.Lock()
        self._bounds = np.asarray(self._upper_bounds, dtype=np.float64)
        for value in (self._sum, *self._buckets):
            value.__class__ = _FoldedValue
            value.fold = self.fold
        self.observe = self._pending.append  # type: ignore[method-assign, assignment] - the C call replaces the method on purpose
        _DRAIN.add(self)

    def fold(self) -> None:
        """Move every observation appended so far into the sum and the buckets, in order."""
        with self._fold_lock:
            self._fold_locked()

    def _fold_locked(self) -> None:
        """Take a copy, then delete exactly that many: values appended in between stay for the next call."""
        taken = self._pending[:]
        if not taken:
            return
        del self._pending[: len(taken)]
        values = np.frombuffer(taken, dtype=np.float64)
        running = np.concatenate(((self._sum._value,), values))
        self._sum._value = float(np.add.accumulate(running)[-1])
        counts = np.bincount(np.searchsorted(self._bounds, values), minlength=len(self._buckets) + 1)
        for bucket, added in zip(self._buckets, counts.tolist(), strict=False):
            if added:
                bucket._value += added

    def _child_samples(self) -> Iterable[Sample]:
        """The samples of ``Histogram``, with buckets, count and sum taken at one instant."""
        with self._fold_lock:
            self._fold_locked()
            total = self._sum._value
            counts = [bucket._value for bucket in self._buckets]
        samples = []
        running = 0.0
        for bound, added in zip(self._upper_bounds, counts, strict=True):
            running += added
            samples.append(Sample("_bucket", {"le": floatToGoString(bound)}, running, None, None))
        samples.append(Sample("_count", {}, running, None, None))
        if self._upper_bounds[0] >= 0:
            samples.append(Sample("_sum", {}, total, None, None))
        if client_metrics._use_created:
            samples.append(Sample("_created", {}, self._created, None, None))
        return tuple(samples)


class _Drain:
    """Bound the memory of every buffered histogram when nothing scrapes the process."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._histograms: list[weakref.ref[BufferedHistogram]] = []
        self._thread: threading.Thread | None = None

    def add(self, histogram: BufferedHistogram) -> None:
        with self._lock:
            self._histograms.append(weakref.ref(histogram))
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, name="metric-buffer-drain", daemon=True)
                self._thread.start()

    def _run(self) -> None:
        pause = threading.Event()
        while not pause.wait(DRAIN_INTERVAL_S):
            try:
                self.drain()
            except Exception as exc:
                logger.error("metric_buffer_drain_failed", error_type=type(exc).__name__)

    def drain(self, threshold: int = DRAIN_THRESHOLD) -> None:
        """Fold every histogram with at least ``threshold`` pending values and forget the collected ones."""
        with self._lock:
            self._histograms = [ref for ref in self._histograms if ref() is not None]
            histograms = list(self._histograms)
        for ref in histograms:
            histogram = ref()
            if histogram is None or len(histogram._pending) < threshold:
                continue
            try:
                histogram.fold()
            except Exception as exc:
                logger.error("metric_buffer_drain_failed", metric=histogram._name, error_type=type(exc).__name__)


_DRAIN = _Drain()


def metric_types() -> tuple[type[Counter], type[Gauge], type[Histogram]]:
    """The classes ``MetricsRegistry`` builds its metrics from."""
    if buffering_enabled():
        return BufferedCounter, BufferedGauge, BufferedHistogram
    return Counter, Gauge, Histogram
