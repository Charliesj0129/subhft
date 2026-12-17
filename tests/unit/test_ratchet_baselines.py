"""Ratchet baselines: no PR may raise an entry of a ratchet baseline file (scripts/check_ratchet_baselines.py)."""

import importlib.util
import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/check_ratchet_baselines.py"
REGISTRY = "scripts/ratchet_baselines.toml"
SUPP = "scripts/suppression_baseline.json"
COMM = "scripts/comment_baseline.json"


def _load():
    spec = importlib.util.spec_from_file_location("check_ratchet_baselines", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["check_ratchet_baselines"] = mod
    spec.loader.exec_module(mod)
    return mod


rb = _load()


def _git(root: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    done = subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "-c", "commit.gpgsign=false", "-C", str(root), *args],
        capture_output=True,
        text=True,
        check=True,
        env=env,
    )
    return done.stdout.strip()


def _toml(paths: tuple[str, ...] = (SUPP,), bootstrap: tuple[str, ...] = ()) -> str:
    rows = [
        f'[[baseline]]\npath = "{p}"\nshape = "count-map"\nbootstrap = {str(p in bootstrap).lower()}\n' for p in paths
    ]
    return "\n".join(rows)


def _json(counts: dict[str, int]) -> str:
    return json.dumps(counts)


def _write(root: Path, files: dict[str, str | None]) -> None:
    for rel, body in files.items():
        target = root / rel
        if body is None:
            target.unlink()
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body)


def _commit(root: Path, files: dict[str, str | None], message: str = "change") -> str:
    _write(root, files)
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", message)
    return _git(root, "rev-parse", "HEAD")


def _repo(tmp_path: Path, files: dict[str, str]) -> tuple[Path, str]:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "symbolic-ref", "HEAD", "refs/heads/main")
    return root, _commit(root, files, "base")


def _standard(counts: dict[str, int]) -> dict[str, str]:
    return {REGISTRY: _toml(), SUPP: _json(counts)}


def _run(root: Path, base: str | None = None) -> int:
    return rb.main(["--root", str(root), *(["--base-ref", base] if base else [])])


def test_raising_an_existing_entry_is_rejected(tmp_path, capsys):
    root, base = _repo(tmp_path, _standard({"src/a.py": 2, "src/b.py": 1}))
    _write(root, {SUPP: _json({"src/a.py": 3, "src/b.py": 1})})
    assert _run(root, base) == 1
    out = capsys.readouterr().out
    assert f"{SUPP}: src/a.py: raised 2 -> 3" in out
    assert "src/b.py" not in out


def test_raising_an_entry_in_a_committed_change_is_rejected(tmp_path):
    root, base = _repo(tmp_path, _standard({"src/a.py": 2}))
    _commit(root, {SUPP: _json({"src/a.py": 9})})
    assert _run(root, base) == 1


def test_raising_a_zero_entry_is_rejected(tmp_path, capsys):
    root, base = _repo(tmp_path, _standard({"src/a.py": 0}))
    _write(root, {SUPP: _json({"src/a.py": 1})})
    assert _run(root, base) == 1
    assert "src/a.py: raised 0 -> 1" in capsys.readouterr().out


@pytest.mark.parametrize("after", [{"src/a.py": 1}, {"src/a.py": 2}, {"src/a.py": 0}, {}])
def test_lowering_keeping_or_removing_entries_passes(tmp_path, after):
    root, base = _repo(tmp_path, _standard({"src/a.py": 2}))
    _write(root, {SUPP: _json(after)})
    assert _run(root, base) == 0


def test_a_lowered_entry_cannot_hide_a_raised_one_next_to_it(tmp_path, capsys):
    root, base = _repo(tmp_path, _standard({"src/a.py": 5, "src/b.py": 1}))
    _write(root, {SUPP: _json({"src/a.py": 1, "src/b.py": 2})})
    assert _run(root, base) == 1
    assert "src/b.py: raised 1 -> 2" in capsys.readouterr().out


def test_a_new_nonzero_key_is_rejected(tmp_path, capsys):
    root, base = _repo(tmp_path, _standard({"src/a.py": 2}))
    _write(root, {SUPP: _json({"src/a.py": 2, "src/new.py": 1})})
    assert _run(root, base) == 1
    assert "src/new.py: new entry 1 (absent at base)" in capsys.readouterr().out


def test_a_new_zero_key_passes(tmp_path):
    root, base = _repo(tmp_path, _standard({"src/a.py": 2}))
    _write(root, {SUPP: _json({"src/a.py": 2, "src/new.py": 0})})
    assert _run(root, base) == 0


