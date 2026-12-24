"""merge_train: one pass updates at most one auto-merge PR and never calls a merge endpoint.

The GitHub API is replaced by FakeApi, which records every request. Each case asserts on the requests the
tool sent as well as on its output and exit code, so a variant that updates every behind PR, touches a PR
without auto-merge, updates a red PR, keeps going past a waiting PR, sends a PUT under --dry-run, calls a merge
endpoint, or swallows an API error fails here.

MERGE_TRAIN_SCRIPT points the suite at a deliberately broken copy of the script (mutation check); it is unset
in normal runs.
"""

from __future__ import annotations

import importlib.util
import io
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = Path(os.environ.get("MERGE_TRAIN_SCRIPT") or REPO_ROOT / "scripts" / "ops" / "merge_train.py")
REPO = "o/n"
PREFIX = "/repos/o/n"
STALE_SHA = "f" * 40


def _load_module():
    spec = importlib.util.spec_from_file_location("merge_train_under_test", SCRIPT_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


MOD = _load_module()

GREEN = (("build", "completed", "success"), ("lint", "completed", "skipped"))


def sha_of(number: int) -> str:
    return f"{number:040x}"


@dataclass(frozen=True)
class Pr:
    number: int
    state: str | None = "clean"
    runs: tuple = GREEN
    auto_merge: bool = True
    draft: bool = False
    base: str = "main"
    lost_auto_merge_on_detail: bool = False

    def list_entry(self) -> dict:
        return {
            "number": self.number,
            "state": "open",
            "draft": self.draft,
            "base": {"ref": self.base},
            "head": {"sha": STALE_SHA},
            "auto_merge": {"merge_method": "squash"} if self.auto_merge else None,
        }

    def detail(self) -> dict:
        entry = self.list_entry()
        entry["head"] = {"sha": sha_of(self.number)}
        entry["mergeable_state"] = self.state
        if self.lost_auto_merge_on_detail:
            entry["auto_merge"] = None
        return entry

    def check_runs(self) -> dict:
        runs = [{"name": n, "status": s, "conclusion": c} for n, s, c in self.runs]
        return {"total_count": len(runs), "check_runs": runs}


LIST_RE = re.compile(rf"^{PREFIX}/pulls\?state=open&base=main&per_page=(\d+)&page=(\d+)$")
DETAIL_RE = re.compile(rf"^{PREFIX}/pulls/(\d+)$")
CHECKS_RE = re.compile(rf"^{PREFIX}/commits/([0-9a-f]{{40}})/check-runs\?per_page=(\d+)&page=(\d+)$")
UPDATE_RE = re.compile(rf"^{PREFIX}/pulls/(\d+)/update-branch$")


class FakeApi:
    def __init__(self, prs, fail=None, replies=None):
        self.prs = {pr.number: pr for pr in prs}
        self.order = [pr.number for pr in prs]
        self.fail = fail
        self.replies = replies or {}
        self.requests: list[tuple[str, str, dict | None]] = []

    def __call__(self, method, path, fields=None):
        self.requests.append((method, path, dict(fields) if fields is not None else None))
        if self.fail is not None and self.fail(method, path):
            raise MOD.ApiError("injected failure")
        listed = LIST_RE.match(path)
        detail = DETAIL_RE.match(path)
        checks = CHECKS_RE.match(path)
        update = UPDATE_RE.match(path)
        if method == "GET" and listed:
            per_page, page = int(listed.group(1)), int(listed.group(2))
            entries = [self.prs[n].list_entry() for n in self.order]
            return self.replies.get("list", entries[(page - 1) * per_page : page * per_page])
        if method == "GET" and detail:
            return self.replies.get("detail", self.prs[int(detail.group(1))].detail())
        if method == "GET" and checks:
            per_page, page = int(checks.group(2)), int(checks.group(3))
            owner = next(pr for pr in self.prs.values() if sha_of(pr.number) == checks.group(1))
            body = owner.check_runs()
            body["check_runs"] = body["check_runs"][(page - 1) * per_page : page * per_page]
            return self.replies.get("checks", body)
        if method == "PUT" and update:
            return {"message": "Updating pull request branch."}
        raise AssertionError(f"unexpected request {method} {path}")

    def puts(self) -> list[tuple[str, str, dict | None]]:
        return [r for r in self.requests if r[0] != "GET"]

    def touched(self, number: int) -> bool:
        needles = (f"/pulls/{number}", sha_of(number))
        return any(any(needle in path for needle in needles) for _, path, _ in self.requests)


def run_main(api: FakeApi, *flags: str) -> tuple[int, list[str]]:
    out = io.StringIO()
    code = MOD.main(["--repo", REPO, *flags], api=api, out=out)
    return code, out.getvalue().splitlines()


SCENARIOS = {
    "mixed": [Pr(1, "blocked", (("ci", "completed", "failure"),)), Pr(2, "dirty"), Pr(3, "behind"), Pr(4, "behind")],
    "all_behind": [Pr(9, "behind"), Pr(8, "behind"), Pr(7, "behind")],
    "ready": [Pr(1, "clean"), Pr(2, "behind")],
    "waiting": [Pr(1, "blocked", (("ci", "in_progress", None),)), Pr(2, "behind")],
    "no_auto_merge": [Pr(1, "behind", auto_merge=False), Pr(2, "clean")],
    "draft_and_other_base": [Pr(1, "behind", draft=True), Pr(2, "behind", base="dev"), Pr(3, "clean")],
    "blocked": [Pr(1, "blocked"), Pr(2, "behind")],
    "red_only": [Pr(1, "behind", (("ci", "completed", "timed_out"),))],
}


def test_prs_without_auto_merge_are_never_touched():
    api = FakeApi(SCENARIOS["no_auto_merge"])
    code, lines = run_main(api)
    assert code == 0
    assert [line.split()[0] for line in lines] == ["#2"]
    assert not api.touched(1)
    assert api.puts() == []


def test_draft_prs_and_prs_for_another_base_are_ignored():
    api = FakeApi(SCENARIOS["draft_and_other_base"])
    code, lines = run_main(api)
    assert code == 0
    assert [line.split()[0] for line in lines] == ["#3"]
    assert not api.touched(1)
    assert not api.touched(2)
    assert api.puts() == []


def test_no_candidate_prs_is_a_completed_pass_with_one_request():
    api = FakeApi([Pr(1, "behind", auto_merge=False)])
    code, lines = run_main(api)
    assert code == 0
    assert len(api.requests) == 1
    assert "no open non-draft PR" in lines[0]


def test_only_the_lowest_numbered_behind_pr_is_updated_and_the_pass_stops():
    api = FakeApi(SCENARIOS["all_behind"])
    code, lines = run_main(api)
    assert code == 0
    assert api.puts() == [("PUT", f"{PREFIX}/pulls/7/update-branch", {"expected_head_sha": sha_of(7)})]
    assert len(lines) == 1
    assert lines[0].startswith("#7 UPDATED")
    assert not api.touched(8)
    assert not api.touched(9)


def test_update_branch_pins_the_head_sha_read_from_the_pull_not_the_list():
    api = FakeApi([Pr(5, "behind")])
    run_main(api)
    (_, _, fields) = api.puts()[0]
    assert fields == {"expected_head_sha": sha_of(5)}
    assert fields["expected_head_sha"] != STALE_SHA


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "timed_out", "action_required"])
def test_red_pr_is_skipped_and_never_updated(conclusion):
    api = FakeApi([Pr(3, "behind", (("ci", "completed", conclusion),)), Pr(4, "behind")])
    code, lines = run_main(api)
    assert code == 0
    assert lines[0].startswith("#3 RED")
    assert conclusion in lines[0]
    assert lines[1].startswith("#4 UPDATED")
    assert api.puts() == [("PUT", f"{PREFIX}/pulls/4/update-branch", {"expected_head_sha": sha_of(4)})]


