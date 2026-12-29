"""The level table and scripts/harness_level.py: every rule, the import rule, and changes through git."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from scripts import harness_level as hl

ROOT = Path(__file__).resolve().parents[2]
S = "src/hft_platform/"

RULE_EXAMPLES = [
    ("money", S + "risk/new_gate.py"),
    ("money", S + "strategies/new_maker.py"),
    ("money", S + "feed_adapter/new_broker/client.py"),
    ("money", S + "contracts/new.py"),
    ("money", S + "services/bootstrap.py"),
    ("money", S + "ops/manual_rearm.py"),
    ("money", S + "cli/_risk.py"),
    ("money", "config/env/live/main.yaml"),
    ("money", "docker-compose.new.yml"),
    ("money", "ops/hft-engine.service"),
    ("operations", "ops/new_report.sh"),
    ("money", "rust_core/src/lib.rs"),
    ("data", S + "recorder/new_writer.py"),
    ("operations", S + "observability/new_metric.py"),
    ("other", S + "alpha/new_study.py"),
    ("other", S + "core/new_helper.py"),
    ("other", "tests/unit/test_new.py"),
    ("other", "config/research/new.yaml"),
    ("other", "scripts/latency/new_probe.py"),
    ("operations", "scripts/check_new.py"),
    ("operations", "Makefile"),
    ("other", "docs/new.md"),
]

JUDGE_EXAMPLES = [
    "tests/fixtures/new.json",
    "scripts/check_new.py",
    "scripts/harness_snapshot.py",
    "Makefile",
    ".claude/hooks/new_guard.py",
    "agent_bench/scenarios/new.yaml",
    S + "alpha/_sub_gates/new.py",
    "reference/positions.py",
    "config/harness/levels.toml",
]


@pytest.fixture(scope="module")
def table() -> hl.Table:
    return hl.load_table(ROOT)


def _rule_index(table: hl.Table, path: str) -> int:
    return next(i for i, (_, patterns) in enumerate(table.rules) if any(p.match(path) for p in patterns))


@pytest.mark.parametrize(("level", "path"), RULE_EXAMPLES)
def test_rule_gives_the_level(table: hl.Table, level: str, path: str) -> None:
    assert table.level(path) == level


def test_every_rule_has_an_example(table: hl.Table) -> None:
    assert {_rule_index(table, path) for _, path in RULE_EXAMPLES} == set(range(len(table.rules)))


@pytest.mark.parametrize("path", JUDGE_EXAMPLES)
def test_judge_paths_are_marked(table: hl.Table, path: str) -> None:
    assert table.is_judge(path)


def test_every_judge_pattern_group_has_an_example() -> None:
    groups = hl.tomllib.loads((ROOT / hl.TABLE_PATH).read_text(encoding="utf-8"))["judge"]
    unused = [g["why"] for g in groups if not any(hl._glob(p).match(x) for p in g["paths"] for x in JUDGE_EXAMPLES)]
    assert unused == []


def test_product_code_is_not_judge_class(table: hl.Table) -> None:
    assert not table.is_judge(S + "risk/engine.py")


@pytest.mark.parametrize("path", [S + "new_package/thing.py", S + "new_module.py", "scripts/new_tool.py", "new.cfg"])
def test_a_file_without_a_rule_is_an_error(table: hl.Table, path: str) -> None:
    with pytest.raises(hl.UnmatchedError, match=path):
        hl.file_level(path, table, {})


def test_every_file_in_the_four_folders_has_a_level(table: hl.Table) -> None:
    paths = [p for p in hl.Trees(ROOT).files(None) if p.startswith(hl.PACKAGES)]
    assert sorted(p for p in paths if table.level(p) is None) == []


def test_unknown_level_in_the_table_is_rejected() -> None:
    with pytest.raises(hl.LevelError, match="unknown level"):
        hl.parse_table('[[rule]]\nlevel = "cash"\npaths = []\n[[judge]]\npaths = []\n')


def test_imports_are_read_from_functions_and_relative_forms_but_not_type_checking() -> None:
    source = (
        "from typing import TYPE_CHECKING\n"
        "from . import sibling\n"
        "from ..core import helper\n"
        "if TYPE_CHECKING:\n    import hidden\nelse:\n    import shown\n"
        "def f():\n    import late\n"
    )
    names = hl.imported_names(source, "pkg.risk.gate", is_package=False)
    assert {"pkg.risk:sibling", "pkg.core:helper", "shown", "late"} <= names
    assert "hidden" not in names


TABLE = """
[[rule]]
level = "money"
paths = ["src/app/risk/**"]
[[rule]]
level = "data"
paths = ["src/app/store/**"]
[[rule]]
level = "other"
paths = ["src/app/**", "tests/**", "config/**", "docs/**"]
[[judge]]
paths = ["tests/**"]
free_when_added = ["tests/**/test_*.py"]
"""


def _git(root: Path, *args: str) -> str:
    base = ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    base += ["-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null"]
    return subprocess.run([*base, *args], check=True, capture_output=True, text=True).stdout.strip()


def _put(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")


def _commit(root: Path, subject: str) -> str:
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", subject)
    return _git(root, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in [n for n in os.environ if n.startswith("GIT_")]:
        monkeypatch.delenv(name)
    _git(tmp_path, "init", "-q", "-b", "main")
    _put(
        tmp_path,
        {
            "config/harness/levels.toml": TABLE,
            "src/app/__init__.py": "",
            "src/app/risk/__init__.py": "",
            "src/app/risk/gate.py": "from app.shared import maths\n",
            "src/app/shared/__init__.py": "from app.shared import unused\n",
            "src/app/shared/unused.py": "",
            "src/app/shared/maths.py": "from .deeper import value\n",
            "src/app/shared/deeper.py": "value = 1\n",
            "src/app/shared/alone.py": "",
            "src/app/store/rows.py": "",
        },
    )
    _commit(tmp_path, "base")
    return tmp_path


def _change(repo: Path, base: str, head: str | None = None) -> hl.ChangeLevel:
    trees = hl.Trees(repo)
    sides = hl.diff_sides(trees, base, head)
    return hl.change_level(trees, hl.load_table(repo), sides, sides[0][0])


def test_shared_code_imported_by_money_is_money(repo: Path) -> None:
    reached = hl.Trees(repo).money_by_import(None, hl.load_table(repo))
    assert reached == {
        "src/app/__init__.py": "src/app/risk/gate.py",
        "src/app/shared/__init__.py": "src/app/risk/gate.py",
        "src/app/shared/maths.py": "src/app/risk/gate.py",
        "src/app/shared/deeper.py": "src/app/shared/maths.py",
    }


def test_a_planted_shared_import_turns_the_module_money(repo: Path) -> None:
    _put(repo, {"src/app/shared/alone.py": "x = 2\n"})
    assert _change(repo, "HEAD").level == "other"

    _put(repo, {"src/app/risk/new.py": "def f():\n    from app.shared.alone import x\n"})
    change = _change(repo, "HEAD")
    alone = next(f for f in change.files if f.path == "src/app/shared/alone.py")
    assert (alone.level, alone.table_level, alone.imported_by) == ("money", "other", "src/app/risk/new.py")


def test_dropping_the_import_in_the_same_change_does_not_lower_the_level(repo: Path) -> None:
    _put(repo, {"src/app/risk/gate.py": "", "src/app/shared/maths.py": "y = 0\n"})
    head = _commit(repo, "drop")
    maths = next(f for f in _change(repo, "HEAD~1", head).files if f.path.endswith("maths.py"))
    assert maths.level == "money"


def test_the_highest_level_of_the_touched_files_applies(repo: Path) -> None:
    _put(repo, {"src/app/store/rows.py": "a = 1\n", "docs/n.md": "n\n"})
    assert _change(repo, "HEAD").level == "data"


@pytest.mark.parametrize("committed", [True, False])
def test_a_deleted_file_is_judged_by_its_old_path(repo: Path, committed: bool) -> None:
    (repo / "src/app/risk/gate.py").unlink()
    head = _commit(repo, "delete") if committed else None
    change = _change(repo, "HEAD~1" if committed else "HEAD", head)
    assert [(f.path, f.level) for f in change.files] == [("src/app/risk/gate.py", "money")]


def test_a_renamed_file_is_judged_by_both_paths(repo: Path) -> None:
    (repo / "docs").mkdir()
    _git(repo, "mv", "src/app/risk/gate.py", "docs/gate.py")
    head = _commit(repo, "rename")
    change = _change(repo, "HEAD~1", head)
    assert [f.path for f in change.files] == ["docs/gate.py", "src/app/risk/gate.py"]
    assert change.level == "money"


@pytest.mark.parametrize(
    ("path", "judge"),
    [("tests/unit/test_new.py", False), ("tests/unit/conftest.py", True), ("tests/fixtures/new.json", True)],
)
@pytest.mark.parametrize("committed", [True, False])
def test_only_a_new_test_file_is_free_of_the_judge_mark(repo: Path, path: str, judge: bool, committed: bool) -> None:
    _put(repo, {path: "x = 1\n"})
    head = _commit(repo, "add") if committed else None
    assert _change(repo, "HEAD~1" if committed else "HEAD", head).judge is judge


@pytest.mark.parametrize("how", ["edit", "delete", "rename"])
def test_an_existing_test_stays_judge_class(repo: Path, how: str) -> None:
    old = repo / "tests/unit/test_old.py"
    _put(repo, {"tests/unit/test_old.py": "assert True\n"})
    _commit(repo, "a test")
    if how == "edit":
        old.write_text("assert 1\n", encoding="utf-8")
    elif how == "delete":
        old.unlink()
    else:
        old.rename(repo / "tests/unit/test_moved.py")
    assert _change(repo, "HEAD").judge
    _commit(repo, how)
    assert _change(repo, "HEAD~1", "HEAD").judge


def test_name_status_fields_split_by_side() -> None:
    fields = ["A", "a", "M", "m", "D", "d", "R090", "old", "new", "C100", "from", "copy", ""]
    assert hl.split_name_status(fields) == (["m", "d", "old", "from"], ["a", "m", "new", "copy"])


def test_history_counts_the_import_rule(repo: Path) -> None:
    _put(repo, {"src/app/shared/maths.py": "z = 1\n"})
    _commit(repo, "shared")
    _put(repo, {"tests/conftest.py": "\n"})
    _commit(repo, "test")
    results = hl.history(hl.Trees(repo), hl.load_table(repo), "2000-01-01", "main")
    report = hl.history_markdown(results)
    assert "Money-class only through the import rule: 1" in report
    assert "Money-class or judge-class: 2" in report
    assert [c.judge for _, _, c in results] == [True, False]


def test_command_line_exit_codes(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert hl.main(["src/app/shared/maths.py"], repo) == 0
    assert "level: money" in capsys.readouterr().out
    assert hl.main(["--check"], repo) == 0
    _put(repo, {"src/elsewhere.py": ""})
    assert hl.main(["--check"], repo) == 1
    assert "src/elsewhere.py" in capsys.readouterr().err
    assert hl.main(["--diff", "no-such-rev"], repo) == 2
    with pytest.raises(SystemExit) as stop:
        hl.main([], repo)
    assert stop.value.code == 2


@pytest.mark.parametrize("committed", [True, False])
def test_a_change_that_only_a_commit_or_the_index_holds_is_seen(repo: Path, committed: bool) -> None:
    gate = "src/app/risk/gate.py"
    before = (repo / gate).read_text(encoding="utf-8")
    base = _git(repo, "rev-parse", "HEAD")
    _put(repo, {gate: "LIMIT = 0\n"})
    _git(repo, "add", "-A")
    if committed:
        _git(repo, "commit", "-q", "-m", "change")
    _put(repo, {gate: before})

    assert _change(repo, base).level == "money"
    assert hl.only_committed(hl.Trees(repo), base) == [gate]


@pytest.mark.parametrize("flag", ["--skip-worktree", "--assume-unchanged"])
def test_a_file_git_was_told_not_to_compare_stops_the_computation(repo: Path, flag: str) -> None:
    _git(repo, "update-index", flag, "src/app/risk/gate.py")

    with pytest.raises(hl.LevelError, match="src/app/risk/gate.py"):
        _change(repo, "HEAD")


def test_a_repository_inside_this_one_stops_the_computation(repo: Path) -> None:
    _put(repo, {"docs/nested/a.md": "a\n"})
    _git(repo / "docs/nested", "init", "-q")
    _commit(repo / "docs/nested", "a")

    with pytest.raises(hl.LevelError, match="docs/nested"):
        _change(repo, "HEAD")


def test_each_table_gets_its_own_import_closure(repo: Path) -> None:
    trees = hl.Trees(repo)
    lowered = hl.parse_table(TABLE.replace('"money"', '"other"'))

    assert trees.money_by_import(None, lowered) == {}
    assert "src/app/shared/maths.py" in trees.money_by_import(None, hl.load_table(repo))


def test_git_variables_do_not_point_at_another_repository(
    repo: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = tmp_path_factory.mktemp("other") / "clone"
    _git(repo, "clone", "-q", str(repo), str(other))
    _put(repo, {"src/app/risk/gate.py": "LIMIT = 0\n"})
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))

    assert _change(repo, "HEAD").level == "money"


def test_history_holds_every_change_or_says_why_not(
    repo: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    for day, name in (("2090-07-01", "risk/a.py"), ("2020-01-01", "store/b.py"), ("2090-07-02", "store/c.py")):
        monkeypatch.setenv("GIT_COMMITTER_DATE", f"{day}T12:00:00")
        _put(repo, {f"src/app/{name}": "x = 1\n"})
        _commit(repo, name)
    table = hl.load_table(repo)

    found = hl.history(hl.Trees(repo), table, "2090-06-01", "main")
    assert [subject for _, subject, _ in found] == ["store/c.py", "risk/a.py"]
    for wrong in ("2090-6-1", "junk"):
        with pytest.raises(hl.LevelError, match="takes a date"):
            hl.history(hl.Trees(repo), table, wrong, "main")
    shallow = tmp_path_factory.mktemp("shallow") / "clone"
    _git(repo, "clone", "-q", "--depth", "2", f"file://{repo}", str(shallow))
    with pytest.raises(hl.LevelError, match="shallow"):
        hl.history(hl.Trees(shallow), table, "2090-06-01", "main")


@pytest.mark.parametrize("path", ["src/app/shared//maths.py", "docs/../src/app/risk/gate.py", "src/app/risk", "/etc"])
def test_a_path_git_does_not_use_is_refused(repo: Path, path: str) -> None:
    assert hl.main([path], repo) == 2


@pytest.mark.parametrize(
    "table",
    [
        TABLE.replace('paths = ["src/app/risk/**"]', 'paths = "src/app/risk/**"'),
        TABLE + '[[Judge]]\npaths = ["docs/**"]\n',
    ],
)
def test_a_misspelt_table_is_an_error(table: str) -> None:
    with pytest.raises(hl.LevelError):
        hl.parse_table(table)


def test_check_sees_a_link_to_a_folder(repo: Path) -> None:
    (repo / "src/elsewhere").symlink_to("app")
    _commit(repo, "link")

    assert hl.main(["--check"], repo) == 1


def test_a_head_without_a_diff_is_refused(repo: Path) -> None:
    with pytest.raises(SystemExit):
        hl.main(["--check", "--head", "main"], repo)
