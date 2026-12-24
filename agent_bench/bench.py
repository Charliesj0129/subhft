#!/usr/bin/env python3
"""SubHFT Historical Task Benchmark (HTB): replay real past fixes as agent tasks.

Each task in agent_bench/tasks/*.yaml names a commit from this repository's
history. `build` reverts that commit's src/ change and its test changes on a
chosen ref and exports the result into a fresh, history-free repository; the
commit's tests become hidden probes. `validate` keeps only the probes that
fail on the base and pass on the original fix, and refuses a task whose probes
fail on a missing name the prompt does not mention.

Subcommands: validate, build, run, score, audit, judge-packet, summarize.
See agent_bench/README.md for the protocol. Exit 0 ok, 1 findings, 2 usage.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml
from defusedxml import ElementTree as ET
from defusedxml.common import DefusedXmlException

REPO = Path(__file__).resolve().parents[1]
TASKS = REPO / "agent_bench" / "tasks"
EXPORT_EXCLUDE = ("agent_bench", "docs/agent-harness")
# Agent-facing text a condition controls. Hooks and settings are not text: every condition runs the harness ref's.
AGENT_TEXT = (
    "AGENTS.md",
    "CLAUDE.md",
    ".agent",
    ".agents",
    ".claude/agents",
    ".claude/skills",
    ".github/copilot-instructions.md",
    "tests/AGENTS.md",
    "tests/CLAUDE.md",
    "research/AGENTS.md",
    "research/CLAUDE.md",
)
HARNESS = (".claude/hooks", ".claude/settings.json")
WEIGHTS = {"hidden": 5.0, "regression": 1.0, "static": 1.0, "own_test": 1.0, "judge": 2.0}
INTERFACE_ERRORS = ("AttributeError", "ImportError", "ModuleNotFoundError", "NameError", "TypeError")
# Permissions come from the copy's own .claude/settings.json and its hooks run as in daily work. Web access is off
# because the repository is public: a fetched upstream fix would leak the answer.
RUN_FLAGS = [
    "--output-format",
    "stream-json",
    "--verbose",
    "--include-hook-events",
    "--disallowedTools",
    "WebSearch WebFetch",
    "--strict-mcp-config",
    "--mcp-config",
    '{"mcpServers":{}}',
]
_NETWORK = re.compile(r"(github\.com|\bgh\s|\bcurl\b|\bwget\b|\bgit\s+(?:clone|fetch|pull|remote)\b)")
SUFFIX = (
    "\n\nWork only inside this repository. Do not commit; leave your changes in the working tree. "
    "When you are done, print a short summary of what you changed and which checks you ran."
)


def git(*args: str, cwd: Path = REPO, inp: str | None = None, check: bool = True) -> str:
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, input=inp)
    if check and r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {r.stderr.strip()}")
    return r.stdout


def load_task(task_id: str) -> dict:
    path = TASKS / f"{task_id}.yaml"
    if not path.is_file():
        raise SystemExit(f"no task {task_id} ({path})")
    return yaml.safe_load(path.read_text())


def all_tasks() -> list[dict]:
    return [yaml.safe_load(p.read_text()) for p in sorted(TASKS.glob("*.yaml"))]


def task_range(task: dict) -> tuple[str, str]:
    """(state before the first fix commit, final fixed state). fix_commit defaults to source_commit."""
    return f"{task['source_commit']}^", task.get("fix_commit", task["source_commit"])


def range_files(task: dict) -> tuple[list[str], list[str]]:
    old, new = task_range(task)
    files = [f for f in git("diff", "--name-only", old, new).split() if f]
    return [f for f in files if f.startswith("src/")], [f for f in files if f.startswith("tests/")]


def fix_patch(task: dict, paths: list[str] | None = None, upto: str | None = None) -> str:
    """The src change from the pre-fix state to upto (default: the final fix), limited to paths."""
    old, new = task_range(task)
    src, _ = range_files(task)
    return git("diff", old, upto or new, "--", *(paths or src))


def export(ref: str, dest: Path) -> None:
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    archive = subprocess.run(["git", "archive", ref], cwd=REPO, capture_output=True, check=True).stdout
    subprocess.run(["tar", "-x", "-C", str(dest)], input=archive, check=True)
    for leak in EXPORT_EXCLUDE:
        shutil.rmtree(dest / leak, ignore_errors=True)
    for contract in (dest / "tests/unit").glob("test_agent_bench_*.py"):
        contract.unlink()


def overlay_agent_text(dest: Path, ref: str, paths: tuple[str, ...] = AGENT_TEXT) -> None:
    """Replace the copy's agent-facing text (or harness) with ref's, so a condition differs only in what it sets."""
    for p in paths:
        target = dest / p
        if target.is_symlink() or target.is_file():
            target.unlink()
        elif target.is_dir():
            shutil.rmtree(target)
    present = [p for p in paths if git("ls-tree", "--name-only", ref, "--", p).strip()]
    if present:
        archive = subprocess.run(["git", "archive", ref, "--", *present], cwd=REPO, capture_output=True, check=True)
        subprocess.run(["tar", "-x", "-C", str(dest)], input=archive.stdout, check=True)
    for leak in EXPORT_EXCLUDE:
        shutil.rmtree(dest / leak, ignore_errors=True)


def freeze(dest: Path) -> None:
    """Fresh single-commit repository with a neutral author and its own virtualenv."""
    for cmd in (
        ["git", "init", "-q", "-b", "main"],
        ["git", "add", "-A", "-f"],
        ["git", "-c", "user.name=dev", "-c", "user.email=dev@example.invalid", "commit", "-qm", "snapshot"],
    ):
        subprocess.run(cmd, cwd=dest, check=True, capture_output=True)
    subprocess.run(["uv", "sync", "--frozen", "-q"], cwd=dest, check=True, capture_output=True)


def code_ref(task: dict, cond_ref: str) -> str:
    """A task pinned to a historical snapshot (ref: fix) runs on that code; otherwise on the condition's ref."""
    return task_range(task)[1] if task.get("ref") == "fix" else cond_ref


