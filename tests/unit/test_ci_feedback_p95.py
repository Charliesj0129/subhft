"""Feedback percentile from GitHub Actions metadata (scripts/ci_feedback_p95.py)."""

import json
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from scripts import ci_feedback_p95 as fb

ROOT = Path(__file__).resolve().parents[2]
CREATED = "2026-12-10T10:00:00Z"
UNIT10_SECONDS = [653, 668, 669, 752, 780, 827, 864, 903, 903, 910, 924, 981, 999, 1003, 1086, 1112, 1123]


def stamp(base, seconds):
    moment = datetime.fromisoformat(base.replace("Z", "+00:00")) + timedelta(seconds=seconds)
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def job(name, started, finished, conclusion="success", attempt=1):
    return {
        "name": name,
        "run_attempt": attempt,
        "conclusion": conclusion,
        "started_at": stamp(CREATED, started),
        "completed_at": stamp(CREATED, finished),
    }


def run(run_id, status="completed"):
    return {"id": run_id, "status": status, "created_at": CREATED}


PATTERN = re.compile("Critical Tests")


def test_nearest_rank_reproduces_the_unit_10_full_job_sample():
    assert fb.nearest_rank(UNIT10_SECONDS, 95) == 1123
    assert fb.nearest_rank(UNIT10_SECONDS, 50) == 903


def test_nearest_rank_of_one_sample_is_that_sample():
    assert fb.nearest_rank([7.5], 95) == 7.5


@pytest.mark.parametrize("percentile", [0, -5, 100.5])
def test_percentile_outside_zero_to_one_hundred_is_refused(percentile):
    with pytest.raises(ValueError, match="percentile"):
        fb.nearest_rank([1.0], percentile)


def test_percentile_of_no_samples_is_refused():
    with pytest.raises(ValueError, match="no samples"):
        fb.nearest_rank([], 95)


def test_feedback_runs_from_run_creation_to_the_last_matching_job_and_includes_queue():
    jobs = [job("Critical Tests (shard 1/5)", 12, 70), job("Critical Tests (shard 2/5)", 30, 95), job("Lint", 5, 400)]
    sample = fb.run_sample(run(1), jobs, PATTERN)
    assert isinstance(sample, fb.Sample)
    assert sample.feedback_seconds == 95
    assert sample.queue_seconds == 30
    assert sample.job_seconds == 65


def test_a_failed_shard_still_counts_as_feedback_and_marks_the_run_failed():
    jobs = [job("Critical Tests (shard 1/5)", 5, 40, conclusion="failure"), job("Critical Tests (shard 2/5)", 5, 60)]
    sample = fb.run_sample(run(1), jobs, PATTERN)
    assert isinstance(sample, fb.Sample)
    assert sample.conclusion == "failure"
    assert sample.feedback_seconds == 60


def test_cancelled_or_skipped_matching_job_gives_no_signal_and_is_excluded():
    assert (
        fb.run_sample(run(1), [job("Critical Tests", 5, 40, conclusion="cancelled")], PATTERN)
        == "matching job cancelled or skipped"
    )
    assert (
        fb.run_sample(run(1), [job("Critical Tests", 5, 40, conclusion="skipped")], PATTERN)
        == "matching job cancelled or skipped"
    )


def test_run_without_a_matching_job_is_excluded_not_counted_as_fast():
    assert fb.run_sample(run(1), [job("Lint", 5, 40)], PATTERN) == "no matching job"


def test_run_still_in_progress_is_excluded():
    assert fb.run_sample(run(1, status="in_progress"), [job("Critical Tests", 5, 40)], PATTERN) == "not completed"


def test_only_the_first_attempt_counts():
    jobs = [job("Critical Tests", 5, 50), job("Critical Tests", 900, 990, attempt=2)]
    sample = fb.run_sample(run(1), jobs, PATTERN)
    assert isinstance(sample, fb.Sample)
    assert sample.feedback_seconds == 50


def test_rerun_only_attempt_leaves_the_run_without_a_first_attempt_sample():
    assert fb.run_sample(run(1), [job("Critical Tests", 900, 990, attempt=2)], PATTERN) == "no matching job"


def test_measure_counts_every_exclusion_reason():
    runs = [run(1), run(2), run(3), run(4, status="in_progress")]
    jobs = {
        "1": [job("Critical Tests", 3, 80)],
        "2": [job("Critical Tests", 3, 80, conclusion="cancelled")],
        "3": [job("Lint", 3, 80)],
        "4": [],
    }
    measurement = fb.measure(runs, jobs, PATTERN)
    assert [s.run_id for s in measurement.samples] == [1]
    assert measurement.excluded == {"matching job cancelled or skipped": 1, "no matching job": 1, "not completed": 1}


def unit10_metadata():
    runs = [run(i) for i in range(len(UNIT10_SECONDS))]
    jobs = {str(i): [job("Tests & Coverage", 4, seconds)] for i, seconds in enumerate(UNIT10_SECONDS)}
    return runs, jobs


def test_summary_over_the_unit_10_sample_reports_p95_1123_and_misses_the_target():
    runs, jobs = unit10_metadata()
    summary = fb.summarise(fb.measure(runs, jobs, re.compile("Tests & Coverage")), 95)
    assert summary["samples"] == 17
    assert summary["feedback_seconds_percentile"] == 1123
    assert summary["queue_seconds_percentile"] == 4


