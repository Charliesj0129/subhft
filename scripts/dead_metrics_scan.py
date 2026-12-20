#!/usr/bin/env python3
"""Report metrics that are defined in the registry but never used, and the alerts that depend on them.

Report mode by default (exit 0, findings listed). ``--strict`` exits 1 when anything but the informational
``dynamic_only_metric`` rows is found.

A metric is *defined* by ``self.<attr> = Counter|Gauge|Histogram|...(_pn("<name>"), ...)`` in
``observability/metrics.py``. It is *used* when ``<attr>`` appears as an attribute anywhere else in
``src/hft_platform`` (including a pre-bound ``child = metrics.<attr>.labels(...)``) or inside
``metrics.py`` outside its own assignment. It is *written* when a mutation (``inc``, ``dec``, ``set``, ``observe``,
``set_to_current_time``, ``time``) is traced to it through the attribute, a getattr, a local or attribute alias
(``child = metrics.<attr>.labels(...)``, a dict of children, a ``cast``), or a helper that takes the collector or its
name as an argument.

Categories (a finding names one):
  unreferenced_metric           defined, but nothing reads the attribute, ``getattr``s it or names it in a string
  unwritten_metric              referenced, but no mutation of it could be traced: the series never moves
  dynamic_only_metric           reached only through ``getattr(obj, "<attr>")`` or another string literal and traced to a
                                writer; informational, listed so a reader can confirm the writer
  alert_on_unreferenced_metric  an active (not commented out) alert or recording rule whose ``expr`` uses an
                                ``unreferenced_metric`` or an ``unwritten_metric``: the series never moves, so the rule
                                cannot do its job

What it cannot see (so a clean report is not proof): a mutation that is traced but never reached at run time,
attributes built with ``getattr(obj, f"...")``, series produced outside the registry (textfile collectors,
exporters), and ``HFT_METRICS_PREFIX`` (alert expressions are compared unprefixed). The run-time proof is
``scripts/critical_metrics_check.py --drive``.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable

import yaml

CATEGORIES = ("unreferenced_metric", "unwritten_metric", "dynamic_only_metric", "alert_on_unreferenced_metric")
INFORMATIONAL = ("dynamic_only_metric",)  # listed for a reader to confirm; never fails --strict
METRIC_KINDS = {"Counter", "Gauge", "Histogram", "Summary", "Info", "Enum"}
DYNAMIC_ACCESSORS = {"getattr", "hasattr", "setattr"}
METRICS_RELPATH = Path("src/hft_platform/observability/metrics.py")
SRC_RELPATH = Path("src/hft_platform")
RULE_DIRS = ("config/monitoring/alerts", "config/monitoring/recording_rules")
DASHBOARD_DIRS = ("config/monitoring/dashboards", "config/monitoring/grafana")
SERIES_SUFFIXES = ("_bucket", "_sum", "_count", "_total", "_created")
MUTATORS = frozenset({"inc", "dec", "set", "observe", "set_to_current_time", "time"})
PASSTHROUGH_CALLS = frozenset({"cast"})
REGISTRY_INIT_FUNCTIONS = frozenset({"__init__", "_init_collectors"})
SELF_PARAMS = frozenset({"self", "cls"})
CONTAINER_ADDERS = frozenset({"append", "add", "appendleft", "extend"})
MAX_ALIAS_ROUNDS = 8


@dataclass(frozen=True, slots=True)
class Finding:
    category: str
    file: str
    line: int
    detail: str


@dataclass(frozen=True, slots=True)
class Definition:
    attr: str
    name: str
    kind: str
    line: int


@dataclass(slots=True)
class Refs:
    attribute: int = 0
    dynamic: int = 0
    string: int = 0
    files: set[str] = field(default_factory=set)


@dataclass(frozen=True, slots=True)
class Consumer:
    kind: str  # "alert" | "record" | "dashboard"
    name: str
    file: str
    line: int


def parse_definitions(metrics_py: Path) -> dict[str, Definition]:
    """Return ``{attr: Definition}`` for every ``self.<attr> = <MetricKind>(...)`` assignment."""
    tree = ast.parse(metrics_py.read_text(encoding="utf-8"))
    defs: dict[str, Definition] = {}
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.value, ast.Call)):
            continue
        target = node.targets[0]
        if not (isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name) and target.value.id == "self"):
            continue
        func = node.value.func
        kind = func.id if isinstance(func, ast.Name) else (func.attr if isinstance(func, ast.Attribute) else "")
        if kind not in METRIC_KINDS:
            continue
        defs[target.attr] = Definition(target.attr, _exported_name(node.value, target.attr), kind, node.lineno)
    return defs


def _exported_name(call: ast.Call, fallback: str) -> str:
    if not call.args:
        return fallback
    first = call.args[0]
    if isinstance(first, ast.Call) and first.args and isinstance(first.args[0], ast.Constant):
        value = first.args[0].value  # _pn("name")
        return value if isinstance(value, str) else fallback
    if isinstance(first, ast.Constant) and isinstance(first.value, str):
        return first.value
    return fallback


def scan_references(src_root: Path, metrics_py: Path, attrs: Iterable[str], root: Path) -> dict[str, Refs]:
    """Count, per metric attribute, attribute loads, ``getattr``-style string arguments and other strings."""
    wanted = set(attrs)
    refs: dict[str, Refs] = defaultdict(Refs)
    metrics_resolved = metrics_py.resolve()
    for path in sorted(src_root.rglob("*.py")):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):
            continue
        is_registry = path.resolve() == metrics_resolved
        rel = _rel(path, root)
        dynamic_nodes: set[int] = set()
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in DYNAMIC_ACCESSORS
                and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant)
                and node.args[1].value in wanted
            ):
                dynamic_nodes.add(id(node.args[1]))
                if not is_registry:
                    ref = refs[node.args[1].value]
                    ref.dynamic += 1
                    ref.files.add(rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr in wanted:
                if is_registry and isinstance(node.ctx, ast.Store):
                    continue
                ref = refs[node.attr]
                ref.attribute += 1
                ref.files.add(rel)
            elif (
                not is_registry
                and isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and node.value in wanted
                and id(node) not in dynamic_nodes
            ):
                ref = refs[node.value]
                ref.string += 1
                ref.files.add(rel)
    return refs


@dataclass(frozen=True, slots=True)
class Writer:
    file: str
    line: int
    via: str
    registry_init: bool = False


@dataclass(slots=True)
class _Facts:
    """What one module contributes to the writer trace: assignments, mutation calls and calls, each with its scope."""

    rel: str
    in_registry: bool
    assigns: list[tuple[str, list[ast.expr], ast.expr]] = field(default_factory=list)
    mutations: list[tuple[str, int, ast.expr, str]] = field(default_factory=list)
    calls: list[tuple[str, int, str, list[ast.expr]]] = field(default_factory=list)
    parent: dict[str, str] = field(default_factory=dict)
    params: dict[str, list[str]] = field(default_factory=dict)
    functions: dict[str, str] = field(default_factory=dict)
    dynamic_param_mutators: set[str] = field(default_factory=set)
    returns: list[tuple[str, ast.expr]] = field(default_factory=list)


def _identity(expr: ast.expr | None) -> list[tuple[str, str]]:
    """Keys naming the object an expression evaluates to: ('attr', name) or ('name', name)."""
    if expr is None:
        return []
    if isinstance(expr, ast.Attribute):
        return [("attr", expr.attr)]
    if isinstance(expr, ast.Name):
        return [("name", expr.id)]
    if isinstance(expr, ast.Subscript):
        return _identity(expr.value)
    if isinstance(expr, ast.Call):
        func = expr.func
        if isinstance(func, ast.Name) and func.id == "getattr" and len(expr.args) >= 2:
            name = expr.args[1]
            return [("attr", name.value)] if isinstance(name, ast.Constant) and isinstance(name.value, str) else []
        if isinstance(func, ast.Name) and func.id in PASSTHROUGH_CALLS and expr.args:
            return _identity(expr.args[-1])
        if isinstance(func, ast.Attribute):
            return _identity(func.value)
        return []
    if isinstance(expr, ast.IfExp):
        return _identity(expr.body) + _identity(expr.orelse)
    if isinstance(expr, ast.BoolOp):
        return [key for value in expr.values for key in _identity(value)]
    if isinstance(expr, (ast.Tuple, ast.List, ast.Set)):
        return [key for element in expr.elts for key in _identity(element)]
    if isinstance(expr, ast.Dict):
        return [key for value in expr.values for key in _identity(value)]
    if isinstance(expr, ast.Starred):
        return _identity(expr.value)
    if isinstance(expr, ast.NamedExpr):
        return _identity(expr.value)
    return []


def _target_keys(target: ast.expr) -> list[tuple[str, str]]:
    if isinstance(target, (ast.Tuple, ast.List)):
        return [key for element in target.elts for key in _target_keys(element)]
    if isinstance(target, ast.Starred):
        return _target_keys(target.value)
    return _identity(target) if isinstance(target, (ast.Name, ast.Attribute, ast.Subscript)) else []


def _call_name(call: ast.Call) -> str:
    if isinstance(call.func, ast.Name):
        return call.func.id
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return ""


def _collect_facts(tree: ast.AST, rel: str, in_registry: bool) -> _Facts:
    facts = _Facts(rel, in_registry)

    def visit(node: ast.AST, scope: str) -> None:
        for child in ast.iter_child_nodes(node):
            child_scope = scope
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                name = getattr(child, "name", "<lambda>")
                child_scope = f"{rel}:{child.lineno}:{name}"
                facts.parent[child_scope] = scope
                facts.params[child_scope] = [a.arg for a in (*child.args.posonlyargs, *child.args.args)]
                facts.functions[child_scope] = name
            if isinstance(child, ast.Assign):
                facts.assigns.append((scope, list(child.targets), child.value))
            elif isinstance(child, ast.AnnAssign) and child.value is not None:
                facts.assigns.append((scope, [child.target], child.value))
            elif isinstance(child, ast.NamedExpr):
                facts.assigns.append((scope, [child.target], child.value))
            elif isinstance(child, (ast.For, ast.AsyncFor, ast.comprehension)):
                facts.assigns.append((scope, [child.target], child.iter))
            elif isinstance(child, ast.Return) and child.value is not None:
                facts.returns.append((scope, child.value))
            elif isinstance(child, ast.Call):
                name = _call_name(child)
                if isinstance(child.func, ast.Attribute) and name in MUTATORS:
                    facts.mutations.append((scope, child.lineno, child.func.value, name))
                if isinstance(child.func, ast.Attribute) and name in CONTAINER_ADDERS and child.args:
                    facts.assigns.append((scope, [child.func.value], child.args[-1]))
                if (
                    isinstance(child.func, ast.Name)
                    and child.func.id == "getattr"
                    and len(child.args) >= 2
                    and isinstance(child.args[1], ast.Name)
                    and child.args[1].id in facts.params.get(scope, [])
                ):
                    facts.dynamic_param_mutators.add(scope)
                if name:
                    facts.calls.append((scope, child.lineno, name, list(child.args)))
            visit(child, child_scope)

    visit(tree, rel)
    return facts


class _Trace:
    """Alias and helper resolution over every module's facts; each method is one pass of the trace."""

    def __init__(self, all_facts: list[_Facts], wanted: set[str]) -> None:
        self.all_facts = all_facts
        self.wanted = wanted
        self.attr_alias: dict[str, set[str]] = defaultdict(set)
        self.name_alias: dict[tuple[str, str], set[str]] = defaultdict(set)
        self.returned: dict[str, set[str]] = defaultdict(set)
        self.parents = {scope: parent for facts in all_facts for scope, parent in facts.parent.items()}

    def resolve(self, keys: list[tuple[str, str]], scope: str) -> set[str]:
        found: set[str] = set()
        for kind, ident in keys:
            if kind == "attr":
                if ident in self.wanted:
                    found.add(ident)
                found |= self.attr_alias.get(ident, set())
                continue
            current: str | None = scope
            while current is not None:
                found |= self.name_alias.get((current, ident), set())
                current = self.parents.get(current)
        return found

    def value_roots(self, value: ast.expr, scope: str) -> set[str]:
        roots = self.resolve(_identity(value), scope)
        for node in ast.walk(value) if isinstance(value, (ast.IfExp, ast.BoolOp)) else (value,):
            if isinstance(node, ast.Call):
                roots |= self.returned.get(_call_name(node), set())
        return roots

    def _propagate_returns(self, facts: _Facts) -> bool:
        changed = False
        for scope, expr in facts.returns:
            name = facts.functions.get(scope, "")
            roots = self.value_roots(expr, scope)
            if name and not roots <= self.returned[name]:
                self.returned[name] |= roots
                changed = True
        return changed

    def _propagate_assigns(self, facts: _Facts) -> bool:
        changed = False
        for scope, targets, value in facts.assigns:
            roots = self.value_roots(value, scope)
            if not roots:
                continue
            for target in targets:
                for kind, ident in _target_keys(target):
                    holder = self.attr_alias[ident] if kind == "attr" else self.name_alias[(scope, ident)]
                    if not roots <= holder:
                        holder |= roots
                        changed = True
        return changed

    def propagate(self) -> None:
        for _ in range(MAX_ALIAS_ROUNDS):
            changed = False
            for facts in self.all_facts:
                changed = self._propagate_returns(facts) or changed
                changed = self._propagate_assigns(facts) or changed
            if not changed:
                break

    def helpers(self) -> tuple[set[str], dict[str, set[int]]]:
        """Functions that bump a collector named by a parameter, and the parameter positions they mutate."""
        by_name = {facts.functions[s] for facts in self.all_facts for s in facts.dynamic_param_mutators}
        by_param: dict[str, set[int]] = defaultdict(set)
        for facts in self.all_facts:
            for scope, _line, receiver, _method in facts.mutations:
                params = [p for p in facts.params.get(scope, []) if p not in SELF_PARAMS]
                for kind, ident in _identity(receiver):
                    if kind == "name" and ident in params:
                        by_param[facts.functions[scope]].add(params.index(ident))
        return by_name, by_param

    def writers(self) -> dict[str, list[Writer]]:
        by_name, by_param = self.helpers()
        found: dict[str, list[Writer]] = defaultdict(list)
        for facts in self.all_facts:
            for scope, line, receiver, _method in facts.mutations:
                init = facts.in_registry and facts.functions.get(scope) in REGISTRY_INIT_FUNCTIONS
                for attr in self.resolve(_identity(receiver), scope):
                    found[attr].append(Writer(facts.rel, line, "direct", init))
            for scope, line, name, args in facts.calls:
                via = Writer(facts.rel, line, f"helper:{name}")
                if name in by_name:
                    for arg in args:
                        if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and arg.value in self.wanted:
                            found[arg.value].append(via)
                for index in by_param.get(name, ()):
                    if index < len(args):
                        for attr in self.resolve(_identity(args[index]), scope):
                            found[attr].append(via)
        return found