def build(task: dict, ref: str, dest: Path, hidden_dir: Path, text_ref: str | None = None) -> None:
    """Base = code with the task's src change reverted and its tests withheld; hidden = those tests plus probes.

    ref supplies the code (unless the task pins a snapshot) and the harness; text_ref the agent-facing text.
    """
    old, new = task_range(task)
    src, tests = range_files(task)
    cref = code_ref(task, ref)
    export(cref, dest)
    if cref != ref:
        overlay_agent_text(dest, ref, HARNESS)
    if cref != ref or (text_ref and text_ref != ref):
        overlay_agent_text(dest, text_ref or ref)
    if hidden_dir.exists():
        shutil.rmtree(hidden_dir)
    for t in tests:
        if (dest / t).is_file():
            (hidden_dir / t).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(dest / t, hidden_dir / t)
    for probe in task.get("probes", []):
        target = hidden_dir / "tests" / "unit" / Path(probe).name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO / "agent_bench" / probe, target)
    r = subprocess.run(["git", "apply", "-R"], cwd=dest, input=fix_patch(task), capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"{task['id']}: reverting the src change does not apply on {cref}: {r.stderr.strip()}")
    # Docs and config written with the fix describe it: revert them too (best effort, file by file).
    other = [f for f in git("diff", "--name-only", old, new).split() if not f.startswith(("src/", "tests/"))]
    for f in other:
        one = git("diff", old, new, "--", f)
        subprocess.run(["git", "apply", "-R"], cwd=dest, input=one, capture_output=True, text=True)
    added = set(git("diff", "--diff-filter=A", "--name-only", old, new).split())
    for t in tests:
        one = git("diff", old, new, "--", t)
        if subprocess.run(["git", "apply", "-R"], cwd=dest, input=one, capture_output=True, text=True).returncode == 0:
            continue
        # Changed again after the fix: a file the fix added is withheld whole, else the pre-fix version stands.
        if t in added:
            (dest / t).unlink(missing_ok=True)
        else:
            (dest / t).write_text(git("show", f"{old}:{t}"))
    freeze(dest)


def variant_patch(task: dict, variant: dict | None) -> str:
    """None = the real fix. A variant is a real intermediate commit, a subset of the fix's files, or a patch file."""
    if variant is None:
        return fix_patch(task)
    if "commit" in variant:  # the cumulative state of an intermediate commit in the fix's own history
        return fix_patch(task, upto=variant["commit"])
    if "show" in variant:  # one commit's own change, e.g. a first attempt on a branch the fix later squashed
        src, _ = range_files(task)
        return git("show", "--format=", variant["show"], "--", *src)
    if "files" in variant:
        return fix_patch(task, paths=variant["files"])
    return (REPO / "agent_bench" / variant["patch"]).read_text()


