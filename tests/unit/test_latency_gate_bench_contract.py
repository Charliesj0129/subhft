"""The latency gate must drive the interfaces the gateway really calls, and must not run under coverage tracing.

The bench stub kept an old order-dispatch interface after GatewayService moved to awaiting
OrderAdapter.execute(), and nothing noticed because the CI step piped the gate's output through tee.
"""

import asyncio
import inspect
import re
import typing
from pathlib import Path

import pytest

from hft_platform.order.adapter import OrderAdapter
from tests.bench.conftest import _StubAdapter, _StubRiskForGateway, _StubStormGuard, make_bench_envelope

ROOT = Path(__file__).resolve().parents[2]


def _gateway_members_used_on(attr: str) -> set[str]:
    source = (ROOT / "src/hft_platform/gateway/service.py").read_text()
    return set(re.findall(rf"self\.{attr}\.(\w+)", source))


def _make_recipe(target: str) -> str:
    makefile = (ROOT / "Makefile").read_text()
    match = re.search(rf"^{re.escape(target)}:[^\n]*\n((?:\t[^\n]*\n?)*)", makefile, re.MULTILINE)
    assert match is not None, f"make {target} does not exist"
    return match.group(1)


def test_gateway_calls_execute_on_the_order_adapter():
    assert "execute" in _gateway_members_used_on("_order_adapter")


def test_bench_stub_adapter_has_every_member_the_gateway_calls_on_the_adapter():
    used = _gateway_members_used_on("_order_adapter")
    stub = _StubAdapter()
    missing = sorted(name for name in used if not hasattr(stub, name))
    assert missing == []


def test_every_member_the_gateway_calls_on_the_adapter_exists_on_the_real_adapter():
    used = _gateway_members_used_on("_order_adapter")
    assert sorted(name for name in used if not hasattr(OrderAdapter, name)) == []


def test_bench_stub_execute_matches_the_real_adapter_execute():
    real = inspect.signature(OrderAdapter.execute)
    stub = inspect.signature(_StubAdapter.execute)
    assert list(stub.parameters) == list(real.parameters)
    assert inspect.iscoroutinefunction(_StubAdapter.execute) is inspect.iscoroutinefunction(OrderAdapter.execute)
    assert (
        typing.get_type_hints(_StubAdapter.execute)["return"] is typing.get_type_hints(OrderAdapter.execute)["return"]
    )


@pytest.fixture()
def bench_gateway(monkeypatch):
    from hft_platform.gateway.channel import LocalIntentChannel
    from hft_platform.gateway.dedup import IdempotencyStore
    from hft_platform.gateway.exposure import ExposureStore
    from hft_platform.gateway.policy import GatewayPolicy
    from hft_platform.gateway.service import GatewayService

    monkeypatch.setenv("HFT_GATEWAY_METRICS", "0")
    monkeypatch.setenv("HFT_GATEWAY_STARTUP_HOLDOFF_S", "0")
    adapter = _StubAdapter()
    svc = GatewayService(
        channel=LocalIntentChannel(maxsize=64, ttl_ms=0),
        risk_engine=_StubRiskForGateway(),
        order_adapter=adapter,
        exposure_store=ExposureStore(global_max_notional=0, max_symbols=1000),
        dedup_store=IdempotencyStore(window_size=1000, persist_enabled=False),
        storm_guard=_StubStormGuard(),
        policy=GatewayPolicy(),
    )
    return svc, adapter


def test_gateway_dispatches_a_bench_envelope_through_the_stub_adapter(bench_gateway):
    svc, adapter = bench_gateway
    asyncio.run(svc._process_envelope(make_bench_envelope(intent_id=1)))
    assert svc._dispatched == 1
    assert adapter._api_queue.qsize() == 1


def test_latency_gate_target_runs_without_coverage_tracing():
    recipe = _make_recipe("latency-gate-ci")
    assert "--no-cov" in recipe
    assert "-m bench" in recipe
