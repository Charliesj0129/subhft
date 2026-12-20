"""Compute the pull request feedback percentile from GitHub Actions metadata, read-only.

The feedback time of a workflow run is the moment the last job matching --job-pattern finished minus the moment the
run was created, so queue time is included. Only the first attempt of a completed run counts: a re-run is not the
feedback the author waited for. A run whose matching job was cancelled or skipped gave no signal and is excluded and
counted. A run with no matching job (it predates the job) is excluded and counted. The percentile is nearest-rank:
the ceil(p/100 * n)-th smallest sample, the definition docs/roadmap/p0/unit-10.md uses.

  python scripts/ci_feedback_p95.py --job-pattern 'Critical Tests' --target-seconds 120
  python scripts/ci_feedback_p95.py --job-pattern 'Tests & Coverage'   (the full-suite baseline)
  python scripts/ci_feedback_p95.py --save runs.json ...               (keep the metadata behind a number)
  python scripts/ci_feedback_p95.py --input runs.json ...              (recompute from saved metadata)

Needs the gh CLI authenticated for the repository unless --input is given; it only reads.
Exit 0 measured (and within --target-seconds when given), 1 the percentile exceeds --target-seconds,
2 usage or environment error, including fewer samples than --min-samples.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

EXIT_OK, EXIT_OVER_TARGET, EXIT_USAGE = 0, 1, 2
PAGE_SIZE = 100
NO_SIGNAL_CONCLUSIONS = frozenset({"cancelled", "skipped"})
SMALL_SAMPLE = 20
DEFAULT_WORKFLOW = "ci.yml"

Fetch = Callable[[str], Any]


class MetadataError(Exception):
    """GitHub metadata could not be read or has an unexpected shape."""


@dataclass(frozen=True)
class Sample:
    run_id: int
    feedback_seconds: float
    queue_seconds: float
    job_seconds: float
    conclusion: str


@dataclass(frozen=True)
class Measurement:
    samples: tuple[Sample, ...]
    excluded: Mapping[str, int]


def parse_time(text: str) -> float:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def nearest_rank(values: Sequence[float], percentile: float) -> float:
    if not values:
        raise ValueError("no samples")
    if not 0 < percentile <= 100:
        raise ValueError("percentile must be in (0, 100]")
    ordered = sorted(values)
    return ordered[max(math.ceil(percentile / 100 * len(ordered)), 1) - 1]


def run_sample(run: Mapping[str, Any], jobs: Sequence[Mapping[str, Any]], pattern: re.Pattern[str]) -> Sample | str:
    """The sample for one run, or the reason it is excluded."""
    if run.get("status") != "completed":
        return "not completed"
    first_attempt = [job for job in jobs if job.get("run_attempt", 1) == 1 and pattern.search(job.get("name", ""))]
    if not first_attempt:
        return "no matching job"
    if any(job.get("conclusion") in NO_SIGNAL_CONCLUSIONS or not job.get("completed_at") for job in first_attempt):
        return "matching job cancelled or skipped"
    created = parse_time(run["created_at"])
    last = max(first_attempt, key=lambda job: parse_time(job["completed_at"]))
    finished = parse_time(last["completed_at"])
    started = parse_time(last["started_at"]) if last.get("started_at") else created
    failed = any(job.get("conclusion") != "success" for job in first_attempt)
    return Sample(
        run_id=int(run["id"]),
        feedback_seconds=finished - created,
        queue_seconds=max(started - created, 0.0),
        job_seconds=finished - started,
        conclusion="failure" if failed else "success",
    )


def measure(
    runs: Sequence[Mapping[str, Any]], jobs_by_run: Mapping[str, Sequence[Mapping[str, Any]]], pattern: re.Pattern[str]
) -> Measurement:
    samples: list[Sample] = []
    excluded: Counter[str] = Counter()
    for run in runs:
        outcome = run_sample(run, jobs_by_run.get(str(run["id"]), []), pattern)
        if isinstance(outcome, Sample):
            samples.append(outcome)
        else:
            excluded[outcome] += 1
    return Measurement(tuple(samples), dict(excluded))


def summarise(measurement: Measurement, percentile: float) -> dict[str, Any]:
    feedback = [s.feedback_seconds for s in measurement.samples]
    summary: dict[str, Any] = {
        "samples": len(feedback),
        "excluded": dict(measurement.excluded),
        "percentile": percentile,
    }
    if feedback:
        summary.update(
            feedback_seconds_p50=nearest_rank(feedback, 50),
            feedback_seconds_percentile=nearest_rank(feedback, percentile),
            feedback_seconds_max=max(feedback),
            queue_seconds_percentile=nearest_rank([s.queue_seconds for s in measurement.samples], percentile),
            job_seconds_percentile=nearest_rank([s.job_seconds for s in measurement.samples], percentile),
            failed_runs=sum(1 for s in measurement.samples if s.conclusion == "failure"),
        )
    return summary


def gh_api(path: str) -> Any:
    result = subprocess.run(["gh", "api", path], capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise MetadataError(f"gh api {path} failed: {result.stderr.strip()[:200]}")
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise MetadataError(f"gh api {path} returned invalid JSON") from exc


def fetch_runs(fetch: Fetch, repo: str, workflow: str, event: str, limit: int) -> list[dict[str, Any]]:
    runs: list[dict[str, Any]] = []
    page = 1
    while len(runs) < limit:
        path = (
            f"repos/{repo}/actions/workflows/{workflow}/runs"
            f"?event={event}&status=completed&per_page={PAGE_SIZE}&page={page}"
        )
        batch = fetch(path).get("workflow_runs", [])
        runs.extend(batch)
        if len(batch) < PAGE_SIZE:
            break
        page += 1
    return runs[:limit]


def fetch_jobs(fetch: Fetch, repo: str, run_id: int) -> list[dict[str, Any]]:
    jobs: list[dict[str, Any]] = []
    page = 1
    while True:
        batch = fetch(f"repos/{repo}/actions/runs/{run_id}/jobs?filter=all&per_page={PAGE_SIZE}&page={page}").get(
            "jobs", []
        )
        jobs.extend(batch)
        if len(batch) < PAGE_SIZE:
            return jobs
        page += 1


def default_repo() -> str:
    from_env = os.environ.get("GITHUB_REPOSITORY")
    if from_env:
        return from_env
    result = subprocess.run(
        ["gh", "repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0 or not result.stdout.strip():
        raise MetadataError("cannot tell the repository: pass --repo OWNER/NAME")
    return result.stdout.strip()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0], prog="ci_feedback_p95.py")
    parser.add_argument("--repo", help="OWNER/NAME (default: GITHUB_REPOSITORY or the gh default repository)")
    parser.add_argument(
        "--workflow", default=DEFAULT_WORKFLOW, help=f"workflow file name or id (default: {DEFAULT_WORKFLOW})"
    )
    parser.add_argument("--event", default="pull_request", help="workflow event to sample (default: pull_request)")
    parser.add_argument("--job-pattern", required=True, help="regular expression matched against job names")
    parser.add_argument("--limit", type=int, default=100, help="most recent completed runs to read (default: 100)")
    parser.add_argument("--percentile", type=float, default=95.0, help="nearest-rank percentile (default: 95)")
    parser.add_argument("--target-seconds", type=float, help="exit 1 when the percentile is above this")
    parser.add_argument("--min-samples", type=int, default=1, help="exit 2 with fewer samples than this (default: 1)")
    parser.add_argument("--input", type=Path, help="read saved metadata instead of calling GitHub")
    parser.add_argument("--save", type=Path, help="write the metadata behind the number to this file")
    parser.add_argument("--json", action="store_true", help="print the summary as JSON")
    return parser


def load_metadata(args: argparse.Namespace) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    if args.input:
        try:
            saved = json.loads(args.input.read_text(encoding="utf-8"))
            return list(saved["runs"]), {str(k): list(v) for k, v in saved["jobs"].items()}
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise MetadataError(f"cannot read {args.input}: {exc}") from exc
    repo = args.repo or default_repo()
    runs = fetch_runs(gh_api, repo, args.workflow, args.event, args.limit)
    return runs, {str(run["id"]): fetch_jobs(gh_api, repo, run["id"]) for run in runs}


def format_summary(summary: Mapping[str, Any], pattern: str, target: float | None) -> str:
    lines = [f"job pattern: {pattern}", f"samples: {summary['samples']}  excluded: {summary['excluded'] or 'none'}"]
    if summary["samples"]:
        p = f"P{summary['percentile']:g}"
        lines += [
            f"feedback seconds (run created to last matching job done, queue included): "
            f"P50 {summary['feedback_seconds_p50']:.0f}  {p} {summary['feedback_seconds_percentile']:.0f}  "
            f"max {summary['feedback_seconds_max']:.0f}",
            f"{p} queue {summary['queue_seconds_percentile']:.0f} s  {p} job run {summary['job_seconds_percentile']:.0f} s  "
            f"runs with a failed job {summary['failed_runs']}",
        ]
        if summary["samples"] < SMALL_SAMPLE:
            lines.append(
                f"warning: {summary['samples']} samples; the nearest-rank {p} of fewer than {SMALL_SAMPLE} is close to the maximum"
            )
        if target is not None:
            met = summary["feedback_seconds_percentile"] <= target
            lines.append(f"target {target:g} s: {'MET' if met else 'NOT MET'}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        pattern = re.compile(args.job_pattern)
        runs, jobs_by_run = load_metadata(args)
        summary = summarise(measure(runs, jobs_by_run, pattern), args.percentile)
    except (MetadataError, re.error, ValueError) as exc:
        print(f"ci_feedback_p95: {exc}", file=sys.stderr)
        return EXIT_USAGE
    if args.save:
        args.save.write_text(json.dumps({"runs": runs, "jobs": jobs_by_run}), encoding="utf-8")
    print(
        json.dumps(summary, indent=2, sort_keys=True)
        if args.json
        else format_summary(summary, args.job_pattern, args.target_seconds)
    )
    if summary["samples"] < args.min_samples:
        print(
            f"ci_feedback_p95: {summary['samples']} samples, fewer than --min-samples {args.min_samples}",
            file=sys.stderr,
        )
        return EXIT_USAGE
    if (
        args.target_seconds is not None
        and summary["samples"]
        and summary["feedback_seconds_percentile"] > args.target_seconds
    ):
        return EXIT_OVER_TARGET
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
