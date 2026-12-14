"""``python -m research status`` and ``python -m research evidence`` (ADR-005 section 6).

status
    One row per alpha: the effective status (ledger-derived, else the
    manifest's), its source, the declared status, run counts from both roots
    and the archived pre-ledger kills. A malformed ledger or archive is rc 2.
evidence init
    Create the evidence layout under the evidence root and ``git init`` it
    locally (no remote).
evidence audit-stale
    Mark the runs that a defect in ``config/research/defects.yaml`` affects,
    in ``ledger/stale.jsonl``. Marks flag evidence; they never change a status.
evidence import-kills
    Archive pre-ledger kills (``_kill_ledger.jsonl`` and ClickHouse
    ``audit.alpha_kill_ledger``, whose rows expire after 365 days) into
    ``legacy/kills.jsonl``. They never derive a status: they predate verdict
    rules v1, and the old Gate D wrote kills a correct run would not have.
evidence verify [RUN_ID ...]
    Check every sealed directory under ``runs/`` and ``validations/`` (or only
    the named runs) against its manifest. rc 1 when a file changed, 2 on error.
evidence compare RUN_A RUN_B
    Compare two sealed runs: the input groups that differ, then every result
    field. Writes nothing. rc 0 REPRODUCED, 1 NOT_REPRODUCED, 3 INPUTS_CHANGED,
    2 on error.
evidence reproduce RUN_ID
    Rerun a sealed run from the invocation its stamp recorded, on the commit it
    used, and append the comparison to ``ledger/reproductions.jsonl``. Same rc
    as ``compare``.
"""

from __future__ import annotations

import argparse
import json
import sys
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

from hft_platform.alpha.evidence import EvidenceRootError, EvidenceWriter, evidence_root, init_root
from hft_platform.alpha.paths import RepoRootNotFoundError, repo_root
from hft_platform.alpha.status import derive_status, effective_status, ledger_events_by_alpha, status_basis
from research.registry import legacy_evidence, reproduce, stale_audit

_EVIDENCE_EXIT_CODE_BY_OUTCOME = {"REPRODUCED": 0, "NOT_REPRODUCED": 1, "INPUTS_CHANGED": 3}
_COMPARE_PATHS_SHOWN = 20
_CLI_ERRORS = (reproduce.ReproduceError, EvidenceRootError, RepoRootNotFoundError, ValueError, OSError)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m research")
    sub = parser.add_subparsers(dest="command", required=True)
    status = sub.add_parser("status", help="Effective alpha status from the verdict ledger")
    status.add_argument("--alpha", help="Show only this alpha")
    status.add_argument("--json", action="store_true", help="Print JSON instead of a table")
    evidence = sub.add_parser("evidence", help="Evidence root maintenance")
    ev_sub = evidence.add_subparsers(dest="evidence_command", required=True)
    ev_sub.add_parser("init", help="Create the evidence layout and git init it locally")
    imp = ev_sub.add_parser("import-kills", help="Archive pre-ledger kills into legacy/kills.jsonl")
    imp.add_argument(
        "--from",
        dest="source",
        choices=("all", "jsonl", "clickhouse"),
        default="all",
        help="Kill sources to read (default: all; a ClickHouse failure is rc 2)",
    )
    imp.add_argument("--dry-run", action="store_true", help="Count what would be archived; write nothing")
    stale = ev_sub.add_parser("audit-stale", help="Mark runs a registered defect affects (ledger/stale.jsonl)")
    stale.add_argument("--dry-run", action="store_true", help="Count what would be marked; write nothing")
    stale.add_argument("--json", action="store_true", help="Print the marks as JSON")
    verify = ev_sub.add_parser("verify", help="Check sealed evidence directories against their manifests")
    verify.add_argument(
        "run_ids", nargs="*", metavar="RUN_ID", help="Check only these runs (default: every sealed dir)"
    )
    verify.add_argument("--json", action="store_true", help="Print the result as JSON")
    compare = ev_sub.add_parser("compare", help="Compare two sealed runs; writes nothing")
    compare.add_argument("run_a", metavar="RUN_A", help="The original run")
    compare.add_argument("run_b", metavar="RUN_B", help="The run compared with it")
    compare.add_argument("--json", action="store_true", help="Print the comparison as JSON")
    repro = ev_sub.add_parser("reproduce", help="Rerun a sealed run and record whether it reproduced")
    repro.add_argument("run_id", metavar="RUN_ID", help="The sealed run to rerun")
    repro.add_argument("--json", action="store_true", help="Print the ledger record as JSON")
    return parser


