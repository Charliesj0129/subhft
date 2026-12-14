"""Comment ratchet: no new '#' comment lines in Python source (scripts/check_comment_ratchet.py)."""

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/check_comment_ratchet.py"
BASELINE = "scripts/comment_baseline.json"


def _load():
    spec = importlib.util.spec_from_file_location("check_comment_ratchet", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["check_comment_ratchet"] = mod
    spec.loader.exec_module(mod)
    return mod


cr = _load()


def _repo(tmp_path: Path, files: dict[str, str], baseline: dict[str, int] | None) -> Path:
    for rel, body in files.items():
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body)
    (tmp_path / "scripts").mkdir(exist_ok=True)
    if baseline is not None:
        (tmp_path / BASELINE).write_text(json.dumps(baseline))
    return tmp_path


def _run(root: Path, *args: str) -> int:
    return cr.main(["--root", str(root), *args])


def _baseline(root: Path) -> dict[str, int]:
    return json.loads((root / BASELINE).read_text())


def test_new_comment_in_a_baselined_file_is_rejected(tmp_path, capsys):
    root = _repo(tmp_path, {"src/m.py": "x = 1\n# old\ny = 2  # new\n"}, {"src/m.py": 1})
    assert _run(root) == 1
    assert "src/m.py: 2 comment line(s) (baseline 1, +1)" in capsys.readouterr().out


def test_any_comment_in_a_file_without_a_baseline_entry_is_rejected(tmp_path, capsys):
    root = _repo(tmp_path, {"src/new.py": "x = 1  # why\n", "src/clean.py": "x = 1\n"}, {})
    assert _run(root) == 1
    out = capsys.readouterr().out
    assert "src/new.py: 1 comment line(s) (no baseline entry)" in out
    assert "src/clean.py" not in out


def test_comment_in_each_scanned_directory_is_rejected(tmp_path):
    for rel in ("src/a.py", "research/a.py", "scripts/a.py", ".claude/hooks/a.py"):
        root = _repo(tmp_path / rel.split("/")[0].lstrip("."), {rel: "x = 1\n# c\n"}, {})
        assert _run(root) == 1, rel


def test_removing_comments_passes_and_prompts_to_lock_the_gain(tmp_path, capsys):
    root = _repo(tmp_path, {"src/m.py": "x = 1\n# one\n"}, {"src/m.py": 3})
    assert _run(root) == 0
    assert "1 file(s) below baseline" in capsys.readouterr().out


def test_file_at_exactly_its_baseline_passes(tmp_path):
    root = _repo(tmp_path, {"src/m.py": "# a\n# b\n"}, {"src/m.py": 2})
    assert _run(root) == 0


def test_hash_inside_strings_fstrings_and_docstrings_is_not_a_comment(tmp_path):
    body = (
        '"""# module docstring\n# second line\n"""\n'
        "a = '# single'\n"
        'b = "# double"\n'
        "c = f'{a} # fstring {b!r:>10} # tail'\n"
        "d = '''\n# inside a triple quote\n'''\n"
        "e = b'# bytes'\n"
        "f = r'# raw'\n"
        "def g():\n"
        '    """# function docstring"""\n'
    )
    root = _repo(tmp_path, {"src/m.py": body}, {})
    assert _run(root) == 0


def test_shebang_encoding_line_and_tool_directives_are_not_counted(tmp_path):
    body = (
        "#!/usr/bin/env python3\n"
        "# -*- coding: utf-8 -*-\n"
        "import os  # noqa: F401\n"
        "import sys  # NOQA\n"
        "x: int = f()  # type: ignore[assignment]\n"
        "y = 1  # pragma: no cover\n"
        "z = 1  # pragma: no branch\n"
        "# fmt: off\n"
        "w = [1,2]\n"
        "# fmt: on\n"
        "v = 1  # pylint: disable=invalid-name\n"
        "# mypy: ignore-errors\n"
        "u = 1  # pyright: ignore\n"
        "t = 1  # nosec B101\n"
        "s = 1.5  # precision-ok: display only\n"
        "r = 1  # noqa: E501  # reason the suppressions gate requires\n"
        "q = 1  # type: ignore[x] - stub gap\n"
    )
    root = _repo(tmp_path, {"src/m.py": body}, {})
    assert _run(root) == 0