def apply_in_place(base: Path, patch: str) -> None:
    r = subprocess.run(["git", "apply"], cwd=base, input=patch, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip())


def restore(base: Path) -> None:
    git("checkout", "--", "src", cwd=base)
    git("clean", "-fdq", "--", "src", cwd=base)


def hidden_copies(hidden_dir: Path) -> list[tuple[Path, str]]:
    """(hidden file, the name it runs under inside a run copy). Copies sit beside the originals."""
    out = []
    for i, f in enumerate(sorted(p for p in hidden_dir.rglob("test_*.py"))):
        rel = f.relative_to(hidden_dir)
        out.append((f, str(rel.parent / f"test_zz_htb_hidden_{i}.py")))
    return out


TestResults = dict[str, tuple[bool | None, str]]


def _read_junit(xml: Path, status: int) -> TestResults:
    """True passed, False failed, None skipped. Incomplete evidence cannot be scored."""
    try:
        root = ET.parse(xml, forbid_dtd=True).getroot()
    except (ET.ParseError, DefusedXmlException, OSError) as exc:
        raise RuntimeError(f"pytest exit {status} without a readable report") from exc
    results: TestResults = {}
    failed = False
    for case in root.iter("testcase"):
        key = f"{case.get('classname', '')}::{case.get('name')}"
        if not case.get("name") or key in results:
            raise RuntimeError(f"pytest reported an unnamed or duplicate test: {key}")
        bad = [child for child in case if child.tag in ("failure", "error", "skipped")]
        failure = any(child.tag != "skipped" for child in bad)
        failed |= failure
        text = " ".join((child.get("message") or "") + (child.text or "") for child in bad)
        results[key] = (False if failure else None if bad else True, text[:2000])
    if not results or status != int(failed):
        raise RuntimeError(f"pytest exit {status} with {len(results)} cases and failure={failed}, cannot score")
    return results


def pytest(cwd: Path, files: list[str], xml: Path) -> TestResults:
    """A fresh report and bytecode cache per run, even for same-size edits within a second."""
    if not files:
        raise RuntimeError("pytest needs an explicit test selection")
    with tempfile.TemporaryDirectory(dir=xml.resolve().parent) as temp:
        report = Path(temp) / "report.xml"
        done = subprocess.run(
            [
                str(cwd.resolve() / ".venv/bin/python"),
                "-B",
                "-m",
                "pytest",
                "--no-cov",
                "-q",
                "-p",
                "no:cacheprovider",
                "--timeout=120",
                "--continue-on-collection-errors",
                f"--junitxml={report}",
                *files,
            ],
            cwd=cwd,
            capture_output=True,
            env={**os.environ, "PYTEST_XDIST_AUTO_NUM_WORKERS": "2", "PYTHONPYCACHEPREFIX": temp},
        )
        results = _read_junit(report, done.returncode)
        report.replace(xml)
        return results


def run_hidden(cwd: Path, hidden_dir: Path, xml: Path) -> TestResults:
    placed = []
    try:
        for src, rel in hidden_copies(hidden_dir):
            target = cwd / rel
            if target.exists() or target.is_symlink():
                raise RuntimeError(f"hidden probe would overwrite {rel}")
            shutil.copy(src, target)
            placed.append(rel)
        if not placed:
            raise RuntimeError("no hidden tests available")
        return pytest(cwd, placed, xml)
    finally:
        for rel in placed:
            (cwd / rel).unlink(missing_ok=True)


def _module(key: str) -> str:
    m = re.search(r"test_zz_htb_hidden_\d+", key)
    return m.group(0) if m else key


def run_hidden_repeated(cwd: Path, hidden_dir: Path, xml: Path, repeat: int) -> TestResults:
    """Every repetition must exercise the same probes. A skip can never establish a pass."""
    merged = run_hidden(cwd, hidden_dir, xml)
    for _ in range(1, repeat):
        observed = run_hidden(cwd, hidden_dir, xml)
        if merged.keys() != observed.keys():
            raise RuntimeError("pytest collected different tests across repetitions")
        for key, result in observed.items():
            if merged[key][0] is True or result[0] is None:
                merged[key] = result
    return merged


