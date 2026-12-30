"""Tests for scripts/harness_evidence.py: a proven repair is accepted, and every false proof leaves the verdict of today."""

from __future__ import annotations

import hashlib
import json
import py_compile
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
FAULTS = ["x * 3", "x * 2", "x + 2"]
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


def _data(test: str = f"{OLD}::test_half", news: list[str] = FAULTS, eased: str = EASED) -> dict[str, Any]:
    return {
        "faults": [{"test": test, "path": HALF, "old": "x / 2", "new": new} for new in news],
        "disturbances": [{"test": test, "plugin": _disturbance(eased)}],
    }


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
    assert "3 planted faults caught, and it stands what the old test tripped over" in base._text(result)
    assert (place.root / HALF).read_text(encoding="utf-8") == base.FILES[HALF]


def test_without_evidence_the_same_repair_stays_unverified(place: card.Place, settings: submit.Settings) -> None:
    result = _judge(place, settings, _repaired(), _data(), named=False)

    assert result.state == submit.UNVERIFIED
    assert "no approved condition names" in base._text(result) and UNPROVEN in base._text(result)
    assert f"nothing shows the known errors are still caught: {OLD}" in base._text(result)


RETRY = """import os
    for _ in range(3):
        try:
            assert half(4) == 2
        except AssertionError:
            os.environ['HALF_IS_SET'] = '1'
            continue
        break
    else:
        raise AssertionError('never')"""


@pytest.mark.parametrize(
    ("body", "extra", "data", "said"),
    [
        ("assert half(4) == 2\n    assert half", "", _data(), "the new test does not stand"),
        (STEADY, "", _data(eased="x / 2"), "the old test does not trip"),
        (STEADY, "", _data(news=FAULTS[:2]), "fewer than 3"),
        (STEADY, "", _data(news=[*FAULTS[:2], FAULTS[0]]), "fewer than 3"),
        (STEADY, "", _data(news=[*FAULTS[:2], "x * 0.5"]), "passes with the fault"),
        (STEADY, "", _data(news=[*FAULTS[:2], "x / missing"]), "the test crashes"),
        (STEADY, "", _data(news=[*FAULTS[:2], "x / 0"]), "the test crashes"),
        (STEADY, "", _data(news=[*FAULTS[:2], "x / ("]), "breaks the run"),
        (STEADY.replace("== 2", "in (2, 3)"), "", _data(), "an assertion of the old test is gone"),
        (RETRY, "", _data(), "depends on a condition"),
        (STEADY.replace("    assert", "    if half(9):\n        assert"), "", _data(), "depends on a condition"),
        (STEADY.replace("    assert", "    if not half(9):\n        return\n    assert"), "", _data(), "end early"),
        (
            STEADY.replace("    assert", "    if not half(9):\n        pytest.skip()\n    assert"),
            "",
            _data(),
            "end early",
        ),
        (STEADY, "\n\nLIMIT = 1\n", _data(), "the part outside its tests"),
        (STEADY, "", {**_data(), "disturbances": []}, "no disturbance shows"),
        (STEADY, "", {"faults": [{"path": HALF}]}, "the evidence was not used"),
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


def test_errors_the_author_picks_prove_nothing_for_a_new_test(place: card.Place, settings: submit.Settings) -> None:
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


@pytest.mark.parametrize(
    "mark", ["@pytest.mark.flaky(reruns=3)", "@pytest.mark.skipif(True, reason='x')", "@pytest.mark.xfail"]
)
def test_a_mark_that_leaves_a_test_out_is_a_way_out(mark: str, tmp_path: Path) -> None:
    base._put(tmp_path, OLD, f"{mark}\ndef test_a():\n    assert 1\n\n\ndef test_b():\n    assert 1\n")

    assert evidence._ways_out(tmp_path / OLD, "test_a") == 1
    assert evidence._ways_out(tmp_path / OLD, "test_b") == 0


def test_a_planted_error_runs_even_when_a_compiled_file_looks_current(tmp_path: Path) -> None:
    source = tmp_path / "part.py"
    source.write_text("SIZE = 1\n", encoding="utf-8")
    py_compile.compile(str(source))
    error = {"path": "part.py", "old": "1", "new": "2"}

    with evidence.planted(tmp_path, error):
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