def _discover_declared() -> dict[str, Any]:
    """Declared status per discovered alpha; discovery output goes to stderr.

    Discovery builds each alpha, and some log on construction; stdout carries
    only this command's own output (``--json`` must parse).
    """
    from research.registry.alpha_registry import AlphaRegistry

    with redirect_stdout(sys.stderr):
        loaded = AlphaRegistry().discover(legacy_evidence.research_root() / "alphas")
    return {aid: item.manifest.status for aid, item in loaded.items()}


def _status_rows(root: Path, only: str | None) -> list[dict[str, Any]]:
    ledger = ledger_events_by_alpha(root)
    declared = _discover_declared()
    runs = legacy_evidence.combined_run_stats(root, known=legacy_evidence.known_alpha_ids(extra=declared))
    stale_runs: dict[str, set[str]] = {}
    stale_keys: set[str] = set()
    for mark in EvidenceWriter(root).read_stale_marks():
        stale_runs.setdefault(str(mark.get("alpha_id", "")), set()).add(str(mark["run_key"]))
        stale_keys.add(str(mark["run_key"]))
    kills: dict[str, int] = {}
    for kill in EvidenceWriter(root).read_legacy_kills():
        if not kill.get("quarantine"):
            kills[kill["alpha_id"]] = kills.get(kill["alpha_id"], 0) + 1
    rows: list[dict[str, Any]] = []
    for alpha_id in sorted(set(declared) | set(ledger)):
        if only is not None and alpha_id != only:
            continue
        events = ledger.get(alpha_id, [])
        if alpha_id in declared:
            eff = effective_status(declared[alpha_id], events)
            status, source, declared_value = eff.status.value, eff.source.value, declared[alpha_id].value
        else:
            derived = derive_status(events)
            status, source, declared_value = (derived.value if derived else ""), "ledger", ""
        stats = runs.get(alpha_id, {})
        # Matched by run identity, not the marks' event snapshot: a run can gain events after its audit.
        basis = {stale_audit.governed_run_key(e) for e in status_basis(events)} if source == "ledger" else set()
        rows.append(
            {
                "alpha_id": alpha_id,
                "status": status,
                "status_source": source,
                "declared_status": declared_value,
                "governed_run_count": int(stats.get("governed_run_count", 0)),
                "legacy_run_count": int(stats.get("legacy_run_count", 0)),
                "legacy_kill_count": kills.get(alpha_id, 0),
                "stale_run_count": len(stale_runs.get(alpha_id, ())),
                "status_on_stale_run": bool(basis & stale_keys),
            }
        )
    return rows