def test_a_lone_red_behind_pr_gets_no_put_at_all():
    api = FakeApi(SCENARIOS["red_only"])
    code, lines = run_main(api)
    assert code == 0
    assert lines[0].startswith("#1 RED")
    assert api.puts() == []


def test_red_check_wins_over_a_conflict_and_over_pending_checks():
    runs = (("ci", "completed", "failure"), ("slow", "in_progress", None))
    api = FakeApi([Pr(1, "dirty", runs), Pr(2, "clean")])
    code, lines = run_main(api)
    assert code == 0
    assert lines[0].startswith("#1 RED")
    assert lines[1].startswith("#2 READY")


def test_conflicting_pr_is_skipped_and_the_next_behind_pr_is_updated():
    api = FakeApi([Pr(1, "dirty"), Pr(2, "behind")])
    code, lines = run_main(api)
    assert code == 0
    assert lines[0].startswith("#1 CONFLICT")
    assert lines[1].startswith("#2 UPDATED")
    assert [path for _, path, _ in api.puts()] == [f"{PREFIX}/pulls/2/update-branch"]


@pytest.mark.parametrize(
    "first",
    [
        Pr(1, "blocked", (("ci", "queued", None),)),
        Pr(1, "blocked", (("ci", "in_progress", None),)),
        Pr(1, "clean", (("ci", "completed", "success"), ("slow", "in_progress", None))),
        Pr(1, None),
        Pr(1, "unknown"),
        Pr(1, "blocked", ()),
    ],
    ids=["queued", "in_progress", "clean_with_pending", "state_null", "state_unknown", "no_check_runs_yet"],
)
def test_waiting_pr_stops_the_pass_before_the_next_behind_pr(first):
    api = FakeApi([first, Pr(2, "behind")])
    code, lines = run_main(api)
    assert code == 0
    assert len(lines) == 1
    assert lines[0].startswith("#1 WAITING")
    assert api.puts() == []
    assert not api.touched(2)


