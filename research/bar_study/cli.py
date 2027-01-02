"""``python -m research bars build | study FILE --mechanism ID | open STUDY | status``."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from . import judge
from .data import Store, build
from .engine import StrategyError


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m research bars", description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("build", help="export the bars from ClickHouse (read only)")
    s = sub.add_parser("study", help="judge a strategy file on discovery days; counts as a trial")
    s.add_argument("file", type=Path)
    s.add_argument("--mechanism", required=True, help="id in config/research/bar_study/program.yaml")
    o = sub.add_parser("open", help="read the held-out days once for a study that passed")
    o.add_argument("study")
    sub.add_parser("status", help="what is left to do; exit 0 only when research is finished")
    return p


def _print_study(row: dict[str, Any]) -> None:
    m = row["measured"]
    print(f"study {row['study']} ({row['mechanism']}), discovery days, costs taken off")
    said = row["premise"]
    print(f"  PREMISE: {said['answer'].upper()}  {judge.PREMISES[said['answer']]}")
    if "effect" in said:
        print(f"    effect before cost and without the index {said['effect']:.2f} ({said['low']:.2f} to {said['high']:.2f})")
        print(f"    needed {said['needed']:.2f}; {said['days_to_tell']:.0f} days would show it, {said['days']:.0f} were used")
    print(f"  Sharpe {m['sharpe']:.2f}   before cost {m['sharpe_gross']:.2f}")
    print(f"  cost x1.5 {m['sharpe_cost_x1_5']:.2f}   cost x2 {m['sharpe_double_cost']:.2f}")
    print(f"  halves {m['sharpe_first_half']:.2f} / {m['sharpe_second_half']:.2f}   by year {row['years']}")
    print(f"  without the best 5 days {m['sharpe_without_best_5_days']:.2f}   active days {m['active_days']:.0f}")
    print(f"  orders {row['orders']}, never filled {row['unfilled']}, filled over 10 minutes late {row['late']}")
    if row["failed"]:
        print("  DISCOVERY GATE: FAIL  " + "; ".join(row["failed"]))
    else:
        print(f"  DISCOVERY GATE: PASS  next: python -m research bars open {row['study']}")


def _print_status(s: dict[str, Any]) -> None:
    print(f"studies {s['studies']}, tried in all {s['tried']}   held-out reads left {s['reads_left']}")
    print(f"passed held-out {len(s['passed'])}, of these strong {len(s['strong'])}")
    if s["stale_studies"]:
        print(f"  {s['stale_studies']} studies were measured by another version of the judge and do not count")
    for path in s["judge_changes"]:
        print(f"  judge differs from origin/main: {path}")
    for item in s["todo"]:
        print(f"  TODO {item}")
    print("FINISHED" if s["done"] else "NOT FINISHED")


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "build":
            print(f"bar store written to {build()}")
        elif args.command == "study":
            _print_study(judge.study(args.file, args.mechanism, Store(), judge.Ledger()))
        elif args.command == "open":
            row = judge.open_heldout(args.study, Store(), judge.Ledger())
            if row["passed"]:
                print(f"study {row['study']}: HELD-OUT PASS{' (strong)' if row['strong'] else ''}, a candidate for forward testing")
                print({k: round(v, 4) for k, v in row["measured"].items()})
            else:
                print(f"study {row['study']}: HELD-OUT FAIL ({row['reason']})")
                print(f"  {judge.FAIL_REASONS[row['reason']]}")
        else:
            state = judge.status(judge.Ledger())
            _print_status(state)
            return 0 if state["done"] else 1
    except (judge.Refused, StrategyError, FileNotFoundError) as exc:
        print(f"REFUSED: {exc}")
        return 2
    return 0