def test_removing_a_key_passes(tmp_path):
    root, base = _repo(tmp_path, _standard({"src/a.py": 2, "src/b.py": 4}))
    _write(root, {SUPP: _json({"src/a.py": 2})})
    assert _run(root, base) == 0


def test_a_key_removed_and_re_added_higher_in_one_change_is_still_a_rise(tmp_path):
    root, base = _repo(tmp_path, _standard({"src/a.py": 2}))
    _write(root, {SUPP: _json({"src/b.py": 1})})
    assert _run(root, base) == 1


def test_every_registered_file_is_checked(tmp_path, capsys):
    base_files = {REGISTRY: _toml((SUPP, COMM)), SUPP: _json({"src/a.py": 1}), COMM: _json({"src/a.py": 1})}
    root, base = _repo(tmp_path, base_files)
    _write(root, {COMM: _json({"src/a.py": 2})})
    assert _run(root, base) == 1
    out = capsys.readouterr().out
    assert f"{COMM}: src/a.py: raised 1 -> 2" in out
    assert SUPP not in out.split("ratchet-baselines:")[0]


def test_an_unregistered_baseline_is_not_checked(tmp_path):
    root, base = _repo(tmp_path, {**_standard({"src/a.py": 1}), COMM: _json({"src/a.py": 1})})
    _write(root, {COMM: _json({"src/a.py": 50})})
    assert _run(root, base) == 0


def test_a_file_absent_at_base_is_all_new_unless_bootstrap_is_set(tmp_path, capsys):
    root, base = _repo(tmp_path, _standard({"src/a.py": 1}))
    _write(root, {REGISTRY: _toml((SUPP, COMM)), COMM: _json({"src/x.py": 4, "src/y.py": 0})})
    assert _run(root, base) == 1
    out = capsys.readouterr().out
    assert f"{COMM}: absent at base" in out
    assert f"{COMM}: src/x.py: new entry 4 (absent at base)" in out
    assert "src/y.py" not in out


def test_bootstrap_accepts_a_baseline_file_that_is_absent_at_base(tmp_path, capsys):
    root, base = _repo(tmp_path, _standard({"src/a.py": 1}))
    _write(root, {REGISTRY: _toml((SUPP, COMM), bootstrap=(COMM,)), COMM: _json({"src/x.py": 4})})
    assert _run(root, base) == 0
    assert "accepted as a first baseline" in capsys.readouterr().out


def test_bootstrap_is_ignored_once_the_file_exists_at_base(tmp_path, capsys):
    base_files = {REGISTRY: _toml((SUPP, COMM)), SUPP: _json({}), COMM: _json({"src/a.py": 1})}
    root, base = _repo(tmp_path, base_files)
    _write(root, {REGISTRY: _toml((SUPP, COMM), bootstrap=(COMM,)), COMM: _json({"src/a.py": 2})})
    assert _run(root, base) == 1
    out = capsys.readouterr().out
    assert f"{COMM}: src/a.py: raised 1 -> 2" in out
    assert "bootstrap = true is stale" in out


def test_a_stale_bootstrap_flag_with_no_rise_passes_with_a_note(tmp_path, capsys):
    base_files = {REGISTRY: _toml((SUPP,), bootstrap=(SUPP,)), SUPP: _json({"src/a.py": 1})}
    root, base = _repo(tmp_path, base_files)
    assert _run(root, base) == 0
    assert "bootstrap = true is stale" in capsys.readouterr().out


def test_dropping_a_registered_baseline_from_the_registry_is_rejected(tmp_path, capsys):
    base_files = {REGISTRY: _toml((SUPP, COMM)), SUPP: _json({"src/a.py": 1}), COMM: _json({"src/a.py": 1})}
    root, base = _repo(tmp_path, base_files)
    _write(root, {REGISTRY: _toml((SUPP,)), COMM: _json({"src/a.py": 99})})
    assert _run(root, base) == 1
    assert f"{COMM}: registered at base, no longer in {REGISTRY}" in capsys.readouterr().out


def test_deleting_a_registered_baseline_file_is_rejected(tmp_path, capsys):
    root, base = _repo(tmp_path, _standard({"src/a.py": 1}))
    _write(root, {SUPP: None})
    assert _run(root, base) == 1
    assert f"{SUPP}: registered baseline is missing from the working tree" in capsys.readouterr().out


@pytest.mark.parametrize(
    "content",
    ["not json", "[1, 2]", '{"src/a.py": -1}', '{"src/a.py": "3"}', '{"src/a.py": true}', '{"src/a.py": 1.5}'],
)
def test_a_malformed_working_baseline_is_rejected(tmp_path, content, capsys):
    root, base = _repo(tmp_path, _standard({"src/a.py": 1}))
    _write(root, {SUPP: content})
    assert _run(root, base) == 1
    assert f"{SUPP}: does not parse as a count-map" in capsys.readouterr().out


