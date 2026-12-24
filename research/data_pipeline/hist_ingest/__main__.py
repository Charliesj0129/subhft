"""CLI: python -m research.data_pipeline.hist_ingest {ticks,kbars,status}.

ticks       Shioaji whole-day ticks, newest day first, quota-guarded (refuses Taipei weekday 08:30-13:50 unless allowed).
ticks-plan  One Shioaji session in a market-closed window: listed near-the-money option ticks first (they cannot be
            queried after expiry), then the futures backlog; budgeted against limit_bytes with a reserve, and refused
            when the account already has too many connections.
kbars       1-minute K bars from Fubon (default) or Shioaji, in windows from the oldest pending weekday.
fubon-plan  Fubon 1-minute K bars for continuous futures months and TXO option series, within a call/time budget;
            ``--options-from listed`` takes the option series from hft.hist_opt_daily instead of a strike range.
taifex-daily TAIFEX daily option market data (free exchange download, one request per month) into hft.hist_opt_daily.
status      Watermark summary per source/product/kind/status.
Credentials come from the environment; --env-file (default ./.env) is loaded without overriding it and never printed.
"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import sys
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import structlog

from . import fubon_plan, fubon_source, shioaji_source, taifex_daily
from .model import (
    TAIPEI,
    IntradayRefusedError,
    SourceError,
    fubon_last_available_day,
    intraday_tick_cap,
    last_completed_trading_day,
)
from .shioaji_budget import UsageBudget, check_connections, closed_window_end
from .store import HistStore

log = structlog.get_logger("hist_ingest")
MIB = 1024 * 1024
EXIT_CLOSED_WINDOW = 2
EXIT_CONNECTIONS = 3
STOP_KEYS = ("PENDING_QUOTA", "window_closed", "call_cap")
DEFAULT_TICK_FUTURES = "TXF:2020-03-23,MXF:2020-03-23,TMF:2024-07-29"
DEFAULT_FUBON_FUTURES = ",".join(f"{p}:{m}:{d}" for p, m, d in fubon_plan.DEFAULT_FUTURES)


def _now() -> dt.datetime:
    return dt.datetime.now(TAIPEI)


def _tick_futures(text: str) -> list[tuple[str, dt.date]]:
    items = []
    for part in filter(None, (p.strip() for p in text.split(","))):
        product, _, since = part.partition(":")
        items.append((product.upper(), _date(since)))
    return items


def _fubon_futures(text: str) -> list[tuple[str, str, dt.date]]:
    items = []
    for part in filter(None, (p.strip() for p in text.split(","))):
        product, month, since = part.split(":")
        items.append((product.upper(), month, _date(since)))
    return items


def _names(text: str) -> list[str]:
    return [p.strip().upper() for p in text.split(",") if p.strip()]


def _date(text: str) -> dt.date:
    return dt.date.fromisoformat(text)


def build_parser() -> argparse.ArgumentParser:
    env = argparse.ArgumentParser(add_help=False)
    env.add_argument("--env-file", default=".env", help="dotenv file to load if it exists (default: ./.env)")
    common = argparse.ArgumentParser(add_help=False, parents=[env])
    common.add_argument("--products", default="TXF,MXF,TMF", help="comma separated futures products")
    common.add_argument("--since", type=_date, help="first trading day (default: today - 30 days)")
    common.add_argument("--until", type=_date, help="last trading day (default: last completed trading day)")
    common.add_argument("--force", action="store_true", help="refetch days already DONE or EMPTY")
    common.add_argument("--dry-run", action="store_true", help="fetch and convert, print counts, write nothing")
    common.add_argument("--min-remaining-mb", type=float, default=50.0, help="Shioaji quota floor in MiB")
    common.add_argument("--max-tick-days", type=int, default=20, help="Shioaji tick calls per run")
    common.add_argument("--allow-intraday", action="store_true", help="allow Shioaji ticks 08:30-13:50 (capped at 8)")
    parser = argparse.ArgumentParser(prog="python -m research.data_pipeline.hist_ingest", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("ticks", parents=[common], help="Shioaji historical ticks")
    kbars = sub.add_parser("kbars", parents=[common], help="1-minute K bars")
    kbars.add_argument("--source", choices=("fubon", "shioaji"), default="fubon")
    sub.add_parser("status", parents=[env], help="watermark summary")
    tdaily = sub.add_parser("taifex-daily", parents=[env], help="TAIFEX daily option data, one request per month")
    tdaily.add_argument("--roots", default="TXO", help="comma separated option roots")
    tdaily.add_argument("--since", type=_date, default=taifex_daily.FIRST_MONTH)
    tdaily.add_argument("--until", type=_date, help="last day (default: today)")
    tdaily.add_argument("--refresh-days", type=int, default=40, help="download again a month ending this recently")
    tdaily.add_argument("--force", action="store_true")
    tdaily.add_argument("--dry-run", action="store_true")
    plan = sub.add_parser("ticks-plan", parents=[env], help="Shioaji ticks in one session, market closed only")
    plan.add_argument("--futures", default=DEFAULT_TICK_FUTURES, help="PRODUCT:first-day,... (R1 continuous)")
    plan.add_argument("--option-roots", default="TXO", help="option roots, empty to skip options")
    plan.add_argument("--option-underlying", default="TXF", help="futures whose R1 reference price is the ATM")
    plan.add_argument("--option-expiries", type=int, default=2, help="nearest listed expiries")
    plan.add_argument("--option-strikes", type=int, default=10, help="strikes each side of ATM")
    plan.add_argument("--option-lookback-days", type=int, default=3, help="weekdays back for a new contract")
    plan.add_argument("--reserve-mb", type=float, default=150.0, help="traffic always left for the engine (MiB)")
    plan.add_argument("--reserve-fraction", type=float, default=0.3, help="share of limit_bytes always left")
    plan.add_argument("--safety", type=float, default=1.5, help="multiplier on the largest cost seen per call")
    plan.add_argument("--futures-day-cost-mb", type=float, default=40.0, help="first guess per futures day (MiB)")
    plan.add_argument("--option-day-cost-mb", type=float, default=2.0, help="first guess per option day (MiB)")
    plan.add_argument("--max-connections", type=int, default=4, help="refuse if more are open including this one")
    plan.add_argument("--max-calls", type=int, default=400, help="tick calls per run")
    plan.add_argument("--window-margin-min", type=float, default=5.0, help="stop this long before the window ends")
    plan.add_argument("--force", action="store_true")
    plan.add_argument("--dry-run", action="store_true")
    fplan = sub.add_parser("fubon-plan", parents=[env], help="Fubon 1-min K for futures months and TXO series")
    fplan.add_argument("--futures", default=DEFAULT_FUBON_FUTURES, help="PRODUCT:MONTH:first-day,...")
    fplan.add_argument("--option-roots", default="TXO", help="option roots, empty to skip options")
    fplan.add_argument("--option-underlying", default="TXF", help="Fubon 1! series whose range picks strikes")
    fplan.add_argument("--option-kinds", default="monthly,weekly_wed", help=",".join(fubon_plan.OPTION_KINDS))
    fplan.add_argument("--option-since", type=_date, default=dt.date(2017, 6, 1))
    fplan.add_argument("--strike-step", type=int, default=100)
    fplan.add_argument("--strike-margin", type=int, default=500, help="index points beyond the underlying range")
    fplan.add_argument("--max-calls", type=int, default=2400, help="candle calls per run (50 a minute)")
    fplan.add_argument("--max-minutes", type=float, default=55.0)
    fplan.add_argument("--options-from", choices=fubon_plan.OPTION_SOURCES, default="range")
    fplan.add_argument("--only-months", default="", help="listed mode: contract months only, e.g. 202508F2,202406")
    fplan.add_argument("--plan-only", action="store_true", help="print the option plan, no broker login")
    fplan.add_argument("--force", action="store_true")
    fplan.add_argument("--dry-run", action="store_true")
    return parser


def _failed(stats: Counter[str]) -> int:
    return int(any(stats.get(key, 0) for key in ("FAILED", "failed", "failed_products")))


def _stopped(stats: Counter[str]) -> bool:
    return any(stats.get(key, 0) for key in STOP_KEYS) or stats.get("FAILED", 0) >= shioaji_source.MAX_FAILURES


def run_ticks_plan(args: argparse.Namespace, now: dt.datetime) -> int:
    window_end = closed_window_end(now)
    if window_end is None:
        log.error("ticks_plan_refused_market_open", now=now.isoformat())
        return EXIT_CLOSED_WINDOW
    stop_at = window_end - dt.timedelta(minutes=args.window_margin_min)
    until = last_completed_trading_day(now)
    futures = _tick_futures(args.futures)
    budget = UsageBudget(
        reserve_bytes=int(args.reserve_mb * MIB),
        reserve_fraction=args.reserve_fraction,
        safety=args.safety,
        start_cost={
            "futures_day": int(args.futures_day_cost_mb * MIB),
            "option_day": int(args.option_day_cost_mb * MIB),
        },
    )
    stats: Counter[str] = Counter()
    store = HistStore.from_env(dry_run=args.dry_run)
    try:
        src = shioaji_source.ShioajiSource.connect()
    except SourceError as exc:
        log.error("connect_failed", error=str(exc))
        return 1
    try:
        usage = src.usage()
        refusal = check_connections(usage, args.max_connections)
        if refusal:
            log.error("ticks_plan_refused_connections", reason=refusal)
            return EXIT_CONNECTIONS
        log.info("ticks_plan_start", remaining=usage.remaining, limit=usage.limit, window_end=window_end.isoformat())
        common = {"budget": budget, "closed": lambda: _now() < stop_at, "max_calls": args.max_calls}
        roots = _names(args.option_roots)
        if roots:
            shioaji_source.ingest_option_ticks(
                src,
                store,
                roots=roots,
                underlying=args.option_underlying.upper(),
                until=until,
                lookback_days=args.option_lookback_days,
                expiries=args.option_expiries,
                strikes_each_side=args.option_strikes,
                force=args.force,
                stats=stats,
                **common,
            )
        for product, since in futures:
            if _stopped(stats):
                break
            shioaji_source.ingest_ticks(
                src,
                store,
                products=[product],
                since=since,
                until=until,
                min_remaining_bytes=budget.reserve_bytes,
                force=args.force,
                stats=stats,
                **common,
            )
    except SourceError as exc:
        log.error("ingest_aborted", error=str(exc))
        return 1
    finally:
        src.close()
    log.info("ingest_done", command="ticks-plan", dry_run=args.dry_run, **stats)
    return _failed(stats)


def run_taifex_daily(args: argparse.Namespace, now: dt.datetime) -> int:
    store = HistStore.from_env(dry_run=args.dry_run)
    stats = taifex_daily.ingest_months(
        store,
        roots=_names(args.roots),
        since=args.since,
        until=args.until or now.date(),
        today=now.date(),
        refresh_days=args.refresh_days,
        force=args.force,
    )
    log.info("ingest_done", command="taifex-daily", dry_run=args.dry_run, **stats)
    return 1 if stats["failed"] else 0


def _print_listed_plan(store: HistStore, roots: Sequence[str], since: dt.date, until: dt.date, months: list[str]) -> int:
    total = 0
    for root in roots:
        jobs = fubon_plan.listed_jobs(store, root=root, since=since, until=until, months=months)
        kinds = Counter("F" if "F" in s.contract_month else "W" if "W" in s.contract_month else "M" for s, _, _ in jobs)
        calls = fubon_plan.listed_calls(jobs)
        total += calls
        sys.stdout.write(f"{root}\tseries={len(jobs)}\tmonthly={kinds['M']}\twed={kinds['W']}\tfri={kinds['F']}\n")
    sys.stdout.write(f"calls_at_most={total}\thours_at_50_per_min={total / 3000:.1f}\n")
    return 0


def run_fubon_plan(args: argparse.Namespace, now: dt.datetime) -> int:
    import time

    until = fubon_last_available_day(now)
    store = HistStore.from_env(dry_run=args.dry_run)
    only_months = [m.strip() for m in args.only_months.split(",") if m.strip()]
    if args.plan_only and args.options_from == "listed":
        return _print_listed_plan(store, _names(args.option_roots), args.option_since, until, only_months)
    options = {
        "option_roots": _names(args.option_roots),
        "underlying": args.option_underlying.upper(),
        "option_kinds": [k.strip() for k in args.option_kinds.split(",") if k.strip()],
        "option_since": args.option_since,
        "until": until,
        "strike_step": args.strike_step,
        "strike_margin": args.strike_margin,
    }
    if args.plan_only:
        rows = fubon_plan.describe_plan(
            store,
            option_roots=options["option_roots"],
            underlying=options["underlying"],
            kinds=options["option_kinds"],
            since=options["option_since"],
            until=until,
            step=args.strike_step,
            margin=args.strike_margin,
        )
        for row in rows:
            sys.stdout.write("\t".join(str(c) for c in row) + "\n")
        total = sum(r[3] for r in rows)
        sys.stdout.write(f"expiries={len(rows)}\tcalls_at_most={total}\thours_at_50_per_min={total / 3000:.1f}\n")
        return 0
    try:
        src = fubon_source.FubonSource.connect()
    except SourceError as exc:
        log.error("connect_failed", error=str(exc))
        return 1
    src.max_calls, src.deadline = args.max_calls, time.monotonic() + args.max_minutes * 60
    try:
        stats = fubon_plan.run_plan(
            src,
            store,
            futures=_fubon_futures(args.futures),
            force=args.force,
            option_source=args.options_from,
            only_months=only_months,
            **options,
        )
    except SourceError as exc:
        log.error("ingest_aborted", error=str(exc))
        return 1
    finally:
        src.close()
    log.info("ingest_done", command="fubon-plan", dry_run=args.dry_run, **stats)
    return _failed(stats)


def load_env_file(path: str) -> None:
    """Load KEY=VALUE pairs without overriding the environment (python-dotenv if installed, else a minimal parser)."""
    target = Path(path)
    if not target.is_file():
        return
    try:
        from dotenv import load_dotenv
    except ImportError:
        for line in target.read_text(encoding="utf-8").splitlines():
            key, sep, value = line.strip().removeprefix("export ").partition("=")
            if sep and key and not key.startswith("#"):
                value = value.strip()
                if value[:1] in {'"', "'"}:
                    value = value[1:].split(value[0], 1)[0]
                else:
                    value = value.split(" #", 1)[0].strip()
                os.environ.setdefault(key.strip(), value)
    else:
        load_dotenv(target, override=False)


def _ingest(args: argparse.Namespace, src: Any, store: HistStore) -> Counter[str]:
    common = {"products": args.products, "since": args.since, "until": args.until, "force": args.force}
    if args.command == "kbars" and args.source == "fubon":
        return fubon_source.ingest_kbars(src, store, **common)
    if args.command == "ticks":
        return shioaji_source.ingest_ticks(src, store, **common, min_remaining_bytes=args.floor, max_calls=args.cap)
    return shioaji_source.ingest_kbars(src, store, **common, min_remaining_bytes=args.floor)


def main(argv: Sequence[str] | None = None, *, now: dt.datetime | None = None) -> int:
    args = build_parser().parse_args(argv)
    now = now or dt.datetime.now(TAIPEI)
    load_env_file(args.env_file)
    cert = os.environ.get("HFT_FUBON_CERT_PATH", "")
    if cert and not Path(cert).is_absolute():
        os.environ["HFT_FUBON_CERT_PATH"] = str((Path(args.env_file).resolve().parent / cert).resolve())
    if args.command == "status":
        for row in HistStore.from_env().summary():
            sys.stdout.write("\t".join(str(c) for c in row) + "\n")
        return 0
    if args.command == "ticks-plan":
        return run_ticks_plan(args, now)
    if args.command == "fubon-plan":
        return run_fubon_plan(args, now)
    if args.command == "taifex-daily":
        return run_taifex_daily(args, now)
    args.products = [p.strip().upper() for p in args.products.split(",") if p.strip()]
    args.since = args.since or now.date() - dt.timedelta(days=30)
    latest = fubon_last_available_day(now) if args.command == "kbars" and args.source == "fubon" else None
    args.until = min(args.until or dt.date.max, latest or last_completed_trading_day(now))
    args.floor = int(args.min_remaining_mb * MIB)
    try:
        args.cap = intraday_tick_cap(now, args.allow_intraday, args.max_tick_days) if args.command == "ticks" else 0
    except IntradayRefusedError as exc:
        log.error("intraday_refused", reason=str(exc))
        return 2
    store = HistStore.from_env(dry_run=args.dry_run)
    try:
        source = "fubon" if args.command == "kbars" and args.source == "fubon" else "shioaji"
        with store.writer_locks(source, args.products, args.command):
            try:
                src = (
                    fubon_source.FubonSource.connect() if source == "fubon" else shioaji_source.ShioajiSource.connect()
                )
            except SourceError as exc:
                log.error("connect_failed", error=str(exc))
                return 1
            try:
                stats = _ingest(args, src, store)
            finally:
                src.close()
    except SourceError as exc:
        log.error("ingest_aborted", error=str(exc))
        return 1
    log.info("ingest_done", command=args.command, dry_run=args.dry_run, **stats)
    return _failed(stats)


if __name__ == "__main__":
    raise SystemExit(main())
