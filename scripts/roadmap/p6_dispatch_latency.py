"""Mock-only P6 seam timing; does not establish full verdict-to-SDK latency."""

from __future__ import annotations

import json
import logging
import platform
import time
from types import SimpleNamespace

import numpy as np
import structlog

from hft_platform.contracts.strategy import IntentType
from hft_platform.hotpath import layout as L
from hft_platform.hotpath._intrinsics import read_tsc
from hft_platform.hotpath.dispatch_control import DC_WIDTH, DG_ALL, publish_dispatch_control
from hft_platform.hotpath.layout import CMD_SDK_TSC, CMD_WIDTH
from hft_platform.hotpath.ring import SpscRing, ring_claim, ring_publish
from hft_platform.hotpath.risk import K_CLOCK_MODE, K_NOW_MONO, new_control
from hft_platform.order.command_consumer import CommandConsumer
from hft_platform.order.kernel_dispatch import DirectDispatcher, PreparedKernelSend, ShadowStampDispatcher


def shadow_consumer(count: int, rate: float) -> dict:
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.ERROR))
    ring = SpscRing(64, CMD_WIDTH)
    ctl, _ = new_control(1)
    ctl[K_CLOCK_MODE] = 1
    ctl[K_NOW_MONO] = 1
    consumer = CommandConsumer(
        ring,
        ctl,
        np.zeros(4),
        builder=lambda fields: fields,
        dispatch=ShadowStampDispatcher(),
        on_abort=lambda record: None,
        tsc_hz=1_000_000_000,
    )
    samples = np.zeros(count, dtype=np.int64)
    verdict = np.zeros(count, dtype=np.int64)
    gil = np.zeros(count, dtype=np.int64)
    for i in range(count + 1000):
        head = int(ring_claim(ring.cursors, ring.mask))
        assert head >= 0
        row = ring.slots[head & ring.mask]
        row[:] = 0
        row[L.CMD_KIND] = L.OP_NEW
        row[L.CMD_QTY] = 1
        row[L.CMD_PRICE] = 10_000
        row[L.CMD_CMD_ID] = i + 1
        ring_publish(ring.cursors, head)
        assert consumer.step() == 0
        if i >= 1000:
            taken = consumer._row
            j = i - 1000
            verdict[j] = taken[L.CMD_SDK_TSC] - taken[L.CMD_VERDICT_TSC]
            gil[j] = taken[L.CMD_GIL_TSC] - taken[L.CMD_VERDICT_TSC]
            samples[j] = verdict[j] - gil[j]
    assert consumer.stats()["aborted_not_sent"] == count + 1000
    return {
        "method": "real CommandConsumer.step + ShadowStampDispatcher, assembly passthrough builder",
        "n": count,
        "sdk_minus_gil_p50_us": float(np.percentile(samples, 50, method="higher") * rate / 1000),
        "sdk_minus_gil_p99_us": float(np.percentile(samples, 99, method="higher") * rate / 1000),
        "sdk_minus_verdict_p99_us": float(np.percentile(verdict, 99, method="higher") * rate / 1000),
        "sdk_minus_verdict_p50_us": float(np.percentile(verdict, 50, method="higher") * rate / 1000),
        "gil_minus_verdict_p50_us": float(np.percentile(gil, 50, method="higher") * rate / 1000),
        "negative_sdk_minus_gil": int(np.count_nonzero(samples < 0)),
        "excluded": ["GIL reacquisition in SDK-GIL", "R47", "broker and SDK", "admission owner"],
        "production_target_verdict": "NOT VERIFIED",
    }


def main() -> None:
    count = 20_000
    calls = 0

    def place(**kwargs):
        nonlocal calls
        calls += 1
        return None

    adapter = SimpleNamespace(
        _order_mode_refusal=lambda intent: "",
        _storm_guard=None,
        shadow_sink=SimpleNamespace(enabled=False),
        register_kernel_send=lambda ticket: True,
        complete_kernel_send=lambda cmd, trade: None,
        reject_kernel_unsent=lambda cmd: None,
    )
    loop = SimpleNamespace(is_closed=lambda: False, call_soon_threadsafe=lambda callback, *args: callback(*args))
    ctl = np.zeros(DC_WIDTH, dtype=np.int64)
    publish_dispatch_control(ctl, 1, 1, time.monotonic_ns() + 60_000_000_000, DG_ALL)
    direct = DirectDispatcher(
        SimpleNamespace(place_order=place), adapter, loop, ctl, time.monotonic_ns, lambda cmd: True, lambda cmd: True
    )
    row = np.zeros(CMD_WIDTH, dtype=np.int64)
    cmd = SimpleNamespace(intent=SimpleNamespace(intent_type=IntentType.NEW))
    kwargs = {"contract_code": "MOCK", "qty": 1}
    tick0 = read_tsc()
    ns0 = time.monotonic_ns()
    while time.monotonic_ns() - ns0 < 20_000_000:
        pass
    rate = (time.monotonic_ns() - ns0) / (read_tsc() - tick0)
    for _ in range(1000):
        direct.dispatch_row(PreparedKernelSend(cmd, kwargs.copy(), 1), row)
    samples = np.zeros(count, dtype=np.int64)
    for i in range(count):
        start = read_tsc()
        ticket = PreparedKernelSend(cmd, kwargs.copy(), 1)
        direct.dispatch_row(ticket, row)
        samples[i] = row[CMD_SDK_TSC] - start
    assert calls == count + 1000
    assert np.all(samples >= 0)
    print(
        json.dumps(
            {
                "method": "mock direct seam with per-order ticket and kwargs copy",
                "n": count,
                "ns_per_tick": rate,
                "p50_us": float(np.percentile(samples, 50, method="higher") * rate / 1000),
                "p99_us": float(np.percentile(samples, 99, method="higher") * rate / 1000),
                "platform": platform.platform(),
                "excluded": [
                    "loop preflight",
                    "real template building",
                    "GIL reacquisition",
                    "ledger owner handoff",
                    "SDK and network",
                    "loop registration",
                ],
                "production_target_verdict": "NOT VERIFIED",
            },
            indent=2,
        )
    )
    print(json.dumps(shadow_consumer(count, rate), indent=2))


if __name__ == "__main__":
    main()
