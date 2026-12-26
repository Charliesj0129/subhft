"""The safety mutant runner mutates what it says, and only a real test failure counts as a kill."""

from __future__ import annotations

import ast
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.timeout(120)

ROOT = Path(__file__).resolve().parents[2]


def _load():
    name = "unit10_safety_mutants"
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts/roadmap/unit10_safety_mutants.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


runner = _load()


def _manifest(tmp_path: Path, monkeypatch, source: str, test: str, functions: str = '["f"]') -> Path:
    (tmp_path / "safety_sample.py").write_text(source, encoding="utf-8")
    (tmp_path / "test_sample.py").write_text(test, encoding="utf-8")
    (tmp_path / "conftest.py").write_text(
        "import sys\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).parent))\n", encoding="utf-8"
    )
    path = tmp_path / "scope.toml"
    path.write_text(
        'version = 1\n[telemetry]\nroots = ["logger"]\nattrs = ["metrics"]\n'
        '[target.sample]\nmodule = "safety_sample"\npath = "safety_sample.py"\nreason = "sample"\n'
        f'functions = {functions}\ntests = ["test_sample.py"]\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    return path


def _changes(path: Path) -> set[tuple[str, str, str]]:
    return {(m.operator, m.before, m.after) for m in runner.inventory(runner.load_manifest(path))}


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("return a < b", {("CMP_BOUNDARY", "a < b#0", "a <= b#0"), ("CMP_NEGATE", "a < b#0", "a >= b#0")}),
        ("x = a is None", {("CMP_NEGATE", "a is None#0", "a is not None#0")}),
        ("x = not a", {("BOOL_NOT_REMOVE", "not a", "a")}),
        ("x = a and b", {("BOOL_OP_SWAP", "a and b", "a or b")}),
        ("x = a + b", {("ARITH", "a + b", "a - b")}),
        ("a *= b", {("ARITH", "a *= b", "a //= b")}),
        ("x = -a", {("UNARY_MINUS_REMOVE", "-a", "a")}),
        ("x = 4", {("CONST_INT", "4", "5")}),
        ("x = True", {("CONST_BOOL", "True", "False")}),
        ("return False", {("CONST_BOOL", "False", "True")}),
        ("raise ValueError(a)", {("EXC_SWALLOW", "raise ValueError(a)", "pass")}),
        ("a.close()", {("CALL_REMOVE", "a.close()", "pass")}),
        ("if a:\n        b()", {("COND_NEGATE", "a", "not a"), ("CALL_REMOVE", "b()", "pass")}),
        ("logger.error('x', n=a + 1)", set()),
        ("self.metrics.total.labels(n=1).inc()", set()),
    ],
)
def test_each_operator_changes_exactly_its_own_construct(tmp_path, monkeypatch, body, expected) -> None:
    path = _manifest(tmp_path, monkeypatch, f"def f(a, b):\n    {body}\n", "")
    found = _changes(path)
    assert expected <= found
    assert {change[0] for change in found} - {"RETURN_VALUE"} == {change[0] for change in expected}


def test_ids_survive_an_edit_elsewhere_in_the_file(tmp_path, monkeypatch) -> None:
    body = "def f(a, b):\n    return a < b or a < b\n"
    path = _manifest(tmp_path, monkeypatch, body, "")
    before = [m.mutant_id for m in runner.inventory(runner.load_manifest(path))]
    (tmp_path / "safety_sample.py").write_text("def g():\n    return 3\n\n\n" + body, encoding="utf-8")
    after = [m.mutant_id for m in runner.inventory(runner.load_manifest(path))]
    assert before == after
    assert len(before) == len(set(before)) == 6


def test_a_region_limits_the_mutants_to_its_lines(tmp_path, monkeypatch) -> None:
    source = "def f(a, b):\n    x = a + 1\n    y = b + 2\n    z = a + 3\n"
    path = _manifest(tmp_path, monkeypatch, source, "", functions='["f @ y = >> b + 2"]')
    assert {m.line for m in runner.inventory(runner.load_manifest(path))} == {3}


def test_an_unknown_function_is_refused(tmp_path, monkeypatch) -> None:
    path = _manifest(tmp_path, monkeypatch, "def f():\n    return 1\n", "", functions='["missing"]')
    with pytest.raises(ValueError, match="missing not found"):
        runner.inventory(runner.load_manifest(path))


def test_a_mutant_changes_only_the_listed_site(tmp_path, monkeypatch) -> None:
    source = "def f(a, b):\n    return a < b\n\n\ndef g(a, b):\n    return a < b\n"
    path = _manifest(tmp_path, monkeypatch, source, "")
    manifest = runner.load_manifest(path)
    mutant = next(m for m in runner.inventory(manifest) if m.operator == "CMP_BOUNDARY")
    tree = ast.parse(source)
    runner._mutate_in(runner._functions(tree)["f"], mutant.ordinal, manifest)
    assert ast.unparse(tree) == source.strip().replace("a < b", "a <= b", 1).replace("\n\n\n", "\n\n")


