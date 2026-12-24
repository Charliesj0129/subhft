#!/usr/bin/env python3
"""Measure local WSGI scrapes against an independent registry series oracle.

This does not exercise HTTP, Prometheus, production workloads, or label sets
that are not initialized locally. The observed rate is not a reliability guarantee.
"""

import argparse
import math
import statistics
import time

from prometheus_client import REGISTRY
from prometheus_client.parser import text_string_to_metric_families

from hft_platform.observability.metrics import MetricsRegistry
from hft_platform.observability.metrics_server import _resilient_metrics_app


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=100)
    args = parser.parse_args()
    if args.samples < 1:
        parser.error("--samples must be positive")

    MetricsRegistry.get()
    expected = {
        (sample.name, tuple(sorted(sample.labels.items())))
        for family in REGISTRY.collect()
        for sample in family.samples
    }
    durations = []
    failures = 0
    missing_series = 0
    started = time.perf_counter_ns()
    for _ in range(args.samples):
        status = []
        begin = time.perf_counter_ns()
        body = b"".join(_resilient_metrics_app({}, lambda code, headers, captured=status: captured.append(code)))
        durations.append(time.perf_counter_ns() - begin)
        actual = {
            (sample.name, tuple(sorted(sample.labels.items())))
            for family in text_string_to_metric_families(body.decode())
            for sample in family.samples
        }
        missing = expected - actual
        missing_series += len(missing)
        failures += bool(status != ["200 OK"] or missing or ("hft_metrics_partial_scrape", ()) in actual)
    elapsed = (time.perf_counter_ns() - started) / 1e9
    durations.sort()

    def percentile(p: float) -> int:
        return durations[max(0, math.ceil(p * len(durations)) - 1)]

    print(f"scrapes={args.samples} expected_series={len(expected)} failures={failures} missing_series={missing_series}")
    print(
        f"wsgi_latency_ns_p50={percentile(0.5)} p99={percentile(0.99)} "
        f"p99_99={percentile(0.9999)} mean={statistics.mean(durations):.0f}"
    )
    print(f"elapsed_s={elapsed:.3f} projected_1m_total_s={elapsed * 1_000_000 / args.samples:.0f}")
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