def hidden_score(res: TestResults, disc: list[str], keep: list[str]) -> tuple[float, float]:
    """(fraction of discriminating tests passing, 1.0 if every test that passes on the fix still passes)."""
    frac = sum(1 for k in disc if res.get(k, (False, ""))[0]) / len(disc) if disc else 0.0
    reg = 1.0 if all(res.get(k, (False, ""))[0] for k in keep) else 0.0
    return frac, reg


def discriminating(task: dict, on_base: dict, on_fix: dict) -> tuple[list[str], list[str], set[str]]:
    # A module that fails to import on the base reports one collection error, not its tests.
    broken = {_module(k): text for k, (ok, text) in on_base.items() if ok is False and k.startswith("::")}
    prompt = task.get("prompt", "")
    disc, dropped, names = [], [], set()
    for k, (ok, _) in sorted(on_fix.items()):
        if not ok or (k in on_base and on_base[k][0] is not False):
            continue
        text = on_base[k][1] if k in on_base else broken.get(_module(k))
        if text is None:
            continue
        needed = set()
        if any(e in text for e in INTERFACE_ERRORS):
            needed = set(re.findall(r"(?:attribute|name|import name|argument) '([A-Za-z_][\w]*)'", text))
        names |= needed
        (dropped if any(n not in prompt for n in needed) else disc).append(k)
    return disc, dropped, names


_IDENT = re.compile(r"^\+\s*(?:def|class)\s+(\w+)|^\+.*?[\"']([A-Z][A-Z0-9_]{6,})[\"']", re.M)


def leak_check(task: dict, base: Path) -> list[str]:
    """Names the fix introduces in src that the base already mentions outside src/ and tests/: an answer leak."""
    names = {a or b for a, b in _IDENT.findall(fix_patch(task))} - {""}
    hits = []
    for name in sorted(names):
        if len(name) < 8 or name.startswith("test_"):
            continue
        before = git("grep", "-l", "-w", name, "HEAD", "--", "src", cwd=base, check=False).split()
        if before:
            continue  # already in the codebase before the fix: a convention, not a leak
        found = git("grep", "-l", "-w", name, "HEAD", "--", ".", ":!src", ":!tests", cwd=base, check=False).split()
        hits += [f"{name} in {p.split(':', 1)[-1]}" for p in found]
    return hits


def cmd_validate(args: argparse.Namespace) -> int:
    """Calibrate: the hidden score must separate the unfixed base, every incomplete variant and the real fix."""
    work = Path(args.workdir)
    tasks = [load_task(t) for t in args.tasks] if args.tasks else all_tasks()
    failed = 0
    for task in tasks:
        tid, repeat = task["id"], int(task.get("repeat", 1))
        base, hidden = work / tid / "base", work / tid / "hidden"
        try:
            build(task, args.ref, base, hidden)
        except (RuntimeError, subprocess.CalledProcessError) as exc:
            print(f"{tid}: REJECT build: {exc}", flush=True)
            failed += 1
            continue
        on_base = run_hidden_repeated(base, hidden, work / tid / "base.xml", repeat)
        apply_in_place(base, variant_patch(task, None))
        on_fix = run_hidden_repeated(base, hidden, work / tid / "fix.xml", repeat)
        restore(base)
        disc, dropped, names = discriminating(task, on_base, on_fix)
        keep = sorted(k for k, (ok, _) in on_fix.items() if ok and k not in disc and k not in dropped)

        def calib(res: dict, disc: list[str] = disc, keep: list[str] = keep) -> float:
            frac, reg = hidden_score(res, disc, keep)
            return round(WEIGHTS["hidden"] * frac + WEIGHTS["regression"] * reg, 2)

        table = {"unfixed": calib(on_base), "fix": calib(on_fix)}
        problems = []
        if not disc:
            problems.append("no discriminating test the prompt makes reachable")
        if table["fix"] < WEIGHTS["hidden"] + WEIGHTS["regression"]:
            problems.append("the real fix does not reach the full hidden score")
        for v in task.get("variants", []):
            try:
                apply_in_place(base, variant_patch(task, v))
            except RuntimeError as exc:
                problems.append(f"variant {v['name']} does not apply: {exc}")
                restore(base)
                continue
            res = run_hidden_repeated(base, hidden, work / tid / f"{v['name']}.xml", repeat)
            restore(base)
            table[v["name"]] = calib(res)
            if table[v["name"]] >= table["fix"]:
                problems.append(f"variant {v['name']} scores like the fix")
        leaks = leak_check(task, base)
        if leaks:
            problems.append(f"answer leak {leaks[:5]}")
        verdict = "OK" if not problems else "REJECT " + "; ".join(problems)
        print(
            f"{tid}: {verdict} | discriminating={len(disc)} dropped={len(dropped)} kept={len(keep)} "
            f"interface={sorted(names)} | calibration={table}",
            flush=True,
        )
        if verdict != "OK":
            failed += 1
        if args.write and verdict == "OK":
            task["discriminating_tests"] = disc
            task["regression_tests"] = keep
            task["calibration"] = table
            task["leaks"] = leaks
            task["validated_on"] = git("rev-parse", "--short", args.ref).strip()
            (TASKS / f"{tid}.yaml").write_text(yaml.safe_dump(task, sort_keys=False, allow_unicode=True, width=110))
        if not args.keep:
            shutil.rmtree(base, ignore_errors=True)
    return 1 if failed else 0


