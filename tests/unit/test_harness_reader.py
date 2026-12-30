"""Tests for scripts/harness_reader.py. Every store, archive and repository here is a temporary directory."""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest

from scripts import harness_card as card
from scripts import harness_ledger as ledger
from scripts import harness_reader as reader
from scripts import harness_submit as submit

TABLE = '[[rule]]\nlevel = "other"\nwhy = "all"\npaths = ["**"]\n[[judge]]\nwhy = "none"\npaths = []\n'
HOLE = {"input": "an empty list", "breaks": "it gives 0"}
BREAK = {"input": "[]", "expected": "unknown", "seen": "0", "how": "total([])"}


def _git(root: Path, *args: str) -> None:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    who = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run(["git", "-C", str(root), *who, *args], check=True, capture_output=True, env=env)


@pytest.fixture
def place(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[card.Place]:
    monkeypatch.delenv(ledger.AGENT_ENV, raising=False)
    root = tmp_path / "repo"
    files = {"config/harness/levels.toml": TABLE, ".gitignore": ".runtime/\n", "a.py": "old = 1\n", "b.py": "b = 1\n"}
    for path, text in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text, encoding="utf-8")
    _git(root, "init", "-q", "-b", "main")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    found = card.Place(root, tmp_path / "store", tmp_path / "archive")
    ledger.init(found.store, found.archive)
    card.open_card(found, "T1", "say unknown when there is nothing", ["a.py", "new.py"])
    card.draft_path(found, "T1").write_text(json.dumps({"conditions": ["totals are right"]}), encoding="utf-8")
    card.freeze(found, "T1")
    yield found
    for folder, _, names in os.walk(tmp_path / "store"):
        os.chmod(folder, 0o700)
        for name in names:
            os.chmod(os.path.join(folder, name), 0o600)


def _cli(place: card.Place, *args: str) -> int:
    options = ["--root", str(place.root), "--store", str(place.store), "--archive", str(place.archive)]
    return reader.main([*options, *args])


def _folder(place: card.Place, what: str, tmp_path: Path, data: object) -> str:
    """Ask, and put the reader's answer beside the question."""
    folder = tmp_path / "q"
    assert _cli(place, what, "T1", "--out", str(folder)) == 0
    (folder / "answer.json").write_text(json.dumps(data), encoding="utf-8")
    return str(folder)


def _record(place: card.Place, folder: str) -> int:
    return _cli(place, "record", "T1", "--model", "m", "--from", folder)


def _judged(place: card.Place, verdict: str, code: str = "new = 1\n") -> None:
    """What a submit leaves in the ledger, without running the judge."""
    (place.root / "a.py").write_text(code, encoding="utf-8")
    card.record_submit(place, "T1", "owner")
    submit._record_verdict(place, "T1", "judge", verdict, ["x"])


def _accepted_and_asked(place: card.Place, tmp_path: Path, answer: object) -> str:
    _judged(place, submit.PROVISIONAL)
    return _folder(place, "change", tmp_path, answer)


def _judge_verdicts(place: card.Place) -> list[str]:
    return [e["verdict"] for e in ledger.entries(place.store, place.archive, "verdicts") if e["by"] == "judge"]


def test_the_question_on_the_conditions_shows_the_old_program_and_nothing_of_a_change(
    place: card.Place, tmp_path: Path
) -> None:
    (place.root / "a.py").write_text("changed = 1\n", encoding="utf-8")
    (place.root / "new.py").write_text("changed = 1\n", encoding="utf-8")

    assert _cli(place, "conditions", "T1", "--out", str(tmp_path / "q")) == 0

    shown = {str(p.relative_to(tmp_path / "q")): p.read_text() for p in (tmp_path / "q").rglob("*") if p.is_file()}
    assert set(shown) == {"question.txt", "asked.json", "before/a.py"}
    assert shown["before/a.py"] == "old = 1\n"
    assert "say unknown when there is nothing" in shown["question.txt"]
    assert "1. totals are right" in shown["question.txt"]
    assert _cli(place, "conditions", "T1", "--out", str(tmp_path / "q")) == 1


