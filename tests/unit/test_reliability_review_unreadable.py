"""scripts/reliability_review_pack.py: a report that cannot be read is not a report that never was."""

from __future__ import annotations

import datetime as dt
import json
import os
import time
from pathlib import Path

import pytest

from scripts import reliability_review_pack as pack

START, END = dt.date(2026, 11, 1), dt.date(2026, 11, 30)


def test_an_unreadable_day_is_counted_as_unknown(tmp_path: Path) -> None:
    (tmp_path / "daily").mkdir()
    (tmp_path / "daily/2026-11-02.json").write_text(json.dumps({"summary": {"overall": "pass"}}))
    (tmp_path / "daily/2026-11-03.json").write_text('{"summary": {"over')

    found = pack._summarize_soak(pack._collect_daily_reports(tmp_path, START, END), tmp_path, 2026, 11)

    assert found["daily_days"] == 2
    assert found["daily_overall_counts"] == {"pass": 1, "warn": 0, "fail": 0, "unknown": 1}


def test_an_older_report_is_not_shown_as_the_latest(tmp_path: Path) -> None:
    checks = tmp_path / "checks"
    checks.mkdir()
    (checks / "check_20261101.json").write_text(json.dumps({"result": {"overall": "pass"}}))
    assert pack._summarize_drift(tmp_path, 2026, 11)["latest_overall"] == "pass"

    (checks / "check_20261102.json").write_text("")

    found = pack._summarize_drift(tmp_path, 2026, 11)
    assert found["latest_overall"] != "pass"
    assert found["latest"]["path"].endswith("check_20261102.json")


def test_an_unreadable_report_is_counted_in_its_month(tmp_path: Path) -> None:
    readable = json.dumps({"generated_at": "2026-11-02T06:00:00Z", "result": {"overall": "pass"}})
    for folder, names in {
        "checks": ("check_20261102T060000Z.json", "check_20261103T060000Z.json", "check_20261203T060000Z.json"),
        "weekly": (
            "week_2026-10-26_2026-11-01.json",
            "week_2026-11-02_2026-11-08.json",
            "week_2026-11-26_2026-12-02.json",
        ),
    }.items():
        (tmp_path / folder).mkdir()
        for name, text in zip(names, (readable, '{"result": {"over', ""), strict=True):
            (tmp_path / folder / name).write_text(text)

    drift = pack._summarize_drift(tmp_path, 2026, 11)
    assert drift["overall_counts"] == {"pass": 1, "warn": 0, "fail": 0, "unknown": 1}
    assert pack._summarize_soak([], tmp_path, 2026, 11)["reports_in_month"]["weekly"] == 2


def _month(root: Path, days: int = 2) -> None:
    """A full month of good reports: two of every kind, and the given number of days."""
    good = {"result": {"overall": "pass"}, "summary": {"overall": "pass"}, "execution": {"status": "pass"}}
    good |= {"status": "pass", "checks": [{"id": "wal_backlog_max_24h", "status": "pass", "value": 1}]}
    for folder, name in {
        "soak/daily": "2026-11-{:02d}.json",
        "soak/weekly": "week_2026-11-{:02d}_2026-11-08.json",
        "soak/canary": "canary_2026-11-{:02d}.json",
        "deploy/checks": "check_202611{:02d}.json",
        "deploy/release_channel/decisions": "release_gate_202611{:02d}.json",
        "deploy/release_channel/promotions": "stable_202611{:02d}.json",
        "guard/checks": "check_202611{:02d}.json",
        "guard/runs": "run_202611{:02d}.json",
        "guard/suites": "suite_202611{:02d}.json",
        "feature": "feature_canary_202611{:02d}.json",
        "callback": "callback_latency_202611{:02d}.json",
        "out/drill_checks": "drill_202611{:02d}.json",
    }.items():
        (root / folder).mkdir(parents=True)
        for day in range(1, 1 + (days if folder == "soak/daily" else 2)):
            report = {**good, "generated_at": f"2026-11-{day:02d}T06:00:00Z"}
            (root / folder / name.format(day)).write_text(json.dumps(report))


def _review(root: Path) -> int:
    folders = {"soak": "soak", "deploy": "deploy", "query-guard": "guard", "feature-canary": "feature"}
    folders |= {"callback-latency": "callback", "output": "out"}
    options = [text for name, folder in folders.items() for text in (f"--{name}-dir", str(root / folder))]
    return pack.main(
        ["--month", "2026-11", "--project-root", str(root), "--disk-path", ".", *options, "--min-disk-free-gb", "0"]
    )


