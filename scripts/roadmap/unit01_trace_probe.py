#!/usr/bin/env python3
"""Compare persisted multiplicities with synthetic IDs through real risk and gateway emitters."""

import json
import os
import sys
import tempfile
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

from hft_platform.diagnostics.trace import DecisionTraceSampler
from hft_platform.gateway.service import GatewayService
from hft_platform.risk.engine import RiskEngine


def compare(directory: Path, count: int) -> tuple[int, int]:
    expected = Counter(
        (stage, f"unit01-{i}") for stage in ("risk_reject", "gateway_reject", "noncritical") for i in range(count)
    )
    actual = Counter()
    for path in directory.glob("*.jsonl"):
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                row = json.loads(line)
                actual[(row["stage"], row["trace_id"])] += 1
    return (expected - actual).total(), (actual - expected).total()


def main() -> int:
    count = 100_000
    with tempfile.TemporaryDirectory(prefix="unit01-trace-") as directory:
        os.environ["HFT_DIAG_TRACE_ENABLED"] = "1"
        os.environ["HFT_DIAG_TRACE_DIR"] = directory
        os.environ.pop("HFT_DIAG_TRACE_SAMPLE_EVERY", None)
        sampler = DecisionTraceSampler.from_env()
        risk = RiskEngine.__new__(RiskEngine)
        risk._trace_sampler = sampler
        gateway = GatewayService.__new__(GatewayService)
        gateway._trace_sampler = sampler
        try:
            for i in range(count):
                trace_id = f"unit01-{i}"
                intent = SimpleNamespace(trace_id=trace_id, strategy_id="unit01", symbol="synthetic")
                risk._emit_trace("risk_reject", intent, {"reason": "synthetic"})
                gateway._emit_trace("gateway_reject", trace_id, {"reason": "synthetic"})
                sampler.emit(stage="noncritical", trace_id=trace_id, payload={})
                if (i + 1) % 1000 == 0 and not sampler.flush():
                    raise RuntimeError("trace drain failed")
        finally:
            closed = sampler.close()
        missing, extra = compare(Path(directory), count)
    sys.stdout.write(
        f"ids={count} expected={3 * count} written={sampler.written_total} missing={missing} extra={extra} "
        f"drops={sampler.dropped_total} errors={sampler.write_errors_total} closed={closed}\n"
    )
    return int(bool(missing or extra or sampler.dropped_total or sampler.write_errors_total or not closed))


if __name__ == "__main__":
    raise SystemExit(main())
