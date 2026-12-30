"""Tests for scripts/harness_evidence.py: a proven repair is accepted, and every false proof leaves the verdict of today."""

from __future__ import annotations

import hashlib
import json
import py_compile
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from scripts import harness_card as card
from scripts import harness_evidence as evidence
from scripts import harness_submit as submit
from tests.unit import test_harness_submit as base

judge_root, settings, files, place = base.judge_root, base.settings, base.files, base.place

HALF = "src/hft_platform/other.py"
NEW, OLD = "tests/unit/test_half_of_odd.py", "tests/unit/test_other.py"
HEAD = "from hft_platform.other import half\n\n\n"
STEADY = "import os\n    os.environ['HALF_IS_SET'] = '1'\n    assert half(4) == 2"
EASED = "x / 2 if FLAG else 9"
UNPROVEN = f"{OLD}::test_half does not fail without the change"


def _disturbance(eased: str = EASED) -> str:
    """half() is wrong until something sets a variable, as a machine that is busy at first."""
    return f"""import os, sys
sys.path.insert(0, "src")
from hft_platform import other
class Late:
    def __bool__(self): return "HALF_IS_SET" in os.environ
FLAG = Late()
other.half = lambda x: {eased}
"""


def _data(test: str = f"{OLD}::test_half", eased: str = EASED) -> dict[str, Any]:
    return {"disturbances": [{"test": test, "plugin": _disturbance(eased)}]}


def _judge(
    place: card.Place,
    settings: submit.Settings,
    change: dict[str, str],
    data: Any,
    test: str = f"{OLD}::test_half",
    named: bool = True,
) -> submit.Judgement:
    """Submit this change with an evidence file that an approved condition names, or not."""
    path = place.root.parent / "evidence.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    base._open(
        place, [f"half is right: {test}"] + ([f"{test}, evidence: {digest}"] if named else []), scope=list(change)
    )
    for name, text in change.items():
        base._put(place.root, name, text)
    listed = place.root.parent / "siblings.json"
    listed.write_text(json.dumps([{"place": "docs/a.md", "no_change_because": "it holds no code"}]), encoding="utf-8")
    return submit.submit(place, "T1", siblings=listed, settings=settings, proof=path)


def _repaired(body: str = STEADY, extra: str = "") -> dict[str, str]:
    return {OLD: HEAD + f"def test_half():\n    {body}\n{extra}"}


def test_a_repair_that_stands_the_disturbance_and_catches_errors_is_shown(
    place: card.Place, settings: submit.Settings
) -> None:
    result = _judge(place, settings, _repaired(), _data())

    assert result.state == submit.PROVISIONAL, base._text(result)
    assert "it stands what the old test tripped over; 4 of 5 planted errors turn the old test red" in base._text(result)
    assert (place.root / HALF).read_text(encoding="utf-8") == base.FILES[HALF]


def test_without_evidence_the_same_repair_stays_unverified(place: card.Place, settings: submit.Settings) -> None:
    result = _judge(place, settings, _repaired(), _data(), named=False)

    assert result.state == submit.UNVERIFIED
    assert "no approved condition names" in base._text(result) and UNPROVEN in base._text(result)
    assert f"nothing shows the known errors are still caught: {OLD}" in base._text(result)


LATE = "import os\n    os.environ['HALF_IS_SET'] = '1'\n    "