def test_a_baseline_that_is_malformed_at_base_cannot_be_compared(tmp_path, capsys):
    root, base = _repo(tmp_path, {REGISTRY: _toml(), SUPP: "not json"})
    _write(root, {SUPP: _json({"src/a.py": 1})})
    assert _run(root, base) == 2
    assert "does not parse as a count-map; cannot tell what rose" in capsys.readouterr().err


def test_a_registry_new_in_this_change_still_compares_the_baselines_at_base(tmp_path):
    root, base = _repo(tmp_path, {SUPP: _json({"src/a.py": 1})})
    _write(root, {REGISTRY: _toml(), SUPP: _json({"src/a.py": 2})})
    assert _run(root, base) == 1


def test_changing_a_registered_shape_is_rejected(tmp_path, monkeypatch, capsys):
    monkeypatch.setitem(rb.SHAPES, "other-map", rb.parse_count_map)
    root, base = _repo(tmp_path, _standard({"src/a.py": 1}))
    _write(root, {REGISTRY: _toml().replace("count-map", "other-map")})
    assert _run(root, base) == 1
    assert f"{SUPP}: shape changed from count-map to other-map" in capsys.readouterr().out


@pytest.mark.parametrize(
    "registry",
    [
        "not = [toml",
        "x = 1\n",
        "baseline = []\n",
        '[[baseline]]\npath = "a.json"\n',
        '[[baseline]]\npath = "a.json"\nshape = "nope"\n',
        '[[baseline]]\npath = "a.json"\nshape = "count-map"\nextra = 1\n',
        '[[baseline]]\npath = "a.json"\nshape = "count-map"\nbootstrap = "yes"\n',
        '[[baseline]]\npath = "../a.json"\nshape = "count-map"\n',
        '[[baseline]]\npath = "/etc/a.json"\nshape = "count-map"\n',
        '[[baseline]]\npath = "./a.json"\nshape = "count-map"\n',
        '[[baseline]]\npath = ""\nshape = "count-map"\n',
        '[[baseline]]\npath = "a.json"\nshape = "count-map"\n[[baseline]]\npath = "a.json"\nshape = "count-map"\n',
    ],
)
def test_an_unusable_registry_is_an_environment_error(tmp_path, registry):
    root, base = _repo(tmp_path, _standard({"src/a.py": 1}))
    _write(root, {REGISTRY: registry})
    assert _run(root, base) == 2


def test_a_missing_registry_is_an_environment_error(tmp_path):
    root, base = _repo(tmp_path, _standard({"src/a.py": 1}))
    _write(root, {REGISTRY: None})
    assert _run(root, base) == 2


def test_an_unreachable_base_ref_fails_closed(tmp_path, capsys):
    root, _ = _repo(tmp_path, _standard({"src/a.py": 1}))
    assert _run(root, "refs/remotes/origin/no-such-branch") == 2
    captured = capsys.readouterr()
    assert "is not a reachable commit" in captured.err
    assert "ok" not in captured.out


def test_a_base_sha_that_is_not_in_the_repository_fails_closed(tmp_path):
    root, _ = _repo(tmp_path, _standard({"src/a.py": 1}))
    assert _run(root, "0123456789abcdef0123456789abcdef01234567") == 2


def test_a_base_ref_that_looks_like_an_option_fails_closed(tmp_path):
    root, _ = _repo(tmp_path, _standard({"src/a.py": 1}))
    assert rb.main(["--root", str(root), "--base-ref=--all"]) == 2


def test_a_directory_that_is_not_a_repository_fails_closed(tmp_path):
    (tmp_path / "scripts").mkdir()
    (tmp_path / REGISTRY).write_text(_toml())
    (tmp_path / SUPP).write_text(_json({}))
    assert _run(tmp_path, "main") == 2
    assert _run(tmp_path) == 2


def test_the_default_base_needs_origin_main_and_fails_closed_without_it(tmp_path, capsys):
    root, _ = _repo(tmp_path, _standard({"src/a.py": 1}))
    assert _run(root) == 2
    assert "no merge-base of HEAD and origin/main" in capsys.readouterr().err


def test_the_default_base_is_the_merge_base_with_origin_main_not_its_tip(tmp_path):
    root, fork = _repo(tmp_path, _standard({"src/a.py": 3}))
    _git(root, "update-ref", "refs/remotes/origin/main", fork)
    _git(root, "checkout", "-q", "-b", "upstream")
    tip = _commit(root, {SUPP: _json({"src/a.py": 1})}, "upstream lowers it")
    _git(root, "update-ref", "refs/remotes/origin/main", tip)
    _git(root, "checkout", "-q", "main")
    assert _run(root) == 0
    assert _run(root, "origin/main") == 1


