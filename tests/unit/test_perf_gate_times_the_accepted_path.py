"""The perf gate's benchmarks must time the path they name, not an early exit.

Until 2026-12 the gateway benchmarks rejected every intent with STARTUP_HOLDOFF, the strategy benchmark
skipped every event as stale, and the recorder ClickHouse drill timed the WAL fallback when CI's server
refused the connection. The gate passed all three. These run in the unit suite, whatever the nightly does.
"""

from __future__ import annotations

import pytest

from tests.benchmark import perf_regression_gate as gate


@pytest.mark.parametrize("bench", [gate.bench_gateway_process_envelope_obj, gate.bench_gateway_process_envelope_typed])
def test_gateway_benchmark_dispatches_every_intent(bench) -> None:
    assert bench(n=50) > 0


def test_gateway_benchmark_dispatches_past_the_default_outstanding_order_cap() -> None:
    """The noop adapter never finishes an order; the heavy drill sends 20,000 against a 10,000 cap."""
    assert gate.bench_gateway_process_envelope_obj(n=10_001) > 0


def test_strategy_benchmark_calls_the_strategy_for_every_event() -> None:
    assert gate.bench_strategy_noop(n=50) > 0


def test_a_benchmark_that_stops_before_the_measured_path_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gate.GatewayPolicy, "gate", lambda *_: (False, "STARTUP_HOLDOFF"))
    with pytest.raises(RuntimeError, match="0 of 5 iterations"):
        gate.bench_gateway_process_envelope_obj(n=5)


def test_clickhouse_drill_fails_when_the_server_is_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HFT_CLICKHOUSE_PORT", "1")
    monkeypatch.setenv("HFT_CLICKHOUSE_ENABLED", "1")
    monkeypatch.setenv("HFT_CH_MAX_RETRIES", "1")
    with pytest.raises(RuntimeError, match="0 of 4 iterations"):
        gate.bench_recorder_ck_columnar_write_ms(rows=4)
