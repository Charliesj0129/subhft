#!/usr/bin/env python3
"""HFT Platform discipline enforcement.

Enforces coding standards from CLAUDE.md (The Constitution) via AST analysis.
Usable as pre-commit hook, CI check, or importable module.

Usage:
    # Pre-commit (specific files)
    python scripts/check_discipline.py --files src/hft_platform/risk/engine.py

    # CI (full scan)
    python scripts/check_discipline.py --ci

    # Strict mode (fail on WARNING+)
    python scripts/check_discipline.py --ci --strict

Errors dropped without a trace are every D001, and a D003 in a core module that does not even log. The old
ones are counted per rule and file in SILENT_BASELINE; one more than that blocks as D004. The baseline may only
fall (scripts/ratchet_baselines.toml).
"""

from __future__ import annotations

import argparse
import ast
import json
import sys
from collections import Counter
from dataclasses import dataclass, replace
from enum import IntEnum
from pathlib import Path
from typing import Iterable, Iterator, Mapping, Sequence

# ---------------------------------------------------------------------------
# Severity & Violation model
# ---------------------------------------------------------------------------

class Severity(IntEnum):
    WARNING = 1
    HIGH = 2
    CRITICAL = 3


@dataclass(frozen=True, slots=True)
class Violation:
    file: str
    line: int
    severity: Severity
    rule_id: str
    message: str

    def __str__(self) -> str:
        sev = self.severity.name
        return f"{sev}: [{self.rule_id}] {self.file}:{self.line} — {self.message}"


# ---------------------------------------------------------------------------
# Path classification helpers
# ---------------------------------------------------------------------------

_HOT_PATH_PARTS = frozenset({"risk", "order", "execution"})
_HOT_PATH_FILES = frozenset({"normalizer.py", "lob_engine.py"})
_CORE_SERVICE_PARTS = frozenset({"services", "gateway", "engine", "recorder", "contracts"})

_SRC_ROOT = Path("src/hft_platform")


def _is_test_file(path: Path) -> bool:
    parts = path.parts
    return "tests" in parts or path.name.startswith("test_")


def _is_alpha_or_research(path: Path) -> bool:
    parts = path.parts
    return "alpha" in parts or "research" in parts


def _is_hot_path(path: Path) -> bool:
    parts = set(path.parts)
    if parts & _HOT_PATH_PARTS:
        return True
    if path.name in _HOT_PATH_FILES:
        return True
    # strategy/runner.py
    if "strategy" in parts and path.name == "runner.py":
        return True
    return False


def _is_core_module(path: Path) -> bool:
    """Hot path or core services (bootstrap, gateway, recorder, etc.)."""
    if _is_hot_path(path):
        return True
    parts = set(path.parts)
    return bool(parts & _CORE_SERVICE_PARTS)


def _is_feed_adapter_broker(path: Path) -> bool:
    """True if path is inside feed_adapter/<broker>/."""
    parts = path.parts
    try:
        idx = parts.index("feed_adapter")
        # Must have a sub-package (shioaji/, fubon/, etc.)
        return idx + 1 < len(parts) and parts[idx + 1] not in ("__init__.py",)
    except ValueError:
        return False


def _is_broker_import_allowed(path: Path) -> bool:
    """Broker SDK imports are allowed in feed_adapter/<broker>/, CLI, and config modules."""
    if _is_feed_adapter_broker(path):
        return True
    parts = set(path.parts)
    # CLI and config modules need broker SDK for contract resolution and utilities
    if parts & {"config"}:
        return True
    # cli.py or cli/ subdirectory
    if "cli" in parts or path.stem == "cli" or path.name.startswith("cli"):
        return True
    return False


def _is_contracts_module(path: Path) -> bool:
    return "contracts" in path.parts


def _is_events_module(path: Path) -> bool:
    return path.name == "events.py"


# ---------------------------------------------------------------------------
# AST-based checkers
# ---------------------------------------------------------------------------

def check_silent_except(tree: ast.Module, path: Path) -> list[Violation]:
    """HFT-D001: Silent exception swallowing (except ...: pass).

    CRITICAL in core modules (hot path, services, gateway, recorder, contracts).
    WARNING in peripheral modules (alpha, monitor, backtest, CLI, features).
    """
    if _is_test_file(path):
        return []

    severity = Severity.CRITICAL if _is_core_module(path) else Severity.WARNING
    violations: list[Violation] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.ExceptHandler):
            continue
        # Check if body is just `pass` (or `...`)
        body = node.body
        if len(body) == 1:
            stmt = body[0]
            is_pass = isinstance(stmt, ast.Pass)
            is_ellipsis = (
                isinstance(stmt, ast.Expr)
                and isinstance(stmt.value, ast.Constant)
                and stmt.value.value is ...
            )
            if is_pass or is_ellipsis:
                violations.append(Violation(
                    file=str(path),
                    line=node.lineno,
                    severity=severity,
                    rule_id="HFT-D001",
                    message=(
                        "the error is dropped without a trace, so a failure here looks like success. Log it, count it, or let "
                        "it rise; for one expected error write 'with contextlib.suppress(KeyError):'"
                    ),
                ))
    return violations


def check_pytest_in_sys_modules(tree: ast.Module, path: Path) -> list[Violation]:
    """HFT-D002: Runtime pytest detection pattern in production code."""
    if _is_test_file(path):
        return []

    violations: list[Violation] = []

    for node in ast.walk(tree):
        # Match: "pytest" in sys.modules
        if isinstance(node, ast.Compare) and len(node.ops) == 1:
            if isinstance(node.ops[0], ast.In):
                left = node.left
                right = node.comparators[0] if node.comparators else None
                if (
                    isinstance(left, ast.Constant)
                    and left.value == "pytest"
                    and isinstance(right, ast.Attribute)
                    and isinstance(right.value, ast.Name)
                    and right.value.id == "sys"
                    and right.attr == "modules"
                ):
                    violations.append(Violation(
                        file=str(path),
                        line=node.lineno,
                        severity=Severity.CRITICAL,
                        rule_id="HFT-D002",
                        message=(
                            'production code asks for "pytest" in sys.modules, so tests run other code than production. Pass the '
                            "difference in as an argument, or fake it in the test"
                        ),
                    ))
    return violations


def check_architecture_boundaries(tree: ast.Module, path: Path) -> list[Violation]:
    """HFT-A001/A002/A003: Architecture boundary violations."""
    if _is_test_file(path):
        return []

    violations: list[Violation] = []
    broker_sdks = {"shioaji", "fubon_neo"}

    for node in ast.walk(tree):
        imported_names: list[tuple[str, int]] = []

        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_names.append((alias.name, node.lineno))
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_names.append((node.module, node.lineno))

        for mod_name, lineno in imported_names:
            top_level = mod_name.split(".")[0]

            # A001: Broker SDK imports outside allowed paths
            if top_level in broker_sdks and not _is_broker_import_allowed(path):
                violations.append(Violation(
                    file=str(path),
                    line=lineno,
                    severity=Severity.HIGH,
                    rule_id="HFT-A001",
                    message=(
                        f"'{top_level}' is one broker's package, so this module works with that broker only. Put the call in "
                        "feed_adapter/<broker>/ and reach it through BrokerClientProtocol (feed_adapter/protocol.py)"
                    ),
                ))

            # A002: contracts module importing runtime services
            # (intra-contracts imports like contracts.strategy are allowed)
            if _is_contracts_module(path):
                runtime_pkgs = {"services", "risk", "order", "execution", "recorder"}
                mod_parts = mod_name.split(".")
                # Skip if the import is within contracts package itself
                is_intra_contracts = "contracts" in mod_parts
                if not is_intra_contracts:
                    for part in mod_parts:
                        if part in runtime_pkgs:
                            violations.append(Violation(
                                file=str(path),
                                line=lineno,
                                severity=Severity.HIGH,
                                rule_id="HFT-A002",
                                message=(
                                    f"contracts imports the runtime package '{part}'. Everything imports contracts, so this makes "
                                    "an import cycle. Move the shared type into contracts and import it from there"
                                ),
                            ))
                            break

            # A003: events.py importing strategy or execution
            if _is_events_module(path):
                forbidden = {"strategy", "execution"}
                mod_parts = mod_name.split(".")
                for part in mod_parts:
                    if part in forbidden:
                        violations.append(Violation(
                            file=str(path),
                            line=lineno,
                            severity=Severity.HIGH,
                            rule_id="HFT-A003",
                            message=(
                                f"events.py imports '{part}', which imports events.py: a cycle. Keep the event plain data and do "
                                "the conversion in the module that needs it"
                            ),
                        ))
                        break

    return violations