@pytest.mark.parametrize(
    ("body", "extra", "data", "said"),
    [
        ("assert half(4) == 2\n    assert half", "", _data(), "the new test does not stand"),
        (STEADY, "", _data(eased="x / 2"), "the old test does not trip"),
        (STEADY.replace("== 2", "in (2, 3)"), "", _data(), "an assertion of the old test is gone"),
        (f"{LATE}if half(9):\n        assert half(4) == 2", "", _data(), "depends on a condition"),
        (f"{LATE}for _ in range(3):\n        assert half(4) == 2", "", _data(), "depends on a condition"),
        (f"{LATE}for _ in range(3):\n        half(4)\n    assert half(4) == 2", "", _data(), "go round"),
        (f"{LATE}if not half(9):\n        return\n    assert half(4) == 2", "", _data(), "end early"),
        (f"{LATE}if not half(9):\n        pytest.skip()\n    assert half(4) == 2", "", _data(), "be skipped"),
        (f"{LATE}half = lambda x: x / 2\n    assert half(4) == 2", "", _data(), "that the new one misses: src/"),
        (STEADY, "\n\nLIMIT = 1\n", _data(), "the part outside its tests"),
        (STEADY, "", {"disturbances": []}, UNPROVEN),
        (STEADY, "", _data(f"{OLD}::test_half[4]"), "not for one of its parameters"),
        (STEADY, "", {"disturbances": [{"plugin": ""}]}, "the evidence was not used"),
        (STEADY, "", ["no", "object"], "the evidence was not used"),
    ],
)
def test_a_proof_that_does_not_hold_changes_nothing(
    body: str, extra: str, data: Any, said: str, place: card.Place, settings: submit.Settings
) -> None:
    result = _judge(place, settings, _repaired(body, extra), data)

    assert result.state == submit.UNVERIFIED
    assert said in base._text(result)
    assert f"nothing shows the known errors are still caught: {OLD}" in base._text(result)
    assert (UNPROVEN in base._text(result)) is (said != "the part outside its tests")


def test_a_new_test_gets_nothing(place: card.Place, settings: submit.Settings) -> None:
    test = f"{NEW}::test_odd"

    result = _judge(place, settings, {NEW: HEAD + "def test_odd():\n    assert half(3) == 1.5\n"}, _data(test), test)

    assert result.state == submit.UNVERIFIED
    assert "the test is new" in base._text(result) and f"{test} does not fail" in base._text(result)


def test_a_change_that_holds_product_code_too_gets_nothing(place: card.Place, settings: submit.Settings) -> None:
    change = {**_repaired(), HALF: base.FILES[HALF] + "\n\nEXTRA = 1\n"}

    result = _judge(place, settings, change, _data())

    assert result.state == submit.UNVERIFIED and "holds more than tests" in base._text(result)


def test_evidence_never_turns_a_wrong_into_anything_else(place: card.Place, settings: submit.Settings) -> None:
    change = {**_repaired(), HALF: base.FILES[HALF].replace("x / 2", "x / 3")}

    result = _judge(place, settings, change, _data())

    assert result.state == submit.WRONG and "evidence" not in base._text(result)


def test_a_helper_inside_the_test_may_choose_and_return(place: card.Place, settings: submit.Settings) -> None:
    helper = (
        "\n\n    def own(x):\n        if x:\n            return half(x)\n        return 0\n\n    assert own(4) == 2"
    )

    result = _judge(place, settings, _repaired(STEADY + helper), _data())

    assert result.state == submit.PROVISIONAL, base._text(result)


OLD_BODY = """@pytest.mark.filterwarnings("error")
@pytest.mark.parametrize("prices", [[7], []])
def test_a(prices, checked):
    order = build(0, -5)
    with pytest.raises(ValueError):
        validate(order)
"""


@pytest.mark.parametrize(
    ("old", "new", "said"),
    [
        ('@pytest.mark.filterwarnings("error")\n', "", "a value written|a decorator"),
        ("[7], []", "[7], [8]", "a value written"),
        ("-5", "5", "a value written"),
        ("@pytest.mark.param", "@pytest.mark.flaky\n@pytest.mark.param", "end early"),
        ("@pytest.mark.param", "@pytest.mark.xfail\n@pytest.mark.param", "end early"),
        (", checked", "", "a parameter"),
        ("    order = build(0, -5)\n    with pytest.raises(ValueError):\n", "", "an assertion"),
        (
            "    order = build(0, -5)\n    with pytest.raises(ValueError):\n",
            "    with pytest.raises(ValueError):\n        order = build(0, -5)\n",
            "an assertion",
        ),
    ],
)
def test_what_the_old_test_wrote_down_has_to_stay(old: str, new: str, said: str, tmp_path: Path) -> None:
    changed = OLD_BODY.replace(old, new)
    if "raises" not in changed:
        changed = changed.replace("        validate", "    validate")
    base._put(tmp_path, OLD, OLD_BODY)
    base._put(tmp_path, NEW, changed)
    before = evidence._written(tmp_path / OLD, "test_a")

    evidence._still_written(before, before)
    with pytest.raises(evidence.NotShown, match=said):
        evidence._still_written(before, evidence._written(tmp_path / NEW, "test_a"))