def scan_writers(src_root: Path, metrics_py: Path, attrs: Iterable[str], root: Path) -> dict[str, list[Writer]]:
    """Trace mutations (inc/dec/set/observe/...) of each metric attribute through aliases and helpers."""
    metrics_resolved = metrics_py.resolve()
    all_facts: list[_Facts] = []
    for path in sorted(src_root.rglob("*.py")):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):
            continue
        all_facts.append(_collect_facts(tree, _rel(path, root), path.resolve() == metrics_resolved))
    trace = _Trace(all_facts, set(attrs))
    trace.propagate()
    return trace.writers()


def _series_pattern(name: str) -> re.Pattern[str]:
    return re.compile(
        r"(?<![A-Za-z0-9_:])" + re.escape(name) + r"(?:" + "|".join(SERIES_SUFFIXES) + r")?(?![A-Za-z0-9_:])"
    )


def _rule_files(root: Path) -> Iterable[Path]:
    for rel in RULE_DIRS:
        base = root / rel
        if base.is_dir():
            yield from sorted(p for p in base.iterdir() if p.suffix in (".yml", ".yaml"))


def scan_rule_consumers(root: Path, names: Iterable[str]) -> dict[str, list[Consumer]]:
    """Active alert and recording rules (parsed YAML, so commented-out rules do not count) using each name."""
    patterns = {n: _series_pattern(n) for n in names}
    found: dict[str, list[Consumer]] = defaultdict(list)
    for path in _rule_files(root):
        try:
            doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (yaml.YAMLError, UnicodeDecodeError):
            continue
        if not isinstance(doc, dict) or not isinstance(doc.get("groups"), list):
            continue
        text = path.read_text(encoding="utf-8").splitlines()
        for group in doc["groups"]:
            for rule in (group or {}).get("rules") or []:
                expr = rule.get("expr") if isinstance(rule, dict) else None
                if not isinstance(expr, str):
                    continue
                kind, label = ("alert", rule["alert"]) if "alert" in rule else ("record", rule.get("record", "?"))
                line = _line_of(text, kind, str(label))
                for name, pat in patterns.items():
                    if pat.search(expr):
                        found[name].append(Consumer(kind, str(label), _rel(path, root), line))
    return found