@pytest.mark.parametrize(
    "line",
    [
        "x = 1  # prose first # noqa",
        "x = 1  # pragma: because I said so",
        "x = 1  # type: int",
        "x = 1  # fmt: later",
        "x = 1  # nosecurity",
        "x = 1  # noqa-ish words",
        "# TODO: remove",
        "# ---- banner ----",
    ],
)
def test_prose_that_only_resembles_a_directive_is_still_a_comment(tmp_path, line):
    root = _repo(tmp_path, {"src/m.py": line + "\n"}, {})
    assert _run(root) == 1


def test_shebang_and_encoding_exemptions_apply_only_where_python_honours_them(tmp_path):
    late_shebang = "x = 1\n#!/usr/bin/env python3\n"
    late_coding = "x = 1\ny = 2\n# coding: utf-8\n"
    trailing_coding = "x = 1  # coding: utf-8\n"
    for body in (late_shebang, late_coding, trailing_coding):
        root = _repo(tmp_path / str(abs(hash(body))), {"src/m.py": body}, {})
        assert _run(root) == 1, body


def test_encoding_declaration_on_line_two_after_a_shebang_is_not_counted(tmp_path):
    root = _repo(tmp_path, {"src/m.py": "#!/usr/bin/env python3\n# vim: set fileencoding=latin-1 :\nx = 1\n"}, {})
    assert _run(root) == 0


def test_a_file_that_does_not_tokenize_fails_closed(tmp_path, capsys):
    root = _repo(tmp_path, {"src/bad.py": "x = (\n"}, {})
    assert _run(root) == 1
    assert "src/bad.py: cannot be checked" in capsys.readouterr().out


def test_cache_and_virtualenv_directories_are_skipped(tmp_path):
    files = {f"src/{d}/m.py": "# c\n" for d in ("__pycache__", ".venv", "node_modules")}
    root = _repo(tmp_path, {**files, "src/ok.py": "x = 1\n"}, {})
    assert _run(root) == 0


def test_update_refuses_to_raise_an_entry_and_writes_nothing(tmp_path, capsys):
    root = _repo(tmp_path, {"src/m.py": "# a\n# b\n"}, {"src/m.py": 1})
    assert _run(root, "--update") == 1
    assert _baseline(root) == {"src/m.py": 1}
    assert "refusing --update" in capsys.readouterr().out


def test_update_refuses_to_add_a_nonzero_entry_and_writes_nothing(tmp_path):
    root = _repo(tmp_path, {"src/m.py": "# a\n", "src/n.py": "# b\n"}, {"src/m.py": 1})
    assert _run(root, "--update") == 1
    assert _baseline(root) == {"src/m.py": 1}


def test_update_refuses_when_any_one_entry_would_rise_even_if_others_fall(tmp_path):
    root = _repo(tmp_path, {"src/a.py": "x = 1\n", "src/b.py": "# 1\n# 2\n"}, {"src/a.py": 5, "src/b.py": 1})
    assert _run(root, "--update") == 1
    assert _baseline(root) == {"src/a.py": 5, "src/b.py": 1}


def test_update_lowers_and_drops_entries(tmp_path):
    files = {"src/a.py": "# 1\nx = 1\n", "src/b.py": "x = 1\n", "src/same.py": "# s\n# t\n"}
    root = _repo(tmp_path, files, {"src/a.py": 3, "src/b.py": 2, "src/gone.py": 4, "src/same.py": 2})
    assert _run(root, "--update") == 0
    assert _baseline(root) == {"src/a.py": 1, "src/same.py": 2}
    assert _run(root) == 0


def test_update_without_a_baseline_is_an_environment_error(tmp_path):
    root = _repo(tmp_path, {"src/m.py": "x = 1\n"}, None)
    assert _run(root, "--update") == 2
    assert not (root / BASELINE).exists()


def test_init_writes_the_first_baseline_and_never_overwrites_one(tmp_path):
    root = _repo(tmp_path, {"src/m.py": "# a\n# b\n", "src/n.py": "x = 1\n"}, None)
    assert _run(root) == 2
    assert _run(root, "--init") == 0
    assert _baseline(root) == {"src/m.py": 2}
    (root / "src/m.py").write_text("# a\n# b\n# c\n")
    assert _run(root, "--init") == 1
    assert _baseline(root) == {"src/m.py": 2}


