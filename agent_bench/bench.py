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
import xml.etree.ElementTree as ET
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
TASKS = REPO / "agent_bench" / "tasks"
EXPORT_EXCLUDE = ("agent_bench", "docs/agent-harness")
WEIGHTS = {"hidden": 5.0, "regression": 1.0, "static": 1.0, "own_test": 1.0, "judge": 2.0}
INTERFACE_ERRORS = ("AttributeError", "ImportError", "ModuleNotFoundError", "NameError", "TypeError")
RUN_FLAGS = [
    "--model",
    "haiku",
    "--output-format",
    "stream-json",
    "--verbose",
    "--allowedTools",
    "Bash Read Edit Write Glob Grep Skill TodoWrite NotebookEdit",
    "--disallowedTools",
    "Agent WebSearch WebFetch",
    "--strict-mcp-config",
    "--mcp-config",
    '{"mcpServers":{}}',
]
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


def commit_files(commit: str) -> tuple[list[str], list[str]]:
    files = [f for f in git("show", "--format=", "--name-only", commit).split() if f]
    return [f for f in files if f.startswith("src/")], [f for f in files if f.startswith("tests/")]


def export(ref: str, dest: Path) -> None:
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    archive = subprocess.run(["git", "archive", ref], cwd=REPO, capture_output=True, check=True).stdout
    subprocess.run(["tar", "-x", "-C", str(dest)], input=archive, check=True)
    for leak in EXPORT_EXCLUDE:  # the benchmark must not ship its own answers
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


def build(task: dict, ref: str, dest: Path, hidden_dir: Path) -> None:
    """Base = ref with the task commit's src and test changes reverted; hidden = ref's versions of those tests."""
    src, tests = commit_files(task["source_commit"])
    export(ref, dest)
    if hidden_dir.exists():
        shutil.rmtree(hidden_dir)
    for t in tests:
        if (dest / t).is_file():
            (hidden_dir / t).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(dest / t, hidden_dir / t)
    patch = git("show", "--format=", task["source_commit"], "--", *src)
    r = subprocess.run(["git", "apply", "-R"], cwd=dest, input=patch, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"{task['id']}: reverting the src change does not apply on {ref}: {r.stderr.strip()}")
    commit = task["source_commit"]
    added = set(git("show", "--format=", "--diff-filter=A", "--name-only", commit).split())
    for t in tests:
        one = git("show", "--format=", commit, "--", t)
        if subprocess.run(["git", "apply", "-R"], cwd=dest, input=one, capture_output=True, text=True).returncode == 0:
            continue
        # Changed again after the commit: a file it added is withheld whole, else the commit's parent version stands.
        if t in added:
            (dest / t).unlink(missing_ok=True)
        else:
            (dest / t).write_text(git("show", f"{commit}^:{t}"))
    freeze(dest)


def hidden_copies(hidden_dir: Path) -> list[tuple[Path, str]]:
    """(hidden file, the name it runs under inside a run copy). Copies sit beside the originals."""
    out = []
    for i, f in enumerate(sorted(p for p in hidden_dir.rglob("test_*.py"))):
        rel = f.relative_to(hidden_dir)
        out.append((f, str(rel.parent / f"test_zz_htb_hidden_{i}.py")))
    return out


def pytest(cwd: Path, files: list[str], xml: Path) -> dict[str, tuple[bool, str]]:
    """{test name: (passed, failure text)} from a junit report."""
    py = cwd / ".venv/bin/python"
    subprocess.run(
        [
            str(py),
            "-m",
            "pytest",
            "--no-cov",
            "-q",
            "-p",
            "no:cacheprovider",
            "--timeout=120",
            f"--junitxml={xml}",
            *files,
        ],
        cwd=cwd,
        capture_output=True,
        text=True,
        env={**os.environ, "PYTEST_XDIST_AUTO_NUM_WORKERS": "2"},
    )
    res: dict[str, tuple[bool, str]] = {}
    try:
        for tc in ET.parse(xml).getroot().iter("testcase"):
            bad = [c for c in tc if c.tag in ("failure", "error", "skipped")]
            key = f"{tc.get('classname', '')}::{tc.get('name')}"
            res[key] = (not bad, " ".join((c.get("message") or "") + (c.text or "") for c in bad)[:2000])
    except (ET.ParseError, FileNotFoundError):
        pass
    return res


