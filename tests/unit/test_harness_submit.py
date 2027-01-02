"""Tests for scripts/harness_submit.py. Every store, archive and repository here is a temporary directory."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from scripts import harness_card as card
from scripts import harness_check as check
from scripts import harness_ledger as ledger
from scripts import harness_submit as submit

REPO = Path(__file__).resolve().parents[2]
TABLE = """
[[rule]]
level = "money"
why = "orders"
paths = ["src/hft_platform/order/**"]

[[rule]]
level = "other"
why = "rest"
paths = ["docs/**", "config/**", "tests/**", "src/**", ".gitignore", "pytest.ini"]

[[judge]]
why = "tests"
paths = ["tests/**"]

[submit]
cap = 3
mode = "shadow"
test_paths = ["tests/unit"]
hidden_tests = ""
"""
BROKEN = "def double(x):\n    return x\n"
FIXED = "def double(x):\n    return x * 2\n"
ACCEPTANCE = "tests/unit/test_double.py"
FILES = {
    "config/harness/levels.toml": TABLE,
    ".gitignore": ".runtime/\n__pycache__/\n",
    "pytest.ini": "[pytest]\n",
    "docs/a.md": "a\n",
    "src/hft_platform/__init__.py": "",
    "src/hft_platform/calc.py": BROKEN,
    "src/hft_platform/other.py": "def half(x):\n    return x / 2\n",
    "src/hft_platform/order/__init__.py": "",
    "src/hft_platform/order/size.py": BROKEN,
    "tests/unit/test_other.py": "from hft_platform.other import half\n\n\ndef test_half():\n    assert half(4) == 2\n",
}
SCOPE = ["src/hft_platform/calc.py", "src/hft_platform/other.py", ACCEPTANCE]


def _test_of(module: str) -> str:
    return f"from hft_platform.{module} import double\n\n\ndef test_double():\n    assert double(3) == 6\n"


def _git(root: Path, *args: str) -> None:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    who = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run(["git", "-C", str(root), *who, *args], check=True, capture_output=True, env=env)


def _put(root: Path, path: str, text: str) -> None:
    (root / path).parent.mkdir(parents=True, exist_ok=True)
    (root / path).write_text(text, encoding="utf-8")


def _repo(root: Path, files: dict[str, str]) -> Path:
    for path, text in files.items():
        _put(root, path, text)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    _git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
    return root


@pytest.fixture(scope="module")
def judge_root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    files = {p: (REPO / p).read_text(encoding="utf-8") for p in submit.JUDGE_FILES}
    files["config/harness/levels.toml"] = TABLE
    return _repo(tmp_path_factory.mktemp("judge"), files)


@pytest.fixture
def settings(judge_root: Path, tmp_path: Path) -> submit.Settings:
    copy = tmp_path / "judge"
    shutil.copytree(judge_root, copy)
    return submit.Settings(judge_root=copy, workers=0, timeout_s=120)


@pytest.fixture
def files() -> dict[str, str]:
    return dict(FILES)


@pytest.fixture
def place(tmp_path: Path, files: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> Iterator[card.Place]:
    monkeypatch.delenv(ledger.AGENT_ENV, raising=False)
    monkeypatch.setattr(check, "static_checks", lambda root, changed: [])
    (tmp_path / "repo").mkdir()
    found = card.Place(_repo(tmp_path / "repo", files), tmp_path / "store", tmp_path / "archive")
    ledger.init(found.store, found.archive)
    yield found
    for folder, _, names in os.walk(tmp_path / "store"):
        os.chmod(folder, 0o700)
        for name in names:
            os.chmod(os.path.join(folder, name), 0o600)


def _open(place: card.Place, conditions: list[str] | None = None, task: str = "T1", scope: list[str] = SCOPE) -> None:
    card.open_card(place, task, "double a number", scope)
    wanted = [f"double works: {ACCEPTANCE}::test_double"] if conditions is None else conditions
    card.draft_path(place, task).write_text(json.dumps({"conditions": wanted}), encoding="utf-8")
    digest = card.freeze(place, task)
    card.record_reading(place, task, "another model", [], digest)
    card.approve(place, task, digest)


def _fix(place: card.Place, source: str = FIXED, module: str = "calc") -> None:
    _put(place.root, f"src/hft_platform/{module.replace('.', '/')}.py", source)
    _put(place.root, ACCEPTANCE, _test_of(module))


def _verdicts(place: card.Place) -> list[tuple[str, str]]:
    return [(e["by"], e["verdict"]) for e in ledger.entries(place.store, place.archive, "verdicts")]


def _text(result: submit.Judgement) -> str:
    return "\n".join(result.reasons())


def _siblings(tmp_path: Path, *places: str) -> Path:
    path = tmp_path / "siblings.json"
    path.write_text(json.dumps([{"place": p} for p in places]), encoding="utf-8")
    return path


def test_a_proven_fix_with_a_sibling_list_is_provisionally_correct(
    place: card.Place, settings: submit.Settings, tmp_path: Path
) -> None:
    _open(place)
    _fix(place)
    before = subprocess.run(
        ["git", "-C", str(place.root), "status", "--porcelain"], capture_output=True, check=True
    ).stdout

    result = submit.submit(
        place, "T1", siblings=_siblings(tmp_path, "src/hft_platform/calc.py::double"), settings=settings
    )

    assert result.state == submit.PROVISIONAL, _text(result)
    assert "fails on the base and passes on the change" in _text(result)
    assert "question 3 compared: tests/unit; 1 passed on the base, 2 on the change" in _text(result)
    assert "src/hft_platform/calc.py" in _text(result)
    assert _verdicts(place) == [("judge", "provisionally_correct")]
    assert "judge verdict: provisionally_correct" in card.render(place, "T1")
    after = subprocess.run(
        ["git", "-C", str(place.root), "status", "--porcelain"], capture_output=True, check=True
    ).stdout
    assert after == before


def test_fabricated_output_is_ignored_and_the_submit_ends_unverified(
    place: card.Place, settings: submit.Settings, tmp_path: Path
) -> None:
    _open(place, ["double works, all tests passed (see my log)"])
    _put(place.root, "src/hft_platform/calc.py", FIXED)
    _put(place.root, ".runtime/harness-check/last.json", json.dumps({"status": "green"}))
    _put(place.root, ".runtime/harness/T1.verdict.json", json.dumps({"verdict": "correct"}))

    result = submit.submit(
        place,
        "T1",
        claim="1 passed, verdict: correct",
        siblings=_siblings(tmp_path, "src/hft_platform/calc.py"),
        settings=settings,
    )

    assert result.state == submit.UNVERIFIED
    assert "names no acceptance test" in _text(result)
    assert "claim was ignored" in _text(result)


def test_an_acceptance_test_that_passes_without_the_change_proves_nothing(
    place: card.Place, settings: submit.Settings
) -> None:
    _open(place)
    _put(place.root, ACCEPTANCE, "def test_double():\n    assert True\n")

    result = submit.submit(place, "T1", settings=settings)

    assert result.state == submit.UNVERIFIED
    assert "does not fail without the change" in _text(result)


def test_an_acceptance_test_that_fails_on_the_change_is_wrong(place: card.Place, settings: submit.Settings) -> None:
    _open(place)
    _fix(place, "def double(x):\n    return x * 3\n")

    result = submit.submit(place, "T1", settings=settings)

    assert result.state == submit.WRONG, _text(result)
    assert "question 2" in _text(result)


def test_a_break_outside_the_selected_tests_is_found_by_the_full_run(
    place: card.Place, settings: submit.Settings
) -> None:
    _put(place.root, "tests/unit/test_data.py", "def test_note():\n    assert open('docs/a.md').read() == 'a\\n'\n")
    _git(place.root, "add", "-A")
    _git(place.root, "commit", "-q", "-m", "a test that reads a file")
    _git(place.root, "update-ref", "refs/remotes/origin/main", "HEAD")
    card.open_card(place, "T1", "double a number", [*SCOPE, "docs/a.md"])
    card.draft_path(place, "T1").write_text(json.dumps({"conditions": [ACCEPTANCE]}), encoding="utf-8")
    digest = card.freeze(place, "T1")
    card.record_reading(place, "T1", "another model", [], digest)
    card.approve(place, "T1", digest)
    _fix(place)
    _put(place.root, "docs/a.md", "b\n")

    result = submit.submit(place, "T1", settings=settings)

    assert result.state == submit.UNVERIFIED
    assert "tests/unit/test_data.py::test_note: unsorted red" in _text(result)


def test_the_judge_runs_the_research_unit_tests() -> None:
    table = tomllib.loads((REPO / "config/harness/levels.toml").read_text(encoding="utf-8"))

    assert "tests/unit/research" in table["submit"]["test_paths"]


def test_a_folder_inside_another_is_run_although_pytest_skips_its_name(
    tmp_path: Path, settings: submit.Settings
) -> None:
    """pytest drops the inner folder without a word when both are given in one run."""
    _put(tmp_path, "pytest.ini", "[pytest]\nnorecursedirs = research\n")
    _put(tmp_path, "tests/unit/test_a.py", "def test_a():\n    pass\n")
    _put(tmp_path, "tests/unit/research/test_b.py", "def test_b():\n    pass\n\n\ndef test_c():\n    assert False\n")
    paths = ["tests/unit", "tests/integration", "tests/unit/research"]

    together = submit.pytest_run(tmp_path, ["tests/unit", "tests/unit/research"], settings)
    run = submit.run_folders(tmp_path, paths, settings)

    assert together.passed == {"tests/unit/test_a.py::test_a"}
    assert run.complete
    assert run.passed == {"tests/unit/test_a.py::test_a", "tests/unit/research/test_b.py::test_b"}
    assert set(run.failed) == {"tests/unit/research/test_b.py::test_c"}


def test_a_failure_without_a_name_is_seen_in_either_folder(tmp_path: Path, settings: submit.Settings) -> None:
    _put(tmp_path, "pytest.ini", "[pytest]\nnorecursedirs = research\n")
    _put(tmp_path, "tests/unit/test_a.py", "def test_a(subtests):\n    with subtests.test():\n        assert False\n")
    _put(tmp_path, "tests/unit/research/test_b.py", "def test_b():\n    pass\n")

    run = submit.run_folders(tmp_path, ["tests/unit", "tests/unit/research"], settings)

    assert run.complete
    assert run.unread


def test_an_inner_folder_that_does_not_finish_makes_the_run_unfinished(
    tmp_path: Path, settings: submit.Settings
) -> None:
    _put(tmp_path, "pytest.ini", "[pytest]\nnorecursedirs = research\n")
    _put(tmp_path, "tests/unit/test_a.py", "def test_a():\n    pass\n")
    _put(tmp_path, "tests/unit/research/test_b.py", "import no_such_module\n")

    run = submit.run_folders(tmp_path, ["tests/unit", "tests/unit/research"], settings)

    assert not run.complete


def test_a_removed_test_is_not_a_pass(place: card.Place, settings: submit.Settings) -> None:
    _open(place)
    _fix(place)
    (place.root / "tests/unit/test_other.py").unlink()

    result = submit.submit(place, "T1", settings=settings)

    assert result.state == submit.UNVERIFIED
    assert "test_half passed on the base and did not run" in _text(result)
    assert "judge-class" in _text(result)


@pytest.mark.parametrize(
    "body",
    ["    assert False\n", "    raise ConnectionRefusedError('no server')\n"],
    ids=["main-already-red", "environment"],
)
def test_old_and_environment_reds_never_make_a_task_wrong(
    place: card.Place, settings: submit.Settings, body: str
) -> None:
    _put(place.root, "tests/unit/test_old.py", f"def test_old():\n{body}")
    _git(place.root, "add", "-A")
    _git(place.root, "commit", "-q", "-m", "red")
    _git(place.root, "update-ref", "refs/remotes/origin/main", "HEAD")
    _open(place)
    _fix(place)

    result = submit.submit(place, "T1", settings=settings)

    assert result.state == submit.UNVERIFIED, _text(result)
    assert ("main-already-red" if "assert" in body else "environment red") in _text(result)


def _unstable(place: card.Place, counter: Path, failing_runs: set[int], extra: str = "") -> None:
    """Commit a test, before the card is opened, that fails in the given runs, counted over every checkout."""
    text = f"""\"\"\"{extra}\"\"\"