def _outcomes(tmp_path, monkeypatch, source: str, test: str) -> dict[str, str]:
    path = _manifest(tmp_path, monkeypatch, source, test)
    script = tmp_path / "run_sample.py"
    script.write_text(
        "import importlib.util, sys\nfrom pathlib import Path\n"
        f"spec = importlib.util.spec_from_file_location('r', {str(runner.__file__)!r})\n"
        "r = importlib.util.module_from_spec(spec)\nsys.modules['r'] = r\nspec.loader.exec_module(r)\n"
        f"r.ROOT = Path({str(tmp_path)!r})\nr.MANIFEST = Path({str(path)!r})\n"
        f"r.CLASSIFIED = Path({str(tmp_path / 'none.toml')!r})\nr.__file__ = __file__\n"
        "r.load_manifest.__defaults__ = (r.MANIFEST,)\nr.load_classified.__defaults__ = (r.CLASSIFIED,)\n"
        "raise SystemExit(r.main())\n",
        encoding="utf-8",
    )
    (tmp_path / "pytest.ini").write_text("[pytest]\ntimeout = 2\n", encoding="utf-8")
    out = tmp_path / "out.jsonl"
    import subprocess

    result = subprocess.run(
        [sys.executable, "-B", str(script), "--out", str(out)], capture_output=True, text=True, check=False, timeout=25
    )
    assert out.exists(), result.stdout + result.stderr
    rows = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    return {f"{row['operator']} {row['before']}": row["outcome"] for row in rows}


def test_kills_survivors_and_unreached_code_are_told_apart(tmp_path, monkeypatch) -> None:
    source = "def f(a, b):\n    if a > 9:\n        b.close()\n    return a < b\n"
    test = "from safety_sample import f\n\n\ndef test_f():\n    assert f(1, 2)\n    assert not f(2, 1)\n"
    outcomes = _outcomes(tmp_path, monkeypatch, source, test)
    assert outcomes["CMP_NEGATE a < b#0"] == "killed"
    assert outcomes["CMP_BOUNDARY a < b#0"] == "survived"
    assert outcomes["CALL_REMOVE b.close()"] == "survived"


def test_a_timeout_and_a_fixture_error_are_not_kills(tmp_path, monkeypatch) -> None:
    source = "def f(a, b):\n    while a < b:\n        a += 1\n    return a\n"
    test = (
        "import pytest\nfrom safety_sample import f\n\n\n@pytest.fixture\ndef value():\n"
        "    assert f(0, 3) == 3\n    return 3\n\n\ndef test_value(value):\n    assert value == 3\n"
    )
    outcomes = _outcomes(tmp_path, monkeypatch, source, test)
    assert outcomes["RETURN_VALUE return a"] == "error"
    assert "killed" not in outcomes.values()
    test = "from safety_sample import f\n\n\ndef test_f():\n    assert f(0, 3) == 3\n"
    assert _outcomes(tmp_path, monkeypatch, source, test)["ARITH a += 1"] == "timeout"


def _row(mutant_id: str, outcome: str) -> dict[str, str]:
    return {"id": mutant_id, "outcome": outcome}


def test_only_a_classified_survivor_leaves_the_denominator() -> None:
    rows = [
        _row("k", "killed"),
        _row("e", "survived"),
        _row("u", "survived"),
        _row("t", "timeout"),
        _row("s", "survived"),
    ]
    classified = {"e": {"status": "equivalent"}, "u": {"status": "unkillable"}, "t": {"status": "equivalent"}}
    summary = runner.summarize(rows, classified)
    assert (summary["equivalent"], summary["unkillable"], summary["killable"]) == (1, 1, 3)
    assert summary["kill_rate_of_killable"] == round(1 / 3, 6)
    assert summary["unclassified_not_killed"] == ["t", "s"]
    endless = runner.summarize([_row("t", "timeout")], {"t": {"status": "unkillable"}})
    assert (endless["unkillable"], endless["unclassified_not_killed"]) == (1, [])


def test_a_classification_that_is_wrong_or_orphaned_is_stale() -> None:
    classified = {"k": {"status": "equivalent"}, "gone": {"status": "unkillable"}}
    assert runner.summarize([_row("k", "killed")], classified)["stale_classifications"] == ["k", "gone"]


def test_a_classification_without_a_reason_is_refused(tmp_path) -> None:
    path = tmp_path / "c.toml"
    path.write_text('[mutant."x"]\nstatus = "equivalent"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="needs status"):
        runner.load_classified(path)


def test_the_committed_manifest_and_classifications_match_the_source() -> None:
    manifest = runner.load_manifest()
    known = {m.mutant_id for m in runner.inventory(manifest)}
    assert len(known) > 1000
    assert set(runner.load_classified()) <= known
    for target in manifest.targets:
        assert all((ROOT / test.split("::")[0]).exists() for test in target.tests), target.name


@pytest.mark.parametrize("stop_at_failure", [True, False])
def test_verification_runs_past_a_failing_test_and_a_mutant_run_stops_at_it(stop_at_failure) -> None:
    session = runner._Session(None, None, stop_at_failure=stop_at_failure)
    session.pytest_sessionstart(SimpleNamespace(shouldstop=False))
    session.pytest_runtest_logreport(
        SimpleNamespace(nodeid="t.py::a", when="call", duration=0.0, failed=True, skipped=False, longrepr="boom")
    )
    assert bool(session._session.shouldstop) is stop_at_failure
    assert session.failures == ["t.py::a"]
