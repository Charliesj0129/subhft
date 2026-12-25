"""Kill an engine-like process at random moments and check that no HALT cause is lost.

Each case forks a writer that triggers random causes on a real StormGuard while a second
thread runs the supervisor half: sync, confirm, release. The writer reports every trigger
after ``trigger_halt`` returned and every release before it starts, over a pipe, and is
killed with SIGKILL. A release answers only for triggers up to the one it was judged on. A new StormGuard then attaches to what is on disk. It must be in HALT
with every reported cause open and its reason intact, unless the release audit accounts for it.

SIGKILL keeps the page cache, so this says nothing about losing power. Synthetic data only.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import signal
import sys
import tempfile
import threading
import time
from pathlib import Path

import structlog

from hft_platform.contracts.strategy import StormGuardState
from hft_platform.core import timebase
from hft_platform.risk import halt_causes
from hft_platform.risk.storm_guard import StormGuard

REASONS = (
    "order_queue_full_persistent",
    "risk_queue_full_persistent",
    "EventBus overflow rate: 10",
    "md_worker_crash: worker 1",
    "exec_overflow_buf_exhausted",
    "recorder_data_loss",
    "DAILY_LOSS_LIMIT_EXCEEDED",
    "Service order crash-loop",
    "a reason nobody planned",
)


def _supervise(causes: halt_causes.HaltCauses, directory: Path, report: int, rng: random.Random) -> None:
    probes = {name: lambda: True for name in ("order_queue_full", "event_bus_overflow", "positions_reconciled")}
    while True:
        confirmations = causes.sync()
        for name, last_ns, reason, actor in causes.releasable(probes, confirmations, lambda _ns: rng.random() < 0.2):
            os.write(report, f"release {name} {last_ns}\n".encode())
            causes.release(name, last_ns, reason=reason, actor=actor)
        for name, cause in halt_causes.stored(directory).items():
            if rng.random() < 0.3 and halt_causes.policy_of(name) != halt_causes.DAY_ROLL:
                try:
                    halt_causes.confirm(name, token=cause.token, reason="campaign", actor="cli", directory=directory)
                except ValueError:
                    continue


def _writer(directory: Path, report: int, seed: int) -> None:
    rng = random.Random(seed)
    guard = StormGuard()
    causes = halt_causes.HaltCauses(cooldown_ns=0, healthy_ticks=2, directory=directory)
    guard.attach_halt_causes(causes)
    threading.Thread(target=_supervise, args=(causes, directory, report, random.Random(seed + 1)), daemon=True).start()
    while True:
        reason = rng.choice(REASONS)
        before_ns = timebase.now_ns()
        guard.trigger_halt(reason)
        os.write(report, f"trigger {halt_causes.classify(reason)} {before_ns}\n".encode())
        time.sleep(rng.random() / 500)


def _reports(read_end: int) -> list[tuple[str, str, int]]:
    with os.fdopen(read_end, encoding="utf-8") as pipe:
        lines = pipe.read().split("\n")[:-1]
    return [(event, name, int(stamp)) for event, name, stamp in (line.split(" ") for line in lines)]


def _released(directory: Path) -> set[str]:
    path = directory / halt_causes.AUDIT_FILE
    if not path.exists():
        return set()
    lines = path.read_text(encoding="utf-8").split("\n")[:-1]
    return {entry["cause"] for entry in map(json.loads, lines) if entry["event"] == "release"}


def trial(directory: Path, seed: int, run_s: float) -> tuple[int, list[str]]:
    """Run one case; the number of causes that had to survive, and what was wrong."""
    read_end, write_end = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(read_end)
        try:
            _writer(directory, write_end, seed)
        finally:
            os._exit(1)
    os.close(write_end)
    time.sleep(run_s)
    os.kill(pid, signal.SIGKILL)
    _, status = os.waitpid(pid, 0)
    reports = _reports(read_end)
    if os.waitstatus_to_exitcode(status) != -signal.SIGKILL:
        return 0, ["the writer ended before it was killed"]
    names = {name for _, name, _ in reports}
    covered: dict[str, int] = {}
    for event, name, stamp in reports:
        if event == "release":
            covered[name] = max(stamp, covered.get(name, 0))
    due = {name for event, name, stamp in reports if event == "trigger" and stamp > covered.get(name, 0)}
    guard = StormGuard()
    causes = halt_causes.HaltCauses(cooldown_ns=0, directory=directory)
    guard.attach_halt_causes(causes)
    found = causes.reasons()
    wrong = [f"lost {name}" for name in sorted(due - set(found))]
    wrong += [f"{name} vanished without an audit line" for name in sorted(names - set(found) - _released(directory))]
    known = {halt_causes.classify(reason): reason for reason in REASONS}
    wrong += [f"{name} came back as {reason!r}" for name, reason in found.items() if known.get(name) != reason]
    if found and guard.state != StormGuardState.HALT:
        wrong.append("not in HALT")
    guard.update()
    if found and guard.state != StormGuardState.HALT:
        wrong.append("the first healthy tick ended HALT")
    return len(due), wrong


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=int, default=1000)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--directory", default=tempfile.gettempdir())
    args = parser.parse_args()
    if args.cases < 1:
        parser.error("--cases must be positive")
    structlog.configure(logger_factory=structlog.ReturnLoggerFactory())
    rng = random.Random(args.seed)
    checked = failed = 0
    with tempfile.TemporaryDirectory(dir=args.directory) as root:
        for case in range(args.cases):
            due, wrong = trial(Path(root) / str(case), args.seed + 2 * case, 0.005 + rng.random() * 0.06)
            checked += due
            if wrong:
                failed += 1
                sys.stderr.write(f"case {case}: {'; '.join(wrong)}\n")
    sys.stdout.write(f"cases={args.cases} causes_due={checked} failed_cases={failed}\n")
    return 1 if failed or not checked else 0


if __name__ == "__main__":
    raise SystemExit(main())
