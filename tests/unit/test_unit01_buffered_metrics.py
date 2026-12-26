"""HFT_METRICS_BUFFERED must change the cost of a metric write and nothing a scrape can see."""

from __future__ import annotations

import ast
import json
import math
import os
import random
import re
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, generate_latest

from hft_platform.observability import buffered_metrics as buffered
from hft_platform.observability.buffered_metrics import (
    LAST_VALUE_GAUGES,
    UNIT_COUNTERS,
    BufferedCounter,
    BufferedGauge,
    BufferedHistogram,
)

SOURCE = Path(__file__).resolve().parents[2] / "src" / "hft_platform"
BOUNDS = [1_000, 5_000, 10_000, 1e6]


def _exposition(registry: CollectorRegistry) -> str:
    return re.sub(r"(_created\S*) \S+", r"\1", generate_latest(registry).decode())


def _pair(build):
    """The same metric in both implementations, each in its own registry."""
    plain, fast = CollectorRegistry(), CollectorRegistry()
    return (
        (build(Counter, Gauge, Histogram, plain), build(BufferedCounter, BufferedGauge, BufferedHistogram, fast)),
        lambda: (_exposition(plain), _exposition(fast)),
    )


def test_exposition_is_identical_before_and_after_the_same_random_writes():
    def build(counter, gauge, histogram, registry):
        return {
            "unit": counter("feed_events_total", "d", ["type"], registry=registry),
            "counter": counter("other_total", "d", ["a", "b"], registry=registry),
            "bare": counter("bare_total", "d", registry=registry),
            "hot": gauge("feed_time_skew_ns", "d", ["topic"], registry=registry),
            "hot_two": gauge("position_pnl_realized", "d", ["strategy", "symbol"], registry=registry),
            "gauge": gauge("other_gauge", "d", registry=registry),
            "histogram": histogram("latency_ns", "d", ["stage"], buckets=BOUNDS, registry=registry),
        }

    metrics, expositions = _pair(build)
    for metric in metrics:
        metric["unit"].labels(type="tick")
    plain, fast = expositions()
    assert plain == fast
    assert 'feed_events_total{type="tick"} 0.0' in fast
    for metric in metrics:
        rng = random.Random(7)
        for _ in range(5_000):
            metric["unit"].labels(type=rng.choice(("tick", "bidask"))).inc()
            metric["counter"].labels(a="x", b=rng.choice("yz")).inc(rng.choice((1, 1, 2, 0.5)))
            metric["bare"].inc()
            metric["hot"].labels(topic=rng.choice(("tick", "bidask"))).set(rng.randrange(10**9))
            metric["hot_two"].labels(strategy="s", symbol=rng.choice("ab")).set(-rng.random())
            metric["gauge"].inc(rng.random())
            value = rng.choice((rng.randrange(2_000_000), rng.random() * 1e4, 1_000, math.inf))
            metric["histogram"].labels(stage="lob").observe(value)
    plain, fast = expositions()
    assert plain == fast


def test_values_on_a_bucket_bound_and_nan_land_where_the_client_puts_them():
    (plain, fast), expositions = _pair(lambda c, g, h, r: h("edges", "d", buckets=BOUNDS, registry=r))
    for histogram in (plain, fast):
        for value in (-1, 0, 1_000, 1_000.5, 1e6, 1e6 + 1, math.nan):
            histogram.observe(value)
    assert len(set(expositions())) == 1


@pytest.mark.timeout(60)
def test_no_write_is_lost_or_doubled_with_concurrent_writers_and_readers():
    counter = BufferedCounter("feed_events_total", "d", registry=None)
    general = BufferedCounter("general_total", "d", registry=None)
    histogram = BufferedHistogram("h", "d", buckets=BOUNDS, registry=None)
    writers, each = 8, 40_000
    stop = threading.Event()
    seen: list[tuple[float, float]] = []

    def write() -> None:
        for n in range(each):
            counter.inc()
            general.inc(1 + (n & 1))
            histogram.observe(n)

    def read() -> None:
        while not stop.is_set():
            count = next(s.value for s in histogram._child_samples() if s.name == "_count")
            seen.append((counter._value.get(), count))

    previous = sys.getswitchinterval()
    sys.setswitchinterval(1e-5)
    try:
        reader = threading.Thread(target=read)
        threads = [threading.Thread(target=write) for _ in range(writers)]
        for thread in (reader, *threads):
            thread.start()
        for thread in threads:
            thread.join()
    finally:
        stop.set()
        sys.setswitchinterval(previous)
    reader.join()
    assert counter._value.get() == writers * each
    assert general._value.get() == writers * each * 1.5
    assert histogram._sum.get() == writers * sum(range(each))
    assert sum(bucket.get() for bucket in histogram._buckets) == writers * each
    assert seen == sorted(seen, key=lambda pair: pair[0])
    assert [count for _, count in seen] == sorted(count for _, count in seen)


def test_reset_returns_to_zero_and_counting_continues():
    counter = BufferedCounter("feed_events_total", "d", registry=None)
    held = counter.inc
    held()
    counter.inc()
    assert counter._value.get() == 2
    counter.reset()
    assert counter._value.get() == 0
    held()
    counter.inc()
    assert counter._value.get() == 2


def test_removed_child_starts_again_at_zero():
    gauge = BufferedGauge("feed_time_skew_ns", "d", ["topic"], registry=None)
    gauge.labels(topic="tick").set(5)
    gauge.remove("tick")
    assert gauge.labels(topic="tick")._value.get() == 0
    gauge.labels("tick").set(6)
    gauge.clear()
    assert gauge.labels(topic="tick")._value.get() == 0