def check_hot_path_antipatterns(tree: ast.Module, path: Path) -> list[Violation]:
    """HFT-P001/P002/P003: Hot-path anti-patterns."""
    if not _is_hot_path(path) or _is_test_file(path):
        return []

    violations: list[Violation] = []

    for node in ast.walk(tree):
        # P001: datetime.now() or time.time()
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            func = node.func
            if isinstance(func.value, ast.Name):
                if func.value.id == "datetime" and func.attr == "now":
                    violations.append(Violation(
                        file=str(path),
                        line=node.lineno,
                        severity=Severity.HIGH,
                        rule_id="HFT-P001",
                        message=(
                            "datetime.now() has no time zone and allocates on every tick, and replay cannot control it. Use "
                            "timebase.now_ns() (core/timebase.py)"
                        ),
                    ))
                if func.value.id == "time" and func.attr == "time":
                    violations.append(Violation(
                        file=str(path),
                        line=node.lineno,
                        severity=Severity.HIGH,
                        rule_id="HFT-P001",
                        message=(
                            "time.time() is a float that loses nanoseconds, and replay cannot control it. Use timebase.now_ns() "
                            "(core/timebase.py)"
                        ),
                    ))

        # P002: import pandas
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "pandas" or alias.name.startswith("pandas."):
                    violations.append(Violation(
                        file=str(path),
                        line=node.lineno,
                        severity=Severity.HIGH,
                        rule_id="HFT-P002",
                        message=PANDAS_MESSAGE,
                    ))
        if isinstance(node, ast.ImportFrom) and node.module:
            if node.module == "pandas" or node.module.startswith("pandas."):
                violations.append(Violation(
                    file=str(path),
                    line=node.lineno,
                    severity=Severity.HIGH,
                    rule_id="HFT-P002",
                    message=PANDAS_MESSAGE,
                ))

        # P003: requests.get / requests.post
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            func = node.func
            if (
                isinstance(func.value, ast.Name)
                and func.value.id == "requests"
                and func.attr in ("get", "post", "put", "delete", "patch")
            ):
                violations.append(Violation(
                    file=str(path),
                    line=node.lineno,
                    severity=Severity.HIGH,
                    rule_id="HFT-P003",
                    message=(
                        f"requests.{func.attr}() blocks the event loop: no quote, fill or cancel is handled until it returns. Move "
                        "the call off the trading path, or make it async with a timeout"
                    ),
                ))

    return violations


def _handler_has_reraise(handler: ast.ExceptHandler) -> bool:
    """Check if an except handler re-raises somewhere in its body."""
    for node in ast.walk(handler):
        if isinstance(node, ast.Raise):
            return True
    return False


def _handler_has_logging(handler: ast.ExceptHandler) -> bool:
    """Heuristic: handler calls something that looks like logging."""
    log_names = {"log", "logger", "logging", "structlog"}
    log_methods = {"debug", "info", "warning", "error", "critical", "exception", "msg"}
    for node in ast.walk(handler):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            func = node.func
            if func.attr in log_methods:
                if isinstance(func.value, ast.Name) and func.value.id in log_names:
                    return True
                # chained: self.log.error, self._log.warning
                if isinstance(func.value, ast.Attribute):
                    if func.value.attr in log_names or func.value.attr.startswith("_log"):
                        return True
    return False


def check_except_without_reraise(tree: ast.Module, path: Path) -> list[Violation]:
    """HFT-D003: Broad except without re-raise.

    In core modules: CRITICAL if no logging, HIGH if logged but no re-raise.
    In peripheral modules: WARNING regardless (existing tech debt).
    """
    if _is_test_file(path) or _is_alpha_or_research(path):
        return []

    is_core = _is_core_module(path)

    violations: list[Violation] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.ExceptHandler):
            continue

        # Only flag broad catches: `except Exception` or bare `except`
        is_broad = node.type is None  # bare except
        if isinstance(node.type, ast.Name) and node.type.id == "Exception":
            is_broad = True

        if not is_broad:
            continue

        if _handler_has_reraise(node):
            continue

        # Already covered by D001 (pass-only body)
        if len(node.body) == 1 and isinstance(node.body[0], ast.Pass):
            continue

        has_logging = _handler_has_logging(node)

        if is_core:
            severity = Severity.WARNING if has_logging else Severity.CRITICAL
        else:
            severity = Severity.WARNING

        violations.append(Violation(
            file=str(path),
            line=node.lineno,
            severity=severity,
            rule_id="HFT-D003",
            message=(
                "every error ends here, also the ones nobody expected. Name the errors you expect and let the rest rise; if this "
                "is the outermost guard of a loop, log the error so it is seen"
            ),
        ))

    return violations


# ---------------------------------------------------------------------------
# Checker registry
# ---------------------------------------------------------------------------



# Money-related field-name fragments. Matched as exact name, prefix
# ("<pat>_..."), suffix ("..._<pat>"), or interior ("..._<pat>_...").
_MONEY_FIELD_PATTERNS: tuple[str, ...] = (
    "price", "bid", "ask", "mid",
    "balance", "equity", "cash", "capital", "notional",
    "pnl", "profit", "loss",
    "fee", "commission", "tax", "cost",
    "premium",
)

# Domains where money values must be scaled-int (Law 4).
_MONEY_DOMAIN_PARTS = frozenset({"contracts", "order", "execution", "risk"})

# Files exempt from HFT-P004. Scenario / what-if simulation code legitimately
# uses float for synthetic inputs (e.g., underlying_price sweeps in stress
# tests). Live trading paths in those domains remain enforced.
_HFT_P004_EXEMPT_FILES = frozenset({"stress_test.py"})


# Suffixes marking a dimensionless quantity. Law 4 governs money *magnitudes*;
# a ratio or percentage of two money values carries no currency unit, so it has
# no scaled-int representation to demand (e.g. cost_sensitivity_ratio =
# signal_magnitude / min_profitable_spread).
_DIMENSIONLESS_SUFFIXES: tuple[str, ...] = ("_ratio", "_pct")


def _is_money_field_name(name: str) -> bool:
    lower = name.lower()
    if lower.endswith(_DIMENSIONLESS_SUFFIXES):
        return False
    for pattern in _MONEY_FIELD_PATTERNS:
        if (
            lower == pattern
            or lower.endswith("_" + pattern)
            or lower.startswith(pattern + "_")
            or "_" + pattern + "_" in lower
        ):
            return True
    return False


def _is_float_annotation(annotation: ast.expr | None) -> bool:
    """True if annotation resolves to bare `float`, `Optional[float]`, or `float | None`."""
    if annotation is None:
        return False
    if isinstance(annotation, ast.Name) and annotation.id == "float":
        return True
    if isinstance(annotation, ast.Subscript):
        return _is_float_annotation(annotation.slice)
    if isinstance(annotation, ast.BinOp) and isinstance(annotation.op, ast.BitOr):
        return _is_float_annotation(annotation.left) or _is_float_annotation(annotation.right)
    if isinstance(annotation, ast.Tuple):
        return any(_is_float_annotation(e) for e in annotation.elts)
    return False


