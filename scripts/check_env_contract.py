#!/usr/bin/env python3
"""Check config/harness/env_contract.toml against the code and the compose files, offline and by name only.

The variables a service reads are found by parsing every module its entry point imports, lazy imports
included. That is more than what is read at startup, never less for reads with a resolvable name; reads
whose name is built at run time are listed. "Provided" means the compose `environment` (or a `NAME=value`
prefix in `command`) gives the name a non-empty value when the host sets nothing. No .env file, settings
module or running container is opened and no value is printed.

Exit 0 pass, 1 findings, 2 usage or input error.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import runpy
import sys
import tomllib
from collections.abc import Callable, Iterable, Sequence
from functools import lru_cache, partial
from pathlib import Path
from typing import Any

import yaml

_GUARD = runpy.run_path(str(Path(__file__).resolve().with_name("env_var_reference_guard.py")))
VAR_EXACT_PATTERN: re.Pattern[str] = _GUARD["VAR_EXACT_PATTERN"]
ROOT = Path(__file__).resolve().parent.parent
CONTRACT = "config/harness/env_contract.toml"
COMPOSE = ("docker-compose.yml", "docker-compose.production.yml")
LEVELS = ("required", "required-host", "optional", "unclassified")
NAME = re.compile(r"^[A-Z][A-Z0-9_]*[A-Z0-9]$")
INNER = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?:(:?[-?+])([^${}]*))?\}")
BARE = re.compile(r"(\$\$)|\$([A-Za-z_][A-Za-z0-9_]*)")
RUNS_MODULE = re.compile(r"\bpython[\d.]*(?:\s+-[A-Za-ln-z]+)*\s+-m\s+([\w.]+)")
RUNS_FILE = re.compile(r"\bpython[\d.]*(?:\s+-[A-Za-ln-z]+)*\s+([\w./-]+\.py)\b")
RUNS_HFT = re.compile(r"(?:^|[;&|]\s*|\b(?:exec|run)\s+|\s-l?c\s+)(?:[A-Za-z_]\w*=\S*\s+)*hft(?=\s|$)")
COMMAND_ASSIGN = re.compile(
    r"(?<![\w$\{])([A-Z_][A-Z0-9_]*)=(\"[^\"]*\"(?=[\s;&|]|$)|'[^']*'(?=[\s;&|]|$)|"
    r"(?:\$\{(?:[^{}]|\$\{(?:[^{}]|\$\{[^{}]*\})*\})*\}|\$(?!\{)|[^\s\"'$])*)"
)


def _module_file(root: Path, module: str) -> Path | None:
    base = root / "src" / Path(*module.split("."))
    for candidate in (base.with_suffix(".py"), base / "__init__.py"):
        if candidate.is_file():
            return candidate
    return None


def _from_module(node: ast.ImportFrom, module: str, is_package: bool) -> str:
    prefix = node.module or ""
    if not node.level:
        return prefix
    parts = module.split(".")
    parts = parts[: len(parts) - node.level + (1 if is_package else 0)]
    return ".".join([*parts, prefix] if prefix else parts)


def _imports(tree: ast.Module, module: str, is_package: bool) -> Iterable[str]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            prefix = _from_module(node, module, is_package)
            yield prefix
            yield from (f"{prefix}.{alias.name}" for alias in node.names)


@lru_cache(maxsize=None)
def _parse(text: str) -> ast.Module:
    """One tree per text: the services share most of their modules, and nobody changes a tree."""
    return ast.parse(text)


def closure(root: Path, entries: Sequence[str]) -> list[Path]:
    """Files an entry imports. An entry is a module, `package.*` for every module in it, or a .py path."""
    pending: list[str] = []
    files: dict[Path, ast.Module] = {}
    for entry in entries:
        if entry.endswith(".py"):
            path = root / entry
            if not path.is_file():
                raise ValueError(f"entry {entry} is not a file")
            files[path] = _parse(path.read_text(encoding="utf-8"))
            pending.extend(_imports(files[path], path.stem, False))
        elif entry.endswith(".*"):
            folder = root / "src" / Path(*entry[:-2].split("."))
            pending.extend(".".join(p.relative_to(root / "src").with_suffix("").parts) for p in folder.rglob("*.py"))
        else:
            if _module_file(root, entry) is None:
                raise ValueError(f"entry module {entry} is not under src/")
            pending.append(entry)
            if _module_file(root, f"{entry}.__main__"):
                pending.append(f"{entry}.__main__")
    seen: set[str] = set()
    while pending:
        module = pending.pop().removesuffix(".__init__")
        if module in seen:
            continue
        seen.add(module)
        path = _module_file(root, module)
        if path is None:
            continue
        files[path] = _parse(path.read_text(encoding="utf-8"))
        parts = module.split(".")
        pending.extend(".".join(parts[:i]) for i in range(1, len(parts)))
        pending.extend(_imports(files[path], module, path.name == "__init__.py"))
    return sorted(files)


SCOPES = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
Chain = tuple[ast.AST, ...]
Binding = tuple[Any, ...]
"""("const", text), ("expr", node, chain), ("module", dotted), ("from", module, name) or ("other",)."""


def _dotted(node: ast.expr) -> str:
    if isinstance(node, ast.Attribute):
        return f"{_dotted(node.value)}.{node.attr}"
    return node.id if isinstance(node, ast.Name) else ""


class _Source:
    """One module's names by scope, so that a name is looked up where it is read and nowhere else."""

    def __init__(self, root: Path, path: Path, tree: ast.Module) -> None:
        self.tree = tree
        inside = path.is_relative_to(root / "src")
        parts = path.relative_to(root / "src").with_suffix("").parts if inside else (path.stem,)
        self.is_package = parts[-1] == "__init__"
        self.name = ".".join(parts[:-1] if self.is_package else parts)
        self.scopes: dict[ast.AST, dict[str, list[Binding]]] = {}
        self.classes: dict[str, ast.ClassDef] = {}
        self.nodes: list[tuple[ast.AST, Chain]] = []
        self._visit(tree, ())

    def _bind(self, scope: ast.AST, name: str, binding: Binding) -> None:
        self.scopes[scope].setdefault(name, []).append(binding)

    def _visit(self, node: ast.AST, chain: Chain) -> None:
        self.nodes.append((node, chain))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            self._bind(chain[-1], node.name, ("other",))
        if isinstance(node, ast.ClassDef):
            self.classes[node.name] = node
        if isinstance(node, SCOPES):
            chain = (*chain, node)
            self.scopes[node] = {}
        if isinstance(node, ast.arg):
            self._bind(chain[-1], node.arg, ("other",))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".", 1)[0]
                self._bind(chain[-1], alias.asname or top, ("module", alias.name if alias.asname else top))
        elif isinstance(node, ast.ImportFrom):
            source = _from_module(node, self.name, self.is_package)
            for alias in node.names:
                self._bind(chain[-1], alias.asname or alias.name, ("from", source, alias.name))
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name):
                    value = node.value
                    text = isinstance(value, ast.Constant) and isinstance(value.value, str)
                    self._bind(chain[-1], target.id, ("const", value.value) if text else ("expr", value, chain))
                else:
                    self._visit(target, chain)
            self._visit(node.value, chain)
            return
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            self._bind(chain[-1], node.id, ("other",))
        for child in ast.iter_child_nodes(node):
            self._visit(child, chain)

    def lookup(self, name: str, chain: Chain) -> list[Binding]:
        for depth, scope in enumerate(reversed(chain)):
            if depth and isinstance(scope, ast.ClassDef):
                continue
            if name in self.scopes[scope]:
                return self.scopes[scope][name]
        return []


