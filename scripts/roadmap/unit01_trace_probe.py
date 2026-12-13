#!/usr/bin/env python3
"""Probe order-trace links through the actual risk and gateway emitters.

The input oracle is the set of synthetic IDs generated here; this is a narrow
local reproduction, not an inventory of all critical events or deployments.
"""

import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

from hft_platform.diagnostics.trace import DecisionTraceSampler
from hft_platform.gateway.service import GatewayService
from hft_platform.risk.engine import RiskEngine


def main() -> int:
    population = {f"unit01-{i}" for i in range(100)}
    with tempfile.TemporaryDirectory(prefix="unit01-trace-") as directory:
        sampler = DecisionTraceSampler(enabled=True, sample_every=100, out_dir=directory, max_bytes_per_file=1_000_000)
        risk = RiskEngine.__new__(RiskEngine)
        risk._trace_sampler = sampler
        gateway = GatewayService.__new__(GatewayService)
        gateway._trace_sampler = sampler

        for trace_id in sorted(population):
            intent = SimpleNamespace(trace_id=trace_id, strategy_id="unit01", symbol="synthetic")
            risk._emit_trace("risk_reject", intent, {"reason": "synthetic"})
            gateway._emit_trace("gateway_reject", trace_id, {"reason": "synthetic"})
        for trace_id in sorted(population):
            sampler.emit(stage="noncritical", trace_id=trace_id, payload={})

        if not sampler.close():
            raise RuntimeError("trace shutdown failed")
        records = [
            json.loads(line) for path in Path(directory).glob("*.jsonl") for line in path.read_text().splitlines()
        ]
        risk_ids = {record["trace_id"] for record in records if record["stage"] == "risk_reject"}
        gateway_ids = {record["trace_id"] for record in records if record["stage"] == "gateway_reject"}
        noncritical_ids = {record["trace_id"] for record in records if record["stage"] == "noncritical"}

    sys.stdout.write(f"oracle_ids={len(population)} risk_ids={len(risk_ids)} gateway_ids={len(gateway_ids)}" + "\n")
    sys.stdout.write(
        f"missing_risk={len(population - risk_ids)} missing_gateway={len(population - gateway_ids)}" + "\n"
    )
    sys.stdout.write(
        f"noncritical_ids={len(noncritical_ids)} missing_noncritical={len(population - noncritical_ids)}" + "\n"
    )
    return int(risk_ids != population or gateway_ids != population or noncritical_ids != population)


if __name__ == "__main__":
    raise SystemExit(main())