def test_the_default_base_still_rejects_a_rise_against_the_fork_point(tmp_path):
    root, fork = _repo(tmp_path, _standard({"src/a.py": 3}))
    _git(root, "update-ref", "refs/remotes/origin/main", fork)
    _commit(root, {SUPP: _json({"src/a.py": 4})})
    assert _run(root) == 1


def test_the_script_runs_as_a_process_with_the_documented_exit_codes(tmp_path):
    root, base = _repo(tmp_path, _standard({"src/a.py": 1}))
    cmd = [sys.executable, str(SCRIPT), "--root", str(root)]
    passed = subprocess.run([*cmd, "--base-ref", base], capture_output=True, text=True, timeout=25)
    _write(root, {SUPP: _json({"src/a.py": 2})})
    failed = subprocess.run([*cmd, "--base-ref", base], capture_output=True, text=True, timeout=25)
    unreachable = subprocess.run([*cmd, "--base-ref", "no-such-ref"], capture_output=True, text=True, timeout=25)
    assert (passed.returncode, failed.returncode, unreachable.returncode) == (0, 1, 2)
    assert "ok" in passed.stdout and "raised 1 -> 2" in failed.stdout and "not a reachable commit" in unreachable.stderr


def test_help_exits_zero_and_unknown_flag_exits_two():
    with pytest.raises(SystemExit) as helped:
        rb.main(["--help"])
    with pytest.raises(SystemExit) as bogus:
        rb.main(["--no-such-flag-xyz"])
    assert (helped.value.code, bogus.value.code) == (0, 2)


def _origin_main_resolves() -> bool:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    probe = subprocess.run(
        ["git", "-C", str(ROOT), "merge-base", "HEAD", "origin/main"], capture_output=True, env=env, timeout=25
    )
    return probe.returncode == 0


@pytest.mark.skipif(
    not _origin_main_resolves(), reason="origin/main is not fetched here; the CI job fetches full history"
)
def test_the_real_repository_raises_no_baseline_against_origin_main():
    assert rb.main(["--root", str(ROOT)]) == 0


REAL = tomllib.loads((ROOT / REGISTRY).read_text())["baseline"]


def test_every_baseline_file_under_scripts_is_registered():
    on_disk = sorted(p.relative_to(ROOT).as_posix() for p in (ROOT / "scripts").glob("*baseline*.json"))
    assert sorted(row["path"] for row in REAL) == on_disk


@pytest.mark.parametrize("row", REAL, ids=[row["path"] for row in REAL])
def test_every_registered_baseline_exists_and_parses_with_its_shape(row):
    parsed = rb.SHAPES[row["shape"]]((ROOT / row["path"]).read_bytes())
    assert parsed is not None


def test_the_real_registry_parses():
    entries = rb.parse_registry((ROOT / REGISTRY).read_bytes(), "working tree")
    assert sorted(entries) == sorted(row["path"] for row in REAL)


CI = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
MAKEFILE = (ROOT / "Makefile").read_text()


def _ratchet_job() -> dict:
    jobs = [job for job in CI.values() if any("make ratchet-baselines-check" in s.get("run", "") for s in job["steps"])]
    assert len(jobs) == 1
    return jobs[0]


def test_ci_runs_the_check_on_pull_requests_with_the_base_history_and_the_base_ref():
    job = _ratchet_job()
    checkout = next(s for s in job["steps"] if s.get("uses", "").startswith("actions/checkout@"))
    step = next(s for s in job["steps"] if "make ratchet-baselines-check" in s.get("run", ""))
    assert job["if"] == "github.event_name == 'pull_request'"
    assert checkout["with"]["fetch-depth"] == 0
    assert step["env"]["BASE_REF"] == "origin/${{ github.base_ref }}"
    assert 'BASE_REF="$BASE_REF"' in step["run"]


def test_the_make_target_passes_the_base_ref_to_the_script_and_joins_check_and_ci():
    recipe = re.search(r"^ratchet-baselines-check:[^\n]*\n(\t[^\n]*\n)", MAKEFILE, re.MULTILINE).group(1)
    assert "scripts/check_ratchet_baselines.py $(if $(BASE_REF),--base-ref $(BASE_REF))" in recipe
    for goal in ("check", "ci"):
        prereqs = re.search(rf"^{goal}:([^\n#]*)", MAKEFILE, re.MULTILINE).group(1).split()
        assert "ratchet-baselines-check" in prereqs, goal
