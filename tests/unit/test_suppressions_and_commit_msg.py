"""Suppression ratchet and conventional-commit check (formerly AGENTS.md prose)."""

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / f"scripts/{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


sup = _load("check_suppressions")
cm = _load("check_commit_msg")


def _tree(tmp_path: Path, body: str) -> tuple[Path, Path]:
    src = tmp_path / "src"
    src.mkdir()
    (src / "m.py").write_text(body)
    return src, tmp_path / "baseline.json"


def test_suppressions_new_reasonless_noqa_fails_the_ratchet(tmp_path):
    src, base = _tree(tmp_path, "import os  # noqa: F401\n")
    base.write_text("{}")
    assert sup.main(["--root", str(src), "--baseline", str(base)]) == 1


def test_suppressions_noqa_with_a_reason_passes(tmp_path):
    src, base = _tree(
        tmp_path, "import os  # noqa: F401  # re-exported for plugins\nx = 1  # type: ignore[x] - stub gap\n"
    )
    base.write_text("{}")
    assert sup.main(["--root", str(src), "--baseline", str(base)]) == 0


def test_suppressions_bare_type_ignore_counts_as_reasonless(tmp_path):
    src, base = _tree(tmp_path, "x = f()  # type: ignore\n")
    base.write_text("{}")
    assert sup.main(["--root", str(src), "--baseline", str(base)]) == 1


def test_suppressions_existing_count_within_baseline_passes(tmp_path):
    src, base = _tree(tmp_path, "import os  # noqa: F401\n")
    base.write_text(json.dumps({(src / "m.py").as_posix(): 1}))
    assert sup.main(["--root", str(src), "--baseline", str(base)]) == 0


def test_suppressions_missing_root_is_a_usage_error(tmp_path):
    assert sup.main(["--root", str(tmp_path / "nope"), "--baseline", str(tmp_path / "b.json")]) == 2


def test_suppressions_repository_is_within_its_baseline():
    import os

    cwd = os.getcwd()
    os.chdir(ROOT)
    try:
        assert sup.main([]) == 0
    finally:
        os.chdir(cwd)


@pytest.mark.parametrize(
    "subject",
    [
        "feat: add x",
        "fix(risk): release exposure on cancel",
        "refactor!: drop legacy path",
        "alpha(r47): record gate C",
        "Merge pull request #1 from a/b",
        'Revert "feat: x"',
        "fixup! feat: x",
    ],
)
def test_commit_msg_accepts_conventional_and_git_generated_subjects(subject):
    assert cm.subject_ok(subject + "\n\nbody")


@pytest.mark.parametrize("subject", ["Add x", "feature: x", "fix:no space", "feat(risk) missing colon", ""])
def test_commit_msg_rejects_nonconventional_subjects(subject):
    assert not cm.subject_ok(subject)


def test_commit_msg_skips_comment_lines_before_the_subject(tmp_path):
    f = tmp_path / "MSG"
    f.write_text("# Please enter the commit message\nfix: real subject\n")
    assert cm.main([str(f)]) == 0


def test_commit_msg_unreadable_file_is_a_usage_error(tmp_path):
    assert cm.main([str(tmp_path / "missing")]) == 2