def check_no_float_money(tree: ast.Module, path: Path) -> list[Violation]:
    """HFT-P004: float annotation on money-related field in price-precision domains.

    Enforces CLAUDE.md Law 4 (Precision): never use float for prices, balances,
    fees, P&L, or notionals. Use scaled int (x10000).

    Scope: contracts/, order/, execution/, risk/ (excluding stress_test.py).
    """
    if _is_test_file(path):
        return []
    if path.name in _HFT_P004_EXEMPT_FILES:
        return []
    parts = set(path.parts)
    if not (parts & _MONEY_DOMAIN_PARTS):
        return []

    violations: list[Violation] = []

    for node in ast.walk(tree):
        # Annotated assignment / class attr:  price: float = 0.0
        if isinstance(node, ast.AnnAssign):
            target = node.target
            name: str | None = None
            if isinstance(target, ast.Name):
                name = target.id
            elif isinstance(target, ast.Attribute):
                name = target.attr
            if name and _is_money_field_name(name) and _is_float_annotation(node.annotation):
                violations.append(Violation(
                    file=str(path),
                    line=node.lineno,
                    severity=Severity.HIGH,
                    rule_id="HFT-P004",
                    message=(
                        f"'{name}: float' holds money as a float, and floats do not add up exactly. Use int scaled x10000 and "
                        "convert at the boundary with core/pricing.py"
                    ),
                ))

        # Function parameter annotations:  def buy(price: float, ...)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            arg_groups = (node.args.args, node.args.posonlyargs, node.args.kwonlyargs)
            for group in arg_groups:
                for arg in group:
                    if (
                        arg.arg
                        and _is_money_field_name(arg.arg)
                        and _is_float_annotation(arg.annotation)
                    ):
                        violations.append(Violation(
                            file=str(path),
                            line=arg.lineno,
                            severity=Severity.HIGH,
                            rule_id="HFT-P004",
                            message=(
                                f"parameter '{arg.arg}: float' takes money as a float, and floats do not add up exactly. Use int "
                                "scaled x10000 and convert at the boundary with core/pricing.py"
                            ),
                        ))

    return violations