@pytest.mark.parametrize(
    ("days", "cut", "code"),
    [
        (2, "", 0),
        (1, "soak/daily/2026-11-01.json", 2),
        (2, "soak/daily/2026-11-01.json", 1),
        (2, "soak/weekly/week_2026-11-01_2026-11-08.json", 1),
        (2, "soak/canary/canary_2026-11-01.json", 1),
        (2, "deploy/checks/check_20261101.json", 1),
        (2, "deploy/release_channel/decisions/release_gate_20261101.json", 1),
        (2, "deploy/release_channel/promotions/stable_20261101.json", 1),
        (2, "guard/checks/check_20261101.json", 1),
        (2, "guard/runs/run_20261101.json", 1),
        (2, "guard/suites/suite_20261101.json", 1),
        (2, "feature/feature_canary_20261101.json", 1),
        (2, "callback/callback_latency_20261101.json", 1),
        (2, "callback/callback_latency_20261102.json", 1),
    ],
)
def test_a_cut_report_never_makes_the_review_greener(tmp_path: Path, days: int, cut: str, code: int) -> None:
    _month(tmp_path, days)
    if cut:
        text = (tmp_path / cut).read_text()
        (tmp_path / cut).write_text(text[: len(text) // 2])

    assert _review(tmp_path) == code


@pytest.mark.parametrize("folder", ["guard/runs", "guard/suites", "guard/checks", "feature", "callback"])
def test_a_cut_report_counts_towards_no_minimum(tmp_path: Path, folder: str) -> None:
    _month(tmp_path)
    for file in (tmp_path / folder).glob("*.json"):
        file.write_text("")
    _review(tmp_path)

    report = json.loads(next((tmp_path / "out").glob("monthly_*.json")).read_text())
    failed = {check["id"] for check in report["result"]["checks"] if check["status"] != "pass"}
    kind = {"guard/runs": "query_guard_min_runs", "guard/suites": "query_guard_min_suite_runs"}
    kind |= {"guard/checks": "query_guard_check_present", "feature": "feature_canary_min_runs"}
    assert {"no_unknown_reports", kind.get(folder, "callback_latency_min_runs")} <= failed


def test_a_promotion_as_the_guard_writes_it_is_readable(tmp_path: Path) -> None:
    """release_channel_guard stamps a promotion with promoted_at and gives it no generated_at."""
    _month(tmp_path)
    for file in (tmp_path / "deploy/release_channel/promotions").glob("*.json"):
        file.write_text(json.dumps({"change_id": "c1", "promoted_at": "2026-11-05T14:00:00+08:00"}))

    found = pack._summarize_release_channel(tmp_path / "deploy", 2026, 11)

    assert (found["promotions_in_month"], found["unknown_in_month"]) == (2, 0)
    assert _review(tmp_path) == 0


@pytest.mark.parametrize(
    ("name", "month"),
    [
        ("release_gate_20261115T060000Z_rollback-to-2026-10-01", (2026, 11)),
        ("stable_20261115T060000Z_20261001", (2026, 11)),
        ("feature_canary_20261130T190000Z", (2026, 12)),
        ("check_20261130T150000Z", (2026, 11)),
        ("check_20261130T250000Z", None),
        ("week_2026-11-26_2026-12-02", (2026, 12)),
        ("canary_2026-10-28_2026-11-03", (2026, 11)),
        ("check_latest", None),
        ("check_latest-2026-10-01", None),
    ],
)
def test_a_cut_report_belongs_to_the_month_it_was_written_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, month: tuple[int, int] | None
) -> None:
    """The guards stamp file names in UTC and generated_at in local time."""
    monkeypatch.setenv("TZ", "Asia/Taipei")
    time.tzset()
    file = tmp_path / f"{name}.json"
    file.write_text("")
    changed = dt.datetime(2026, 9, 9, 12, tzinfo=dt.timezone.utc).timestamp()
    os.utime(file, (changed, changed))
    try:
        assert pack._month_of_file(file) == (month or (2026, 9))
    finally:
        monkeypatch.undo()
        time.tzset()


def test_a_link_to_a_file_that_is_gone_is_an_unreadable_report(tmp_path: Path) -> None:
    _month(tmp_path)
    (tmp_path / "deploy/checks/check_latest.json").symlink_to(tmp_path / "gone.json")

    assert _review(tmp_path) != 0
    assert next((tmp_path / "out").glob("monthly_*.json")).is_file()


def test_a_file_that_hides_its_date_counts_in_the_month_asked_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A folder that can be listed but not entered shows the names of its files and nothing else."""
    _month(tmp_path)
    (tmp_path / "deploy/checks/check_latest.json").write_text("")

    def refused(self: Path) -> os.stat_result:
        raise PermissionError(13, "Permission denied", str(self))

    monkeypatch.setattr(Path, "lstat", refused)
    assert pack._summarize_drift(tmp_path / "deploy", 2026, 11)["unknown_in_month"] == 1
    assert pack._summarize_drift(tmp_path / "deploy", 2026, 10)["unknown_in_month"] == 1


@pytest.mark.parametrize(
    "link",
    [
        "soak/daily/2026-11-04.json",
        "deploy/checks/check_20261104T000000Z.json",
        "deploy/release_channel/promotions/stable_20261104T000000Z_c.json",
    ],
)
def test_a_link_to_itself_is_an_unreadable_report(tmp_path: Path, link: str) -> None:
    _month(tmp_path)
    (tmp_path / link).symlink_to(tmp_path / link)
    assert _review(tmp_path) != 0


def test_a_cut_drill_does_not_hide_the_failed_one_before_it(tmp_path: Path) -> None:
    _month(tmp_path)
    drills = tmp_path / "out/drill_checks"
    (drills / "drill_20261102.json").write_text("")
    assert _review(tmp_path) == 1, "the last known drill passed"

    (drills / "drill_20261101.json").write_text(json.dumps({"status": "fail"}))
    assert _review(tmp_path) == 2


@pytest.mark.parametrize(
    "folder", ["soak/daily", "soak/weekly", "deploy/release_channel/promotions", "guard/runs", "feature"]
)
def test_a_folder_that_cannot_be_listed_is_not_an_empty_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, folder: str
) -> None:
    _month(tmp_path)
    plain = os.listdir

    def listdir(path: Path) -> list[str]:
        if Path(path) == tmp_path / folder:
            raise PermissionError(13, "Permission denied", str(path))
        return plain(path)

    monkeypatch.setattr(pack.os, "listdir", listdir)
    assert _review(tmp_path) != 0


@pytest.mark.parametrize(("written", "month"), [("2026-11-02", 11), ("2026-10-30", 10), ("2026-12-20", 10)])
def test_a_weekly_report_belongs_to_the_month_after_its_last_day_when_it_was_written_then(
    tmp_path: Path, written: str, month: int
) -> None:
    """A week that ends on Friday 30 October is reported on Monday 2 November; a copy made much later says nothing."""
    file = tmp_path / "week_2026-10-26_2026-10-30.json"
    file.write_text("")
    changed = dt.datetime.fromisoformat(f"{written}T12:00:00").timestamp()
    os.utime(file, (changed, changed))
    assert pack._month_of_file(file) == (2026, month)


@pytest.mark.parametrize(
    "name", ["check_20261131.json", "check_20261301T000000Z.json", "week_2026-11-02_2026-11-31.json"]
)
def test_a_name_with_a_day_that_does_not_exist_falls_back_to_the_last_change(tmp_path: Path, name: str) -> None:
    file = tmp_path / name
    file.write_text("")
    changed = dt.datetime.fromisoformat("2026-11-20T12:00:00").timestamp()
    os.utime(file, (changed, changed))
    assert pack._month_of_file(file) == (2026, 11)


@pytest.mark.parametrize(
    ("older", "newer"),
    [
        ("canary_2026-11-11_2026-11-20", "canary_2026-11-01_2026-11-30"),
        ("canary_2026-11-21_2026-11-30", "canary_2026-11-01_2026-11-30"),
        ("week_2026-11-23_2026-11-29", "week_2026-11-02_2026-11-30"),
    ],
)
def test_a_wider_window_that_ends_later_is_the_newest(tmp_path: Path, older: str, newer: str) -> None:
    for number, name in enumerate((older, newer)):
        file = tmp_path / f"{name}.json"
        file.write_text(json.dumps({"status": "pass"}) if name == older else "{")
        os.utime(file, (1_796_000_000 + number, 1_796_000_000 + number))
    latest = pack._latest_json(sorted(tmp_path.glob("*.json")))
    assert latest is not None and latest["path"].endswith(f"{newer}.json") and latest["report"] == {}