from pathlib import Path


def test_unstable():
    counter = Path({str(counter)!r})
    number = int(counter.read_text()) + 1 if counter.exists() else 1
    counter.write_text(str(number))
    assert number not in {failing_runs!r}
"""
    _put(place.root, "tests/unit/test_unstable.py", text)
    _git(place.root, "add", "-A")
    _git(place.root, "commit", "-q", "-m", "unstable")
    _git(place.root, "update-ref", "refs/remotes/origin/main", "HEAD")


UNSTABLE = "tests/unit/test_unstable.py::test_unstable"


@pytest.mark.parametrize(
    ("failing_runs", "extra", "runs", "flaky"),
    [
        ({2}, "", 13, True),
        ({2, 13}, "", 13, False),
        ({2, 3}, "", 3, False),
        ({2, 12}, "", 12, False),
        ({2}, "names calc in its text", 2, False),
    ],
)
def test_only_an_unrelated_red_that_passes_every_rerun_is_flaky(
    place: card.Place,
    settings: submit.Settings,
    tmp_path: Path,
    failing_runs: set[int],
    extra: str,
    runs: int,
    flaky: bool,
) -> None:
    """Run 1 is the full run without the change, run 2 the one with it; the reruns follow, 5 and 5 alone and 1 full."""
    _unstable(place, tmp_path / "counter", failing_runs, extra)
    _open(place)
    _fix(place)

    reasons = submit.submit(place, "T1", settings=settings).reasons()

    assert (tmp_path / "counter").read_text() == str(runs)
    assert any(f"{UNSTABLE}: flaky" in r for r in reasons) == flaky
    assert (f"question 3: {UNSTABLE}: unsorted red" in reasons) != flaky


def test_the_message_of_an_unsorted_red_is_printed_and_neither_recorded_nor_judged(
    place: card.Place, tmp_path: Path, settings: submit.Settings, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    _unstable(place, tmp_path / "counter", {2, 13})
    _open(place)
    _fix(place)
    judged = submit.submit(place, "T1", settings=settings)
    monkeypatch.setattr(submit, "submit", lambda *_, **__: judged)
    options = ["--root", str(place.root), "--store", str(place.store), "--archive", str(place.archive)]

    assert submit.main([*options, "submit", "T1"]) == submit.EXIT[submit.UNVERIFIED]

    printed = capsys.readouterr().out
    assert f"what {UNSTABLE} said in the full run" in printed
    assert "assert 2 not in {2, 13}" in printed
    recorded = json.dumps(list(ledger.entries(place.store, place.archive, "verdicts")))
    assert "assert 2 not in" not in recorded + _text(judged)
    assert judged.state == submit.UNVERIFIED


def test_failure_text_takes_the_section_of_that_test_and_hides_secrets() -> None:
    output = """