def check_file_size(tree: ast.Module, path: Path) -> list[Violation]:
    """HFT-S001: File size enforcement (800 line warning, 1500 line critical).

    Excludes __init__.py and __main__.py.
    """
    if path.name in ("__init__.py", "__main__.py"):
        return []
    if not str(path).startswith(str(_SRC_ROOT)):
        return []

    try:
        line_count = sum(1 for _ in path.open(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return []

    if line_count > 1500:
        return [Violation(
            file=str(path),
            line=1,
            severity=Severity.CRITICAL,
            rule_id="HFT-S001",
            message=f"{line_count} lines, more than 1500: too long to read before a change. Move one responsibility to its own module",
        )]
    if line_count > 800:
        return [Violation(
            file=str(path),
            line=1,
            severity=Severity.WARNING,
            rule_id="HFT-S001",
            message=f"{line_count} lines, more than 800. Put new code in its own module instead of adding to this one",
        )]
    return []

PANDAS_MESSAGE = (
    "importing pandas takes about 0.4 s and its frames are slow per tick. Use numpy arrays or plain ints here; pandas "
    "belongs in research and reports"
)
_BROKER_SDKS = ("shioaji", "fubon_neo")


def check_broker_sdk_imports(tree: ast.Module, path: Path) -> list[Violation]:
    """HFT-A004: broker SDK imported outside feed_adapter/ (platform code uses BrokerProtocol)."""
    if "feed_adapter" in path.parts or _is_test_file(path) or "hft_platform" not in path.parts:
        return []
    violations: list[Violation] = []
    for node in ast.walk(tree):
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names = [node.module]
        for name in names:
            if name.split(".", 1)[0] in _BROKER_SDKS:
                violations.append(Violation(
                    file=str(path),
                    line=node.lineno,
                    severity=Severity.HIGH,
                    rule_id="HFT-A004",
                    message=(
                        f"broker SDK '{name}' imported outside feed_adapter/, so this module works with that broker only. Reach "
                        "it through BrokerClientProtocol (feed_adapter/protocol.py)"
                    ),
                ))
    return violations


def check_hot_path_decimal(tree: ast.Module, path: Path) -> list[Violation]:
    """HFT-P005: Decimal constructed on the hot path (Law 4: scaled int, not Decimal).

    Annotations and isinstance checks are allowed; building a Decimal is the
    per-tick allocation and slow arithmetic the law forbids.
    """
    if not _is_hot_path(path) or _is_test_file(path):
        return []
    violations: list[Violation] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        is_decimal = (isinstance(f, ast.Name) and f.id == "Decimal") or (
            isinstance(f, ast.Attribute) and f.attr == "Decimal" and isinstance(f.value, ast.Name)
            and f.value.id == "decimal"
        )
        if is_decimal:
            violations.append(Violation(
                file=str(path),
                line=node.lineno,
                severity=Severity.HIGH,
                rule_id="HFT-P005",
                message=(
                    "Decimal allocates and is slow on every tick. Use int scaled x10000 here and convert at the boundary with "
                    "core/pricing.py"
                ),
            ))
    return violations


_PROMETHEUS_MODULES = frozenset({"prometheus_client", "prometheus_client.metrics", "prometheus_client.core"})
_PROMETHEUS_COLLECTORS = frozenset({"Counter", "Gauge", "Histogram", "Summary", "Info", "Enum"})
_PROMETHEUS_ORIGINS = frozenset(f"{mod}.{name}" for mod in _PROMETHEUS_MODULES for name in _PROMETHEUS_COLLECTORS)


class _ImportTimeCollectorFinder(ast.NodeVisitor):
    """Collect Prometheus collector constructions that run when a module is imported.

    Walks in source order, tracking what each name was imported from, so
    ``collections.Counter`` is told apart from ``prometheus_client.Counter`` by
    import origin and not by spelling. Function and lambda bodies are not entered
    (they run on call, after ``MetricsRegistry`` exists); their decorators and
    default values are, because those run at definition time. Class bodies, which
    run at import, are entered.
    """

    def __init__(self) -> None:
        self.origins: dict[str, str] = {}
        self.found: list[tuple[int, str]] = []

    def _origin(self, node: ast.expr) -> str | None:
        if isinstance(node, ast.Name):
            return self.origins.get(node.id)
        if isinstance(node, ast.Attribute):
            base = self._origin(node.value)
            return None if base is None else f"{base}.{node.attr}"
        return None

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            if alias.asname:
                self.origins[alias.asname] = alias.name
            else:
                top = alias.name.split(".", 1)[0]
                self.origins[top] = top

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        module = "." * node.level + (node.module or "")
        for alias in node.names:
            if alias.name == "*":
                if module in _PROMETHEUS_MODULES:
                    for collector in _PROMETHEUS_COLLECTORS:
                        self.origins[collector] = f"{module}.{collector}"
                continue
            self.origins[alias.asname or alias.name] = f"{module}.{alias.name}"

    def visit_Assign(self, node: ast.Assign) -> None:
        self.visit(node.value)
        origin = self._origin(node.value)
        if origin is None:
            return
        for target in node.targets:
            if isinstance(target, ast.Name):
                self.origins[target.id] = origin

    def visit_Call(self, node: ast.Call) -> None:
        origin = self._origin(node.func)
        if origin in _PROMETHEUS_ORIGINS:
            self.found.append((node.lineno, origin.rsplit(".", 1)[1]))
        self.generic_visit(node)

    def _visit_definition_time_parts(self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda) -> None:
        if not isinstance(node, ast.Lambda):
            for decorator in node.decorator_list:
                self.visit(decorator)
        for default in node.args.defaults:
            self.visit(default)
        for kw_default in node.args.kw_defaults:
            if kw_default is not None:
                self.visit(kw_default)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_definition_time_parts(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_definition_time_parts(node)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        self._visit_definition_time_parts(node)


def check_module_level_metrics(tree: ast.Module, path: Path) -> list[Violation]:
    """HFT-O001: Prometheus collector constructed at import time under src/hft_platform.

    ``MetricsRegistry.__init__`` unregisters every non-default collector from the
    default registry. A Counter/Gauge built at module level (or in a class body) in
    a module imported before that registry exists keeps counting in-process but is
    never exported, so every alert over it reads an empty series. Declare the
    collector in ``MetricsRegistry._init_collectors`` and use
    ``MetricsRegistry.get().<name>`` at the call site. Constructing one inside a
    function or method body is allowed.
    """
    if "hft_platform" not in path.parts or _is_test_file(path):
        return []
    finder = _ImportTimeCollectorFinder()
    finder.visit(tree)
    return [
        Violation(
            file=str(path),
            line=lineno,
            severity=Severity.HIGH,
            rule_id="HFT-O001",
            message=(
                f"module-level Prometheus {collector}(...) is unregistered by MetricsRegistry and never exported; "
                "declare it in MetricsRegistry._init_collectors and use MetricsRegistry.get().<name>"
            ),
        )
        for lineno, collector in finder.found
    ]


_BROAD_EXCEPTION_NAMES = frozenset({"Exception", "BaseException"})
_TRY_NODES = tuple(t for t in (ast.Try, getattr(ast, "TryStar", None)) if t is not None)
_FUNCTION_NODES = (ast.FunctionDef, ast.AsyncFunctionDef)
_SCOPE_NODES = (*_FUNCTION_NODES, ast.ClassDef)

_INERT_CALL_NAMES = frozenset(
    {
        "sleep", "wait", "wait_for", "is_set", "clear", "get", "get_nowait", "popleft",
        "monotonic", "monotonic_ns", "perf_counter", "time", "time_ns",
        "debug", "info", "warning", "warn", "error", "exception", "critical",
        "len", "range", "min", "max", "abs", "isinstance", "bool",
    }
)

_LOG_SIGNAL_NAMES = frozenset({"warning", "warn", "error", "exception", "critical", "fatal"})
_METRIC_SIGNAL_NAMES = frozenset({"inc", "observe"})
_SIGNAL_NAME_PARTS = ("error", "fail", "alert", "halt", "disarm", "latch", "stall", "notify")
_BEST_EFFORT_METRIC_NAMES = frozenset({"inc", "dec", "set", "observe", "labels", "hasattr", "getattr", "qsize"})
_PACING_NAME_PARTS = ("sleep", "wait", "backoff")
_PACING_BLOCKING_NAMES = frozenset({"join", "acquire", "recv", "accept", "select", "poll"})

_HFT_T001_EXEMPT: dict[tuple[str, str], str] = {
    ("hft_platform/feed_adapter/shioaji/quote_runtime.py", "QuoteRuntime.start_quote_watchdog._watch"): (
        "Bounded, deliberate shutdown: the handler counts errors with a decay and re-raises only after "
        "_WATCHDOG_MAX_CONSECUTIVE_ERRORS of them inside the decay window; the finally then clears "
        "_quote_watchdog_running and the shioaji_thread_alive{thread=quote_watchdog} gauge, which the "
        "ShioajiWatchdogThreadDown alert reads. An isolated error does not end the thread."
    ),
    ("hft_platform/services/loop_watchdog.py", "LoopStallWatchdog._run"): (
        "Deliberate fail-closed exit: if check_once() itself raises, the handler dispatches on_stall (the "
        "production default hard-exits the process so the restart policy recovers the engine) and returns. A "
        "watchdog that can no longer observe the event loop must not keep running silently."
    ),
    ("hft_platform/services/_md_sharded.py", "ShardedMDPipeline._run_worker"): (
        "A worker crash is the designed outcome: the BaseException handler _worker_crashed() records it, stops "
        "admission (_admitting = False) and reports to the event loop through on_crash, whose handler "
        "(_md_shard_on_crash) logs md_worker_crash_fail_closed, triggers a StormGuard HALT and fails the crash "
        "future. A worker that kept running after an error would hide that."
    ),
    ("hft_platform/feed_adapter/shioaji/quote_runtime.py", "QuoteRuntime.start_callback_retry._retry_loop"): (
        "A retry loop that ends on an error by design: the finally clears _callbacks_retrying and the "
        "callback_retry liveness gauge on any exit, so a dead thread cannot read alive, and the next "
        "_ensure_callbacks call (session refresh, reconnect and the quote watchdog all make it) starts a new "
        "one while callbacks are unregistered."
    ),
    ("hft_platform/feed_adapter/shioaji/quote_runtime.py", "QuoteRuntime.start_event_callback_retry._retry_loop"): (
        "A retry loop that ends on an error by design: the finally clears _event_callback_retrying and the "
        "event_callback_retry liveness gauge on any exit, so a dead thread cannot read alive, and the next "
        "_ensure_callbacks call (session refresh, reconnect and the quote watchdog all make it) starts a new "
        "one while the event callback is unregistered."
    ),
    ("hft_platform/services/bootstrap.py", "SystemBootstrapper._start_lease_refresh_thread._refresh_loop"): (
        "The Redis work sits inside a try/except Exception that logs, counts a lease-refresh error and keeps "
        "looping; the only call outside it is float(interval_s) on an int the thread computed, which the rule "
        "cannot tell from risky work. The return inside the try is the lease-lost halt, taken after "
        "on_lease_lost has run. services/ is outside the scope of this change."
    ),
    ("hft_platform/monitor/_redis_publish.py", "MonitorLivePublisher._run"): (
        "The publish path is guarded; the only call outside a guard is _maybe_heartbeat() in the queue.Empty "
        "branch, which reads one monotonic clock and catches its own errors. Residual: the publish handler's "
        "self._client.close() is unguarded. monitor/ is outside the scope of this change."
    ),
    ("hft_platform/hotpath/control.py", "RiskPublisher.start.run"): (
        "The loop's only work is self.publish(), whose whole body sits inside a try/except Exception under "
        "self._lock that counts the error, zeroes K_DL_OPEN_OK (the daily-loss open flag, fail closed) and "
        "logs, so a failing cycle does not end the loop; the rule does not follow the call into publish() and "
        "sees an unguarded call. Not covered: the handler's own statements (the error counter, the control "
        "array write, logger.exception) are outside the try, so a failure of logging itself would escape "
        "publish() and end this thread. A dead publisher stops the K_PUBLISH_MONO heartbeat, and a stale "
        "heartbeat sends every new intent to the Python RiskEngine (risk.S_STALE_CONTROL), so that failure "
        "falls back to the slow path; but nothing restarts the thread and no liveness gauge reads it. "
        "hotpath/ is the risk lane and outside the scope of this change."
    ),
    ("hft_platform/recorder/wal.py", "WALBatchWriter._flush_timer_loop"): (
        "Guarded, with one residual gap left open. The buffer swap under self._lock does no I/O (attribute "
        "reads, arithmetic, monotonic clock reads, and getattr with a default on attributes __init__ sets "
        "before the thread starts; the rule counts getattr as work), and the write, latency record, metrics "
        "and success bookkeeping sit inside a try/except Exception that merges the rows back and keeps "
        "looping. KNOWN FOLLOW-UP, not fixed: the except handler itself is not guarded. The row count, the "
        "merge-back under the lock (_preserve_retry_order, list concatenation; MemoryError is an Exception) "
        "and logger.critical/error can raise out of the handler and end the thread with _timer_running still "
        "True, rows already taken from the buffer possibly not merged back, no liveness gauge or alert for "
        "wal-batch-timer, and nothing that restarts it. Time-based flushing would stop; the flush the add "
        "path triggers at the batch row threshold and stop() would still write. Follow-up: guard the handler's "
        "bookkeeping and expose a liveness gauge. recorder/wal.py is the durability path and outside the "
        "scope of this change."
    ),
    ("hft_platform/hotpath/journal.py", "HotpathJournal._run"): (
        "Deliberate fail-closed exit: the try surrounds the loop on purpose. Any error out of the drain or the "
        "full-state update ends the drainer, and the handler first latches J_FULL=1 under the journal lock "
        "(so append() refuses every new record with JournalFullError and the kernel rejects NEW orders with "
        "R_JOURNAL_FULL), "
        "publishes the full flag, sets the circuit_breaker_state{component=hotpath_journal} gauge, and stores "
        "the exception in drainer_error in a finally. Retrying a failing drainer would let a journal that "
        "cannot drain look healthy while records pile up; a dead drainer must stay a refusal until restart."
    ),
    ("hft_platform/order/broker_worker.py", "_worker_main"): (
        "A worker lost to a call is the designed outcome, and it is not silent: core.execute() catches "
        "BaseException around call.run(), counts worker_deaths, logs broker_worker_died at critical and "
        "delivers BrokerWorkerDied to the waiter through the call's reject callback, so the order is "
        "rejected and never left pending; it returns False and the worker ends. The finally runs "
        "core.thread_lost(), which decrements threads_alive, and submit() starts a replacement "
        "while threads_alive is below the admitted calls. A worker that kept running after the SDK "
        "call escaped would reuse a thread in an unknown state."
    ),
    ("hft_platform/order/command_consumer.py", "CommandConsumer._run"): (
        "KNOWN GAP, not fixed: the handler counts loop_errors, logs the exception and continues at once, with no "
        "wait, so a step() that raises on every poll (a failing take_checked, say) spins the order-command "
        "thread and floods the log, though the failure is visible. Left as it is because the retry timing of "
        "the order path is the owner's call: a wait there delays every command queued behind a failing one, "
        "safety cancels included. Follow-up: a bounded backoff after N consecutive errors. order/ is outside "
        "the scope of this change."
    ),
    ("hft_platform/feed_adapter/shioaji/quote_runtime.py", "QuoteRuntime.start_sub_retry_thread._retry_loop"): (
        "KNOWN GAP, not fixed: the retry pass has no guard, so an error out of it (subscribe, queue drain) ends "
        "the thread with _sub_retry_running and the sub_retry gauge still set, and start_sub_retry_thread then "
        "refuses to start another; no alert reads that gauge. Not trivially safe to wrap: the pass pops a symbol "
        "before it subscribes, and the exit path clears the flag under _sub_retry_lock to avoid a lost wake-up, "
        "so a plain finally would race a new worker. Follow-up: guard the pass and re-append the popped symbol."
    ),
}


def _is_broad_exception_type(node: ast.expr | None) -> bool:
    """True for Exception or BaseException (also as builtins.X), a tuple that holds one, and a bare "except:" (None)."""
    if node is None:
        return True
    if isinstance(node, ast.Name):
        return node.id in _BROAD_EXCEPTION_NAMES
    if isinstance(node, ast.Attribute):
        return (
            node.attr in _BROAD_EXCEPTION_NAMES
            and isinstance(node.value, ast.Name)
            and node.value.id == "builtins"
        )
    if isinstance(node, ast.Tuple):
        return any(_is_broad_exception_type(e) for e in node.elts)
    return False


def _walk_scope(stmts: list[ast.stmt]) -> Iterator[ast.AST]:
    """Every node under stmts without entering a nested function, lambda or class."""
    stack: list[ast.AST] = list(stmts)
    while stack:
        node = stack.pop()
        yield node
        for child in ast.iter_child_nodes(node):
            if not isinstance(child, (*_SCOPE_NODES, ast.Lambda)):
                stack.append(child)


def _leaves_on_every_path(stmts: list[ast.stmt], breaks_leave: bool) -> bool:
    """True if every path through stmts ends in return, raise or (when it leaves our loop) break."""
    for stmt in stmts:
        if isinstance(stmt, (ast.Return, ast.Raise)):
            return True
        if isinstance(stmt, ast.Break):
            return breaks_leave
        if isinstance(stmt, ast.Continue):
            return False
        if isinstance(stmt, ast.If):
            if _leaves_on_every_path(stmt.body, breaks_leave) and _leaves_on_every_path(stmt.orelse, breaks_leave):
                return True
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            if _leaves_on_every_path(stmt.body, breaks_leave):
                return True
        elif isinstance(stmt, _TRY_NODES):
            if _leaves_on_every_path(stmt.finalbody, breaks_leave):
                return True
            if _leaves_on_every_path([*stmt.body, *stmt.orelse], breaks_leave) and all(
                _leaves_on_every_path(handler.body, breaks_leave) for handler in stmt.handlers
            ):
                return True
    return False


def _handler_keeps_looping(handler: ast.ExceptHandler, breaks_leave: bool) -> bool:
    """A broad handler that neither can raise nor leaves the loop on every path."""
    if any(isinstance(node, ast.Raise) for node in _walk_scope(handler.body)):
        return False
    return not _leaves_on_every_path(handler.body, breaks_leave)


def _call_name(call: ast.Call) -> str:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id
    return func.attr if isinstance(func, ast.Attribute) else ""


def _handler_signals_failure(handler: ast.ExceptHandler) -> bool:
    """True when the handler makes the failure visible: a warning-or-worse log, a metric increment, an error counter
    bumped, or a call named for the failure (record_error, disarm, latch_fault). pass, continue and debug or info
    logs alone hide a failure that repeats."""
    for node in _walk_scope(handler.body):
        if isinstance(node, ast.AugAssign):
            target = node.target
            name = target.attr if isinstance(target, ast.Attribute) else getattr(target, "id", "")
            if any(part in name.lower() for part in ("err", "fail", "drop")):
                return True
        if isinstance(node, ast.Call):
            name = _call_name(node)
            lowered = name.lower()
            if name in _LOG_SIGNAL_NAMES or name in _METRIC_SIGNAL_NAMES:
                return True
            if any(part in lowered for part in _SIGNAL_NAME_PARTS):
                return True
    return False


def _is_guard(stmt: ast.stmt, breaks_leave: bool, require_signal: bool = True) -> bool:
    """A try whose first broad handler absorbs an Exception, lets the loop run on and (require_signal) says so."""
    if not isinstance(stmt, _TRY_NODES):
        return False
    broad = next((h for h in stmt.handlers if _is_broad_exception_type(h.type)), None)
    if broad is None or not _handler_keeps_looping(broad, breaks_leave):
        return False
    return not require_signal or _handler_signals_failure(broad) or _is_best_effort_metric_write(stmt)


def _is_best_effort_metric_write(stmt: ast.stmt) -> bool:
    """True for a try whose body only reads and writes metrics: a lost gauge write is not a hidden failure."""
    calls = [node for node in _walk_scope(stmt.body) if isinstance(node, ast.Call)]
    return bool(calls) and all(
        _is_inert_call(call) or _call_name(call) in _BEST_EFFORT_METRIC_NAMES for call in calls
    )


def _is_inert_call(call: ast.Call) -> bool:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id in _INERT_CALL_NAMES
    return isinstance(func, ast.Attribute) and func.attr in _INERT_CALL_NAMES


def _statement_calls(stmt: ast.stmt) -> Iterator[ast.Call]:
    """Calls in the statement's own expressions: an if's test, a with's items, an assignment's value.

    The statements nested in its body, else, finally, handlers and cases are separate statements.
    """
    for name, value in ast.iter_fields(stmt):
        if name in {"body", "orelse", "finalbody", "handlers", "cases"}:
            continue
        for item in value if isinstance(value, list) else [value]:
            if isinstance(item, ast.AST) and not isinstance(item, ast.stmt):
                yield from (node for node in ast.walk(item) if isinstance(node, ast.Call))


def _has_exposed_work(stmts: list[ast.stmt], breaks_leave: bool, require_signal: bool = True) -> bool:
    """True if a call that is work runs outside every guard in stmts (see check_thread_loop_guard).

    A guard covers its try body only; its else and finally run outside the handlers' reach and are examined.
    Inside a nested for or while a break leaves only that loop, so breaks_leave is False below it.
    """
    for stmt in stmts:
        if isinstance(stmt, _SCOPE_NODES):
            continue
        if _is_guard(stmt, breaks_leave, require_signal):
            orelse_exposed = _has_exposed_work(stmt.orelse, breaks_leave, require_signal)
            if orelse_exposed or _has_exposed_work(stmt.finalbody, breaks_leave, require_signal):
                return True
            continue
        if any(not _is_inert_call(call) for call in _statement_calls(stmt)):
            return True
        inner_breaks_leave = False if isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)) else breaks_leave
        if any(_has_exposed_work(child, inner_breaks_leave, require_signal) for child in _child_statement_lists(stmt)):
            return True
    return False


def _child_statement_lists(stmt: ast.stmt) -> list[list[ast.stmt]]:
    """The statement lists directly nested in a compound statement."""
    lists: list[list[ast.stmt]] = []
    for field in ("body", "orelse", "finalbody"):
        value = getattr(stmt, field, None)
        if isinstance(value, list) and value and isinstance(value[0], ast.stmt):
            lists.append(value)
    for handler in getattr(stmt, "handlers", None) or []:
        lists.append(handler.body)
    for case in getattr(stmt, "cases", None) or []:
        lists.append(case.body)
    return lists


def _unguarded_while_loops(func: ast.FunctionDef | ast.AsyncFunctionDef, require_signal: bool = True) -> list[ast.While]:
    """The while loops of a thread target whose work is not covered by a guard inside the loop.

    Only a guard inside a while body keeps the thread alive past an error in its try body, so a guard that
    surrounds the loop covers nothing in it.
    """
    found: list[ast.While] = []

    def visit(stmts: list[ast.stmt], in_while: bool, nearest_is_while: bool, covered: bool) -> None:
        for stmt in stmts:
            if isinstance(stmt, _SCOPE_NODES):
                continue
            if isinstance(stmt, ast.While):
                if not covered and _has_exposed_work(stmt.body, True, require_signal):
                    found.append(stmt)
                visit(stmt.body, True, True, covered)
                visit(stmt.orelse, in_while, nearest_is_while, covered)
                continue
            if _is_guard(stmt, nearest_is_while, require_signal):
                visit(stmt.body, in_while, nearest_is_while, covered or in_while)
                for handler in stmt.handlers:
                    visit(handler.body, in_while, nearest_is_while, covered)
                visit(stmt.orelse, in_while, nearest_is_while, covered)
                visit(stmt.finalbody, in_while, nearest_is_while, covered)
                continue
            child_nearest = False if isinstance(stmt, (ast.For, ast.AsyncFor)) else nearest_is_while
            for child in _child_statement_lists(stmt):
                visit(child, in_while, child_nearest, covered)

    visit(func.body, False, False, False)
    return found


def _is_pacing_call(call: ast.Call) -> bool:
    """A sleep, an Event or Condition wait, or a blocking fetch: the call that bounds how often a loop retries."""
    name = _call_name(call)
    if any(part in name.lower() for part in _PACING_NAME_PARTS) or name in _PACING_BLOCKING_NAMES:
        return True
    return name == "get" and (not call.args or any(kw.arg in {"timeout", "block"} for kw in call.keywords))


def _has_pacing_call(roots: Iterable[ast.AST]) -> bool:
    return any(isinstance(node, ast.Call) and _is_pacing_call(node) for root in roots for node in ast.walk(root))


def _continues_the_loop(stmts: list[ast.stmt]) -> bool:
    """True when stmts hold a continue for the enclosing loop (one inside a nested loop belongs to that loop)."""
    stack: list[ast.AST] = list(stmts)
    while stack:
        node = stack.pop()
        if isinstance(node, ast.Continue):
            return True
        if not isinstance(node, (*_SCOPE_NODES, ast.Lambda, ast.For, ast.AsyncFor, ast.While)):
            stack.extend(ast.iter_child_nodes(node))
    return False


def _guards_of_loop(loop: ast.While) -> list[ast.stmt]:
    """The guards whose handler hands control back to this loop: every guard not inside a nested while."""
    guards: list[ast.stmt] = []
    stack: list[ast.stmt] = list(loop.body)
    while stack:
        stmt = stack.pop()
        if isinstance(stmt, (*_SCOPE_NODES, ast.While)):
            continue
        if _is_guard(stmt, True):
            guards.append(stmt)
        for child in _child_statement_lists(stmt):
            stack.extend(child)
    return guards


def _nodes_outside(root: ast.AST, skipped: list[ast.stmt]) -> Iterator[ast.AST]:
    skipped_ids = {id(node) for node in skipped}
    stack: list[ast.AST] = [root]
    while stack:
        node = stack.pop()
        if id(node) in skipped_ids:
            continue
        yield node
        stack.extend(ast.iter_child_nodes(node))


def _guard_retry_is_paced(loop: ast.While, guard: ast.stmt) -> bool:
    """True when something on the path from the guard's handler back to its try body waits.

    That path runs the handler, then the rest of the loop body (skipped when the handler continues), the loop
    condition, and the loop body before the guard. A wait inside the try body counts only as its first
    statement: a later one may never be reached.
    """
    broad = next(h for h in guard.handlers if _is_broad_exception_type(h.type))
    if _has_pacing_call([loop.test, guard.body[0], *broad.body, *guard.finalbody]):
        return True
    top_index = next(i for i, stmt in enumerate(loop.body) if any(node is guard for node in ast.walk(stmt)))
    top = loop.body[top_index]
    if _has_pacing_call(loop.body[:top_index]):
        return True
    if top is not guard and any(
        isinstance(node, ast.Call) and _is_pacing_call(node) for node in _nodes_outside(top, guard.body)
    ):
        return True
    return not _continues_the_loop(broad.body) and _has_pacing_call(loop.body[top_index + 1 :])


def _outermost_while_loops(stmts: list[ast.stmt]) -> Iterator[ast.While]:
    for stmt in stmts:
        if isinstance(stmt, _SCOPE_NODES):
            continue
        if isinstance(stmt, ast.While):
            yield stmt
            continue
        for child in _child_statement_lists(stmt):
            yield from _outermost_while_loops(child)


def _unpaced_while_loops(func: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.While]:
    """Outermost while loops with a guard whose retry path has no wait: a failure that repeats spins the thread.

    A loop nested in another while is not examined: it drains work and leaves, or the outer loop paces it.
    """
    loops = list(_outermost_while_loops(func.body))
    return [
        loop for loop in loops if any(not _guard_retry_is_paced(loop, guard) for guard in _guards_of_loop(loop))
    ]


REASON_EXPOSED = "exposed"
REASON_SILENT = "silent"
REASON_UNPACED = "unpaced"


def _thread_loop_problems(func: ast.FunctionDef | ast.AsyncFunctionDef) -> list[tuple[ast.While, str]]:
    """Each while loop of a thread target that is unguarded, guarded only by silent handlers, or retries too fast."""
    problems: dict[int, tuple[ast.While, str]] = {}
    for loop in _unguarded_while_loops(func, require_signal=False):
        problems[id(loop)] = (loop, REASON_EXPOSED)
    for loop in _unguarded_while_loops(func):
        problems.setdefault(id(loop), (loop, REASON_SILENT))
    for loop in _unpaced_while_loops(func):
        problems.setdefault(id(loop), (loop, REASON_UNPACED))
    return sorted(problems.values(), key=lambda item: item[0].lineno)


class _ThreadTargetFinder(ast.NodeVisitor):
    """Collect (Thread(...) call, resolved target function, qualified name).

    Tracks which import each name came from, so `threading.Thread`, an aliased
    module and `from threading import Thread` are all recognised while a
    class that merely happens to be called Thread is not.
    """

    def __init__(self) -> None:
        self.thread_names: set[str] = set()
        self.threading_modules: set[str] = set()
        self.partial_names: set[str] = {"partial"}
        self.module: ast.Module | None = None
        self.scopes: list[ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef] = []
        self.qualnames: dict[int, str] = {}
        self.hits: list[tuple[ast.Call, ast.FunctionDef | ast.AsyncFunctionDef]] = []

    def collect_imports(self, tree: ast.Module) -> None:
        self.module = tree
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "threading":
                        self.threading_modules.add(alias.asname or "threading")
            elif isinstance(node, ast.ImportFrom) and node.module == "threading" and node.level == 0:
                for alias in node.names:
                    if alias.name == "Thread":
                        self.thread_names.add(alias.asname or "Thread")

    def _is_thread_constructor(self, func: ast.expr) -> bool:
        if isinstance(func, ast.Name):
            return func.id in self.thread_names
        return (
            isinstance(func, ast.Attribute)
            and func.attr == "Thread"
            and isinstance(func.value, ast.Name)
            and func.value.id in self.threading_modules
        )

    def _is_partial(self, func: ast.expr) -> bool:
        if isinstance(func, ast.Name):
            return func.id in self.partial_names
        return isinstance(func, ast.Attribute) and func.attr == "partial"

    @staticmethod
    def _scope_functions(body: list[ast.stmt]) -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
        """Functions defined directly in one scope (not in nested scopes)."""
        defs: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
        stack: list[ast.stmt] = list(reversed(body))
        while stack:
            stmt = stack.pop()
            if isinstance(stmt, _FUNCTION_NODES):
                defs[stmt.name] = stmt
                continue
            if isinstance(stmt, ast.ClassDef):
                continue
            for stmts in _child_statement_lists(stmt):
                stack.extend(reversed(stmts))
        return defs

    def _resolve(self, target: ast.expr) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
        """The function a Thread target names, or None when it cannot be resolved in this module.

        Follows functools.partial, and a lambda that makes exactly one call (lambda: self._run()) into the
        function it calls. A lambda with parameters may shadow the names it calls through, and one that does
        more than make a single call is not a plain forwarder; neither is followed. Class-body names are not
        visible from the methods, so a bare name is looked up in the enclosing functions and then the module.
        """
        if isinstance(target, ast.Call) and self._is_partial(target.func) and target.args:
            return self._resolve(target.args[0])
        if isinstance(target, ast.Lambda):
            params = target.args
            has_params = params.posonlyargs or params.args or params.vararg or params.kwonlyargs or params.kwarg
            if not has_params and isinstance(target.body, ast.Call):
                return self._resolve(target.body.func)
            return None
        if isinstance(target, ast.Name):
            for scope in reversed(self.scopes):
                if isinstance(scope, ast.ClassDef):
                    continue
                found = self._scope_functions(scope.body).get(target.id)
                if found is not None:
                    return found
            if self.module is not None:
                return self._scope_functions(self.module.body).get(target.id)
            return None
        if (
            isinstance(target, ast.Attribute)
            and isinstance(target.value, ast.Name)
            and target.value.id in {"self", "cls"}
        ):
            for scope in reversed(self.scopes):
                if isinstance(scope, ast.ClassDef):
                    return self._scope_functions(scope.body).get(target.attr)
        return None

    def _enter(self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef, name: str) -> None:
        parent = self.qualnames[id(self.scopes[-1])] if self.scopes else ""
        self.qualnames[id(node)] = f"{parent}.{name}" if parent else name
        self.scopes.append(node)
        self.generic_visit(node)
        self.scopes.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._enter(node, node.name)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._enter(node, node.name)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._enter(node, node.name)

    def visit_Call(self, node: ast.Call) -> None:
        """Record a Thread(...) call whose target resolves; the target is the keyword or Thread(group, target, ...)."""
        if self._is_thread_constructor(node.func):
            target: ast.expr | None = None
            for kw in node.keywords:
                if kw.arg == "target":
                    target = kw.value
            if target is None and len(node.args) >= 2:
                target = node.args[1]
            if target is not None:
                resolved = self._resolve(target)
                if resolved is not None:
                    self.hits.append((node, resolved))
        self.generic_visit(node)


def _src_relative(path: Path) -> str:
    """Path from the hft_platform package down, e.g. hft_platform/feed_adapter/x.py.

    Uses the last "hft_platform" component: the checkout itself may live in a
    directory of that name (~/hft_platform/...), which is not the package.
    """
    parts = path.parts
    for index in range(len(parts) - 1, -1, -1):
        if parts[index] == "hft_platform":
            return "/".join(parts[index:])
    return path.as_posix()


def thread_loop_findings(tree: ast.Module, path: Path) -> list[tuple[str, ast.Call, ast.While, str]]:
    """Every (target qualname, Thread(...) call, while loop, reason) the rule would flag, exemptions not applied.

    A target started from more than one Thread(...) call is reported once per loop.
    """
    if "hft_platform" not in path.parts or _is_test_file(path):
        return []
    finder = _ThreadTargetFinder()
    finder.collect_imports(tree)
    if not (finder.thread_names or finder.threading_modules):
        return []
    finder.visit(tree)

    found: list[tuple[str, ast.Call, ast.While, str]] = []
    seen: set[tuple[int, int]] = set()
    for call, func in finder.hits:
        qualname = finder.qualnames.get(id(func), func.name)
        for loop, reason in _thread_loop_problems(func):
            if (id(func), loop.lineno) in seen:
                continue
            seen.add((id(func), loop.lineno))
            found.append((qualname, call, loop, reason))
    return found


def unguarded_thread_loops(tree: ast.Module, path: Path) -> list[tuple[str, ast.Call, ast.While]]:
    """thread_loop_findings without the reason: (target qualname, Thread(...) call, while loop)."""
    return [(qualname, call, loop) for qualname, call, loop, _reason in thread_loop_findings(tree, path)]


_T001_REASONS = {
    REASON_EXPOSED: (
        "has a while loop whose work is not all inside a try/except Exception, located in the loop, that keeps it "
        "looping (a try around the loop, a handler that breaks, returns or can raise, and work beside the try do "
        "not count); one exception ends the thread while its running flag and liveness gauge keep claiming it "
        "is alive"
    ),
    REASON_SILENT: (
        "has a while loop whose try/except Exception handler hides the failure: it neither logs at warning or "
        "above, nor increments a metric or an error counter, nor calls something named for the failure "
        "(pass, continue and debug or info logs do not count), so a failure that repeats is never seen"
    ),
    REASON_UNPACED: (
        "has a while loop that retries after an error with no wait on the retry path (no sleep, wait or blocking "
        "get in the handler, in the loop condition, before the try, or after it when the handler does not "
        "continue), so a failure that repeats spins the thread and floods the log"
    ),
}


def check_thread_loop_guard(tree: ast.Module, path: Path) -> list[Violation]:
    """HFT-T001: a threading.Thread target's "while" loop is not protected by a broad try/except inside it.

    A background thread that dies on its first exception does so quietly: Python
    prints one traceback through threading.excepthook and the thread is gone. If a
    "running" flag or a liveness gauge was set before the loop, it stays set, so
    the process reports a live thread that does nothing. THESHOW 2026-12-13: the
    shioaji-contract-refresh thread died on shioaji.AuthError out of a logged-out
    api.Contracts read, and "thread_alive" stayed 1 until the process restarted.

    The rule is lexical, on purpose, so it can be read and reasoned about:
      * the thread target must be resolvable in the same module -- a local
        function, a module-level function, or "self.<method>" of the enclosing
        class, also through functools.partial, or through a lambda with no
        parameters whose whole body is one call to such a function
        (lambda: self._run()). Anything else is not examined;
      * every "while" loop in that function must be protected. A loop is protected
        when all the work in its body runs inside a guard: a try located inside the
        loop body whose first broad handler (Exception, BaseException, bare
        "except:") keeps the loop going. "Work" is every call that is not a wait, a
        queue fetch, a log line, a clock read or a trivial builtin
        (_INERT_CALL_NAMES). Where the guard sits does not matter (directly in the
        body, or under an "if" or "with"); that no work sits outside one does:
        a call before or after the try, in a condition, or in the try's
        else/finally is exposed and one error from it ends the thread;
      * a handler keeps the loop going unless it can end the thread: it leaves the
        loop on every path (break, return or raise as the last step of each branch)
        or it can raise at all. A try AROUND the loop (try: while ...: except
        Exception: log) is therefore not protection: the first error is logged and
        the thread is gone, with its running flag still set unless a finally
        clears it. That is the 2026-12-13 symptom;
      * a guard's handler must also make the failure visible: a warning-or-worse
        log, a metric increment (inc, observe), an error counter bumped (a name
        holding err, fail or drop), or a call named for the failure (record_error,
        disarm, latch_fault). pass, continue and debug or info logs hide a failure
        that repeats, so such a try does not count as a guard. The one exception is
        a try whose body only touches metrics (a gauge set, a labelled inc), which is
        best-effort by design;
      * an outermost loop with a guard must also bound its retry rate: a sleep, an
        Event or Condition wait, a blocking get, or a join, acquire, recv, accept,
        select or poll, in the loop condition, before the try, as the try's first
        statement, in the handler, or after the try when the handler does not
        continue (a continue skips it). Otherwise a failure that repeats spins the
        thread and floods the log. A loop nested in another while is not examined;
      * a loop inside a guard is covered by it. A loop outside any guard is
        checked, and reported, on its own;
      * nested functions and classes are separate scopes and are not entered.

    A conditional "raise" in a handler ("give up after N consecutive errors") is a
    deliberate shutdown path at best, and a lexical rule cannot tell deliberate
    from forgotten. It does not count as protection. Such a function is accepted
    only through an _HFT_T001_EXEMPT entry whose reason says what bounds the raise
    and what the finally clears, so the decision is written down where a reviewer
    reads it, and test_discipline_thread_loops.py fails when the entry goes stale.
    A finding is exempt by (path, function) whichever of the three reasons it has:
    exposed work, a handler that hides the failure, or a retry with no wait.

    Known limits (a presence check, not a coverage proof): calls are matched by
    name, so a method called "wait" that does real work counts as a wait; what a
    handler does is not examined, and a guard's else and finally are examined only
    for work (they run outside its try); loop conditions are not examined; "for"
    loops and threading.Thread subclasses ("run" methods) are not examined; a
    target that only calls the loop from another function is followed only through
    the lambda form above. Those need review, not a rule.

    _INERT_CALL_NAMES lists the calls that are not work, matched by name whatever the receiver: a wait or a
    queue fetch that paces the loop, a clock read, a log line, a trivial builtin. A loop may make them
    outside its guard.

    _HFT_T001_EXEMPT maps (path under src/, qualified function name) to a reason. An exemption is a claim a
    reviewer can check; test_discipline_thread_loops.py fails when an entry no longer matches a real hit, so
    the table cannot quietly outlive its code. The entries run from deliberate exits, through exits whose
    finally clears the flag and gauge, to guards the rule cannot see and gaps left open; a gap says so in
    its reason.
    """
    rel = _src_relative(path)
    return [
        Violation(
            file=str(path),
            line=loop.lineno,
            severity=Severity.HIGH,
            rule_id="HFT-T001",
            message=f"thread target '{qualname}' (Thread started at line {call.lineno}) {_T001_REASONS[reason]}",
        )
        for qualname, call, loop, reason in thread_loop_findings(tree, path)
        if (rel, qualname) not in _HFT_T001_EXEMPT
    ]



def check_isdigit(tree: ast.Module, path: Path) -> list[Violation]:
    """HFT-D005: ``str.isdigit()``, which is true for characters ``int()`` cannot read, such as a superscript two."""
    if _is_test_file(path):
        return []
    return [
        Violation(
            file=str(path),
            line=node.lineno,
            severity=Severity.CRITICAL,
            rule_id="HFT-D005",
            message=(
                "isdigit() is true for characters that int() raises on, such as a superscript two, so the check passes "
                "and the conversion crashes. Use isdecimal()"
            ),
        )
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "isdigit"
        and not node.args
    ]


ALL_CHECKS = [
    check_isdigit,
    check_silent_except,
    check_pytest_in_sys_modules,
    check_architecture_boundaries,
    check_hot_path_antipatterns,
    check_no_float_money,
    check_except_without_reraise,
    check_file_size,
    check_broker_sdk_imports,
    check_hot_path_decimal,
    check_module_level_metrics,
    check_thread_loop_guard,
]


# ---------------------------------------------------------------------------
# File scanning
# ---------------------------------------------------------------------------

def check_file(filepath: Path) -> list[Violation]:
    """Run all checks against a single Python file."""
    if filepath.suffix != ".py":
        return []

    try:
        source = filepath.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []

    try:
        tree = ast.parse(source, filename=str(filepath))
    except SyntaxError:
        return []

    violations: list[Violation] = []
    for checker in ALL_CHECKS:
        violations.extend(checker(tree, filepath))

    return violations


def scan_directory(root: Path) -> list[Violation]:
    """Recursively scan a directory for violations."""
    violations: list[Violation] = []
    for py_file in sorted(root.rglob("*.py")):
        violations.extend(check_file(py_file))
    return violations


# ---------------------------------------------------------------------------
# Report & CLI
# ---------------------------------------------------------------------------

_SEVERITY_COLORS = {
    Severity.WARNING: "\033[33m",   # yellow
    Severity.HIGH: "\033[91m",      # red
    Severity.CRITICAL: "\033[1;91m", # bold red
}
_RESET = "\033[0m"


SILENT_BASELINE = Path(__file__).resolve().parent / "silent_except_baseline.json"


def _silent_key(v: Violation) -> str | None:
    if v.rule_id == "HFT-D001" or (v.rule_id == "HFT-D003" and v.severity == Severity.CRITICAL):
        name = v.file.replace("\\", "/")
        start = name.find("src/hft_platform/")
        return f"{v.rule_id} {name[start:]}" if start >= 0 else None
    return None


def silent_counts(violations: Iterable[Violation]) -> dict[str, int]:
    return dict(sorted(Counter(key for v in violations if (key := _silent_key(v))).items()))


def load_silent_baseline(path: Path = SILENT_BASELINE) -> dict[str, int]:
    baseline: dict[str, int] = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    return baseline


def block_new_silent(violations: list[Violation], baseline: Mapping[str, int]) -> list[Violation]:
    """Turn the silent-except findings of a file into HFT-D004 findings when the file has more than its baseline."""
    counts = silent_counts(violations)
    result: list[Violation] = []
    for v in violations:
        key = _silent_key(v)
        allowed = baseline.get(key, 0) if key else 0
        if key and counts[key] > allowed:
            note = f"this file has {counts[key]} of these and may have {allowed}: {v.message}"
            v = replace(v, rule_id="HFT-D004", severity=Severity.HIGH, message=f"({v.rule_id}) {note}")
        result.append(v)
    return result


def _is_blocking(v: Violation, *, strict: bool = False) -> bool:
    """Check if a single violation is blocking."""
    if strict:
        return v.severity >= Severity.WARNING
    return v.rule_id in _BLOCKING_RULES and v.severity >= Severity.HIGH


def print_report(
    violations: list[Violation], *, color: bool = True, strict: bool = False
) -> None:
    """Print a human-readable violation report."""
    if not violations:
        print("All checks passed.")
        return

    sorted_vs = sorted(violations, key=lambda v: (-v.severity, v.file, v.line))
    for v in sorted_vs:
        marker = " [BLOCKING]" if _is_blocking(v, strict=strict) else ""
        if color and sys.stdout.isatty():
            c = _SEVERITY_COLORS.get(v.severity, "")
            print(f"{c}{v}{marker}{_RESET}")
        else:
            print(f"{v}{marker}")

    n_blocking = sum(1 for v in violations if _is_blocking(v, strict=strict))
    n_warnings = len(violations) - n_blocking
    print(f"\n{len(violations)} violations ({n_blocking} blocking, {n_warnings} warnings)")

    if n_blocking > 0:
        print("FAILED: blocking violations found.")
    elif violations:
        print("PASSED (with non-blocking warnings).")
    else:
        print("PASSED: no violations found.")


# Rules that are hard boundaries (fail CI immediately).
# Old D001/D002/D003 findings are reported but do not block; a new silent one becomes D004, which does.
_BLOCKING_RULES = frozenset({
    "HFT-A001", "HFT-A002", "HFT-A003", "HFT-A004",
    "HFT-P001", "HFT-P002", "HFT-P003", "HFT-P004", "HFT-P005",
    "HFT-O001",
    "HFT-T001",
    "HFT-D004",
    "HFT-D005",
})


def should_fail(violations: list[Violation], *, strict: bool = False) -> bool:
    """Determine if the run should exit with failure.

    Default mode: only fail on blocking rules (architecture + performance).
    Strict mode: fail on any WARNING+ violation.
    """
    return any(_is_blocking(v, strict=strict) for v in violations)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="HFT Platform discipline enforcement",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--files",
        nargs="+",
        type=Path,
        help="Check specific files (pre-commit mode)",
    )
    parser.add_argument(
        "--ci",
        action="store_true",
        help="Scan entire src/ directory",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit 1 on WARNING+ (default: only CRITICAL/HIGH)",
    )

    parser.add_argument(
        "--update-silent-baseline",
        action="store_true",
        help="With --ci: lower scripts/silent_except_baseline.json to the current counts (never raises an entry)",
    )

    args = parser.parse_args(argv)

    if not args.files and not args.ci:
        parser.error("Specify --files or --ci")

    violations: list[Violation] = []

    if args.ci:
        src_root = Path("src")
        if not src_root.is_dir():
            print(f"Error: {src_root} not found. Run from project root.", file=sys.stderr)
            return 2
        violations = scan_directory(src_root)
    elif args.files:
        for f in args.files:
            violations.extend(check_file(f))

    baseline = load_silent_baseline()
    if args.ci and args.update_silent_baseline:
        current = silent_counts(violations)
        baseline = {k: min(n, current[k]) for k, n in baseline.items() if k in current}
        SILENT_BASELINE.write_text(json.dumps(baseline, indent=1) + "\n", encoding="utf-8")
    violations = block_new_silent(violations, baseline)

    print_report(violations, strict=args.strict)

    if should_fail(violations, strict=args.strict):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