def save(tmp_path, runs, jobs):
    path = tmp_path / "meta.json"
    path.write_text(json.dumps({"runs": runs, "jobs": jobs}))
    return path


def test_main_exits_one_when_the_percentile_is_above_the_target(tmp_path, capsys):
    path = save(tmp_path, *unit10_metadata())
    code = fb.main(["--input", str(path), "--job-pattern", "Tests & Coverage", "--target-seconds", "120"])
    assert code == fb.EXIT_OVER_TARGET
    assert "NOT MET" in capsys.readouterr().out


def test_main_exits_zero_when_the_percentile_is_within_the_target(tmp_path, capsys):
    path = save(tmp_path, *unit10_metadata())
    code = fb.main(["--input", str(path), "--job-pattern", "Tests & Coverage", "--target-seconds", "1200"])
    assert code == fb.EXIT_OK
    assert "MET" in capsys.readouterr().out


def test_main_warns_that_a_small_sample_makes_p95_the_maximum(tmp_path, capsys):
    path = save(tmp_path, *unit10_metadata())
    fb.main(["--input", str(path), "--job-pattern", "Tests & Coverage"])
    assert "close to the maximum" in capsys.readouterr().out


def test_main_json_output_carries_the_exclusion_counts(tmp_path, capsys):
    runs, jobs = unit10_metadata()
    runs.append(run(99))
    jobs["99"] = []
    path = save(tmp_path, runs, jobs)
    fb.main(["--input", str(path), "--job-pattern", "Tests & Coverage", "--json"])
    summary = json.loads(capsys.readouterr().out)
    assert summary["excluded"] == {"no matching job": 1}
    assert summary["samples"] == 17


def test_main_fails_with_exit_two_when_fewer_samples_than_required(tmp_path):
    path = save(tmp_path, *unit10_metadata())
    code = fb.main(["--input", str(path), "--job-pattern", "Tests & Coverage", "--min-samples", "50"])
    assert code == fb.EXIT_USAGE


def test_main_fails_with_exit_two_when_no_run_has_the_job(tmp_path):
    path = save(tmp_path, *unit10_metadata())
    code = fb.main(["--input", str(path), "--job-pattern", "Critical Tests", "--min-samples", "1"])
    assert code == fb.EXIT_USAGE


def test_main_fails_with_exit_two_on_unreadable_input(tmp_path, capsys):
    code = fb.main(["--input", str(tmp_path / "absent.json"), "--job-pattern", "x"])
    assert code == fb.EXIT_USAGE
    assert "cannot read" in capsys.readouterr().err


def test_main_fails_with_exit_two_on_an_invalid_pattern(tmp_path):
    path = save(tmp_path, *unit10_metadata())
    assert fb.main(["--input", str(path), "--job-pattern", "("]) == fb.EXIT_USAGE


def test_save_writes_the_metadata_that_input_reads_back(tmp_path, monkeypatch, capsys):
    runs, jobs = unit10_metadata()
    monkeypatch.setattr(fb, "default_repo", lambda: "owner/name")
    monkeypatch.setattr(fb, "fetch_runs", lambda *args: runs)
    monkeypatch.setattr(fb, "fetch_jobs", lambda _fetch, _repo, run_id: jobs[str(run_id)])
    saved = tmp_path / "saved.json"
    assert fb.main(["--job-pattern", "Tests & Coverage", "--save", str(saved), "--json"]) == fb.EXIT_OK
    live = json.loads(capsys.readouterr().out)
    assert fb.main(["--input", str(saved), "--job-pattern", "Tests & Coverage", "--json"]) == fb.EXIT_OK
    assert json.loads(capsys.readouterr().out) == live


class Pages:
    def __init__(self, pages):
        self.pages = pages
        self.paths = []

    def __call__(self, path):
        self.paths.append(path)
        number = int(re.search(r"[?&]page=(\d+)", path).group(1))
        return self.pages[number - 1] if number <= len(self.pages) else {}


def test_runs_are_read_page_by_page_until_the_limit():
    full = {"workflow_runs": [{"id": n} for n in range(fb.PAGE_SIZE)]}
    fetch = Pages([full, {"workflow_runs": [{"id": 1000}, {"id": 1001}]}])
    runs = fb.fetch_runs(fetch, "o/n", "ci.yml", "pull_request", 102)
    assert len(runs) == 102
    assert "status=completed" in fetch.paths[0]
    assert "event=pull_request" in fetch.paths[0]


def test_run_listing_stops_at_a_short_page():
    fetch = Pages([{"workflow_runs": [{"id": 1}]}])
    assert fb.fetch_runs(fetch, "o/n", "ci.yml", "pull_request", 100) == [{"id": 1}]
    assert len(fetch.paths) == 1


def test_jobs_are_read_with_every_attempt_and_every_page():
    full = {"jobs": [{"name": str(n)} for n in range(fb.PAGE_SIZE)]}
    fetch = Pages([full, {"jobs": [{"name": "last"}]}])
    jobs = fb.fetch_jobs(fetch, "o/n", 7)
    assert len(jobs) == fb.PAGE_SIZE + 1
    assert "filter=all" in fetch.paths[0]


def test_unknown_flag_exits_two():
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts/ci_feedback_p95.py"), "--no-such-flag"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