@lru_cache(maxsize=None)
def _source(root: Path, path: Path, text: str) -> _Source:
    return _Source(root, path, _parse(text))


class _Names:
    def __init__(self, root: Path, files: Sequence[Path]) -> None:
        self.root = root
        self.sources: dict[Path, _Source] = {}
        for path in files:
            self.load(path)

    def load(self, path: Path) -> _Source:
        if path not in self.sources:
            self.sources[path] = _source(self.root, path, path.read_text(encoding="utf-8"))
        return self.sources[path]

    def module(self, name: str) -> _Source | None:
        path = _module_file(self.root, name) if name else None
        return self.load(path) if path else None

    def qualified(self, source: _Source, node: ast.expr, chain: Chain, depth: int = 0) -> str:
        """The dotted name of an expression, with import aliases and `env = os.environ` followed."""
        if depth > 8:
            return ""
        if isinstance(node, ast.Attribute):
            return f"{self.qualified(source, node.value, chain, depth + 1)}.{node.attr}"
        if isinstance(node, (ast.IfExp, ast.BoolOp)):
            branches = node.values if isinstance(node, ast.BoolOp) else [node.body, node.orelse]
            found = [self.qualified(source, branch, chain, depth + 1) for branch in branches]
            return next((name for name in found if name == "os.environ"), "")
        if not isinstance(node, ast.Name):
            return ""
        for binding in source.lookup(node.id, chain):
            if binding[0] == "module":
                return str(binding[1])
            if binding[0] == "from" and binding[1] == "os":
                return f"os.{binding[2]}"
            if binding[0] == "expr":
                target = self.qualified(source, binding[1], binding[2], depth + 1)
                if target.startswith("os."):
                    return target
        return node.id

    def values(self, source: _Source, node: ast.expr, chain: Chain, depth: int = 0) -> tuple[set[str], bool]:
        """The strings a name expression can hold, and whether those are all it can hold."""
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return {node.value}, True
        if depth > 8:
            return set(), False
        if isinstance(node, ast.Name):
            return self._union(source, source.lookup(node.id, chain), depth)
        if isinstance(node, ast.Attribute):
            return self._attribute(source, node, chain, depth)
        return set(), False

    def _union(self, source: _Source, bindings: list[Binding], depth: int) -> tuple[set[str], bool]:
        found: set[str] = set()
        complete = bool(bindings)
        for binding in bindings:
            values: set[str] = set()
            whole = False
            if binding[0] == "const":
                values, whole = {binding[1]}, True
            elif binding[0] == "expr":
                values, whole = self.values(source, binding[1], binding[2], depth + 1)
            elif binding[0] == "from" and (other := self.module(binding[1])):
                values, whole = self._union(other, other.lookup(binding[2], (other.tree,)), depth + 1)
            found |= values
            complete &= whole
        return found, complete

    def _attribute(self, source: _Source, node: ast.Attribute, chain: Chain, depth: int) -> tuple[set[str], bool]:
        """`self.X`, `Class.X` and `module.X`, where the class or module is this one or an import."""
        base = _dotted(node.value)
        scope: ast.AST | None = None
        if base in ("self", "cls"):
            scope = next((s for s in reversed(chain) if isinstance(s, ast.ClassDef)), None)
        elif base in source.classes:
            scope = source.classes[base]
        elif base:
            head, _, rest = base.partition(".")
            for binding in source.lookup(head, chain):
                if binding[0] == "module":
                    target = self.module(f"{binding[1]}.{rest}" if rest else binding[1])
                elif binding[0] == "from" and not rest:
                    target = self.module(f"{binding[1]}.{binding[2]}")
                    owner = None if target else self.module(binding[1])
                    if owner and binding[2] in owner.classes:
                        cls = owner.classes[binding[2]]
                        return self._union(owner, owner.scopes[cls].get(node.attr, []), depth + 1)
                else:
                    target = None
                if target:
                    return self._union(target, target.lookup(node.attr, (target.tree,)), depth + 1)
        if scope is None:
            return set(), False
        return self._union(source, source.scopes[scope].get(node.attr, []), depth + 1)