def test_the_steps_of_the_old_test_stay_in_their_order(tmp_path: Path) -> None:
    before = "def test_a():\n    clone = make()\n    time.sleep(1)\n    add(clone)\n    assert one(clone)\n"
    base._put(tmp_path, "old.py", before)
    base._put(tmp_path, "fine.py", before.replace("time.sleep(1)", "event = watch()\n    await_it(event)"))
    base._put(
        tmp_path,
        "early.py",
        "def test_a():\n    clone = make()\n    assert one(clone)\n    time.sleep(1)\n    add(clone)\n",
    )
    old, fine, early = (evidence._written(tmp_path / f"{name}.py", "test_a") for name in ("old", "fine", "early"))
    old = replace(old, values=fine.values)

    evidence._still_written(old, fine)
    with pytest.raises(evidence.NotShown, match="another order"):
        evidence._still_written(old, early)


def test_an_assertion_parked_in_a_namesake_is_gone(tmp_path: Path) -> None:
    base._put(tmp_path, OLD, "class TestB:\n    def test_a(self):\n        assert 1\n\n\ndef test_a():\n    pass\n")

    assert not evidence._written(tmp_path / OLD, "test_a").asserts
    assert evidence._written(tmp_path / OLD, "TestB::test_a").asserts


def test_the_program_plants_errors_only_in_the_lines_that_ran_inside_functions(tmp_path: Path) -> None:
    source = (
        "LIMIT = 3\n\n\n"
        "def fits(size, book):\n"
        '    """Text."""\n'
        "    if size < LIMIT and book:  # ü\n"
        "        book.append(size + 1)\n"
        "    if not book:\n"
        "        raise ValueError(f'{size} is empty')\n"
        "    return size\n"
    )
    base._put(tmp_path, HALF, source)

    found = evidence.errors_in(tmp_path, HALF, {1, 5, 6, 7, 8, 9, 10})

    assert sorted((error.line, error.new) for error in found) == [
        (6, "(not (size < LIMIT and book))"),
        (6, "(size < LIMIT or book)"),
        (6, "(size <= LIMIT)"),
        (6, "(size >= LIMIT)"),
        (7, "(size - 1)"),
        (7, "2"),
        (7, "pass"),
        (8, "(book)"),
        (9, "pass"),
        (10, "(size) and None"),
        (10, "(size) or 1"),
        (10, "None"),
    ]
    for error in found:
        with evidence.planted(tmp_path, error):
            text = (tmp_path / HALF).read_text(encoding="utf-8")
            assert text != source
            compile(text, HALF, "exec")
    assert (tmp_path / HALF).read_text(encoding="utf-8") == source


def test_a_planted_error_runs_even_when_a_compiled_file_looks_current(tmp_path: Path) -> None:
    source = tmp_path / "part.py"
    source.write_text("SIZE = 1\n", encoding="utf-8")
    py_compile.compile(str(source))

    with evidence.planted(tmp_path, evidence.Error("part.py", 1, 7, 8, "2")):
        assert source.read_text(encoding="utf-8") == "SIZE = 2\n"
        assert not list(tmp_path.glob("__pycache__/part.*"))
        py_compile.compile(str(source))

    assert source.read_text(encoding="utf-8") == "SIZE = 1\n"
    assert not list(tmp_path.glob("__pycache__/part.*"))


def test_a_second_changed_test_in_the_file_needs_its_own_evidence(tmp_path: Path) -> None:
    old = "def test_a():\n    assert 1\n\n\nclass TestB:\n    def test_b(self):\n        assert 2\n"
    trees = submit.Trees(tmp_path / "before", tmp_path / "after", None)
    base._put(trees.before, OLD, old)
    base._put(trees.after, OLD, old.replace("assert 1", "assert 3").replace("assert 2", "assert 4"))

    assert evidence.rewritten(trees, OLD) == [f"{OLD}::test_a", f"{OLD}::TestB::test_b"]
    with pytest.raises(evidence.NotShown, match="TestB::test_b"):
        evidence._untouched(trees, OLD, {f"{OLD}::test_a"})
    with pytest.raises(evidence.NotShown, match="test_a"):
        evidence._untouched(trees, OLD, {f"{OLD}::test_a[one case]", f"{OLD}::TestB::test_b"})