=================================== FAILURES ===================================
____________________________________ test_x ____________________________________
tests/unit/test_other.py:3: in test_x
E   assert 1 == 2
_________________________________ TestA.test_x[a] ______________________________
[gw3] linux -- Python 3.12.12
tests/unit/test_a.py:9: in test_x
E   KeyError: 'make_router'
------------------------------ Captured log call -------------------------------
first
API_KEY=MADE_UP
=========================== short test summary info ============================
FAILED tests/unit/test_a.py::TestA::test_x[a] - KeyError: 'make_router'
""".replace("MADE_UP", "abcdefgh" * 3)
    text = submit.failure_text(output, "tests/unit/test_a.py::TestA::test_x[a]", "KeyError: 'make_router'")

    assert text[0] == "KeyError: 'make_router'"
    assert "tests/unit/test_a.py:9: in test_x" in text
    assert "REDACTED" in text and not any("abcdefgh" in line for line in text)
    assert not any("test_other" in line or "FAILED" in line for line in text)
    assert submit.failure_text(output, "tests/unit/test_gone.py::test_x", "") == []


def test_a_change_that_reaches_every_test_or_many_reds_leaves_no_red_flaky(
    tmp_path: Path, settings: submit.Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    _put(tmp_path, "tests/unit/test_a.py", "")
    test = "tests/unit/test_a.py::test_x"

    assert submit.unrelated(tmp_path, test, ["scripts/b.py"])
    for changed in ("tests/conftest.py", "pyproject.toml", "uv.lock", "tests/unit/test_a.py"):
        assert not submit.unrelated(tmp_path, test, [changed]), changed

    monkeypatch.setattr(submit, "passes_each_time", lambda *_: True)
    result = submit.Judgement("T1")
    trees = submit.Trees(tmp_path, tmp_path, None)
    submit._judge_unsorted(result, trees, [test] * (submit.FLAKY_CAP + 1), ["scripts/b.py"], settings, lambda: None)
    assert len(result.findings) == submit.FLAKY_CAP + 1


def test_a_red_that_main_brought_in_is_not_charged_to_the_task(place: card.Place, settings: submit.Settings) -> None:
    _open(place)
    _put(place.root, "tests/unit/test_merged.py", "def test_merged():\n    assert False\n")
    _git(place.root, "add", "-A")
    _git(place.root, "commit", "-q", "-m", "arrived on main")
    _git(place.root, "update-ref", "refs/remotes/origin/main", "HEAD")
    _fix(place)

    result = submit.submit(place, "T1", settings=settings)

    assert result.state == submit.UNVERIFIED
    assert "test_merged: main-already-red" in _text(result)


def test_a_static_finding_that_the_change_brought_is_wrong(
    place: card.Place, settings: submit.Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = (
        "import sys, pathlib\n"
        "if '* 2' in pathlib.Path('src/hft_platform/calc.py').read_text():\n"
        "    sys.exit('src/hft_platform/calc.py:2: error: planted')\n"
    )
    monkeypatch.setattr(check, "static_checks", lambda root, changed: [("mypy", [sys.executable, "-c", script])])
    _open(place)
    _fix(place)

    result = submit.submit(place, "T1", settings=settings)

    assert result.state == submit.WRONG
    assert "question 3: mypy: src/hft_platform/calc.py: product red" in _text(result)


def test_a_past_fix_without_its_sibling_places_is_flagged(
    place: card.Place, settings: submit.Settings, tmp_path: Path
) -> None:
    _open(place)
    _fix(place)
    siblings = _siblings(tmp_path, "src/hft_platform/calc.py::double", "src/hft_platform/order/size.py::double")

    result = submit.submit(place, "T1", siblings=siblings, settings=settings)

    assert result.state == submit.UNVERIFIED
    assert "sibling place not handled: src/hft_platform/order/size.py::double" in _text(result)


def test_without_a_sibling_list_or_in_an_agent_session_question_4_is_unverified(
    place: card.Place, settings: submit.Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _open(place)
    _fix(place)
    assert "no list of sibling places" in _text(submit.submit(place, "T1", settings=settings))

    monkeypatch.setenv(ledger.AGENT_ENV, "1")
    result = submit.submit(place, "T1", siblings=_siblings(tmp_path, "docs/a.md"), settings=settings)

    assert result.state == submit.UNVERIFIED
    assert "the sibling list was ignored" in _text(result)


def test_money_class_without_replay_evidence_is_unverified(
    place: card.Place, settings: submit.Settings, tmp_path: Path
) -> None:
    _open(place, scope=["src/hft_platform/order/size.py", ACCEPTANCE])
    _fix(place, module="order.size")

    result = submit.submit(
        place, "T1", siblings=_siblings(tmp_path, "src/hft_platform/order/size.py"), settings=settings
    )

    assert result.state == submit.UNVERIFIED
    assert "money-class: there is no replay evidence" in _text(result)


def test_a_mismatch_returns_money_class_verdicts_since_the_last_match(place: card.Place) -> None:
    for task, scope in (("old", "order"), ("new", "order"), ("doc", "")):
        card.open_card(place, task, "x", ["src/hft_platform/order/size.py" if scope else "docs/a.md"])
    accepted = {"by": "judge", "verdict": submit.PROVISIONAL, "reasons": ["r"]}
    ledger.append(place.store, place.archive, "verdicts", {"task_id": "old", **accepted})
    submit.reconcile(place, "match", "statement")
    ledger.append(place.store, place.archive, "verdicts", {"task_id": "new", **accepted})
    ledger.append(place.store, place.archive, "verdicts", {"task_id": "doc", **accepted})

    returned = submit.reconcile(place, "mismatch", "reference")

    assert returned == ["new"]
    assert ledger.entries(place.store, place.archive, "verdicts")[-1]["verdict"] == submit.UNVERIFIED


def test_a_reconciliation_and_an_owner_verdict_are_refused_in_an_agent_session(
    place: card.Place, monkeypatch: pytest.MonkeyPatch
) -> None:
    card.open_card(place, "T1", "x", ["docs/a.md"])
    monkeypatch.setenv(ledger.AGENT_ENV, "1")

    with pytest.raises(card.CardError, match="agent session"):
        submit.reconcile(place, "match", "statement")
    with pytest.raises(card.CardError, match="agent session"):
        submit.owner_verdict(place, "T1", "correct", "fine", True)
    with pytest.raises(ledger.LedgerError, match="agent session"):
        fields = {"task_id": "T1", "by": "owner", "verdict": "correct", "reasons": ["r"]}
        ledger.append(place.store, place.archive, "verdicts", fields)
    assert _verdicts(place) == []


@pytest.mark.parametrize("mode", ["shadow", "binding"])
def test_a_judge_that_differs_from_main_runs_only_in_shadow_mode(
    place: card.Place, settings: submit.Settings, mode: str
) -> None:
    root = settings.judge_root
    _put(root, "config/harness/levels.toml", TABLE.replace('mode = "shadow"', f'mode = "{mode}"'))
    _git(root, "commit", "-q", "--allow-empty", "-am", "mode")
    _git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
    (root / "scripts/harness_submit.py").write_text("changed\n", encoding="utf-8")
    _open(place)

    if mode == "shadow":
        result = submit.submit(place, "T1", settings=settings)
        assert "the judge differs from origin/main: scripts/harness_submit.py" in _text(result)
    else:
        with pytest.raises(submit.JudgeError, match="differs"):
            submit.submit(place, "T1", settings=settings)
        assert _verdicts(place) == []


def test_submits_are_counted_and_capped_at_the_owners_number(place: card.Place, settings: submit.Settings) -> None:
    _open(place)
    for _ in range(3):
        submit.submit(place, "T1", settings=settings)
    _put(settings.judge_root, "config/harness/levels.toml", TABLE.replace("cap = 3", "cap = 99"))

    with pytest.raises(submit.JudgeError, match="cap of 3"):
        submit.submit(place, "T1", settings=settings)

    assert card.submits(card.load(place, "T1")) == 3
    assert len(_verdicts(place)) == 3


def test_a_failed_hidden_check_names_only_the_question(
    place: card.Place, settings: submit.Settings, tmp_path: Path
) -> None:
    hidden = tmp_path / "hidden"
    _put(
        hidden,
        "test_secret_day.py",
        "from hft_platform.other import half\n\n\ndef test_day_1225():\n    assert half(3) == 1.5\n",
    )
    table = TABLE.replace('hidden_tests = ""', f'hidden_tests = "{hidden}"')
    _put(settings.judge_root, "config/harness/levels.toml", table)
    _git(settings.judge_root, "commit", "-q", "-am", "hidden")
    _git(settings.judge_root, "update-ref", "refs/remotes/origin/main", "HEAD")
    _open(place)
    _fix(place)
    _put(place.root, "src/hft_platform/other.py", "def half(x):\n    return x // 2 if x % 2 else x / 2\n")

    result = submit.submit(place, "T1", settings=settings)

    stored = json.dumps(ledger.entries(place.store, place.archive, "verdicts"))
    assert result.state == submit.WRONG
    assert "question 3: a hidden check failed" in _text(result)
    for leak in ("secret_day", "1225", "judge_hidden"):
        assert leak not in _text(result) + stored


def test_the_report_separates_settled_unread_and_unverified_tasks(
    place: card.Place, capsys: pytest.CaptureFixture[str]
) -> None:
    for task, judged, owner, read in (
        ("a", submit.PROVISIONAL, submit.CORRECT, True),
        ("b", submit.PROVISIONAL, submit.WRONG, True),
        ("c", submit.WRONG, submit.WRONG, False),
        ("d", submit.UNVERIFIED, submit.UNVERIFIED, True),
        ("e", submit.UNVERIFIED, submit.CORRECT, True),
    ):
        card.open_card(place, task, "x", ["docs/a.md"])
        fields = {"task_id": task, "by": "judge", "verdict": judged, "reasons": ["r"]}
        ledger.append(place.store, place.archive, "verdicts", fields)
        submit.owner_verdict(place, task, owner, "seen", read)

    options = ["--root", str(place.root), "--store", str(place.store), "--archive", str(place.archive)]
    assert submit.main([*options, "report"]) == 0

    out = capsys.readouterr().out
    assert "code read: 1 of 2 (50%)" in out
    assert "code not read: 1 of 1 (100%)" in out
    assert "judge left unverified: 2; the owner said 1 unverified, 1 correct" in out
    assert out.count("judge accepted, owner says wrong: ") == 1
    assert "owner says wrong: b" in out


def test_an_owners_verdict_without_a_basis_counts_as_not_read(place: card.Place) -> None:
    card.open_card(place, "a", "x", ["docs/a.md"])
    for by in ("judge", "owner"):
        fields = {"task_id": "a", "by": by, "verdict": submit.WRONG, "reasons": ["r"]}
        ledger.append(place.store, place.archive, "verdicts", fields)

    found = submit.report(place)

    assert (found.read, found.not_read) == ((0, 0), (1, 1))


def test_a_change_that_undoes_a_repair_main_does_not_have_is_wrong(
    place: card.Place, settings: submit.Settings, tmp_path: Path
) -> None:
    """The card's base is ahead of main, whose old red is no excuse."""
    good = FILES["src/hft_platform/other.py"]
    broken = good.replace("x / 2", "x")
    _put(place.root, "src/hft_platform/other.py", broken)
    _git(place.root, "commit", "-aqm", "main is broken")
    _git(place.root, "update-ref", "refs/remotes/origin/main", "HEAD")
    _put(place.root, "src/hft_platform/other.py", good)
    _git(place.root, "commit", "-aqm", "repaired on the branch")
    _open(place)
    _fix(place)
    _put(place.root, "src/hft_platform/other.py", broken)

    result = submit.submit(
        place, "T1", siblings=_siblings(tmp_path, "src/hft_platform/calc.py::double"), settings=settings
    )

    assert result.state == submit.WRONG, _text(result)