def _read_key(node: ast.AST, qualified: Callable[[ast.expr], str]) -> tuple[ast.expr | None, bool]:
    """The name expression of an environment read, and whether it goes to `os` directly."""
    if isinstance(node, ast.Call) and node.args:
        func = qualified(node.func)
        if func in {"os.getenv", "getenv"} or re.fullmatch(r"os\.environ\.(get|pop|setdefault)", func):
            return node.args[0], True
        written = _dotted(node.func)
        if "env" in written.rsplit(".", 1)[-1].lower() and isinstance(node.args[0], ast.Constant):
            return node.args[0], False
    if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load):
        if qualified(node.value) == "os.environ":
            return node.slice, True
    if isinstance(node, ast.Compare) and isinstance(node.ops[0], (ast.In, ast.NotIn)):
        if qualified(node.comparators[0]) == "os.environ":
            return node.left, True
    return None, False


def scan_reads(root: Path, files: Sequence[Path]) -> tuple[set[str], list[str]]:
    """Variable names the files read, and the `file:line` of reads whose name cannot be resolved."""
    resolver = _Names(root, files)
    names: set[str] = set()
    unresolved: list[str] = []
    for path in files:
        source = resolver.sources[path]
        for node, chain in source.nodes:
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if VAR_EXACT_PATTERN.match(node.value) and NAME.match(node.value):
                    names.add(node.value)
            key, direct = _read_key(node, partial(resolver.qualified, source, chain=chain))
            if key is None:
                continue
            values, complete = resolver.values(source, key, chain)
            found = {v for v in values if NAME.match(v)}
            names |= found
            if direct and not (complete and found):
                unresolved.append(f"{path.relative_to(root).as_posix()}:{node.lineno}")
    return names, sorted(unresolved)


