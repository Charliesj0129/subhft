"""Paired performance gate: baseline and candidate code of one benchmark, in short alternating blocks.

compare  decide whether the candidate tree is slower than the baseline tree; exit 1 when it may be
collect  write replicates, with slowdowns injected into the candidate side, for a later report
report   from collected replicates: false alarms, interval width and how often each level is caught

Run under the benchmark lock. A source tree is a checkout of this repository.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import random
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from unit10_paired_cases import CASES
from unit10_paired_stats import (
    TOLERANCE,
    changes,
    disjoint_groups,
    interval,
    is_regression,
    median,
    pair_value,
    performance,
    replicate_spread,
    smallest_detectable,
)

ROOT = Path(__file__).resolve().parents[2]
WORKER = Path(__file__).with_name("unit10_paired_worker.py")


class Worker:
    def __init__(self, tree: Path, cpu: int, seed: int, directory: str) -> None:
        environment = dict(os.environ)
        environment.update(
            HFT_ORDER_MODE="disabled",
            PYTHONHASHSEED=str(seed),
            NUMBA_NUM_THREADS="1",
            OMP_NUM_THREADS="1",
            OPENBLAS_NUM_THREADS="1",
            TMPDIR=directory,
        )
        environment.pop("PYTHONPATH", None)
        self.process = subprocess.Popen(
            [sys.executable, str(WORKER), "--root", str(tree), "--cpu", str(cpu)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            env=environment,
            cwd=directory,
        )

    def ask(self, do: str, case: str, k: int = 0, slow: float = 0.0) -> dict[str, Any]:
        self.process.stdin.write(json.dumps({"do": do, "case": case, "k": k, "slow": slow}) + "\n")
        self.process.stdin.flush()
        line = self.process.stdout.readline()
        if not line:
            raise RuntimeError(f"benchmark worker exited during {do} {case}")
        return json.loads(line)

    def time(self, case: str, k: int, slow: float = 0.0) -> int:
        response = self.ask("run", case, k, slow)
        if "error" in response:
            raise RuntimeError(f"{case}: {response['error']}")
        return response["ns"]

    def close(self) -> None:
        self.process.stdin.close()
        try:
            self.process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            self.process.kill()


def block_size(worker: Worker, case: str, block_ns: int) -> tuple[int, int, list[int]]:
    """Operations per block near block_ns, its time, and the sizes run to find it (to replay on the other side).

    From 100 operations up the size is a multiple of 100, so 1% of it is a whole number of operations.
    """
    k = 1
    called = []
    while True:
        called.append(k)
        elapsed = worker.time(case, k)
        if elapsed >= block_ns / 4 or k >= 1 << 20:
            break
        k *= 8
    wanted = max(1, round(k * block_ns / max(elapsed, 1)))
    if wanted >= 100:
        wanted = round(wanted / 100) * 100
    called.append(wanted)
    return wanted, worker.time(case, wanted), called


def paired_blocks(order: random.Random, levels: int) -> list[tuple[int, list[bool]]]:
    """The blocks of one round: per level one baseline and one candidate block side by side, orders randomized."""
    pairs = [(level, order.sample([False, True], 2)) for level in range(levels)]
    order.shuffle(pairs)
    return pairs


def replicate(args: argparse.Namespace, seed: int, levels: list[float]) -> dict[str, Any]:
    """One pair of fresh processes: the median block-pair value of every benchmark at every level."""
    order = random.Random(seed)
    result: dict[str, Any] = {"seed": seed, "cpu": args.cpu, "cases": {}, "errors": {}}
    with tempfile.TemporaryDirectory(prefix="unit10_paired_") as directory:
        sides = [("baseline", args.baseline), ("candidate", args.candidate)]
        order.shuffle(sides)
        workers = {name: Worker(tree.resolve(), args.cpu, seed % 4096, directory) for name, tree in sides}
        try:
            sizes: dict[str, int] = {}
            rounds: dict[str, int] = {}
            for case in args.cases:
                failures = [w.ask("setup", case).get("error") for w in workers.values()]
                if any(failures):
                    result["errors"][case] = next(filter(None, failures))
                    continue
                k, elapsed, called = block_size(workers["baseline"], case, args.block_ms * 1_000_000)
                for size in called:
                    workers["candidate"].time(case, size)
                for _ in range(args.warmup):
                    for worker in workers.values():
                        worker.time(case, k)
                sizes[case] = k
                affordable = int(args.case_seconds * 1e9 / (max(elapsed, 1) * 2 * len(levels)))
                rounds[case] = min(args.pairs, max(5, affordable))
                result["cases"][case] = {"k": k, "rounds": rounds[case], "block_ns": elapsed}
            values: dict[str, list[list[float]]] = {case: [[] for _ in levels] for case in sizes}
            for index in range(args.pairs):
                todo = [case for case in sizes if index < rounds[case]]
                order.shuffle(todo)
                for case in todo:
                    for level, sides_in_order in paired_blocks(order, len(levels)):
                        elapsed_by_side = {}
                        for candidate in sides_in_order:
                            worker = workers["candidate" if candidate else "baseline"]
                            slow = levels[level] if candidate else 0.0
                            elapsed_by_side[candidate] = worker.time(case, sizes[case], slow)
                        values[case][level].append(pair_value(elapsed_by_side[False], elapsed_by_side[True]))
            for case, per_level in values.items():
                result["cases"][case]["values"] = [median(pairs) for pairs in per_level]
        finally:
            for worker in workers.values():
                with contextlib.suppress(OSError):
                    worker.close()
    return result


def collect(args: argparse.Namespace) -> int:
    args.out.mkdir(parents=True, exist_ok=True)
    levels = [percent / 100 for percent in args.levels]
    started = time.monotonic()
    longest = 0.0
    for number in range(args.replicates):
        path = args.out / f"replicate_{number:04d}.json"
        if path.exists():
            continue
        if args.budget_s and time.monotonic() - started + longest * 1.1 > args.budget_s:
            break
        begin = time.monotonic()
        result = replicate(args, args.seed + number, levels)
        result.update(levels=args.levels, seconds=time.monotonic() - begin, load=os.getloadavg()[0])
        longest = max(longest, result["seconds"])
        partial_path = path.with_suffix(".partial")
        partial_path.write_text(json.dumps(result), encoding="utf-8")
        partial_path.replace(path)
        print(f"replicate {number}: {result['seconds']:.0f} s, errors {len(result['errors'])}", flush=True)
    done = len(list(args.out.glob("replicate_*.json")))
    print(f"paired gate: {done} of {args.replicates} replicates collected")
    return 0


def load(directories: list[Path]) -> tuple[list[float], dict[str, list[list[float]]], list[str]]:
    """levels, per benchmark the replicate values of every level, and the benchmarks that failed."""
    files = [path for directory in directories for path in sorted(directory.glob("replicate_*.json"))]
    if not files:
        raise ValueError(f"no replicates in {' '.join(map(str, directories))}")
    levels: list[float] = []
    values: dict[str, list[list[float]]] = {}
    failed: set[str] = set()
    for path in files:
        data = json.loads(path.read_text(encoding="utf-8"))
        if levels and data["levels"] != levels:
            raise ValueError("replicates were collected with different levels")
        levels = data["levels"]
        failed.update(data["errors"])
        for case, entry in data["cases"].items():
            per_level = values.setdefault(case, [[] for _ in levels])
            for level, value in enumerate(entry["values"]):
                per_level[level].append(value)
    return levels, values, sorted(failed)


def report(args: argparse.Namespace) -> int:
    levels, values, failed = load(args.data)
    if levels[0] != 0:
        raise ValueError("the first level must be 0, the identical-code comparison")
    print(f"group={args.group} replicates per comparison; fail when the 95% interval reaches past +{TOLERANCE:.0%}")
    columns = " ".join(f"caught_{level:g}%" for level in levels[1:])
    print(
        f"benchmark | comparisons | false_alarms | half_width_med% | half_width_max% | {columns} | "
        "detects_from% | replicate_sd% | above_zero_rule"
    )
    totals = [0] * len(levels)
    above_zero = [0] * len(levels)
    comparisons = 0
    for case in sorted(values):
        results = [performance(disjoint_groups(per_level, args.group)) for per_level in values[case]]
        null = results[0]
        comparisons += null.comparisons
        for index, item in enumerate(results):
            totals[index] += item.flagged
        caught = " ".join(f"{item.flagged}/{item.comparisons}" for item in results[1:])
        estimates = " ".join(f"{item.median_estimate * 100:+.2f}" for item in results)
        detects = smallest_detectable(disjoint_groups(values[case][0], args.group))
        weaker = [changes(disjoint_groups(per_level, args.group)) for per_level in values[case]]
        above_zero = [total + count for total, count in zip(above_zero, weaker, strict=True)]
        print(
            f"{case} | {null.comparisons} | {null.flagged} | {null.median_half_width * 100:.2f} | "
            f"{null.max_half_width * 100:.2f} | {caught} | {detects * 100:.2f} | "
            f"{replicate_spread(values[case][0]) * 100:.2f} | {' '.join(map(str, weaker))} | estimates {estimates}"
        )
    for label, counts in (("flagged", totals), ("whole interval above zero", above_zero)):
        summary = " ".join(f"{level:g}%:{count}/{comparisons}" for level, count in zip(levels, counts, strict=True))
        print(f"{label}, over all benchmarks: {summary}")
    if failed:
        print(f"benchmarks that failed to run: {' '.join(failed)}")
    return 0


def compare(args: argparse.Namespace) -> int:
    collected: dict[str, list[float]] = {}
    errors: dict[str, str] = {}
    for number in range(args.replicates):
        result = replicate(args, args.seed + number, [0.0])
        errors.update(result["errors"])
        for case, entry in result["cases"].items():
            collected.setdefault(case, []).append(entry["values"][0])
    failures = 0
    for case in args.cases:
        if case in errors or len(collected.get(case, [])) != args.replicates:
            print(f"paired gate: {case}: FAILED to run: {errors.get(case, 'incomplete')}")
            failures += 1
            continue
        result_interval = interval(collected[case])
        verdict = is_regression(result_interval)
        failures += verdict
        label = "ok"
        if verdict:
            label = "REGRESSION" if result_interval.low > TOLERANCE else "NOT SHOWN within tolerance"
        print(
            f"paired gate: {case}: {result_interval.estimate:+.2%} "
            f"[{result_interval.low:+.2%}, {result_interval.high:+.2%}] {label}"
        )
    print(f"paired gate: compared {len(args.cases)}, not shown within {TOLERANCE:.0%}: {failures}")
    return int(bool(failures))


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = result.add_subparsers(dest="command", required=True)
    run = argparse.ArgumentParser(add_help=False)
    run.add_argument("--baseline", type=Path, default=ROOT)
    run.add_argument("--candidate", type=Path, default=ROOT)
    run.add_argument("--cases", nargs="+", default=sorted(CASES), choices=sorted(CASES))
    run.add_argument("--cpu", type=int, default=2)
    run.add_argument("--seed", type=int, default=1225)
    run.add_argument("--pairs", type=int, default=30, help="block pairs per benchmark and replicate")
    run.add_argument("--block-ms", type=float, default=2.0)
    run.add_argument("--warmup", type=int, default=3, help="untimed blocks per benchmark and side")
    run.add_argument("--case-seconds", type=float, default=1.5, help="limits the pairs of slow benchmarks")
    command = commands.add_parser("compare", parents=[run])
    command.add_argument("--replicates", type=int, default=8)
    command.set_defaults(function=compare)
    command = commands.add_parser("collect", parents=[run])
    command.add_argument("--replicates", type=int, required=True)
    command.add_argument("--out", type=Path, required=True)
    command.add_argument("--levels", type=float, nargs="+", default=[0.0, 1.0, 2.0, 5.0], help="percent")
    command.add_argument("--budget-s", type=float, default=0.0, help="start no replicate that would pass this")
    command.set_defaults(function=collect)
    command = commands.add_parser("report")
    command.add_argument("--data", type=Path, nargs="+", required=True)
    command.add_argument("--group", type=int, required=True)
    command.set_defaults(function=report)
    return result


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    if hasattr(args, "cpu"):
        others = os.sched_getaffinity(0) - {args.cpu}
        if others:
            os.sched_setaffinity(0, others)
    try:
        return args.function(args)
    except (OSError, ValueError, KeyError, RuntimeError) as exc:
        print(f"paired gate: invalid run: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