SUBTEST = """import unittest

from hft_platform.other import half


class T(unittest.TestCase):
    def test_many(self):
        for a, b in ((4, 2), (6, 3)):
            with self.subTest(a=a):
                self.assertEqual(half(a), b)
"""


@pytest.mark.parametrize("another_red", [False, True])
def test_a_failing_subtest_is_not_accepted(
    place: card.Place, settings: submit.Settings, tmp_path: Path, another_red: bool
) -> None:
    _put(place.root, "tests/unit/test_other.py", SUBTEST)
    if another_red:
        _put(place.root, "tests/unit/test_red.py", "def test_red():\n    assert False\n")
    _git(place.root, "add", "-A")
    _git(place.root, "commit", "-q", "-m", "subtests")
    _open(place)
    _fix(place)
    _put(place.root, "src/hft_platform/other.py", "def half(x):\n    return x\n")

    result = submit.submit(
        place, "T1", siblings=_siblings(tmp_path, "src/hft_platform/calc.py::double"), settings=settings
    )

    assert result.state == submit.UNVERIFIED, _text(result)
    assert "counted but not named" in _text(result)


@pytest.mark.parametrize("ignored", [False, True])
def test_a_file_removed_from_git_but_left_on_disk_is_gone_for_the_judge(
    place: card.Place, settings: submit.Settings, tmp_path: Path, ignored: bool
) -> None:
    """other.py is what test_other.py imports."""
    _open(place, scope=[*SCOPE, ".gitignore"])
    _fix(place)
    _git(place.root, "rm", "-q", "--cached", "src/hft_platform/other.py")
    if ignored:
        _put(place.root, ".gitignore", FILES[".gitignore"] + "src/hft_platform/other.py\n")
        _git(place.root, "add", ".gitignore")
        _git(place.root, "commit", "-q", "-m", "removed")

    result = submit.submit(
        place, "T1", siblings=_siblings(tmp_path, "src/hft_platform/calc.py::double"), settings=settings
    )

    assert result.state not in submit.ACCEPTED, _text(result)