def test_behind_pr_is_updated_even_while_its_old_checks_are_running():
    api = FakeApi([Pr(1, "behind", (("ci", "in_progress", None),))])
    code, lines = run_main(api)
    assert code == 0
    assert lines[0].startswith("#1 UPDATED")
    assert len(api.puts()) == 1


def test_ready_pr_stops_the_pass_and_is_not_merged_by_the_tool():
    api = FakeApi(SCENARIOS["ready"])
    code, lines = run_main(api)
    assert code == 0
    assert len(lines) == 1
    assert lines[0].startswith("#1 READY")
    assert api.puts() == []
    assert not api.touched(2)


def test_blocked_pr_with_every_check_green_stops_the_pass():
    api = FakeApi(SCENARIOS["blocked"])
    code, lines = run_main(api)
    assert code == 0
    assert len(lines) == 1
    assert lines[0].startswith("#1 BLOCKED")
    assert api.puts() == []
    assert not api.touched(2)


def test_mixed_train_reports_each_pr_and_updates_exactly_one():
    api = FakeApi(SCENARIOS["mixed"])
    code, lines = run_main(api)
    assert code == 0
    assert [line.split()[0:2] for line in lines] == [["#1", "RED"], ["#2", "CONFLICT"], ["#3", "UPDATED"]]
    assert [path for _, path, _ in api.puts()] == [f"{PREFIX}/pulls/3/update-branch"]
    assert not api.touched(4)


def test_dry_run_reports_the_update_but_sends_no_put():
    api = FakeApi(SCENARIOS["all_behind"])
    code, lines = run_main(api, "--dry-run")
    assert code == 0
    assert len(lines) == 1
    assert lines[0].startswith("#7 WOULD_UPDATE")
    assert api.puts() == []
    assert {method for method, _, _ in api.requests} == {"GET"}


def test_pr_that_lost_auto_merge_after_listing_is_not_updated():
    api = FakeApi([Pr(1, "behind", lost_auto_merge_on_detail=True), Pr(2, "clean")])
    code, lines = run_main(api)
    assert code == 0
    assert lines[0].startswith("#1 SKIPPED")
    assert lines[1].startswith("#2 READY")
    assert api.puts() == []
    assert not any(sha_of(1) in path for _, path, _ in api.requests)


def test_every_page_of_the_list_is_read(monkeypatch):
    monkeypatch.setattr(MOD, "PER_PAGE", 2)
    api = FakeApi([Pr(9, "behind"), Pr(8, "behind"), Pr(7, "behind"), Pr(3, "behind"), Pr(2, "behind")])
    code, lines = run_main(api)
    assert code == 0
    assert lines[0].startswith("#2 UPDATED")
    pages = [int(m.group(2)) for _, path, _ in api.requests if (m := LIST_RE.match(path))]
    assert pages == [1, 2, 3]


@pytest.mark.parametrize("name", sorted(SCENARIOS))
@pytest.mark.parametrize("flags", [(), ("--dry-run",)], ids=["live", "dry_run"])
def test_no_request_reaches_a_merge_or_graphql_endpoint(name, flags):
    api = FakeApi(SCENARIOS[name])
    code, _ = run_main(api, *flags)
    assert code == 0
    assert api.requests
    for method, path, _ in api.requests:
        assert method in {"GET", "PUT"}
        assert "merge" not in path.split("?")[0].split("/")[-1]
        assert "graphql" not in path
        if method == "PUT":
            assert UPDATE_RE.match(path)
            assert not flags


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("PUT", f"{PREFIX}/pulls/1/merge"),
        ("POST", f"{PREFIX}/pulls/1/merge"),
        ("PUT", f"{PREFIX}/pulls/1"),
        ("PATCH", f"{PREFIX}/pulls/1"),
        ("DELETE", f"{PREFIX}/git/refs/heads/x"),
        ("POST", "/graphql"),
        ("GET", "/repos/other/repo/pulls"),
        ("PUT", "/repos/other/repo/pulls/1/update-branch"),
        ("GET", f"{PREFIX}/pulls/1/merge"),
    ],
)
def test_allowlist_refuses_anything_but_reads_and_update_branch(method, path):
    api = FakeApi([])
    call = MOD.guarded(api, REPO)
    with pytest.raises(MOD.ApiError):
        call(method, path, None)
    assert api.requests == []


