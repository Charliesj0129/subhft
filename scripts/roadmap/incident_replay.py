"""Reconstruct historical incidents from retained evidence and report the honest rate.

Each inventory record names a scenario that feeds the recorded or faithfully
minimised inputs through the real platform code, once on the source tree from just
before the fix and once on the current tree. The observed causal chain and end state
are compared with ground truth that was written into the inventory from the incident
record, not copied from replay output. An incident counts as reconstructed only when
the pre-fix tree reproduces the recorded chain and end state and the current tree
shows the incident absent. Records without a runnable scenario stay in the
denominator as not reconstructed, with the reason.

Usage:
    .venv/bin/python scripts/roadmap/incident_replay.py report [--json] [--only ID]
    .venv/bin/python scripts/roadmap/incident_replay.py validate
    .venv/bin/python scripts/roadmap/incident_replay.py mine
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

REPO = Path(__file__).resolve().parents[2]
INVENTORY = REPO / "docs" / "incidents" / "incident_inventory.yaml"
SCENARIOS = REPO / "scripts" / "roadmap" / "incident_scenarios"
FIXTURES = REPO / "tests" / "fixtures" / "incidents"
RESULT_MARKER = "INCIDENT_REPLAY_RESULT "
SCENARIO_TIMEOUT_S = 180
DOCKER_IMAGE_PREFIX = "docker-image:"
MAX_SCENARIO_TIMEOUT_S = 900

KINDS = {"production_incident", "deploy_defect", "audit", "near_miss", "recurring_condition", "research_defect"}
STATUSES = {"replay", "not_reconstructed"}
REASONS = {
    "evidence_gone",
    "needs_production_state",
    "needs_broker_or_venue",
    "no_code_path",
    "code_removed",
    "not_attempted",
    "partial_ground_truth",
}
RETAINED = {"yes", "partial", "no"}
INPUT_CLASSES = {"retained", "minimised", "inferred"}
NON_PLATFORM_SCOPES = r"fix\((hooks|agents)\b"
REQUIRED_FIELDS = (
    "id",
    "date",
    "kind",
    "title",
    "trigger",
    "causal_chain",
    "expected_end_state",
    "evidence",
    "reconstruction",
)
INFERRED_RESULT = "reproduced_with_inferred_inputs"
FAULT_FREE = "head"
FIX_COMMIT = "fix_commit"
INCIDENT_SIDE = "pre_fix"


@dataclass
class Outcome:
    incident_id: str
    result: str
    detail: str = ""
    pre_fix: dict[str, Any] | None = None
    fixed: dict[str, Any] | None = None
    mismatches: list[str] = field(default_factory=list)

    @property
    def reconstructed(self) -> bool:
        return self.result == "reconstructed"


def load_inventory(path: Path = INVENTORY) -> dict[str, Any]:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def validate_inventory(inventory: dict[str, Any]) -> list[str]:
    """Structural checks that keep the denominator honest; returns problems, empty when sound."""
    problems: list[str] = []
    records = inventory.get("incidents")
    if not isinstance(records, list) or not records:
        return ["inventory has no incidents list"]
    seen: set[str] = set()
    for index, record in enumerate(records):
        label = str(record.get("id", f"#{index}"))
        for name in REQUIRED_FIELDS:
            if record.get(name) in (None, "", [], {}):
                problems.append(f"{label}: missing {name}")
        if label in seen:
            problems.append(f"{label}: duplicate id")
        seen.add(label)
        if record.get("kind") not in KINDS:
            problems.append(f"{label}: unknown kind {record.get('kind')!r}")
        problems.extend(_validate_evidence(label, record.get("evidence") or {}))
        problems.extend(_validate_reconstruction(label, record))
    return problems


def _validate_evidence(label: str, evidence: dict[str, Any]) -> list[str]:
    problems = []
    if evidence.get("retained") not in RETAINED:
        problems.append(f"{label}: evidence.retained must be one of {sorted(RETAINED)}")
    if not evidence.get("sources"):
        problems.append(f"{label}: evidence.sources is empty")
    if not evidence.get("note"):
        problems.append(f"{label}: evidence.note must say what exists and what is gone")
    return problems


def _validate_reconstruction(label: str, record: dict[str, Any]) -> list[str]:
    problems = []
    recon = record.get("reconstruction") or {}
    status = recon.get("status")
    if status not in STATUSES:
        return [f"{label}: reconstruction.status must be one of {sorted(STATUSES)}"]
    if status == "not_reconstructed":
        if recon.get("reason") not in REASONS:
            problems.append(f"{label}: not_reconstructed needs a reason from {sorted(REASONS)}")
        if recon.get("scenario"):
            problems.append(f"{label}: a record with a scenario must use status replay")
        return problems
    for name in ("scenario", "fix_commit", "fixture"):
        if not recon.get(name):
            problems.append(f"{label}: replay needs reconstruction.{name}")
    if recon.get("scenario") and not (SCENARIOS / f"{recon['scenario']}.py").is_file():
        problems.append(f"{label}: scenario {recon['scenario']} has no file")
    if recon.get("fixture") and not (FIXTURES / recon["fixture"]).is_dir():
        problems.append(f"{label}: fixture {recon['fixture']} is not a directory")
    problems.extend(_validate_tree_paths(label, recon.get("tree_paths") or []))
    limit = recon.get("timeout_s", SCENARIO_TIMEOUT_S)
    if not isinstance(limit, int) or not 0 < limit <= MAX_SCENARIO_TIMEOUT_S:
        problems.append(f"{label}: timeout_s must be an integer up to {MAX_SCENARIO_TIMEOUT_S}")
    problems.extend(_validate_ground_truth(label, record.get("ground_truth") or {}))
    evidence = record.get("evidence") or {}
    if evidence.get("retained") == "no":
        problems.append(f"{label}: replay is impossible when evidence.retained is no")
    if evidence.get("inputs") not in INPUT_CLASSES:
        problems.append(f"{label}: replay needs evidence.inputs from {sorted(INPUT_CLASSES)}")
    return problems


def _validate_tree_paths(label: str, paths: list[str]) -> list[str]:
    """Extra files a replay may extract: single tracked files inside the repository, never secrets."""
    problems = []
    for raw in paths:
        path = Path(raw)
        secret = path.name.startswith(".env") or path.as_posix() == "config/settings.py"
        if path.is_absolute() or ".." in path.parts or not path.suffix or secret:
            problems.append(f"{label}: tree_paths entry {raw!r} is not an allowed repository file")
    return problems


def _validate_ground_truth(label: str, truth: dict[str, Any]) -> list[str]:
    problems = []
    incident, fixed = truth.get("incident") or {}, truth.get("fixed") or {}
    if not incident.get("chain") or not incident.get("end_state"):
        problems.append(f"{label}: ground_truth.incident needs chain and end_state")
    if "absent_steps" not in fixed or not fixed.get("end_state"):
        problems.append(f"{label}: ground_truth.fixed needs absent_steps and end_state")
    if not truth.get("basis"):
        problems.append(f"{label}: ground_truth.basis must cite the record the values come from")
    return problems


def git(*args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(["git", "-C", str(REPO), *args], capture_output=True, check=False)


def resolve_commit(ref: str) -> str | None:
    result = git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    return result.stdout.decode().strip() if result.returncode == 0 else None


def extract_tree(sha: str, destination: Path, extra_paths: tuple[str, ...] = ()) -> Path:
    """Extract src/ and the named extra files of one commit; returns the src directory.

    A fix that lives outside src/ (a rule file, a migration, an ops script) is only
    replayable when the scenario can read that file as of the same commit. A path the
    commit does not have is skipped, so the scenario sees it as absent.
    """
    target = destination / sha
    src = target / "src"
    wanted = [] if src.is_dir() else ["src"]
    wanted += [p for p in extra_paths if not (target / p).exists() and git("cat-file", "-e", f"{sha}:{p}").returncode == 0]
    if not wanted:
        return src
    archive = git("archive", "--format=tar", sha, "--", *wanted)
    if archive.returncode != 0:
        raise RuntimeError(f"git archive {sha} failed: {archive.stderr.decode().strip()}")
    target.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
        tar.extractall(target, filter="data")
    return src


def run_scenario(
    scenario: str, src: Path, fixture: str, workdir: Path, timeout_s: int = SCENARIO_TIMEOUT_S
) -> dict[str, Any]:
    """Run one scenario in its own interpreter against one source tree."""
    home = workdir / "home"
    cwd = workdir / "cwd"
    home.mkdir(parents=True, exist_ok=True)
    cwd.mkdir(parents=True, exist_ok=True)
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(home),
        "PYTHONDONTWRITEBYTECODE": "1",
        "INCIDENT_REPLAY_TREE_SRC": str(src),
        "PYTHONPATH": str(src),
    }
    proc = subprocess.run(
        [sys.executable, str(SCENARIOS / f"{scenario}.py"), str(FIXTURES / fixture)],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout_s,
        check=False,
    )
    lines = [line for line in proc.stdout.splitlines() if line.startswith(RESULT_MARKER)]
    if proc.returncode != 0 or not lines:
        tail = (proc.stderr or proc.stdout).strip().splitlines()[-6:]
        raise RuntimeError(f"scenario {scenario} exited {proc.returncode}: " + " | ".join(tail))
    return json.loads(lines[-1][len(RESULT_MARKER) :])


def compare_incident_side(truth: dict[str, Any], observed: dict[str, Any]) -> list[str]:
    """Differences between the recorded incident and what the pre-fix tree did."""
    mismatches = []
    if observed["chain"] != truth["chain"]:
        mismatches.append(f"chain {observed['chain']} != recorded {truth['chain']}")
    if observed["end_state"] != truth["end_state"]:
        mismatches.append(f"end_state {observed['end_state']} != recorded {truth['end_state']}")
    return mismatches


def compare_fixed_side(truth: dict[str, Any], observed: dict[str, Any]) -> list[str]:
    """Differences between the recorded fixed behaviour and what the current tree did."""
    mismatches = []
    present = sorted(set(truth["absent_steps"]) & set(observed["chain"]))
    if present:
        mismatches.append(f"incident steps still occur with the fix: {present}")
    if observed["end_state"] != truth["end_state"]:
        mismatches.append(f"end_state {observed['end_state']} != recorded {truth['end_state']}")
    return mismatches


def missing_tools(requirements: list[str]) -> list[str]:
    """Local tools a scenario needs and this machine lacks: an executable name, or docker-image:<ref>."""
    missing = []
    for requirement in requirements:
        if not requirement.startswith(DOCKER_IMAGE_PREFIX):
            if not shutil.which(requirement):
                missing.append(requirement)
            continue
        image = requirement.removeprefix(DOCKER_IMAGE_PREFIX)
        inspect = ["docker", "image", "inspect", image]
        if not shutil.which("docker") or subprocess.run(inspect, capture_output=True, check=False).returncode != 0:
            missing.append(requirement)
    return missing


def provenance_problems(observed: dict[str, Any], src: Path) -> list[str]:
    info = observed.get("provenance", {})
    problems = []
    if Path(info.get("tree_src", "")).resolve() != src.resolve():
        problems.append(f"scenario ran on {info.get('tree_src')} instead of {src}")
    if info.get("modules_outside_tree"):
        problems.append(f"modules imported from outside the tree: {info['modules_outside_tree'][:3]}")
    if not info.get("modules_imported"):
        problems.append("no hft_platform module was imported")
    return problems


def replay(record: dict[str, Any], trees: Path, workdir: Path) -> Outcome:
    recon = record["reconstruction"]
    incident_id = record["id"]
    fix_sha = resolve_commit(recon["fix_commit"])
    parent_sha = resolve_commit(f"{recon['fix_commit']}^") if fix_sha else None
    if not parent_sha:
        return Outcome(incident_id, "pre_fix_tree_unavailable", f"cannot resolve {recon['fix_commit']}^ in this clone")
    absent = missing_tools(recon.get("requires") or [])
    if absent:
        return Outcome(incident_id, "tool_unavailable", f"needs {', '.join(absent)}")
    truth = record["ground_truth"]
    try:
        extra = tuple(recon.get("tree_paths") or ())
        pre_src = extract_tree(parent_sha, trees, extra)
        fix_src = extract_tree(fix_sha, trees, extra)
        limit = recon.get("timeout_s", SCENARIO_TIMEOUT_S)
        pre_obs = run_scenario(recon["scenario"], pre_src, recon["fixture"], workdir / "pre", limit)
        fix_obs = run_scenario(recon["scenario"], fix_src, recon["fixture"], workdir / "fix", limit)
        head_obs = run_scenario(recon["scenario"], REPO / "src", recon["fixture"], workdir / "head", limit)
    except (RuntimeError, subprocess.TimeoutExpired, KeyError) as error:
        return Outcome(incident_id, "scenario_error", str(error))
    mismatches = [f"{INCIDENT_SIDE}: {m}" for m in provenance_problems(pre_obs, pre_src)]
    mismatches += [f"{FIX_COMMIT}: {m}" for m in provenance_problems(fix_obs, fix_src)]
    mismatches += [f"{FAULT_FREE}: {m}" for m in provenance_problems(head_obs, REPO / "src")]
    mismatches += [f"{INCIDENT_SIDE}: {m}" for m in compare_incident_side(truth["incident"], pre_obs)]
    mismatches += [f"{FIX_COMMIT}: {m}" for m in compare_fixed_side(truth["fixed"], fix_obs)]
    mismatches += [f"{FAULT_FREE}: {m}" for m in compare_fixed_side(truth["fixed"], head_obs)]
    if not mismatches:
        result = "reconstructed" if (record.get("evidence") or {}).get("inputs") != "inferred" else INFERRED_RESULT
    elif any(m.startswith(INCIDENT_SIDE) for m in mismatches):
        result = "incident_not_reproduced"
    else:
        result = "fix_not_effective"
    return Outcome(incident_id, result, pre_fix=pre_obs, fixed=head_obs, mismatches=mismatches)


def unreconstructed_outcome(record: dict[str, Any]) -> Outcome:
    recon = record["reconstruction"]
    return Outcome(record["id"], "not_reconstructed", recon.get("reason", "unknown"))


def run_inventory(inventory: dict[str, Any], workdir: Path, only: str | None = None) -> list[Outcome]:
    trees = workdir / "trees"
    outcomes = []
    for record in inventory["incidents"]:
        if only and record["id"] != only:
            continue
        if record["reconstruction"]["status"] == "replay":
            outcomes.append(replay(record, trees, workdir / "runs" / record["id"]))
        else:
            outcomes.append(unreconstructed_outcome(record))
    return outcomes


def summarize(inventory: dict[str, Any], outcomes: list[Outcome]) -> dict[str, Any]:
    """Counts and the reconstruction rate; the denominator is every record plus unreviewed candidates."""
    total = len(outcomes)
    reconstructed = sum(outcome.reconstructed for outcome in outcomes)
    candidates = len(inventory.get("unreviewed_fix_commits") or [])
    inferred = sum(outcome.result == INFERRED_RESULT for outcome in outcomes)
    by_result: dict[str, int] = {}
    for outcome in outcomes:
        key = outcome.result if outcome.result != "not_reconstructed" else f"not_reconstructed:{outcome.detail}"
        by_result[key] = by_result.get(key, 0) + 1
    return {
        "records": total,
        "reconstructed": reconstructed,
        "reproduced_with_inferred_inputs": inferred,
        "rate_over_records": round(reconstructed / total, 4) if total else 0.0,
        "unreviewed_fix_commits": candidates,
        "rate_including_unreviewed": round(reconstructed / (total + candidates), 4) if total else 0.0,
        "target": 1.0,
        "by_result": dict(sorted(by_result.items())),
    }


def covered_commits(inventory: dict[str, Any]) -> set[str]:
    covered = {str(item["commit"])[:9] for item in inventory.get("unreviewed_fix_commits") or []}
    for record in inventory["incidents"]:
        for source in record["evidence"]["sources"]:
            if source["kind"] == "commit":
                covered.add(str(source["ref"])[:9])
        recon = record["reconstruction"]
        for key in ("fix_commit", "candidate_fix_commit"):
            if recon.get(key):
                covered.add(str(recon[key])[:9])
    return covered


def mine_fix_commits(since: str = "2026-06-01", covered: set[str] | None = None) -> list[dict[str, str]]:
    """Fix commits whose message names a dated production observation and no inventory record yet."""
    raw = git("log", f"--since={since}", "--no-merges", "--format=%x1e%H|%ad|%s%n%b", "--date=short").stdout.decode()
    found = []
    date_pattern = re.compile(r"2026-\d\d-\d\d|\b\d\d/\d\d\b|Measured|THESHOW")
    for chunk in raw.split("\x1e")[1:]:
        head, _, body = chunk.partition("\n")
        sha, day, subject = head.split("|", 2)
        if not re.match(r"fix", subject, re.IGNORECASE) or re.match(NON_PLATFORM_SCOPES, subject, re.IGNORECASE):
            continue
        if re.search(r"THESHOW|production|\bprod\b|\blive\b", body + subject, re.IGNORECASE) and date_pattern.search(
            body
        ):
            if sha[:9] not in (covered or set()):
                found.append({"commit": sha[:9], "date": day, "subject": subject})
    return found


def format_report(summary: dict[str, Any], outcomes: list[Outcome]) -> str:
    lines = ["incident reconstruction report", ""]
    if summary.get("partial_run"):
        lines += [f"PARTIAL RUN: the figures below cover only {summary['partial_run']}, not the inventory", ""]
    for outcome in outcomes:
        mark = "RECONSTRUCTED" if outcome.reconstructed else "not reconstructed"
        lines.append(
            f"  {mark:17} {outcome.incident_id}  [{outcome.result}{': ' + outcome.detail if outcome.detail else ''}]"
        )
        lines.extend(f"      {m}" for m in outcome.mismatches)
    lines += ["", f"records in inventory        : {summary['records']}"]
    lines.append(f"reconstructed               : {summary['reconstructed']}")
    lines.append(f"reproduced, inferred inputs : {summary['reproduced_with_inferred_inputs']} (not counted)")
    lines.append(f"rate over records           : {summary['rate_over_records']:.1%}")
    lines.append(f"unreviewed fix commits      : {summary['unreviewed_fix_commits']}")
    lines.append(f"rate incl. unreviewed       : {summary['rate_including_unreviewed']:.1%}")
    lines.append(f"target                      : {summary['target']:.0%}")
    for key, count in summary["by_result"].items():
        lines.append(f"  {key}: {count}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["report", "validate", "mine"])
    parser.add_argument("--inventory", type=Path, default=INVENTORY)
    parser.add_argument("--workdir", type=Path, default=None)
    parser.add_argument("--only", default=None)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    inventory = load_inventory(args.inventory)
    if args.command == "mine":
        sys.stdout.write(json.dumps(mine_fix_commits(covered=covered_commits(inventory)), indent=1) + "\n")
        return 0
    problems = validate_inventory(inventory)
    if args.command == "validate" or problems:
        sys.stdout.write("\n".join(problems or ["inventory is structurally sound"]) + "\n")
        return 1 if problems else 0
    with tempfile.TemporaryDirectory(prefix="incident-replay-") as temp:
        workdir = args.workdir or Path(temp)
        outcomes = run_inventory(inventory, workdir, args.only)
    summary = summarize(inventory, outcomes)
    if args.only:
        summary["partial_run"] = args.only
    if args.json:
        sys.stdout.write(json.dumps({"summary": summary, "outcomes": [o.__dict__ for o in outcomes]}, indent=1) + "\n")
    else:
        sys.stdout.write(format_report(summary, outcomes) + "\n")
    return 0 if summary["reconstructed"] == summary["records"] else 1


if __name__ == "__main__":
    sys.exit(main())