def run_hidden(cwd: Path, hidden_dir: Path, xml: Path) -> dict[str, tuple[bool, str]]:
    placed = []
    for src, rel in hidden_copies(hidden_dir):
        shutil.copy(src, cwd / rel)
        placed.append(rel)
    try:
        return pytest(cwd, placed, xml)
    finally:
        for rel in placed:
            (cwd / rel).unlink(missing_ok=True)


def _module(key: str) -> str:
    m = re.search(r"test_zz_htb_hidden_\d+", key)
    return m.group(0) if m else key


def cmd_validate(args: argparse.Namespace) -> int:
    work = Path(args.workdir)
    tasks = [load_task(t) for t in args.tasks] if args.tasks else all_tasks()
    failed = 0
    fix = work / "_fix"
    if not (fix / ".venv").exists():
        export(args.ref, fix)
        freeze(fix)
    for task in tasks:
        tid = task["id"]
        base, hidden = work / tid / "base", work / tid / "hidden"
        try:
            build(task, args.ref, base, hidden)
        except (RuntimeError, subprocess.CalledProcessError) as exc:
            print(f"{tid}: REJECT build: {exc}")
            failed += 1
            continue
        on_base = run_hidden(base, hidden, work / tid / "base.xml")
        on_fix = run_hidden(fix, hidden, work / tid / "fix.xml")
        # A module that fails to import on the base reports one collection error, not its tests.
        broken = {_module(k): text for k, (ok, text) in on_base.items() if k.startswith("::")}
        prompt = task.get("prompt", "")
        disc, dropped, names = [], [], set()
        for k, (ok, _) in sorted(on_fix.items()):
            if not ok:
                continue
            module = _module(k)
            if k in on_base and on_base[k][0]:
                continue
            text = on_base[k][1] if k in on_base else broken.get(module)
            if text is None:
                continue
            needed = set()
            if any(e in text for e in INTERFACE_ERRORS):
                needed = set(re.findall(r"(?:attribute|name|import name|argument) '([A-Za-z_][\w]*)'", text))
            names |= needed
            (dropped if any(n not in prompt for n in needed) else disc).append(k)
        regression = sorted(k for k, (ok, _) in on_base.items() if ok and on_fix.get(k, (False, ""))[0])
        verdict = "OK" if disc else "REJECT no discriminating test the prompt makes reachable"
        print(
            f"{tid}: {verdict} discriminating={len(disc)} dropped(interface not in prompt)={len(dropped)} "
            f"regression={len(regression)} interface={sorted(names)}"
        )
        if verdict != "OK":
            failed += 1
        if args.write and verdict == "OK":
            task["discriminating_tests"] = disc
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
        build(task, row["ref"], dest, Path(args.workdir) / "_hidden" / row["id"])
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
                ["timeout", str(args.timeout), "claude", "-p", prompt, *RUN_FLAGS],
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
    res = run_hidden(cwd, hidden_dir, tmp / "hidden.xml")
    disc = task.get("discriminating_tests", [])
    hidden_frac = sum(1 for k in disc if res.get(k, (False, ""))[0]) / len(disc) if disc else 0.0
    others = [ok for k, (ok, _) in res.items() if k not in disc]
    regression = 1.0 if others and all(others) else (1.0 if not others else 0.0)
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
        if after and all(ok for ok, _ in after.values()) and any(not ok for ok, _ in before.values()):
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
        skills, outside, cost, turns = [], set(), None, None
        log = Path(args.logs) / f"{row['id']}.jsonl"
        for line in log.open(errors="ignore") if log.exists() else []:
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            if d.get("type") == "result":
                cost, turns = d.get("total_cost_usd"), d.get("num_turns")
            content = (d.get("message") or {}).get("content")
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
        out[row["id"]] = {
            **row,
            "opened": opened,
            "skills": skills,
            "outside": sorted(outside),
            "cost": cost,
            "turns": turns,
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
    v = sub.add_parser("validate", help="build each task on --ref and keep fail-on-base/pass-on-fix probes")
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