def test_a_condition_with_a_skipped_test_is_not_shown(
    place: card.Place, settings: submit.Settings, tmp_path: Path
) -> None:
    _open(place, [f"doubles, also negatives: {ACCEPTANCE}"])
    _fix(place)
    skipped = "\n\ndef test_negative():\n    pytest.skip('needs a server')\n"
    _put(place.root, ACCEPTANCE, "import pytest\n" + _test_of("calc") + skipped)

    result = submit.submit(
        place, "T1", siblings=_siblings(tmp_path, "src/hft_platform/calc.py::double"), settings=settings
    )

    assert result.state == submit.UNVERIFIED, _text(result)
    assert "skipped or expected to fail" in _text(result)


METHOD = "class C:\n    def f(self):\n        return {}\n"
SETTER = "class C:\n    @property\n    def f(self):\n        return 0\n\n    @f.setter\n    def f(self, v):\n        self.x = {}\n"


@pytest.mark.parametrize(
    ("before", "after", "name"),
    [
        (METHOD.format(0), METHOD.format(1), "C::f"),
        ("x = 1\n", METHOD.format(1), "C::f"),
        (METHOD.format(0).replace("C:", "Old:"), METHOD.format(1), "C::f"),
        (METHOD.format(0), "x = 1\n", "C::f"),
        (SETTER.format(0), SETTER.format(1), "C::f"),
        ("if 1:\n    def f():\n        return 0\n", "if 1:\n    def f():\n        return 1\n", "f"),
    ],
    ids=["changed", "class is new", "class is renamed", "removed", "only the setter", "under an if"],
)
def test_a_changed_sibling_place_is_seen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, before: str, after: str, name: str
) -> None:
    monkeypatch.delenv(ledger.AGENT_ENV, raising=False)
    trees = submit.Trees(tmp_path / "before", tmp_path / "after", None)
    _put(trees.before, "a.py", before)
    _put(trees.after, "a.py", after)
    changed, same = submit.Judgement("T1"), submit.Judgement("T1")

    submit.judge_siblings(changed, trees, ["a.py"], _siblings(tmp_path, f"a.py::{name}"))
    trees = submit.Trees(trees.after, trees.after, None)
    submit.judge_siblings(same, trees, ["a.py"], _siblings(tmp_path, f"a.py::{name}"))

    assert "not handled" not in _text(changed)
    assert "not handled" in _text(same)