@pytest.mark.parametrize(
    "content", ["not json", "[1, 2]", '{"src/m.py": -1}', '{"src/m.py": "3"}', '{"src/m.py": true}']
)
def test_malformed_baseline_is_an_environment_error(tmp_path, content):
    root = _repo(tmp_path, {"src/m.py": "x = 1\n"}, None)
    (root / BASELINE).write_text(content)
    assert _run(root) == 2


def test_root_without_any_scanned_directory_is_an_environment_error(tmp_path):
    assert _run(tmp_path) == 2


def test_help_exits_zero_and_unknown_flag_exits_two():
    with pytest.raises(SystemExit) as helped:
        cr.main(["--help"])
    with pytest.raises(SystemExit) as bogus:
        cr.main(["--no-such-flag-xyz"])
    assert (helped.value.code, bogus.value.code) == (0, 2)


@pytest.mark.parametrize("mode", ["--init", "--update"])
def test_files_cannot_be_combined_with_a_baseline_write(tmp_path, mode):
    root = _repo(tmp_path, {"src/m.py": "x = 1\n"}, {})
    with pytest.raises(SystemExit) as combined:
        _run(root, "--files", str(root / "src/m.py"), mode)
    assert combined.value.code == 2


def test_files_mode_checks_only_the_named_files(tmp_path, capsys):
    root = _repo(tmp_path, {"src/a.py": "# c\n", "src/b.py": "# c\n"}, {})
    assert _run(root, "--files", str(root / "src/a.py")) == 1
    out = capsys.readouterr().out
    assert "src/a.py" in out and "src/b.py" not in out


def test_files_mode_ignores_unscanned_and_non_python_files(tmp_path):
    root = _repo(tmp_path, {"src/ok.py": "x = 1\n", "tests/t.py": "# c\n", "src/notes.txt": "# c\n"}, {})
    named = [str(root / "tests/t.py"), str(root / "src/notes.txt"), str(root / "src/missing.py"), "/etc/hostname"]
    assert _run(root, "--files", *named) == 0


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "-c", "commit.gpgsign=false", *args],
        cwd=root,
        check=True,
        capture_output=True,
    )


def test_files_mode_names_the_added_comment_lines_and_not_the_old_ones(tmp_path, capsys):
    root = _repo(tmp_path, {"src/m.py": "# old one\nx = 1\n# old two\n"}, {"src/m.py": 2})
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    (root / "src/m.py").write_text("# old one\nx = 1\n# old two\ny = 2  # brand new\n")
    assert _run(root, "--files", str(root / "src/m.py")) == 1
    out = capsys.readouterr().out
    assert "src/m.py:4: # brand new" in out
    assert "old one" not in out and "old two" not in out


def test_files_mode_lists_every_comment_of_an_untracked_file(tmp_path, capsys):
    root = _repo(tmp_path, {"src/seed.py": "x = 1\n"}, {})
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    (root / "src/fresh.py").write_text("# first\nx = 1  # second\n")
    assert _run(root, "--files", str(root / "src/fresh.py")) == 1
    out = capsys.readouterr().out
    assert "src/fresh.py:1: # first" in out and "src/fresh.py:2: # second" in out


def test_files_mode_caps_a_long_listing(tmp_path, capsys):
    root = _repo(tmp_path, {"src/m.py": "".join(f"# c{i}\n" for i in range(30))}, {})
    assert _run(root, "--files", str(root / "src/m.py")) == 1
    assert "... and 10 more" in capsys.readouterr().out


def test_the_script_runs_as_a_process_with_the_documented_exit_codes(tmp_path):
    root = _repo(tmp_path, {"src/m.py": "x = 1  # c\n"}, {})
    ran = subprocess.run([sys.executable, str(SCRIPT), "--root", str(root)], capture_output=True, text=True, timeout=25)
    assert (ran.returncode, "src/m.py" in ran.stdout) == (1, True)


def test_the_real_repository_is_within_its_baseline():
    assert cr.main(["--root", str(ROOT)]) == 0


def test_the_real_baseline_has_no_zero_or_stale_entries():
    base = json.loads((ROOT / BASELINE).read_text())
    assert [rel for rel, n in base.items() if n <= 0 or not (ROOT / rel).is_file()] == []
