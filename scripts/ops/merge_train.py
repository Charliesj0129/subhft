#!/usr/bin/env python3
"""Merge train: keep exactly one auto-merge PR up to date with main (single pass).

Why: the ruleset requires the required checks AND a branch that is up to date with main. GitHub auto-merge lands a
PR only while its head contains main's tip, so with several auto-merge PRs open each merge makes every other PR
behind again. Updating all of them at once spends CI on branches that are behind again after the next merge.
This tool updates one PR at a time, the first (lowest number) one that needs it, so auto-merge can land the PRs
one by one. It runs locally with the user's own gh token: a branch update pushed by an Actions GITHUB_TOKEN would
not trigger CI, one pushed with the user's token does.

One pass (python scripts/ops/merge_train.py [--repo OWNER/NAME] [--dry-run]):
  1. Open, non-draft PRs with base main whose REST "auto_merge" field is not null, by PR number ascending.
     A PR without auto-merge is never touched.
  2. For each PR, read /pulls/N and the check-runs of its head, then:
       any completed check-run that is not success/neutral/skipped  RED, next PR (a red PR is never updated)
       mergeable_state dirty                                         CONFLICT, next PR
       mergeable_state null                                          WAITING, stop (GitHub is still computing)
       mergeable_state behind                                        UPDATED via PUT /pulls/N/update-branch
                                                                     with expected_head_sha, then stop
       a check-run queued or in progress                             WAITING, stop (the head is being tested)
       mergeable_state clean                                         READY, stop (auto-merge will merge it)
       mergeable_state unknown, or no check-run reported yet         WAITING, stop
       anything else (all checks done and green, still not clean)    BLOCKED, stop (needs a human)
     Only one update per pass.
  3. One line per PR examined. Nothing here calls a merge endpoint: the only requests are GET of pulls and
     check-runs and PUT of update-branch, and every request is checked against that allowlist first.

REST only (gh api, an argument list, never a shell): GraphQL is unreliable here. Fail closed: a failed or
malformed API response stops the pass with exit 2 and nothing is guessed.
Exit 0 a completed pass (including WAITING, READY and BLOCKED), 2 an API error or bad usage.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, TextIO

DEFAULT_REPO = "Charliesj0129/subhft"
BASE_BRANCH = "main"
PER_PAGE = 100
MAX_PAGES = 20
GH_TIMEOUT_SECONDS = 60
GH_RETRY_DELAYS_SECONDS = (2.0, 4.0, 8.0, 15.0, 30.0)
TRANSPORT_FAILURE_MARKER = "error connecting to api.github.com"
EXIT_OK, EXIT_API_ERROR = 0, 2
REPO_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SHA_PATTERN = re.compile(r"^[0-9a-f]{40}$")
OK_CONCLUSIONS = frozenset({"success", "neutral", "skipped"})

RED, CONFLICT, UPDATE, UPDATED, WOULD_UPDATE = "RED", "CONFLICT", "UPDATE", "UPDATED", "WOULD_UPDATE"
WAITING, READY, BLOCKED, SKIPPED = "WAITING", "READY", "BLOCKED", "SKIPPED"

Api = Callable[[str, str, Mapping[str, str] | None], Any]


class ApiError(RuntimeError):
    """A GitHub request failed, was refused by the allowlist, or returned something unexpected."""


@dataclass(frozen=True)
class CheckRun:
    name: str
    status: str
    conclusion: str | None

    @property
    def pending(self) -> bool:
        return self.status != "completed"

    @property
    def failed(self) -> bool:
        return self.status == "completed" and self.conclusion not in OK_CONCLUSIONS


@dataclass(frozen=True)
class PullRequest:
    number: int
    head_sha: str
    mergeable_state: str | None
    eligible: bool


@dataclass(frozen=True)
class Verdict:
    label: str
    detail: str
    stop: bool


def _printable(text: str) -> str:
    return "".join(ch if ch.isprintable() else "?" for ch in text)


def _mapping(value: Any, what: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ApiError(f"{what}: expected a JSON object, got {type(value).__name__}")
    return value


def _is_candidate(pr: Mapping[str, Any]) -> bool:
    base = pr.get("base")
    base_ref = base.get("ref") if isinstance(base, Mapping) else None
    return (
        pr.get("state") == "open"
        and pr.get("draft") is False
        and base_ref == BASE_BRANCH
        and pr.get("auto_merge") is not None
    )


def _paged(api: Api, path: str, key: str | None) -> list[Any]:
    items: list[Any] = []
    joiner = "&" if "?" in path else "?"
    for page in range(1, MAX_PAGES + 1):
        body = api("GET", f"{path}{joiner}per_page={PER_PAGE}&page={page}", None)
        batch = body if key is None else _mapping(body, path).get(key)
        if not isinstance(batch, list):
            raise ApiError(f"{path}: expected a JSON list, got {type(batch).__name__}")
        items.extend(batch)
        if len(batch) < PER_PAGE:
            return items
    raise ApiError(f"{path}: more than {MAX_PAGES * PER_PAGE} items, refusing to guess")


def list_candidates(api: Api, repo: str) -> list[int]:
    listed = _paged(api, f"/repos/{repo}/pulls?state=open&base={BASE_BRANCH}", None)
    numbers = []
    for entry in listed:
        pr = _mapping(entry, "pull request list entry")
        if _is_candidate(pr):
            number = pr.get("number")
            if not isinstance(number, int) or isinstance(number, bool):
                raise ApiError(f"pull request without an integer number: {number!r}")
            numbers.append(number)
    return sorted(set(numbers))


def fetch_pull(api: Api, repo: str, number: int) -> PullRequest:
    pr = _mapping(api("GET", f"/repos/{repo}/pulls/{number}", None), f"pull request {number}")
    head = _mapping(pr.get("head"), f"pull request {number} head")
    sha = head.get("sha")
    if not isinstance(sha, str) or not SHA_PATTERN.match(sha):
        raise ApiError(f"pull request {number}: head sha is not a 40-hex commit id: {sha!r}")
    state = pr.get("mergeable_state")
    if state is not None and not isinstance(state, str):
        raise ApiError(f"pull request {number}: mergeable_state is not a string: {state!r}")
    return PullRequest(number=number, head_sha=sha, mergeable_state=state, eligible=_is_candidate(pr))


def fetch_check_runs(api: Api, repo: str, sha: str) -> list[CheckRun]:
    raw = _paged(api, f"/repos/{repo}/commits/{sha}/check-runs", "check_runs")
    runs = []
    for entry in raw:
        run = _mapping(entry, "check-run")
        name, status, conclusion = run.get("name"), run.get("status"), run.get("conclusion")
        if not isinstance(name, str) or not isinstance(status, str):
            raise ApiError(f"check-run without a name and status: {run!r}")
        if conclusion is not None and not isinstance(conclusion, str):
            raise ApiError(f"check-run {name}: conclusion is not a string: {conclusion!r}")
        runs.append(CheckRun(name=_printable(name), status=status, conclusion=conclusion))
    return runs


def _describe(runs: Sequence[CheckRun]) -> str:
    return ", ".join(f"{run.name}={run.conclusion or run.status}" for run in runs)


def classify(state: str | None, runs: Sequence[CheckRun]) -> Verdict:
    failed = [run for run in runs if run.failed]
    if failed:
        return Verdict(RED, f"failed checks: {_describe(failed)}", stop=False)
    if state == "dirty":
        return Verdict(CONFLICT, "merge conflict with main", stop=False)
    if state is None:
        return Verdict(WAITING, "mergeable_state not computed yet", stop=True)
    if state == "behind":
        return Verdict(UPDATE, "behind main", stop=True)
    pending = [run for run in runs if run.pending]
    if pending:
        return Verdict(WAITING, f"checks pending: {_describe(pending)}", stop=True)
    if state == "clean":
        return Verdict(READY, "up to date and green, auto-merge will merge it", stop=True)
    if state == "unknown" or not runs:
        return Verdict(WAITING, f"mergeable_state={state}, {len(runs)} check-runs reported", stop=True)
    return Verdict(BLOCKED, f"mergeable_state={state} with every check complete and green", stop=True)


def _line(number: int, label: str, detail: str) -> str:
    return f"#{number} {label} {_printable(detail)}"


def run_pass(api: Api, repo: str, dry_run: bool, emit: Callable[[str], None]) -> None:
    candidates = list_candidates(api, repo)
    if not candidates:
        emit(f"no open non-draft PR against {BASE_BRANCH} has auto-merge enabled")
        return
    for number in candidates:
        pr = fetch_pull(api, repo, number)
        if not pr.eligible:
            emit(_line(number, SKIPPED, "no longer an open non-draft auto-merge PR against " + BASE_BRANCH))
            continue
        verdict = classify(pr.mergeable_state, fetch_check_runs(api, repo, pr.head_sha))
        if verdict.label == UPDATE:
            verdict = update_branch(api, repo, pr, dry_run)
        emit(_line(number, verdict.label, verdict.detail))
        if verdict.stop:
            return


def update_branch(api: Api, repo: str, pr: PullRequest, dry_run: bool) -> Verdict:
    if dry_run:
        return Verdict(WOULD_UPDATE, f"behind main at {pr.head_sha[:12]}, dry-run: no PUT sent", stop=True)
    api("PUT", f"/repos/{repo}/pulls/{pr.number}/update-branch", {"expected_head_sha": pr.head_sha})
    return Verdict(UPDATED, f"update-branch requested at {pr.head_sha[:12]}", stop=True)


def guarded(api: Api, repo: str) -> Api:
    prefix = re.escape(f"/repos/{repo}")
    reads = re.compile(rf"^{prefix}/(?:pulls(?:/\d+)?|commits/[0-9a-f]{{40}}/check-runs)(?:\?[A-Za-z0-9_=&.-]*)?$")
    writes = re.compile(rf"^{prefix}/pulls/\d+/update-branch$")

    def call(method: str, path: str, fields: Mapping[str, str] | None = None) -> Any:
        allowed = (method == "GET" and reads.match(path)) or (method == "PUT" and writes.match(path))
        if not allowed:
            raise ApiError(f"refusing {method} {path}: outside the merge-train allowlist")
        return api(method, path, fields)

    return call


def _run_gh_with_retry(
    command: list[str], method: str, path: str, sleep: Callable[[float], None]
) -> subprocess.CompletedProcess[str]:
    """Run gh, retrying only failures where GitHub cannot have acted on the request.

    A connection failure means the request never left this host, so any method is retried. A timeout may
    mean the request arrived, so only a GET (which changes nothing) is retried after one. HTTP errors are
    answers, never retried. After the last delay the failure is raised, so the pass still fails closed.
    """
    delays = iter(GH_RETRY_DELAYS_SECONDS)
    while True:
        try:
            proc = subprocess.run(command, capture_output=True, text=True, timeout=GH_TIMEOUT_SECONDS, check=False)
        except subprocess.TimeoutExpired as exc:
            delay = next(delays, None) if method == "GET" else None
            if delay is None:
                raise ApiError(f"gh api {method} {path}: {exc}") from exc
            sleep(delay)
            continue
        except OSError as exc:
            raise ApiError(f"gh api {method} {path}: {exc}") from exc
        not_sent = proc.returncode != 0 and TRANSPORT_FAILURE_MARKER in (proc.stderr or "") + (proc.stdout or "")
        if not not_sent:
            return proc
        delay = next(delays, None)
        if delay is None:
            return proc
        sleep(delay)


def gh_api(
    method: str, path: str, fields: Mapping[str, str] | None = None, sleep: Callable[[float], None] = time.sleep
) -> Any:
    command = ["gh", "api", "--method", method, path]
    for key, value in (fields or {}).items():
        command += ["-f", f"{key}={value}"]
    proc = _run_gh_with_retry(command, method, path, sleep)
    if proc.returncode != 0:
        lines = (proc.stderr or proc.stdout or "no output").strip().splitlines()
        raise ApiError(f"gh api {method} {path} exited {proc.returncode}: {_printable(lines[0] if lines else '')}")
    if not proc.stdout.strip():
        return None
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise ApiError(f"gh api {method} {path}: response is not JSON: {exc}") from exc


def _repo_arg(value: str) -> str:
    if not REPO_PATTERN.match(value):
        raise argparse.ArgumentTypeError(f"expected OWNER/NAME, got {value!r}")
    return value


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="One merge-train pass: update the first behind auto-merge PR.")
    parser.add_argument("--repo", type=_repo_arg, default=DEFAULT_REPO, help=f"OWNER/NAME (default {DEFAULT_REPO})")
    parser.add_argument("--dry-run", action="store_true", help="report only; send no PUT")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None, api: Api | None = None, out: TextIO | None = None) -> int:
    args = parse_args(argv)
    stream = out if out is not None else sys.stdout

    def emit(line: str) -> None:
        print(line, file=stream, flush=True)

    try:
        run_pass(guarded(api or gh_api, args.repo), args.repo, args.dry_run, emit)
    except ApiError as exc:
        print(f"merge-train: API error: {exc}", file=sys.stderr)
        return EXIT_API_ERROR
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