def scan_dashboard_consumers(root: Path, names: Iterable[str]) -> dict[str, list[Consumer]]:
    patterns = {n: _series_pattern(n) for n in names}
    found: dict[str, list[Consumer]] = defaultdict(list)
    for rel in DASHBOARD_DIRS:
        base = root / rel
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.json")):
            text = path.read_text(encoding="utf-8", errors="replace")
            for name, pat in patterns.items():
                if pat.search(text):
                    found[name].append(Consumer("dashboard", path.stem, _rel(path, root), 1))
    return found


def _line_of(lines: list[str], kind: str, label: str) -> int:
    needle = re.compile(rf"^\s*-?\s*{kind}:\s*{re.escape(label)}\s*$")
    for i, line in enumerate(lines, start=1):
        if needle.match(line):
            return i
    return 1


def _rel(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def evaluate(root: Path) -> tuple[list[Finding], dict[str, Any]]:
    findings, summary, _ = evaluate_with_writers(root)
    return findings, summary


def evaluate_with_writers(root: Path) -> tuple[list[Finding], dict[str, Any], dict[str, list[Writer]]]:
    metrics_py = root / METRICS_RELPATH
    defs = parse_definitions(metrics_py)
    refs = scan_references(root / SRC_RELPATH, metrics_py, defs, root)
    writers = scan_writers(root / SRC_RELPATH, metrics_py, defs, root)

    unreferenced = sorted(a for a in defs if a not in refs)
    unwritten = sorted(a for a in defs if a in refs and a not in writers)
    dynamic_only = sorted(a for a, r in refs.items() if r.attribute == 0 and a in defs and a in writers)

    never_moves = [*unreferenced, *unwritten]
    names = {defs[a].name for a in never_moves}
    rule_users = scan_rule_consumers(root, names)
    dash_users = scan_dashboard_consumers(root, names)

    findings: list[Finding] = []
    rel_metrics = METRICS_RELPATH.as_posix()
    for attr in never_moves:
        d = defs[attr]
        users = [*rule_users.get(d.name, []), *dash_users.get(d.name, [])]
        used_by = ", ".join(f"{u.kind} {u.name}" for u in users) or "no alert, rule or dashboard"
        if attr in unwritten:
            r = refs[attr]
            findings.append(
                Finding(
                    "unwritten_metric",
                    rel_metrics,
                    d.line,
                    f"{d.name} ({d.kind}): {r.attribute} attribute, {r.dynamic} getattr and {r.string} string "
                    f"reference(s) but no inc/set/observe traced to it; used by {used_by}",
                )
            )
        else:
            findings.append(
                Finding(
                    "unreferenced_metric", rel_metrics, d.line, f"{d.name} ({d.kind}): never touched; used by {used_by}"
                )
            )
        for u in rule_users.get(d.name, []):
            findings.append(
                Finding(
                    "alert_on_unreferenced_metric",
                    u.file,
                    u.line,
                    f"{u.kind} {u.name} uses {d.name}, which nothing in src/ ever updates",
                )
            )
    for attr in dynamic_only:
        d = defs[attr]
        r = refs[attr]
        site = writers[attr][0]
        findings.append(
            Finding(
                "dynamic_only_metric",
                rel_metrics,
                d.line,
                f"{d.name} ({d.kind}): only {r.dynamic} getattr and {r.string} string reference(s) in "
                f"{', '.join(sorted(r.files)[:3])}; written at {site.file}:{site.line} ({site.via})",
            )
        )
    summary = {
        "defined": len(defs),
        "written": sum(1 for a in defs if a in writers),
        **{c: sum(1 for f in findings if f.category == c) for c in CATEGORIES},
    }
    return findings, summary, writers


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--output-dir", type=Path, default=None, help="default: <root>/outputs/dead_scan")
    parser.add_argument(
        "--strict", action="store_true", help="exit 1 when any finding but a dynamic_only_metric is reported"
    )
    parser.add_argument(
        "--show-dynamic",
        action="store_true",
        help="also list dynamic_only_metric rows on the console (they are always in the JSON report)",
    )
    args = parser.parse_args(argv)

    root = args.root.resolve()
    findings, summary = evaluate(root)
    out_dir = (args.output_dir or root / "outputs" / "dead_scan").resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    report = out_dir / "dead_metrics_report.json"
    report.write_text(
        json.dumps({"summary": summary, "findings": [asdict(f) for f in findings]}, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    for category in CATEGORIES:
        rows = [f for f in findings if f.category == category]
        if not rows:
            continue
        print(f"== {category} ({len(rows)})")
        if category == "dynamic_only_metric" and not args.show_dynamic:
            print("  (informational; --show-dynamic lists them, the JSON report always does)")
            continue
        for f in rows:
            print(f"  {f.file}:{f.line}: {f.detail}")
    print(f"dead_metrics_scan: {summary}  report={_rel(report, root)}")
    actionable = [f for f in findings if f.category not in INFORMATIONAL]
    return 1 if args.strict and actionable else 0


if __name__ == "__main__":
    sys.exit(main())