def _classify(value: str) -> str:
    """`set`, `empty` or `host` (only the host can give it a value), with nothing set on the host.

    A value with a gap where a variable has no default is `host` too: `${ROOT}/x` becomes the path /x.
    """
    value = BARE.sub(lambda m: m[1] or f"${{{m[2]}}}", value)
    gaps = 0

    def default(match: re.Match[str]) -> str:
        nonlocal gaps
        text = {"-": match[3], ":-": match[3], "?": "required", ":?": "required"}.get(match[2] or "", "")
        gaps += not text
        return text

    resolved, count = value, 1
    while count:
        resolved, count = INNER.subn(default, resolved)
    if resolved.strip() and not gaps:
        return "set"
    return "host" if "$" in value else "empty"


def _environment(raw: Any) -> dict[str, str | None]:
    if isinstance(raw, dict):
        return {str(k): None if v is None else str(v) for k, v in raw.items()}
    pairs = (str(item).partition("=") for item in raw or [])
    return {name: value if sep else None for name, sep, value in pairs}


def _words(value: Any) -> str:
    return " ".join(map(str, value)) if isinstance(value, list) else str(value or "")


def _sources(value: str) -> set[str]:
    """Host variables a compose value is built from."""
    braced = BARE.sub(lambda m: m[1] or f"${{{m[2]}}}", value)
    return set(re.findall(r"(?<!\$)\$\{([A-Za-z_][A-Za-z0-9_]*)", braced))


def load_services(root: Path, compose: Sequence[str]) -> dict[str, dict[str, Any]]:
    """Merge the compose files by service: `{"hft": bool, "run": command line, "env": {name: (state, hosts)}}`.

    A later file replaces `command` and `entrypoint` whole, so their `NAME=value` prefixes go with them.
    """
    bodies: dict[str, dict[str, Any]] = {}
    environments: dict[str, dict[str, str | None]] = {}
    for name in compose:
        path = root / name
        if not path.is_file():
            continue
        document = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for service, body in (document.get("services") or {}).items():
            bodies.setdefault(service, {}).update(body)
            environments.setdefault(service, {}).update(_environment(body.get("environment")))
    services: dict[str, dict[str, Any]] = {}
    for service, body in bodies.items():
        run = " ".join(filter(None, (_words(body.get("entrypoint")), _words(body.get("command")))))
        build = body.get("build")
        context = build.get("context", ".") if isinstance(build, dict) else build
        hft = (
            "hft-platform" in str(body.get("image", ""))
            or "hft_platform" in run
            or bool(RUNS_HFT.search(run))
            or context in (".", "./")
        )
        env: dict[str, tuple[str, set[str]]] = {}
        for var, value in environments[service].items():
            env[var] = ("host", {var}) if value is None else (_classify(value), _sources(value))
        for var, quoted in COMMAND_ASSIGN.findall(run):
            value = quoted.strip("\"'")
            env[var] = (_classify(value), _sources(value))
        services[service] = {"hft": hft, "run": run, "env": env}
    return services


def _entry_findings(service: str, entries: Sequence[str], run: str) -> list[str]:
    """The reads are collected from `entry`, so `entry` has to hold what the command starts."""
    if not run:
        return []
    targets = RUNS_MODULE.findall(run) + [p.removeprefix("./").removeprefix("/app/") for p in RUNS_FILE.findall(run)]
    if RUNS_HFT.search(run):
        targets.append("hft_platform.cli")
    if not targets:
        return [f"{service}: its command runs no module the check can read, so the contract entry is not confirmed"]
    return [
        f"{service}: the command runs {target} and the contract entry does not name it"
        for target in targets
        if not any(target == e or (e.endswith(".*") and target.startswith(e[:-1])) for e in entries)
    ]