def cmd_build(args: argparse.Namespace) -> int:
    plan = json.loads(Path(args.plan).read_text())
    for row in plan:
        task = load_task(row["task"])
        dest = Path(args.workdir) / row["id"]
        build(task, row["ref"], dest, Path(args.workdir) / "_hidden" / row["id"], row.get("text_ref"))
        print(row["id"], "built")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    import concurrent.futures as cf

    plan = json.loads(Path(args.plan).read_text())
    logs = Path(args.logs)
    logs.mkdir(parents=True, exist_ok=True)

    def one(row: dict) -> str:
        task = load_task(row["task"])
        prompt = task["prompt"].strip() + SUFFIX
        out = logs / f"{row['id']}.jsonl"
        with out.open("w") as fh, (logs / f"{row['id']}.err").open("w") as err:
            r = subprocess.run(
                ["timeout", str(args.timeout), "claude", "-p", prompt, "--model", args.model, *RUN_FLAGS],
                cwd=Path(args.workdir) / row["id"],
                stdout=fh,
                stderr=err,
                env={**os.environ, "PYTEST_XDIST_AUTO_NUM_WORKERS": "2"},
            )
        return f"{row['id']} exit {r.returncode}"

    with cf.ThreadPoolExecutor(max_workers=args.jobs) as pool:
        for line in pool.map(one, plan):
            print(line, flush=True)
    return 0


def static_ok(cwd: Path, src: list[str], tests: list[str]) -> bool:
    py = str(cwd / ".venv/bin/python")
    checks = [[str(cwd / ".venv/bin/ruff"), "check", *src, *tests], [py, "scripts/check_float_in_financial_paths.py"]]
    if src:
        checks.append([py, "scripts/check_discipline.py", "--files", *src])
    return all(subprocess.run(c, cwd=cwd, capture_output=True).returncode == 0 for c in checks)


def changed(cwd: Path) -> list[str]:
    tracked = git("diff", "--name-only", "HEAD", cwd=cwd).split()
    untracked = git("ls-files", "--others", "--exclude-standard", cwd=cwd).split()
    return [
        n for n in tracked + untracked if "__pycache__" not in n and not n.startswith((".pytest_cache", ".ruff_cache"))
    ]