def test_a_recorded_hole_stops_the_approval(place: card.Place, tmp_path: Path) -> None:
    digest = card.load(place, "T1").history[-1]["digest"]

    assert _record(place, _folder(place, "conditions", tmp_path, [HOLE])) == 0

    with pytest.raises(card.CardError, match="holes without an answer: 1"):
        card.approve(place, "T1", digest)
    assert "hole 1. input: an empty list; breaks: it gives 0 -> OPEN" in card.render(place, "T1")


@pytest.mark.parametrize(
    "data",
    [{}, "[]", [{"input": "x"}], [{**HOLE, "more": "y"}], [{**HOLE, "breaks": " "}], ["an empty list"]],
)
def test_an_answer_in_another_form_is_refused_and_not_read_as_nothing_found(
    place: card.Place, tmp_path: Path, data: object
) -> None:
    before = card.cards(place)
    folder = _folder(place, "conditions", tmp_path, data)

    assert _record(place, folder) == 1
    (Path(folder) / "answer.json").unlink()
    assert _record(place, folder) == 2
    assert _cli(place, "record", "T2", "--model", "m", "--from", folder) == 1

    assert card.cards(place) == before


def test_a_broken_change_goes_back_to_unverified(place: card.Place, tmp_path: Path) -> None:
    _judged(place, submit.PROVISIONAL)

    assert _record(place, _folder(place, "change", tmp_path, [BREAK])) == 3

    assert _judge_verdicts(place) == [submit.PROVISIONAL, submit.UNVERIFIED]
    shown = card.render(place, "T1")
    assert "second model on the last submitted change: broken by m: input: []; expected: unknown; seen: 0" in shown