def test_invalid_use_is_refused_as_the_client_refuses_it():
    counter = BufferedCounter("other_total", "d", ["a"], registry=None)
    with pytest.raises(ValueError):
        counter.inc()
    with pytest.raises(ValueError):
        counter.labels(a="x").inc(-1)
    with pytest.raises(ValueError):
        counter.labels(wrong="x")
    with pytest.raises(ValueError):
        BufferedHistogram("h", "d", ["a"], registry=None).observe(1)
    assert counter.labels(a=1) is counter.labels(a="1")


def test_drain_bounds_the_pending_values_without_a_scrape():
    histogram = BufferedHistogram("h", "d", buckets=BOUNDS, registry=None)
    for value in range(buffered.DRAIN_THRESHOLD):
        histogram.observe(value)
    buffered._DRAIN.drain(buffered.DRAIN_THRESHOLD + 1)
    assert len(histogram._pending) == buffered.DRAIN_THRESHOLD
    buffered._DRAIN.drain()
    assert not histogram._pending
    assert histogram._sum.get() == sum(range(buffered.DRAIN_THRESHOLD))
    assert buffered._DRAIN._thread is not None and buffered._DRAIN._thread.is_alive()


def test_one_broken_histogram_does_not_stop_the_drain():
    broken = BufferedHistogram("broken", "d", buckets=BOUNDS, registry=None)
    healthy = BufferedHistogram("healthy", "d", buckets=BOUNDS, registry=None)
    for histogram in (broken, healthy):
        histogram.observe(1)
    broken._fold_lock = {}
    buffered._DRAIN.drain(1)
    assert not healthy._pending


@pytest.mark.parametrize("value,expected", [(None, False), ("0", False), ("off", False), ("1", True), ("true", True)])
def test_switch_is_off_unless_asked_for(monkeypatch, value, expected):
    monkeypatch.delenv("HFT_METRICS_BUFFERED", raising=False)
    if value is not None:
        monkeypatch.setenv("HFT_METRICS_BUFFERED", value)
    assert buffered.buffering_enabled() is expected
    assert (buffered.metric_types()[0] is BufferedCounter) is expected


def test_switch_is_refused_without_a_gil_or_with_multiprocess_values(monkeypatch):
    monkeypatch.setenv("HFT_METRICS_BUFFERED", "1")
    monkeypatch.setattr(sys, "_is_gil_enabled", lambda: False, raising=False)
    assert buffered.metric_types() == (Counter, Gauge, Histogram)
    monkeypatch.setattr(sys, "_is_gil_enabled", lambda: True, raising=False)
    assert buffered.buffering_enabled()
    monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", "/nonexistent")
    assert buffered.metric_types() == (Counter, Gauge, Histogram)


def _registry_exposition(switch: str) -> tuple[list[str], str]:
    program = (
        "import json\n"
        "from prometheus_client import REGISTRY, generate_latest\n"
        "from hft_platform.observability import metrics\n"
        "metrics.MetricsRegistry.get()\n"
        "print(json.dumps([metrics.Counter.__name__, generate_latest(REGISTRY).decode()]))\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", program],
        env=os.environ | {"HFT_METRICS_BUFFERED": switch},
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    name, text = json.loads(done.stdout.splitlines()[-1])
    volatile = ("process_", "python_", "hft_running_code")
    lines = [
        line
        for line in text.splitlines()
        if not line.replace("# HELP ", "").replace("# TYPE ", "").startswith(volatile)
    ]
    return [re.sub(r"^(\w+_created\S*) \S+$", r"\1", line) for line in lines], name


def test_whole_platform_registry_starts_with_the_same_series_at_the_same_values():
    plain, plain_type = _registry_exposition("0")
    fast, fast_type = _registry_exposition("1")
    assert (plain_type, fast_type) == ("Counter", "BufferedCounter")
    assert len(plain) > 1_000
    assert plain == fast


def _attribute_calls():
    for path in sorted(SOURCE.rglob("*.py")):
        if path.name == "buffered_metrics.py":
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                yield path, node


def test_hot_metrics_are_only_written_the_way_their_c_method_accepts():
    """A listed counter takes no amount, a listed gauge is only set, and no histogram gets an exemplar."""
    wrong = []
    for path, node in _attribute_calls():
        target = ast.unparse(node.func.value)
        named = {name for name in UNIT_COUNTERS | LAST_VALUE_GAUGES if re.search(rf"\b{name}\b", target)}
        if node.func.attr == "observe" and (len(node.args) != 1 or node.keywords):
            wrong.append(f"{path}:{node.lineno}")
        if named & UNIT_COUNTERS and node.func.attr == "inc" and (node.args or node.keywords):
            wrong.append(f"{path}:{node.lineno}")
        if named & LAST_VALUE_GAUGES and node.func.attr in {"inc", "dec", "set_function", "track_inprogress"}:
            wrong.append(f"{path}:{node.lineno}")
    assert not wrong


def test_listed_names_exist_in_the_registry():
    from hft_platform.observability.metrics import MetricsRegistry

    registry = MetricsRegistry.get()
    for name in UNIT_COUNTERS:
        assert isinstance(getattr(registry, name), Counter), name
    for name in LAST_VALUE_GAUGES:
        assert isinstance(getattr(registry, name), Gauge), name


def test_prefixed_registry_keeps_the_hot_path(monkeypatch):
    monkeypatch.setattr(buffered, "_PREFIX", "blue_")
    counter = BufferedCounter("blue_feed_events_total", "d", registry=None)
    assert "inc" in vars(counter)