@pytest.mark.parametrize(
    "fail",
    [
        lambda m, p: m == "GET" and LIST_RE.match(p) is not None,
        lambda m, p: m == "GET" and DETAIL_RE.match(p) is not None,
        lambda m, p: m == "GET" and CHECKS_RE.match(p) is not None,
        lambda m, p: m == "PUT",
    ],
    ids=["list", "detail", "check_runs", "update_branch"],
)
def test_api_error_exits_2_and_stops_at_the_failing_request(fail, capsys):
    api = FakeApi([Pr(1, "behind"), Pr(2, "behind")], fail=fail)
    out = io.StringIO()
    code = MOD.main(["--repo", REPO], api=api, out=out)
    assert code == 2
    assert "API error" in capsys.readouterr().err
    assert fail(*api.requests[-1][:2])
    assert "UPDATED" not in out.getvalue()
    assert not api.touched(2)


@pytest.mark.parametrize(
    "replies",
    [
        {"list": {"not": "a list"}},
        {"detail": []},
        {"detail": {"head": {"sha": "abc"}, "mergeable_state": "behind", "state": "open"}},
        {"detail": {"head": {"sha": sha_of(1)}, "mergeable_state": 7}},
        {"checks": {"check_runs": "nope"}},
        {"checks": {"check_runs": [{"name": "ci"}]}},
    ],
    ids=["list_shape", "detail_shape", "bad_sha", "bad_state_type", "checks_shape", "check_run_fields"],
)
def test_malformed_responses_exit_2_and_send_no_put(replies, capsys):
    api = FakeApi([Pr(1, "behind")], replies=replies)
    code = MOD.main(["--repo", REPO], api=api, out=io.StringIO())
    assert code == 2
    assert "API error" in capsys.readouterr().err
    assert api.puts() == []


def test_gh_api_runs_an_argument_list_and_never_a_shell(monkeypatch):
    seen = {}

    def fake_run(command, **kwargs):
        seen["command"] = command
        seen["kwargs"] = kwargs
        return subprocess.CompletedProcess(command, 0, stdout='{"ok": true}', stderr="")

    monkeypatch.setattr(MOD.subprocess, "run", fake_run)
    path = f"{PREFIX}/pulls/1/update-branch"
    assert MOD.gh_api("PUT", path, {"expected_head_sha": sha_of(1)}) == {"ok": True}
    assert seen["command"] == ["gh", "api", "--method", "PUT", path, "-f", f"expected_head_sha={sha_of(1)}"]
    assert isinstance(seen["command"], list)
    assert not seen["kwargs"].get("shell")
    assert "graphql" not in " ".join(seen["command"])


@pytest.mark.parametrize(
    "outcome",
    [
        subprocess.CompletedProcess([], 1, stdout="", stderr="HTTP 422: head sha changed\nmore"),
        subprocess.CompletedProcess([], 0, stdout="<html>", stderr=""),
        FileNotFoundError("gh"),
        subprocess.TimeoutExpired("gh", 60),
    ],
    ids=["nonzero_exit", "not_json", "gh_missing", "timeout"],
)
def test_gh_api_failures_become_api_errors(monkeypatch, outcome):
    def fake_run(command, **kwargs):
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(MOD.subprocess, "run", fake_run)
    with pytest.raises(MOD.ApiError):
        MOD.gh_api("GET", f"{PREFIX}/pulls", sleep=lambda _: None)


@pytest.mark.parametrize("repo", ["subhft", "a/b/c", "o/n; rm -rf /", "o/n --paginate", ""])
def test_repo_argument_must_be_owner_slash_name(repo):
    api = FakeApi([Pr(1, "behind")])
    with pytest.raises(SystemExit) as stop:
        MOD.main(["--repo", repo], api=api, out=io.StringIO())
    assert stop.value.code == 2
    assert api.requests == []