def test_finding_nothing_is_recorded_and_changes_no_verdict(
    place: card.Place, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _judged(place, submit.PROVISIONAL)
    assert submit.report(place).not_attacked == ("T1",)
    assert "second model on the last submitted change: not tried" in card.render(place, "T1")

    assert _record(place, _folder(place, "change", tmp_path, [])) == 0

    assert "proves nothing" in capsys.readouterr().out
    assert _judge_verdicts(place) == [submit.PROVISIONAL]
    assert submit.report(place).not_attacked == ()

    card.record_submit(place, "T1", "owner")
    submit._record_verdict(place, "T1", "judge", submit.PROVISIONAL, ["x"])
    assert submit.report(place).not_attacked == ("T1",)


@pytest.mark.parametrize("verdict", [submit.WRONG, submit.UNVERIFIED])
def test_only_an_accepted_change_is_attacked(place: card.Place, tmp_path: Path, verdict: str) -> None:
    folder = _accepted_and_asked(place, tmp_path, [])
    _judged(place, verdict)

    assert _cli(place, "change", "T1", "--out", str(tmp_path / "again")) == 1
    assert _record(place, folder) == 1

    assert not (tmp_path / "again").exists()
    assert card.load(place, "T1").attack() is None


def test_an_answer_on_earlier_code_says_nothing_about_a_later_submit(place: card.Place, tmp_path: Path) -> None:
    folder = _accepted_and_asked(place, tmp_path, [])
    _judged(place, submit.PROVISIONAL, "later = 1\n")

    assert _record(place, folder) == 1

    assert submit.report(place).not_attacked == ("T1",)


def test_a_break_of_the_judged_code_counts_although_the_worktree_moved_on(place: card.Place, tmp_path: Path) -> None:
    folder = _accepted_and_asked(place, tmp_path, [BREAK])
    (place.root / "a.py").write_text("later = 1\n", encoding="utf-8")
    assert _cli(place, "change", "T1", "--out", str(tmp_path / "again")) == 1

    assert _record(place, folder) == 3

    assert _judge_verdicts(place)[-1] == submit.UNVERIFIED


def test_a_submit_that_ended_without_a_verdict_does_not_borrow_an_earlier_one(
    place: card.Place, tmp_path: Path
) -> None:
    _judged(place, submit.PROVISIONAL)
    card.record_submit(place, "T1", "owner")

    assert _cli(place, "change", "T1", "--out", str(tmp_path / "q")) == 1


@pytest.mark.parametrize("text", ["volume 1000000", "token=abcdef123"])
def test_a_break_whose_text_the_secret_scan_refuses_is_recorded_without_it(
    place: card.Place, tmp_path: Path, text: str
) -> None:
    folder = _accepted_and_asked(place, tmp_path, [{**BREAK, "input": text}])

    assert _record(place, folder) == 3

    assert _judge_verdicts(place)[-1] == submit.UNVERIFIED
    shown = card.render(place, "T1")
    assert "1 break(s), text withheld by the secret scan" in shown
    assert "judge verdict: unverified: a second model (m) broke the accepted change, text withheld" in shown


def test_a_reading_belongs_to_the_conditions_the_reader_was_shown(place: card.Place, tmp_path: Path) -> None:
    folder = _folder(place, "conditions", tmp_path, [])
    card.draft_path(place, "T1").write_text(json.dumps({"conditions": ["anything goes"]}), encoding="utf-8")
    digest = card.freeze(place, "T1")

    assert _record(place, folder) == 0

    with pytest.raises(card.CardError, match="no second model has read"):
        card.approve(place, "T1", digest)


def test_the_question_on_the_change_gives_both_states_of_the_repository(place: card.Place, tmp_path: Path) -> None:
    _judged(place, submit.PROVISIONAL)

    assert _cli(place, "change", "T1", "--out", str(tmp_path / "q")) == 0

    assert (tmp_path / "q/before/a.py").read_text() == "old = 1\n"
    assert (tmp_path / "q/after/a.py").read_text() == "new = 1\n"
    assert (tmp_path / "q/after/b.py").read_text() == "b = 1\n"
    assert "Changed files: a.py" in (tmp_path / "q/question.txt").read_text()
    assert "verdict" not in (tmp_path / "q/question.txt").read_text()


def test_a_refused_model_name_loses_no_break(place: card.Place, tmp_path: Path) -> None:
    folder = _accepted_and_asked(place, tmp_path, [BREAK])
    before = card.cards(place)

    assert _cli(place, "record", "T1", "--model", "reader 1234567", "--from", folder) == 1
    assert card.cards(place) == before
    assert _judge_verdicts(place) == [submit.PROVISIONAL]

    assert _record(place, folder) == 3
    assert _judge_verdicts(place)[-1] == submit.UNVERIFIED


def test_a_record_that_stopped_between_its_two_writes_can_be_repeated(
    place: card.Place, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _accepted_and_asked(place, tmp_path, [BREAK])
    with monkeypatch.context() as stopped:
        stopped.setattr(submit, "_record_verdict", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt))
        with pytest.raises(KeyboardInterrupt):
            _record(place, folder)
    assert card.load(place, "T1").broken_by(card.content_digest(place, "T1")) == "m"

    assert _record(place, folder) == 3

    assert _judge_verdicts(place)[-1] == submit.UNVERIFIED


def test_an_accepted_change_shows_what_broke_an_earlier_version_but_the_question_does_not(
    place: card.Place, tmp_path: Path
) -> None:
    assert _record(place, _accepted_and_asked(place, tmp_path, [BREAK])) == 3
    _judged(place, submit.PROVISIONAL, "new = 1  # the same\n")

    text = "m: input: []; expected: unknown; seen: 0; how: total([])"
    assert submit.report(place).broken_before == (f"T1: {text}",)
    assert f"some version was broken: T1: {text}" in submit.report(place).text()
    assert f"broken in some version by {text}" in card.render(place, "T1")
    assert _cli(place, "change", "T1", "--out", str(tmp_path / "again")) == 0
    assert "total([])" not in (tmp_path / "again/question.txt").read_text()


SECOND = {"input": "[0]", "expected": "0", "seen": "unknown", "how": "total([0])"}


def _sorting(tmp_path: Path, *entries: tuple[dict[str, str], str]) -> str:
    data = [
        {"input": e["input"], "sorted": what, "by": "a second session", "why": "no one sends it"} for e, what in entries
    ]
    path = tmp_path / "sorting.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return str(path)


def _record_sorted(place: card.Place, folder: str, sorting: str) -> int:
    return _cli(place, "record", "T1", "--model", "m", "--from", folder, "--sorted", sorting)


def test_a_change_with_limits_only_stays_accepted_and_both_counts_say_so(
    place: card.Place, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = _accepted_and_asked(place, tmp_path, [BREAK])

    assert _record_sorted(place, folder, _sorting(tmp_path, (BREAK, "limit"))) == 0

    assert "the strict count says not passed" in capsys.readouterr().out
    assert _judge_verdicts(place) == [submit.PROVISIONAL]
    found = submit.report(place)
    assert (found.nothing_found, found.limits_only, found.not_attacked) == ((), ("T1",), ())
    assert "found nothing (strict count): 0\n" in found.text()
    assert "found nothing or limits only: 1\n  limits only: T1" in found.text()
    words = "input: []; expected: unknown; seen: 0; how: total([])"
    shown = card.render(place, "T1")
    assert f"m found limits only: {words} [limit, sorted by a second session: no one sends it]" in shown
    assert card.load(place, "T1").attack()["items"] == [words]
    assert card.load(place, "T1").broken_by(card.content_digest(place, "T1")) is None


def test_one_break_that_counts_takes_the_card_back_and_the_limit_is_no_reason(
    place: card.Place, tmp_path: Path
) -> None:
    folder = _accepted_and_asked(place, tmp_path, [BREAK, SECOND])

    assert _record_sorted(place, folder, _sorting(tmp_path, (BREAK, "limit"), (SECOND, "counts"))) == 3

    last = ledger.entries(place.store, place.archive, "verdicts")[-1]
    assert last["verdict"] == submit.UNVERIFIED
    assert len(last["reasons"]) == 1 and "total([0])" in last["reasons"][0]
    assert len(card.load(place, "T1").attack()["items"]) == 2
    assert card.load(place, "T1").broken_by(card.content_digest(place, "T1")) == "m"


@pytest.mark.parametrize(
    ("level_name", "judge"), [("data", False), ("money", False), ("operations", True), ("other", True)]
)
def test_a_money_data_or_judge_card_takes_no_sorting(
    place: card.Place, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, level_name: str, judge: bool
) -> None:
    folder = _accepted_and_asked(place, tmp_path, [BREAK])
    monkeypatch.setattr(card.Card, "level", level_name)
    monkeypatch.setattr(card.Card, "judge", judge)
    before = card.cards(place)

    assert _record_sorted(place, folder, _sorting(tmp_path, (BREAK, "limit"))) == 1
    assert card.cards(place) == before

    assert _record(place, folder) == 3


@pytest.mark.parametrize(
    "change",
    [
        lambda entries: entries[:1],
        lambda entries: entries[::-1],
        lambda entries: [{**entries[0], "input": "another"}, entries[1]],
        lambda entries: [{**entries[0], "sorted": "no"}, entries[1]],
        lambda entries: [{**entries[0], "by": " "}, entries[1]],
        lambda entries: [{**entries[0], "why": ""}, entries[1]],
        lambda entries: [{**entries[0], "why": "token=abcdef123"}, entries[1]],
        lambda entries: [{k: v for k, v in entries[0].items() if k != "why"}, entries[1]],
    ],
)
def test_an_incomplete_sorting_is_refused_before_anything_is_written(place: card.Place, tmp_path: Path, change) -> None:
    folder = _accepted_and_asked(place, tmp_path, [BREAK, SECOND])
    path = Path(_sorting(tmp_path, (BREAK, "limit"), (SECOND, "limit")))
    path.write_text(json.dumps(change(json.loads(path.read_text()))), encoding="utf-8")
    before = card.cards(place)

    assert _record_sorted(place, folder, str(path)) == 1

    assert card.cards(place) == before
    assert _judge_verdicts(place) == [submit.PROVISIONAL]


def test_words_that_the_scan_withholds_cannot_be_sorted(place: card.Place, tmp_path: Path) -> None:
    hidden = {**BREAK, "input": "volume 1000000"}
    folder = _accepted_and_asked(place, tmp_path, [hidden])

    assert _record_sorted(place, folder, _sorting(tmp_path, (hidden, "limit"))) == 1
    assert _record(place, folder) == 3


@pytest.mark.parametrize("name", ["Owner", "a model for the owner"])
def test_a_session_cannot_sort_as_the_owner(
    place: card.Place, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    folder = _accepted_and_asked(place, tmp_path, [BREAK])
    path = Path(_sorting(tmp_path, (BREAK, "limit")))
    path.write_text(path.read_text().replace("a second session", name), encoding="utf-8")
    monkeypatch.setenv(ledger.AGENT_ENV, "1")

    assert _record_sorted(place, folder, str(path)) == 1


def test_a_limit_that_a_later_reader_names_again_counts_until_it_is_sorted_again(
    place: card.Place, tmp_path: Path
) -> None:
    folder = _accepted_and_asked(place, tmp_path, [BREAK])
    assert _record_sorted(place, folder, _sorting(tmp_path, (BREAK, "limit"))) == 0

    assert _record(place, folder) == 3

    assert card.load(place, "T1").broken_by(card.content_digest(place, "T1")) == "m"


def test_a_record_that_stopped_before_the_sorting_counts_and_can_be_repeated(
    place: card.Place, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder, sorting = _accepted_and_asked(place, tmp_path, [BREAK]), _sorting(tmp_path, (BREAK, "limit"))
    with monkeypatch.context() as stopped:
        stopped.setattr(card, "record_sorting", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt))
        with pytest.raises(KeyboardInterrupt):
            _record_sorted(place, folder, sorting)
    code = card.content_digest(place, "T1")
    assert card.load(place, "T1").broken_by(code) == "m"

    assert _record_sorted(place, folder, sorting) == 0

    assert card.load(place, "T1").broken_by(code) is None
    assert _judge_verdicts(place) == [submit.PROVISIONAL]


def test_holes_and_an_empty_answer_take_no_sorting(place: card.Place, tmp_path: Path) -> None:
    folder = _folder(place, "conditions", tmp_path, [HOLE])
    assert _record_sorted(place, folder, _sorting(tmp_path, (HOLE, "limit"))) == 1
    assert card.load(place, "T1").holes() == []


def test_an_empty_second_reading_does_not_clear_the_limits_of_the_first(place: card.Place, tmp_path: Path) -> None:
    _judged(place, submit.PROVISIONAL)
    code = card.content_digest(place, "T1")
    card.record_attack(place, "T1", "m1", ["[] gives 0"], code)
    card.record_sorting(place, "T1", ["[] gives 0"], [(card.LIMIT, "a reader", "known")], code)
    card.record_attack(place, "T1", "m2", [], code)

    found = submit.report(place)

    assert found.nothing_found == ()
    assert found.limits_only == ("T1",)


def test_a_try_on_other_code_does_not_count_for_the_last_submit(place: card.Place) -> None:
    _judged(place, submit.PROVISIONAL)
    card.record_attack(place, "T1", "m", [], "0" * 64)

    assert card.load(place, "T1").attack() is None


@pytest.mark.parametrize("scope", ["pkg", "./a.py"])
def test_a_scope_that_shows_nothing_is_not_called_a_new_file(place: card.Place, tmp_path: Path, scope: str) -> None:
    (place.root / "pkg").mkdir()
    (place.root / "pkg/m.py").write_text("m = 1\n", encoding="utf-8")
    _git(place.root, "add", "-A")
    _git(place.root, "commit", "-q", "-m", "pkg")
    card.open_card(place, "T2", "text", [scope])
    card.draft_path(place, "T2").write_text(json.dumps({"conditions": ["c"]}), encoding="utf-8")
    card.freeze(place, "T2")

    assert _cli(place, "conditions", "T2", "--out", str(tmp_path / "q2")) == 1


def test_a_hole_the_secret_scan_refuses_still_stops_the_approval(place: card.Place, tmp_path: Path) -> None:
    hole = {"input": "a volume of 1000000", "breaks": "it gives 0"}

    assert _record(place, _folder(place, "conditions", tmp_path, [hole])) == 0

    assert card.load(place, "T1").holes() == ["1 hole(s), text withheld by the secret scan"]
    assert "holes without an answer" in str(card.load(place, "T1").reading_problem())


def test_the_reader_is_not_shown_code_that_changed_during_the_copy(
    place: card.Place, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _judged(place, submit.PROVISIONAL)
    real = submit.checkouts

    def edited(root: Path, base: str, changed: list[str]):
        (root / "a.py").write_text("other = 1\n", encoding="utf-8")
        return real(root, base, changed)

    monkeypatch.setattr(submit, "checkouts", edited)

    assert _cli(place, "change", "T1", "--out", str(tmp_path / "q")) == 1


def test_a_link_is_not_the_code_of_a_file_with_its_target_as_text(place: card.Place) -> None:
    (place.root / "a.py").write_text("b.py", encoding="utf-8")
    before = card.content_digest(place, "T1")
    (place.root / "a.py").unlink()
    (place.root / "a.py").symlink_to("b.py")

    assert card.content_digest(place, "T1") != before