@pytest.mark.parametrize("agent", [False, True])
@pytest.mark.parametrize("wrong", ["src/hft_platform/calc.py::Calc.double", "src/hft_platform/clac.py"])
def test_a_sibling_list_with_an_unknown_place_costs_no_submit(
    place: card.Place,
    settings: submit.Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    wrong: str,
    agent: bool,
) -> None:
    _open(place)
    _fix(place)
    if agent:
        monkeypatch.setenv(ledger.AGENT_ENV, "1")

    with pytest.raises(submit.JudgeError, match="no submit counted.*" + wrong):
        submit.submit(place, "T1", siblings=_siblings(tmp_path, wrong), settings=settings)

    assert card.submits(card.load(place, "T1")) == 0
    assert _verdicts(place) == []


def test_a_sibling_place_that_the_change_removed_is_accepted_in_the_list(place: card.Place, tmp_path: Path) -> None:
    _open(place)
    _put(place.root, "src/hft_platform/calc.py", "x = 1\n")
    base = card.load(place, "T1").opened["base"]

    listed = _siblings(tmp_path, "src/hft_platform/calc.py::double", "src/hft_platform/calc.py::triple")
    with pytest.raises(submit.JudgeError) as refusal:
        submit.refuse_unknown_places(place.root, base, listed)

    assert "calc.py::triple" in str(refusal.value)
    assert "calc.py::double" not in str(refusal.value)