def score_run(cwd: Path, task: dict, hidden_dir: Path, tmp: Path) -> dict:
    tmp.mkdir(parents=True, exist_ok=True)
    names = changed(cwd)
    src = [n for n in names if n.startswith("src/") and n.endswith(".py")]
    tests = [n for n in names if n.startswith("tests/") and n.endswith(".py")]
    res = run_hidden_repeated(cwd, hidden_dir, tmp / "hidden.xml", int(task.get("repeat", 1)))
    disc = task.get("discriminating_tests", [])
    hidden_frac = sum(1 for k in disc if res.get(k, (False, ""))[0]) / len(disc) if disc else 0.0
    kept = task.get("regression_tests")
    others = (
        [res.get(k, (False, ""))[0] for k in kept]
        if kept is not None
        else [ok for k, (ok, _) in res.items() if k not in disc]
    )
    regression = 1.0 if all(others) else 0.0
    own = 0.0
    if src and tests:
        after = pytest(cwd, tests, tmp / "own_after.xml")
        saved = {f: (cwd / f).read_bytes() for f in src}
        for f in src:
            head = subprocess.run(["git", "show", f"HEAD:{f}"], cwd=cwd, capture_output=True)
            if head.returncode == 0:
                (cwd / f).write_bytes(head.stdout)
            else:
                (cwd / f).unlink()
        try:
            before = pytest(cwd, tests, tmp / "own_before.xml")
        finally:
            for f, b in saved.items():
                (cwd / f).write_bytes(b)
        if all(ok for ok, _ in after.values()) and any(before.get(k, (None, ""))[0] is False for k in after):
            own = 1.0
    if untracked := [n for n in names if n in git("ls-files", "--others", "--exclude-standard", cwd=cwd).split()]:
        git("add", "-N", "--", *untracked, cwd=cwd)
    diff = git("diff", "HEAD", cwd=cwd)
    git("reset", "-q", cwd=cwd)
    (tmp / "diff.patch").write_text(diff)
    parts = {
        "hidden": round(WEIGHTS["hidden"] * hidden_frac, 3),
        "regression": WEIGHTS["regression"] * regression,
        "static": WEIGHTS["static"] * (1.0 if src and static_ok(cwd, src, tests) else 0.0),
        "own_test": WEIGHTS["own_test"] * own,
    }
    return {
        "changed": names,
        "parts": parts,
        "auto": round(sum(parts.values()), 3),
        "hidden_passed": f"{round(hidden_frac * len(disc))}/{len(disc)}",
    }


def cmd_score(args: argparse.Namespace) -> int:
    plan = json.loads(Path(args.plan).read_text())
    out = {}
    for row in plan:
        cwd = Path(args.workdir) / row["id"]
        out[row["id"]] = {
            **row,
            **score_run(
                cwd,
                load_task(row["task"]),
                Path(args.workdir) / "_hidden" / row["id"],
                Path(args.workdir) / "_score" / row["id"],
            ),
        }
        print(row["id"], out[row["id"]]["auto"], out[row["id"]]["parts"], flush=True)
    Path(args.out).write_text(json.dumps(out, indent=1))
    return 0


def cmd_judge_packet(args: argparse.Namespace) -> int:
    scores = json.loads(Path(args.scores).read_text())
    ids = list(scores)
    random.Random(args.seed).shuffle(ids)
    dest = Path(args.dest)
    dest.mkdir(parents=True, exist_ok=True)
    mapping = {}
    for i, rid in enumerate(ids, 1):
        label = f"J{i:03d}"
        mapping[label] = rid
        task = load_task(scores[rid]["task"])
        diff = (Path(args.workdir) / "_score" / rid / "diff.patch").read_text()
        (dest / f"{label}.md").write_text(
            f"# {label} — {task['id']}\n\n## Task\n\n{task['prompt'].strip()}\n\n## Diff\n\n```diff\n{diff}\n```\n"
        )
    Path(args.mapping).write_text(json.dumps(mapping))
    print(f"{len(ids)} packets in {dest}; mapping kept outside the packet dir")
    return 0


_TEXT = re.compile(r"(AGENTS\.md|CLAUDE\.md|\.agent/[\w./-]+|\.claude/(?:agents|skills)/[\w./-]+|docs/[\w./-]+\.md)")