def load_contract(root: Path) -> dict[str, Any]:
    data = tomllib.loads((root / CONTRACT).read_text(encoding="utf-8"))
    data.setdefault("variables", {})
    data.setdefault("skip", {})
    for var, levels in data["variables"].items():
        for service, level in levels.items():
            if level not in LEVELS or service not in data["service"]:
                raise ValueError(f"{CONTRACT}: {var} has unknown service or level {service}={level!r}")
    return data


def evaluate(
    root: Path, compose: Sequence[str] = COMPOSE, host_names: set[str] | None = None
) -> tuple[list[str], list[str], dict[str, set[str]]]:
    """Findings, unresolved reads, and the names each contracted service reads."""
    contract = load_contract(root)
    services = load_services(root, compose)
    findings = [
        f"{name}: compose service runs platform code and the contract neither lists nor skips it"
        for name, body in sorted(services.items())
        if body["hft"] and name not in contract["service"] and name not in contract["skip"]
    ]
    reads: dict[str, set[str]] = {}
    unresolved: set[str] = set()
    for service, spec in contract["service"].items():
        reads[service], missing = scan_reads(root, closure(root, spec["entry"]))
        unresolved.update(missing)
        if service not in services:
            findings.append(f"{service}: in the contract and in no compose file")
            continue
        provided = services[service]["env"]
        findings += _entry_findings(service, spec["entry"], services[service]["run"])
        levels = {var: entry[service] for var, entry in contract["variables"].items() if service in entry}
        findings += [f"{service}: {v} is read and not in the contract" for v in sorted(reads[service] - set(levels))]
        findings += [f"{service}: {v} is in the contract and not read" for v in sorted(set(levels) - reads[service])]
        for var, level in sorted(levels.items()):
            state, sources = provided.get(var, ("absent", set()))
            if level == "unclassified":
                findings.append(f"{service}: {var} is unclassified; set required, required-host or optional")
            elif level.startswith("required") and state != "set":
                if level == "required-host" and state == "host":
                    if host_names is not None and not sources & host_names:
                        findings.append(f"{service}: {var} is required and the host list does not set it")
                    continue
                why = {"absent": "not named", "empty": "set to empty", "host": "passed from the host, no default"}
                findings.append(f"{service}: {var} is required and {why[state]} in compose")
    return findings, sorted(unresolved), reads


def update(root: Path) -> None:
    """Rewrite the variables table from the code, keeping levels; a new read becomes `unclassified`."""
    contract = load_contract(root)
    reads = {s: scan_reads(root, closure(root, spec["entry"]))[0] for s, spec in contract["service"].items()}
    text = (root / CONTRACT).read_text(encoding="utf-8")
    lines = [text.split("\n[variables]", 1)[0].rstrip(), "", "[variables]"]
    for var in sorted(set().union(*reads.values())):
        old = contract["variables"].get(var, {})
        cells = ", ".join(f"{s} = {json.dumps(old.get(s, 'unclassified'))}" for s in reads if var in reads[s])
        lines.append(f"{var} = {{ {cells} }}")
    (root / CONTRACT).write_text("\n".join(lines) + "\n", encoding="utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n", 1)[0])
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--compose", action="append", help=f"compose file, repeatable (default: {', '.join(COMPOSE)})")
    parser.add_argument("--host-names", type=Path, help="file of variable names the host sets, one per line, no values")
    parser.add_argument("--update", action="store_true", help="rewrite the variables table from the code")
    args = parser.parse_args(argv)
    try:
        if args.update:
            update(args.root)
        host = None
        if args.host_names:
            host = {line.split("=", 1)[0].strip() for line in args.host_names.read_text(encoding="utf-8").splitlines()}
        findings, unresolved, reads = evaluate(args.root, args.compose or COMPOSE, host)
    except (OSError, ValueError, KeyError, SyntaxError, yaml.YAMLError) as exc:
        print(f"env-contract-check: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    for service, names in reads.items():
        print(f"env-contract-check: {service} reads {len(names)} variables")
    if unresolved:
        print(f"env-contract-check: {len(unresolved)} reads whose name is built at run time (not checked):")
        print("\n".join(f"  {site}" for site in unresolved))
    for finding in findings:
        print(f"FINDING {finding}")
    print(f"env-contract-check: {len(findings)} findings")
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