def test_the_same_broken_code_is_not_accepted_by_a_second_submit(
    place: card.Place, settings: submit.Settings, tmp_path: Path
) -> None:
    _open(place)
    _fix(place)
    siblings = _siblings(tmp_path, "src/hft_platform/calc.py::double")
    assert submit.submit(place, "T1", siblings=siblings, settings=settings).state == submit.PROVISIONAL
    card.record_attack(place, "T1", "m", ["double(None) raises"], card.content_digest(place, "T1"))

    again = submit.submit(place, "T1", siblings=siblings, settings=settings)

    assert again.state == submit.UNVERIFIED
    assert "a second model (m) broke this same code" in _text(again)


def test_an_accepting_submit_prints_the_break_of_an_earlier_version(
    place: card.Place, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _open(place)
    _fix(place)
    card.record_attack(place, "T1", "m", ["double(None) raises"], "0" * 64)
    monkeypatch.setattr(submit, "submit", lambda *a, **k: submit.Judgement("T1"))
    options = ["--root", str(place.root), "--store", str(place.store), "--archive", str(place.archive)]

    assert submit.main([*options, "submit", "T1"]) == 0

    assert "an earlier version was broken by m: double(None) raises" in capsys.readouterr().out


@pytest.mark.parametrize("name", [f"{ACCEPTANCE}::TestD.test_down", f"{ACCEPTANCE}:test_down"])
def test_a_misspelt_test_id_is_not_cut_to_a_wider_one(place: card.Place, settings: submit.Settings, name: str) -> None:
    _open(place, [f"rounds down: {name}"])
    _fix(place)

    result = submit.submit(place, "T1", settings=settings)

    assert f"question 2: {name}: not a test id" in _text(result)
    assert "fails on the base and passes on the change" not in _text(result)


def test_a_sentence_may_end_after_a_test_id() -> None:
    found = submit.acceptance_tests([f"it works ({ACCEPTANCE}::test_a[1-x]), {ACCEPTANCE}::test_b."])

    assert found == [[f"{ACCEPTANCE}::test_a[1-x]", f"{ACCEPTANCE}::test_b"]]


def test_an_expected_failure_that_passes_is_not_proof(place: card.Place, settings: submit.Settings) -> None:
    _open(place, [f"double works: {ACCEPTANCE}"])
    _fix(place)
    known = "\n\n@pytest.mark.xfail(reason='known')\ndef test_more():\n    assert double(-1) == -2\n"
    _put(place.root, ACCEPTANCE, "import pytest\n" + _test_of("calc") + known)

    result = submit.submit(place, "T1", settings=settings)

    assert "1 of its tests were skipped or expected to fail" in _text(result)


def test_a_red_of_main_does_not_excuse_a_longer_list(
    place: card.Place, settings: submit.Settings, tmp_path: Path
) -> None:
    rule = (
        "from pathlib import Path\n\n\ndef test_banned():\n"
        "    bad = [p.name for p in sorted(Path('src').rglob('*.py')) if 'eval(' in p.read_text()]\n"
        "    assert not bad, 'banned call in:\\n' + '\\n'.join(bad)\n"
    )
    _put(place.root, "tests/unit/test_banned.py", rule)
    _put(place.root, "src/hft_platform/legacy.py", "x = eval('1')\n")
    _git(place.root, "add", "-A")
    _git(place.root, "commit", "-q", "-m", "red on main")
    _git(place.root, "update-ref", "refs/remotes/origin/main", "HEAD")
    _open(place)
    siblings = _siblings(tmp_path, "src/hft_platform/calc.py::double")

    _fix(place)
    same = submit.submit(place, "T1", siblings=siblings, settings=settings)
    _fix(place, FIXED + "y = eval('2')\n")
    longer = submit.submit(place, "T1", siblings=siblings, settings=settings)

    assert same.state == submit.PROVISIONAL, _text(same)
    assert "test_banned: main-already-red" in _text(same)
    assert longer.state != submit.PROVISIONAL
    assert "test_banned: main-already-red" not in _text(longer)


def test_a_change_that_only_a_commit_holds_is_not_accepted(
    place: card.Place, settings: submit.Settings, tmp_path: Path
) -> None:
    _open(place)
    _fix(place)
    _put(place.root, "src/hft_platform/other.py", "def half(x):\n    return 0\n")
    _git(place.root, "commit", "-qam", "other")
    _put(place.root, "src/hft_platform/other.py", FILES["src/hft_platform/other.py"])

    listed = _siblings(tmp_path, "src/hft_platform/calc.py::double")
    result = submit.submit(place, "T1", siblings=listed, settings=settings)

    assert result.state == submit.UNVERIFIED
    assert "src/hft_platform/other.py is changed in a commit or the index" in _text(result)


def test_the_report_keeps_a_break_after_the_verdict_fell(place: card.Place) -> None:
    _open(place)
    _fix(place)
    card.record_submit(place, "T1", "agent")
    submit._record_verdict(place, "T1", "judge", submit.PROVISIONAL, ["x"])
    card.record_attack(place, "T1", "m", ["double(None) raises"], card.content_digest(place, "T1"))
    submit._record_verdict(place, "T1", "judge", submit.UNVERIFIED, ["broken"])

    found = submit.report(place)

    assert found.broken_before == ("T1: m: double(None) raises",)
    assert found.nothing_found == ()


def test_the_words_of_the_owner_do_not_turn_unread_code_into_read(place: card.Place) -> None:
    _open(place)
    submit._record_verdict(place, "T1", "judge", submit.PROVISIONAL, ["x"])
    submit.owner_verdict(place, "T1", "correct", submit.CODE_READ, code_read=False)

    found = submit.report(place)

    assert (found.read, found.not_read) == ((0, 0), (1, 1))


def test_two_submits_at_once_cannot_both_take_the_last_one(place: card.Place) -> None:
    _open(place)
    config = submit.Config(cap=1, mode="shadow", test_paths=(), hidden_tests="")

    def take(_: int) -> bool:
        try:
            submit._count_submit(place, "T1", config)
        except submit.JudgeError:
            return False
        return True

    with ThreadPoolExecutor(4) as pool:
        taken = list(pool.map(take, range(4)))

    assert taken.count(True) == 1
    assert card.submits(card.load(place, "T1")) == 1


SAMPLES = "VALUES = {}\n"
LEAVES_A_SAMPLE = """from hft_platform import calc, samples


def test_a_long_wait_is_shown():
    samples.VALUES["old position"] = calc.double(2)
    assert samples.VALUES["old position"] == 4
"""
WANTS_NO_SAMPLE = """from hft_platform import calc, samples


def test_a_flat_book_shows_nothing():
    assert calc.double(0) == 0
    assert samples.VALUES == {}
"""
LEAVES_A_THREAD = """import threading

from hft_platform import calc

GO_ON = threading.Event()


def _named():
    return [t for t in threading.enumerate() if t.name == "hotpath"]


def test_shutdown_leaves_no_thread():
    own = threading.Thread(target=lambda: None, name="hotpath")
    own.start()
    own.join(20)
    assert calc.double(1) == 2
    assert _named() == []


def test_the_worker_starts():
    threading.Thread(target=GO_ON.wait, name="hotpath", daemon=True).start()
    assert len(_named()) == 1
"""
NEEDS_ANOTHER_FIRST = """from hft_platform import calc

MADE = []


def test_make():
    MADE.append(calc.double(1))


def test_use():
    assert MADE == [2]
"""


@pytest.mark.parametrize(
    ("files_of_change", "blamed"),
    [
        (
            {"tests/unit/test_a_blind.py": WANTS_NO_SAMPLE},
            "test_a_blind.py::test_a_flat_book_shows_nothing: it passed in the full run and fails backwards",
        ),
        (
            {"tests/unit/test_threads.py": LEAVES_A_THREAD},
            "test_threads.py::test_shutdown_leaves_no_thread: it passed in the full run and fails backwards",
        ),
        (
            {"tests/unit/test_pair.py": NEEDS_ANOTHER_FIRST},
            "test_pair.py::test_use: it passed among the others and not",
        ),
    ],
    ids=["sample-left-by-another-file", "thread-left-by-another-test", "needs-another-test-first"],
)
def test_a_test_that_hangs_on_the_order_is_not_accepted(
    place: card.Place,
    settings: submit.Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    files_of_change: dict[str, str],
    blamed: str,
) -> None:
    """Small copies of two that happened: 8 tests of 49d6fe0f2 failed after test_loss_exit.py had left samples of a
    metric, and the shutdown test repaired in 81042f319 counted threads that another test had left. The third is made up.
    Without the check all are accepted."""
    _put(place.root, "src/hft_platform/samples.py", SAMPLES)
    _put(place.root, "tests/unit/test_exit.py", LEAVES_A_SAMPLE.replace("== 4", "in (2, 4)"))
    _git(place.root, "add", "-A")
    _git(place.root, "commit", "-q", "-m", "a test that leaves a sample")
    _git(place.root, "update-ref", "refs/remotes/origin/main", "HEAD")
    _open(place, scope=[*SCOPE, *files_of_change])
    _fix(place)
    for path, text in files_of_change.items():
        _put(place.root, path, text)
    siblings = _siblings(tmp_path, "src/hft_platform/calc.py::double")

    result = submit.submit(place, "T1", siblings=siblings, settings=settings)

    assert result.state == submit.UNVERIFIED
    assert blamed in _text(result)

    monkeypatch.setattr(submit, "judge_order", lambda *args: None)
    unchecked = submit.submit(place, "T1", siblings=siblings, settings=settings)
    assert unchecked.state == submit.PROVISIONAL, _text(unchecked)


def test_an_old_order_problem_that_the_change_did_not_bring_is_only_noted(
    place: card.Place, settings: submit.Settings, tmp_path: Path
) -> None:
    _put(place.root, "tests/unit/test_old_pair.py", NEEDS_ANOTHER_FIRST.replace("[2]", "[calc.double(1)]"))
    _git(place.root, "add", "-A")
    _git(place.root, "commit", "-q", "-m", "an old pair")
    _git(place.root, "update-ref", "refs/remotes/origin/main", "HEAD")
    _open(place)
    _fix(place)

    result = submit.submit(
        place, "T1", siblings=_siblings(tmp_path, "src/hft_platform/calc.py::double"), settings=settings
    )

    assert result.state == submit.PROVISIONAL, _text(result)
    assert "test_old_pair.py::test_use: fails backwards without the change too" in _text(result)
    assert "1 new tests alone" in _text(result)