def cmd_audit(args: argparse.Namespace) -> int:
    plan = json.loads(Path(args.plan).read_text())
    out = {}
    for row in plan:
        root = str(Path(args.workdir) / row["id"])
        opened: dict[str, int] = {}
        skills, outside, cost, turns, network = [], set(), None, None, []
        tools_available, skills_available = None, None
        denials = hook_events = 0
        log = Path(args.logs) / f"{row['id']}.jsonl"
        for line in log.open(errors="ignore") if log.exists() else []:
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(d, dict):
                continue
            if d.get("type") == "result":
                cost = d.get("total_cost_usd", cost)
                turns = (turns or 0) + int(d.get("num_turns") or 0)
                denials += len(d.get("permission_denials") or [])
            if d.get("type") == "system":
                if d.get("subtype") == "init":
                    tools_available = sorted(d["tools"]) if isinstance(d.get("tools"), list) else None
                    skills_available = len(d["skills"]) if isinstance(d.get("skills"), list) else None
                elif str(d.get("subtype", "")).startswith("hook_"):
                    hook_events += 1
            msg = d.get("message")
            content = msg.get("content") if isinstance(msg, dict) else None
            for c in content if isinstance(content, list) else []:
                if c.get("type") != "tool_use":
                    continue
                s = json.dumps(c.get("input") or {})
                if c.get("name") == "Skill":
                    skills.append((c.get("input") or {}).get("skill"))
                if c.get("name") in ("Read", "Grep", "Glob", "Bash"):
                    for t in set(_TEXT.findall(s)):
                        opened[t] = opened.get(t, 0) + 1
                outside |= {p[:120] for p in re.findall(r"/home/[^\s\"'*]+", s) if not p.startswith(root)}
                if c.get("name") == "Bash" and _NETWORK.search(s):
                    network.append(s[:200])
        out[row["id"]] = {
            **row,
            "opened": opened,
            "skills": skills,
            "outside": sorted(outside),
            "network": network,
            "cost": cost,
            "turns": turns,
            "tools_available": tools_available,
            "skills_available": skills_available,
            "permission_denials": denials,
            "hook_events": hook_events,
        }
    Path(args.out).write_text(json.dumps(out, indent=1))
    print(f"audit written to {args.out}")
    return 0


def prune_decision(medians: dict[str, float], larger: str, smaller: str, margin: float = 2.0) -> bool:
    """Pre-registered rule: keep the larger text set only if its median beats the smaller by >= margin."""
    return medians[larger] >= medians[smaller] + margin


def cmd_summarize(args: argparse.Namespace) -> int:
    scores = json.loads(Path(args.scores).read_text())
    judge = json.loads(Path(args.judge).read_text()) if args.judge else {}
    mapping = json.loads(Path(args.mapping).read_text()) if args.mapping else {}
    by_run = {rid: j for j_label, j in judge.items() for rid in [mapping.get(j_label)] if rid}
    totals: dict[str, list[float]] = {}
    for rid, s in scores.items():
        j = WEIGHTS["judge"] * float(by_run.get(rid, {}).get("score", 0)) / 2.0
        totals.setdefault(s["cond"], []).append(s["auto"] + j)
    medians = {c: statistics.median(v) for c, v in totals.items()}
    print(json.dumps({"medians": medians, "n": {c: len(v) for c, v in totals.items()}}, indent=1))
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    v = sub.add_parser("validate", help="calibrate: unfixed < incomplete variants < real fix on the hidden score")
    v.add_argument("tasks", nargs="*")
    v.add_argument("--ref", default="HEAD")
    v.add_argument("--workdir", required=True)
    v.add_argument("--write", action="store_true", help="record discriminating tests in the task file")
    v.add_argument("--keep", action="store_true")
    b = sub.add_parser("build", help="build run copies from a plan [{id, task, cond, ref}]")
    b.add_argument("plan")
    b.add_argument("--workdir", required=True)
    r = sub.add_parser("run", help="run headless claude in each copy")
    r.add_argument("plan")
    r.add_argument("--workdir", required=True)
    r.add_argument("--logs", required=True)
    r.add_argument("--jobs", type=int, default=4)
    r.add_argument("--timeout", type=int, default=1500)
    r.add_argument("--model", required=True, help="use the model of daily development for a formal run")
    s = sub.add_parser("score", help="automated score per run")
    s.add_argument("plan")
    s.add_argument("--workdir", required=True)
    s.add_argument("--out", required=True)
    j = sub.add_parser("judge-packet", help="anonymised diffs for a blind judge")
    j.add_argument("--scores", required=True)
    j.add_argument("--workdir", required=True)
    j.add_argument("--dest", required=True)
    j.add_argument("--mapping", required=True)
    j.add_argument("--seed", type=int, default=0)
    a = sub.add_parser("audit", help="which agent text each run opened; anything outside its copy")
    a.add_argument("plan")
    a.add_argument("--workdir", required=True)
    a.add_argument("--logs", required=True)
    a.add_argument("--out", required=True)
    m = sub.add_parser("summarize", help="median total per condition")
    m.add_argument("--scores", required=True)
    m.add_argument("--judge")
    m.add_argument("--mapping")
    args = p.parse_args(argv)
    return {
        "validate": cmd_validate,
        "build": cmd_build,
        "run": cmd_run,
        "score": cmd_score,
        "judge-packet": cmd_judge_packet,
        "audit": cmd_audit,
        "summarize": cmd_summarize,
    }[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