def cmd_status(args: argparse.Namespace) -> int:
    try:
        root = evidence_root()
        rows = _status_rows(root, args.alpha)
    except (EvidenceRootError, ValueError, OSError) as exc:
        print(f"Cannot read the evidence root: {exc}", file=sys.stderr)
        return 2
    if args.alpha is not None and not rows:
        print(f"Unknown alpha: {args.alpha}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps({"evidence_root": str(root), "alphas": rows}, indent=2, sort_keys=True))
        return 0
    print(f"evidence root: {root}")
    for row in rows:
        print(
            f"{row['alpha_id']}\tstatus={row['status']}\tsource={row['status_source']}"
            f"\tdeclared={row['declared_status'] or '-'}\tgoverned_runs={row['governed_run_count']}"
            f"\tlegacy_runs={row['legacy_run_count']}\tlegacy_kills={row['legacy_kill_count']}"
            f"\tstale_runs={row['stale_run_count']}" + ("\tSTATUS_ON_STALE_RUN" if row["status_on_stale_run"] else "")
        )
    return 0


def cmd_evidence_init(_args: argparse.Namespace) -> int:
    try:
        root = evidence_root()
        created = init_root(root)
    except (EvidenceRootError, OSError) as exc:
        print(f"Cannot initialise the evidence root: {exc}", file=sys.stderr)
        return 2
    print(f"evidence root: {root}")
    print("created: " + (", ".join(created) if created else "nothing (already initialised)"))
    return 0


def cmd_import_kills(args: argparse.Namespace) -> int:
    from hft_platform.alpha import audit
    from hft_platform.alpha.kill_ledger import _jsonl_path

    kills: list[dict[str, Any]] = []
    try:
        root = evidence_root()
        known = legacy_evidence.known_alpha_ids(extra=_discover_declared())
        if args.source in ("all", "jsonl"):
            kills += legacy_evidence.read_jsonl_kills(_jsonl_path(), known)
        if args.source in ("all", "clickhouse"):
            kills += legacy_evidence.read_ch_kills(audit._get_client(), known)  # noqa: SLF001 - the canonical CH client
    except Exception as exc:  # noqa: BLE001 - any source failure stops the import with rc 2
        print(f"Cannot read the kill sources: {exc}", file=sys.stderr)
        return 2
    quarantined = sum(1 for k in kills if k["quarantine"])
    if args.dry_run:
        print(f"read {len(kills)} kills ({quarantined} quarantined as fixtures); dry run, nothing written")
        return 0
    try:
        added = EvidenceWriter(root).append_legacy_kills(kills)
    except (ValueError, OSError) as exc:
        print(f"Cannot archive the kills: {exc}", file=sys.stderr)
        return 2
    print(f"read {len(kills)} kills ({quarantined} quarantined as fixtures); archived {added} new under {root}")
    return 0


def cmd_audit_stale(args: argparse.Namespace) -> int:
    try:
        root = evidence_root()
        registry = stale_audit.load_registry()
        known = legacy_evidence.known_alpha_ids(extra=_discover_declared())
        runs = stale_audit.governed_runs(root) + stale_audit.legacy_runs(known=known)
        marks = stale_audit.audit(runs, registry, stale_audit.GitHistory())
    except (EvidenceRootError, ValueError, OSError, RuntimeError) as exc:
        print(f"Cannot audit stale runs: {exc}", file=sys.stderr)
        return 2
    per_defect: dict[str, set[str]] = {d.id: set() for d in registry.defects}
    for mark in marks:
        per_defect[mark["defect_id"]].add(mark["run_key"])
    added = 0
    if not args.dry_run:
        try:
            added = EvidenceWriter(root).append_stale_marks(marks)
        except (ValueError, OSError) as exc:
            print(f"Cannot write the stale marks: {exc}", file=sys.stderr)
            return 2
    if args.json:
        payload = {
            "evidence_root": str(root),
            "registry_sha256": registry.sha256,
            "audited_runs": len(runs),
            "stale_runs_per_defect": {k: len(v) for k, v in per_defect.items()},
            "marks": marks,
            "added": added,
            "dry_run": bool(args.dry_run),
        }
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    print(f"evidence root: {root}")
    print(f"audited {len(runs)} runs against {len(registry.defects)} defects (registry {registry.sha256[:12]})")
    for defect_id, keys in per_defect.items():
        print(f"{defect_id}\tstale_runs={len(keys)}")
    stale = len({m["run_key"] for m in marks})
    tail = "dry run, nothing written" if args.dry_run else f"{added} new marks under {root}"
    print(f"{stale} stale runs, {len(marks)} marks; {tail}")
    return 0


def cmd_evidence_verify(args: argparse.Namespace) -> int:
    try:
        root = evidence_root()
        results = reproduce.verify_all(root, args.run_ids or None)
    except _CLI_ERRORS as exc:
        print(f"Cannot verify the evidence: {exc}", file=sys.stderr)
        return 2
    changed = {directory: files for directory, files in results.items() if files}
    if args.json:
        payload = {"evidence_root": str(root), "checked": len(results), "changed": len(changed), "directories": results}
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 1 if changed else 0
    print(f"evidence root: {root}")
    for directory, files in results.items():
        print(f"CHANGED {directory}: {', '.join(files)}" if files else f"OK {directory}")
    print(f"checked {len(results)} sealed directories, {len(changed)} changed")
    return 1 if changed else 0


def _print_comparison(root: Path, event: dict[str, Any]) -> None:
    changed = event["inputs_changed"]
    unrecorded = event["inputs_unrecorded"]
    print(f"evidence root: {root}")
    print(f"original: {event['original_run_id']} ({event['alpha_id']})")
    print(f"rerun: {event['rerun_run_id']}")
    print(f"outcome: {event['outcome']}")
    print("inputs changed: " + (", ".join(changed) if changed else "none"))
    print("inputs unrecorded: " + (", ".join(unrecorded) if unrecorded else "none"))
    print(
        f"compared {event['n_compared']} fields: {event['n_differences']} differences, "
        f"{len(event['masked_differences'])} masked differences"
    )
    for diff in event["differences"][:_COMPARE_PATHS_SHOWN]:
        print(f"  {diff['path']}: {diff['original']} -> {diff['rerun']}")
    if event["n_differences"] > _COMPARE_PATHS_SHOWN:
        print(f"  ... {event['n_differences'] - _COMPARE_PATHS_SHOWN} more")


def _finish_comparison(root: Path, event: dict[str, Any], *, as_json: bool) -> int:
    if as_json:
        print(json.dumps({"evidence_root": str(root), **event}, indent=2, sort_keys=True))
    else:
        _print_comparison(root, event)
    return _EVIDENCE_EXIT_CODE_BY_OUTCOME[event["outcome"]]


def cmd_evidence_compare(args: argparse.Namespace) -> int:
    try:
        root = evidence_root()
        event = reproduce.reproduction_event(reproduce.load_run(root, args.run_a), reproduce.load_run(root, args.run_b))
    except _CLI_ERRORS as exc:
        print(f"Cannot compare the runs: {exc}", file=sys.stderr)
        return 2
    return _finish_comparison(root, event, as_json=args.json)


def cmd_evidence_reproduce(args: argparse.Namespace) -> int:
    """Rerun a sealed run and record the comparison; any error exits 2.

    The rerun prints as it works, so its output goes to stderr: stdout carries only this command's own output
    (``--json`` must parse).
    """
    try:
        root = evidence_root()
        with redirect_stdout(sys.stderr):
            record = reproduce.reproduce(args.run_id, root=root, project_root=repo_root())
    except _CLI_ERRORS as exc:
        print(f"Cannot reproduce the run: {exc}", file=sys.stderr)
        return 2
    rc = _finish_comparison(root, record, as_json=args.json)
    if not args.json:
        print(f"recorded: {record['event_id']} in ledger/reproductions.jsonl")
    return rc


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.command == "status":
        return cmd_status(args)
    commands = {
        "init": cmd_evidence_init,
        "import-kills": cmd_import_kills,
        "audit-stale": cmd_audit_stale,
        "verify": cmd_evidence_verify,
        "compare": cmd_evidence_compare,
        "reproduce": cmd_evidence_reproduce,
    }
    command = commands.get(args.evidence_command)
    if command is None:
        parser.error(f"unknown evidence command: {args.evidence_command}")
    return command(args)
