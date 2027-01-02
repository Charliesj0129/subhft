"""Compute the level of a change from the files it touches (task T02 of docs/agent-harness).

The table is config/harness/levels.toml. A file gets the level of the first rule that matches its path;
a path no rule matches is an error. A Python file that a money module imports, directly or through other
imports, is money-class too: the import graph is read from the source with ast, so it works on any
revision, and nothing about it is listed by hand. Judge-class is a second mark, set by the table's judge
patterns; a new file may be free of it. The level of a change is the highest level of the files it touches, each judged at the base and
at the head of the change, and a deleted or renamed file is judged by its old path as well.

Usage: harness_level.py PATH...            levels of files in the working tree
       harness_level.py --diff BASE        level of the change since the merge base with BASE
       harness_level.py --check            every tracked file under src/, scripts/, tests/, config/ has a level
       harness_level.py --history DATE     levels of the first-parent changes on a branch, as Markdown

Exit 0 computed; 1 a file has no rule; 2 usage, table or git error.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import posixpath
import re
import subprocess
import sys
import tomllib
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TABLE_PATH = "config/harness/levels.toml"
LEVELS = ("other", "operations", "data", "money")
MONEY = "money"
PACKAGES = ("src/", "scripts/", "tests/", "config/")
IMPORT_ROOTS = (("src/", ""), ("scripts/", "scripts."), ("research/", "research."))
SEED_PREFIX = "src/"
TABLE_KEYS = {"rule", "judge", "submit"}


class LevelError(Exception):
    """A table or git problem that stops the computation."""


class UnmatchedError(Exception):
    def __init__(self, paths: Iterable[str]) -> None:
        self.paths = sorted(set(paths))
        super().__init__(f"no rule in {TABLE_PATH} matches: " + ", ".join(self.paths))


def _glob(pattern: str) -> re.Pattern[str]:
    parts = re.split(r"(\*\*/|\*\*|\*)", pattern)
    wildcards = {"**/": "(?:.*/)?", "**": ".*", "*": "[^/]*"}
    return re.compile("".join(wildcards.get(part, re.escape(part)) for part in parts) + r"\Z")


@dataclass(frozen=True)
class Table:
    rules: tuple[tuple[str, tuple[re.Pattern[str], ...]], ...]
    judge: tuple[re.Pattern[str], ...]
    free_when_added: tuple[re.Pattern[str], ...] = ()

    def level(self, path: str) -> str | None:
        for level, patterns in self.rules:
            if any(p.match(path) for p in patterns):
                return level
        return None

    def is_judge(self, path: str) -> bool:
        return any(p.match(path) for p in self.judge)

    def is_free_when_added(self, path: str) -> bool:
        return any(p.match(path) for p in self.free_when_added)


def _globs(patterns: object) -> tuple[re.Pattern[str], ...]:
    if not isinstance(patterns, list) or not all(isinstance(p, str) for p in patterns):
        raise LevelError(f"{TABLE_PATH}: paths is a list of patterns, not {patterns!r}")
    return tuple(map(_glob, patterns))


def parse_table(text: str) -> Table:
    try:
        data = tomllib.loads(text)
        rules = []
        for rule in data["rule"]:
            if rule["level"] not in LEVELS:
                raise LevelError(f"{TABLE_PATH}: unknown level {rule['level']!r}")
            rules.append((rule["level"], _globs(rule["paths"])))
        judge = tuple(g for group in data["judge"] for g in _globs(group["paths"]))
        free = tuple(g for group in data["judge"] for g in _globs(group.get("free_when_added", [])))
        unknown = data.keys() - TABLE_KEYS
        if unknown:
            raise LevelError(f"{TABLE_PATH}: unknown part {', '.join(sorted(unknown))}")
    except (tomllib.TOMLDecodeError, KeyError, TypeError) as exc:
        raise LevelError(f"{TABLE_PATH}: {exc!r}") from exc
    return Table(tuple(rules), judge, free)


def load_table(root: Path) -> Table:
    try:
        return parse_table((root / TABLE_PATH).read_text(encoding="utf-8"))
    except OSError as exc:
        raise LevelError(f"cannot read {TABLE_PATH}: {exc}") from exc


def _git(root: Path, *args: str, stdin: str | None = None) -> bytes:
    """Git in this checkout, whatever GIT_* variable points elsewhere."""
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    command = ["git", "-C", str(root), *args]
    done = subprocess.run(command, input=stdin.encode() if stdin else None, capture_output=True, check=False, env=env)
    if done.returncode:
        raise LevelError(f"git {args[0]} failed: {done.stderr.decode(errors='replace').strip()}")
    return done.stdout


def module_name(path: str) -> str | None:
    """The dotted name a Python file is imported by, or None if it is not importable source."""
    if not path.endswith(".py"):
        return None
    for folder, prefix in IMPORT_ROOTS:
        if path.startswith(folder):
            name = prefix + path[len(folder) : -3].replace("/", ".")
            return name.removesuffix(".__init__")
    return None


def _type_checking(node: ast.AST) -> bool:
    if not isinstance(node, ast.If):
        return False
    test = node.test
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
    )


def imported_names(source: str, module: str, is_package: bool) -> frozenset[str]:
    """What the source may import at run time, imports inside functions included.

    `import a.b` gives "a.b"; `from a.b import c` gives "a.b:c", since c may be a module or a name.
    """
    found: set[str] = set()
    stack: list[ast.AST] = [ast.parse(source)]
    while stack:
        node = stack.pop()
        if isinstance(node, ast.If) and _type_checking(node):
            stack.extend(node.orelse)
            continue
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                package = module.split(".") if is_package else module.split(".")[:-1]
                package = package[: len(package) - node.level + 1]
                base = ".".join([*package, base] if base else package)
            found.update(f"{base}:{alias.name}" for alias in node.names)
        stack.extend(ast.iter_child_nodes(node))
    return frozenset(found)


def _there(path: Path) -> bool:
    return path.is_file() or path.is_symlink()


class Trees:
    """Files and imports of the working tree (rev None) or of a revision, parsed once per content."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._parsed: dict[tuple[str, str], frozenset[str]] = {}
        self._money: dict[tuple[str | None, Table], Mapping[str, str]] = {}

    def files(self, rev: str | None) -> dict[str, str]:
        """Path to blob id; the working tree has no blob ids and includes untracked files."""
        if rev is None:
            out = _git(self.root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
            return {p: "" for p in out.decode().split("\0") if p and _there(self.root / p)}
        out = _git(self.root, "ls-tree", "-r", "-z", "--full-tree", rev)
        entries = (line.split("\t", 1) for line in out.decode().split("\0") if line)
        return {path: meta.split()[2] for meta, path in entries}

    def _read_blobs(self, shas: Sequence[str]) -> list[bytes]:
        if not shas:
            return []
        out = _git(self.root, "cat-file", "--batch", stdin="\n".join(shas) + "\n")
        blobs, at = [], 0
        for _ in shas:
            end = out.index(b"\n", at)
            size = int(out[at:end].split()[2])
            blobs.append(out[end + 1 : end + 1 + size])
            at = end + size + 2
        return blobs

    def graph(self, rev: str | None) -> dict[str, tuple[str, frozenset[str]]]:
        """Module name to (path, imported names)."""
        files = self.files(rev)
        modules = {path: name for path in files if (name := module_name(path))}
        wanted = [(files[p], m) for p, m in modules.items() if rev and (files[p], m) not in self._parsed]
        sources = dict(zip(wanted, self._read_blobs([sha for sha, _ in wanted]), strict=True))
        graph = {}
        for path, name in modules.items():
            key = (files[path], name)
            names = self._parsed.get(key) if rev else None
            if names is None:
                raw = sources[key] if rev else (self.root / path).read_bytes()
                try:
                    names = imported_names(raw.decode("utf-8"), name, path.endswith("/__init__.py"))
                except (SyntaxError, UnicodeDecodeError) as exc:
                    raise LevelError(f"cannot parse {path} at {rev or 'working tree'}: {exc}") from exc
                if rev:
                    self._parsed[key] = names
            graph[name] = (path, names)
        return graph

    def money_by_import(self, rev: str | None, table: Table) -> Mapping[str, str]:
        """Path the table puts below money but a money module imports, to the module that imports it."""
        key = (rev, table)
        if key not in self._money:
            self._money[key] = money_closure(self.graph(rev), table)
        return self._money[key]


def resolve(name: str, modules: Mapping[str, object]) -> str:
    """The module an imported name loads: the submodule if there is one, else the module it comes from."""
    base, _, member = name.partition(":")
    submodule = f"{base}.{member}"
    return submodule if member and submodule in modules else base


def money_closure(graph: Mapping[str, tuple[str, frozenset[str]]], table: Table) -> dict[str, str]:
    """Follows explicit imports. A parent package of an imported module is reached, since its
    `__init__` runs, but what that file re-exports is followed only if something imports it by name.
    """
    seeds = [m for m, (path, _) in graph.items() if path.startswith(SEED_PREFIX) and table.level(path) == MONEY]
    seen, stack = set(seeds), sorted(seeds)
    reached: dict[str, str] = {}
    while stack:
        importer = stack.pop()
        for target in sorted({resolve(name, graph) for name in graph[importer][1]}):
            if target not in graph:
                continue
            if target not in seen:
                seen.add(target)
                stack.append(target)
                _reach(reached, graph, target, importer, table)
            parts = target.split(".")
            for end in range(1, len(parts)):
                package = ".".join(parts[:end])
                if package in graph and package not in seen:
                    _reach(reached, graph, package, importer, table)
    return reached


def _reach(
    reached: dict[str, str],
    graph: Mapping[str, tuple[str, frozenset[str]]],
    target: str,
    importer: str,
    table: Table,
) -> None:
    path = graph[target][0]
    if table.level(path) != MONEY:
        reached.setdefault(path, graph[importer][0])


@dataclass(frozen=True)
class FileLevel:
    path: str
    level: str
    table_level: str
    imported_by: str | None
    judge: bool


def file_level(path: str, table: Table, by_import: Mapping[str, str]) -> FileLevel:
    level = table.level(path)
    if level is None:
        raise UnmatchedError([path])
    importer = by_import.get(path)
    return FileLevel(path, MONEY if importer else level, level, importer, table.is_judge(path))


def highest(levels: Iterable[str]) -> str:
    return max(levels, key=LEVELS.index, default=LEVELS[0])


@dataclass(frozen=True)
class ChangeLevel:
    files: tuple[FileLevel, ...]

    @property
    def level(self) -> str:
        return highest(f.level for f in self.files)

    @property
    def table_level(self) -> str:
        return highest(f.table_level for f in self.files)

    @property
    def judge(self) -> bool:
        return any(f.judge for f in self.files)


Sides = Sequence[tuple[str | None, Sequence[str]]]


def change_level(trees: Trees, table: Table, sides: Sides, base: str | None = None) -> ChangeLevel:
    """Each side is a revision and the touched paths that exist in it; a path on both sides keeps the higher.

    With a base, a file that is not in it is an addition, and the table may free additions from the judge mark.
    """
    existed = trees.files(base) if base else None
    found: dict[str, FileLevel] = {}
    unmatched: list[str] = []
    for rev, paths in sides:
        by_import = trees.money_by_import(rev, table) if paths else {}
        for path in paths:
            try:
                now = file_level(path, table, by_import)
            except UnmatchedError:
                unmatched.append(path)
                continue
            if now.judge and existed is not None and path not in existed and table.is_free_when_added(path):
                now = replace(now, judge=False)
            before = found.get(path)
            if before is None or LEVELS.index(now.level) > LEVELS.index(before.level):
                found[path] = now
    if unmatched:
        raise UnmatchedError(unmatched)
    return ChangeLevel(tuple(found[p] for p in sorted(found)))


def split_name_status(fields: Sequence[str]) -> tuple[list[str], list[str]]:
    """Old-side and new-side paths from `git diff --name-status -z` fields."""
    old: list[str] = []
    new: list[str] = []
    at = 0
    while at < len(fields) and fields[at]:
        status = fields[at][0]
        if status in "RC":
            old.append(fields[at + 1])
            new.append(fields[at + 2])
            at += 3
            continue
        if status != "A":
            old.append(fields[at + 1])
        if status != "D":
            new.append(fields[at + 1])
        at += 2
    return old, new


def _changed(root: Path, *revs: str) -> tuple[list[str], list[str]]:
    out = _git(root, "diff", "--ignore-submodules=none", "--name-status", "-z", "-M", *revs, "--")
    return split_name_status(out.decode().split("\0"))


def _refuse_unseen(root: Path) -> None:
    """Files git was told not to compare, and repositories inside this one, would be missing from every list."""
    flagged = [line[2:] for line in _git(root, "ls-files", "-v", "-z").decode().split("\0") if line[:1] in "Shmrck"]
    untracked = _git(root, "ls-files", "-z", "--others", "--exclude-standard").decode().split("\0")
    unseen = [p for p in flagged if p] + [p for p in untracked if p.endswith("/")]
    if unseen:
        raise LevelError(f"git does not show what changed in: {', '.join(sorted(unseen)[:10])}")


def only_committed(trees: Trees, base: str) -> list[str]:
    """Files a commit or the index changes since the base while the working tree holds them as they were."""
    start = _git(trees.root, "merge-base", base, "HEAD").decode().strip()
    shown = {p for _, paths in diff_sides(trees, base, None)[:2] for p in paths}
    stored = {
        p for revs in ((start, "HEAD"), ("--cached", start)) for side in _changed(trees.root, *revs) for p in side
    }
    return sorted(stored - shown)


def diff_sides(trees: Trees, base: str, head: str | None) -> Sides:
    """The base and the head; for the working tree also what only a commit or the index holds, as a third side."""
    start = _git(trees.root, "merge-base", base, head or "HEAD").decode().strip()
    if head:
        old, new = _changed(trees.root, start, head)
        return ((start, old), (head, new))
    _refuse_unseen(trees.root)
    old, new = _changed(trees.root, start)
    untracked = _git(trees.root, "ls-files", "-z", "--others", "--exclude-standard")
    new += [p for p in untracked.decode().split("\0") if p]
    committed = _changed(trees.root, start, "HEAD")
    staged = _changed(trees.root, "--cached", start)
    stored = {p for side in (*committed, *staged) for p in side} - {*old, *new}
    return ((start, old), (None, new), ("HEAD", sorted(stored))) if stored else ((start, old), (None, new))


def history(trees: Trees, table: Table, since: str, branch: str) -> list[tuple[str, str, ChangeLevel]]:
    try:
        start = datetime.fromisoformat(since).isoformat()
    except ValueError:
        raise LevelError(f"--history takes a date like 2026-01-31, not {since!r}") from None
    if _git(trees.root, "rev-parse", "--is-shallow-repository").strip() != b"false":
        raise LevelError("a shallow clone does not hold every change; run git fetch --unshallow")
    log = _git(trees.root, "log", "--first-parent", f"--since-as-filter={start}", "--format=%H%x09%P%x09%s", branch)
    results, unmatched = [], []
    for line in log.decode().splitlines():
        commit, parents, subject = line.split("\t", 2)
        if not parents:
            continue
        parent = parents.split()[0]
        out = _git(trees.root, "diff", "--name-status", "-z", "-M", parent, commit, "--")
        old, new = split_name_status(out.decode().split("\0"))
        try:
            results.append((commit, subject, change_level(trees, table, ((parent, old), (commit, new)), parent)))
        except UnmatchedError as exc:
            unmatched += exc.paths
    if unmatched:
        raise UnmatchedError(unmatched)
    return results


def history_markdown(results: Sequence[tuple[str, str, ChangeLevel]]) -> str:
    final = Counter(c.level for _, _, c in results)
    plain = Counter(c.table_level for _, _, c in results)
    judged = Counter(c.level for _, _, c in results if c.judge)
    lines = [
        "| Level | Changes | By the table alone | Of which judge-class |",
        "|---|---|---|---|",
        *(f"| {level} | {final[level]} | {plain[level]} | {judged[level]} |" for level in reversed(LEVELS)),
        f"| total | {len(results)} | {len(results)} | {sum(judged.values())} |",
        "",
    ]
    only_import = sum(c.level == MONEY and c.table_level != MONEY for _, _, c in results)
    strict = sum(c.level == MONEY or c.judge for _, _, c in results)
    lines.append(f"- Money-class only through the import rule: {only_import}")
    lines.append(f"- Money-class or judge-class: {strict}")
    return "\n".join(lines) + "\n"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    parser.add_argument("paths", nargs="*", help="repo-relative files in the working tree")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--diff", metavar="BASE", help="level of the change since the merge base with BASE")
    mode.add_argument("--check", action="store_true", help="every tracked file in scope has a level")
    mode.add_argument("--history", metavar="DATE", help="first-parent changes since DATE")
    parser.add_argument("--head", help="with --diff: a revision instead of the working tree")
    parser.add_argument("--branch", default="main", help="with --history")
    parser.add_argument("--list", action="store_true", help="with --history: one line per change")
    parser.add_argument("--json", action="store_true", help="with paths or --diff: every file as JSON")
    return parser


def _report(change: ChangeLevel, as_json: bool) -> str:
    if as_json:
        files = [vars(f) for f in change.files]
        return json.dumps({"level": change.level, "judge": change.judge, "files": files}, indent=2) + "\n"
    lines = [f"level: {change.level}", f"judge-class: {'yes' if change.judge else 'no'}"]
    for f in change.files:
        why = f" (imported by {f.imported_by}; table: {f.table_level})" if f.imported_by else ""
        lines.append(f"  {f.level:<10} {'judge ' if f.judge else '      '}{f.path}{why}")
    return "\n".join(lines) + "\n"


def _run(args: argparse.Namespace, root: Path) -> str:
    table, trees = load_table(root), Trees(root)
    if args.history:
        results = history(trees, table, args.history, args.branch)
        listing = "".join(
            f"{c[:9]} {change.level}{' judge' if change.judge else ''} {subject}\n" for c, subject, change in results
        )
        return listing if args.list else history_markdown(results)
    if args.check:
        paths = [p for p in trees.files(None) if p.startswith(PACKAGES)]
        change = change_level(trees, table, ((None, paths),))
        counts = Counter((f.path.split("/")[0], f.level) for f in change.files)
        return "".join(f"{folder} {level} {n}\n" for (folder, level), n in sorted(counts.items()))
    if args.diff:
        sides = diff_sides(trees, args.diff, args.head)
        return _report(change_level(trees, table, sides, sides[0][0]), args.json)
    for path in args.paths:
        if posixpath.normpath(path) != path or path.startswith(("/", "..")) or (root / path).is_dir():
            raise LevelError(f"{path}: give a file as git names it, such as src/a/b.py")
    return _report(change_level(trees, table, ((None, args.paths),)), args.json)


def main(argv: Sequence[str] | None = None, root: Path = ROOT) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if bool(args.paths) == bool(args.diff or args.check or args.history):
        parser.error("give either paths or one of --diff, --check, --history")
    if args.head and not args.diff:
        parser.error("--head goes with --diff")
    try:
        sys.stdout.write(_run(args, root))
    except UnmatchedError as exc:
        sys.stderr.write(f"harness_level: {exc}\nAdd a rule; a file is never 'other' by default.\n")
        return 1
    except LevelError as exc:
        sys.stderr.write(f"harness_level: {exc}\n")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
