"""Measure risk evaluation through entry to a local broker double with durable admission.

Run with python -m scripts.roadmap.unit07_admission_probe. The benchmark fixture owns
isolated configuration, temporary files and a stub with no SDK or network methods.
A synthetic zero-fill terminal settles each command outside the timed window.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
from pathlib import Path
from time import perf_counter_ns

import numpy as np

from hft_platform.risk.admission import bind_risk_engine
from hft_platform.risk.admission_journal import AdmissionJournal
from hft_platform.risk.ledger_journal import read_journal, replay_ledger
from scripts.roadmap.ledger_journal_latency import _build, _intent, _quiet, _stats, _StubBroker


async def measure(directory: Path, samples: int) -> dict[str, object]:
    engine, adapter, broker = _build(directory)
    if type(broker) is not _StubBroker or adapter.client is not broker:
        raise RuntimeError("admission probe requires the local broker double")
    journal = AdmissionJournal(directory)
    owner = bind_risk_engine(engine, lambda: "synthetic", journal)
    adapter.set_admission(owner)
    times = np.empty(samples, dtype=np.int64)
    await journal.start()
    try:
        for i in range(samples):
            intent = _intent(i + 1)
            started = perf_counter_ns()
            if not engine.evaluate(intent).approved:
                raise RuntimeError("synthetic risk refusal")
            cmd = engine.create_command(intent)
            approved, reason = owner.admit(cmd)
            if not approved:
                raise RuntimeError(reason)
            if not await adapter.execute(cmd) or broker.calls != i + 1 or broker.entered_ns < started:
                raise RuntimeError("expected one new stub call per command")
            times[i] = broker.entered_ns - started
            owner.terminal(cmd.cmd_id, 0)
            await adapter.on_terminal_state("s1", str(intent.intent_id))
            await journal.confirm()
            if len(owner):
                raise RuntimeError("terminal left outstanding exposure")
    finally:
        await asyncio.to_thread(journal.close)
    (path,) = directory.glob("pending-ledger-*.journal")
    records = read_journal(path).records
    expected = ["observe_position"] + ["admit", "mark_sent", "terminal"] * samples
    if [row["op"] for row in records] != expected:
        raise RuntimeError("unexpected journal sequence")
    book = replay_ledger(path)
    if book.sums("single", "s1", "2330", "BUY") != (0, 0):
        raise RuntimeError("replay left outstanding exposure")
    return {"stub_calls": broker.calls, "records": len(records), "pending": len(owner), "latency_ns": _stats(times)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=1000)
    args = parser.parse_args()
    if args.samples < 1:
        parser.error("samples must be positive")
    _quiet()
    with tempfile.TemporaryDirectory(prefix="unit07-admission-") as scratch:
        result = asyncio.run(measure(Path(scratch), args.samples))
    sys.stdout.write(json.dumps(result, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
