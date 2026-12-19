#!/usr/bin/env python3
"""Check the critical business metric inventory (config/monitoring/critical_metrics.yaml).

The inventory is the authoritative list of what must be observable about money-facing behaviour. It is written from
the decisions and failure modes of the platform (orders, rejects, fills, positions, PnL, risk limits, StormGuard,
reconciliation, feed, recorder/WAL, broker sessions, recovery), the alert expressions and the runbooks, and only then
mapped to metric names. This script checks that every inventoried metric

  * is defined (MetricsRegistry, a lazily created collector, or a named external exporter),
  * has a producer: a file in which a mutation of it is traced (scripts/dead_metrics_scan.py), outside the registry's
    own constructor,
  * is exposed on the endpoint a scrape job reads: it is in the exposition of a built registry, and it survives the
    scrape job's metric_relabel_configs (the wal-loader keeps only wal_*, dlq_* and the partial-scrape marker),
  * is consumed: an active alert or recording rule, a dashboard or a runbook reads it, or the inventory says why not,
  * is driven: a named test runs the real code path and the sample changes (proved by --drive), or the inventory
    says why it cannot be driven,

and that the inventory is complete against the sources it is derived from: every series read by an alert of severity
critical is inventoried, every module that builds its own collector is declared (a module-level collector is
unregistered by MetricsRegistry at start-up and never reaches /metrics), and every closed label set that an alert
reads through increase() or rate() is created at 0.

Report mode prints the findings and the coverage; --strict exits 1 on any violation. --drive also runs the named
driver tests under a probe that records every write to a prometheus_client collector and where it was made from.
"""

from __future__ import annotations

import argparse
import ast
import functools
import importlib.util
import json
import os
import re
import subprocess
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import yaml

INVENTORY_RELPATH = Path("config/monitoring/critical_metrics.yaml")
PROMETHEUS_RELPATH = Path("config/monitoring/prometheus.yml")
ALERT_DIR_RELPATH = Path("config/monitoring/alerts")
PROBE_ENV = "CRITICAL_METRICS_PROBE_OUT"
DOMAINS = (
    "orders",
    "risk",
    "fills",
    "positions",
    "stormguard",
    "reconciliation",
    "feed",
    "recorder_wal",
    "broker_sessions",
    "recovery",
    "scrape",
)
REGISTRY_KINDS = ("registry", "lazy", "external")
CONSUMER_KINDS = ("alert", "record", "dashboard", "runbook")
COLLECTOR_CONSTRUCTORS = frozenset({"Counter", "Gauge", "Histogram", "Summary", "Info", "Enum"})
PROMQL_WORDS = frozenset(
    "abs absent absent_over_time and avg avg_over_time bool by clamp_max clamp_min count count_over_time delta group_left "
    "group_right histogram_quantile idelta ignoring increase irate label_join label_replace last_over_time max "
    "max_over_time min min_over_time offset on or predict_linear quantile rate resets round scalar sort sort_desc sqrt "
    "stddev_over_time sum sum_over_time time timestamp topk unless vector without bottomk changes ceil floor deriv "
    "present_over_time inf nan le".split()
)
STRING = re.compile(r'"(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\'')
BRACES = re.compile(r"\{[^}]*\}")
RANGE = re.compile(r"\[[^\]]*\]")
GROUPING = re.compile(r"\b(?:by|without|on|ignoring|group_left|group_right)\s*\([^)]*\)")
IDENT = re.compile(r"(?<![A-Za-z0-9_:])[A-Za-z_][A-Za-z0-9_:]*")


@dataclass(frozen=True, slots=True)
class Violation:
    code: str
    subject: str
    detail: str


@functools.lru_cache(maxsize=4)
def _load_scan(root: Path) -> Any:
    path = root / "scripts" / "dead_metrics_scan.py"
    spec = importlib.util.spec_from_file_location("dead_metrics_scan", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def load_inventory(root: Path) -> dict[str, Any]:
    data = yaml.safe_load((root / INVENTORY_RELPATH).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{INVENTORY_RELPATH} is not a mapping")
    return data


def family_names(name: str, kind: str) -> list[str]:
    """Series names a collector registered as name exposes."""
    if kind == "Counter":
        return [name if name.endswith("_total") else f"{name}_total"]
    if kind == "Histogram":
        return [f"{name}_bucket", f"{name}_sum", f"{name}_count"]
    return [name]


def _collector_name(name: str) -> str:
    return name[: -len("_total")] if name.endswith("_total") else name


def _prometheus_jobs(root: Path) -> dict[str, dict[str, Any]]:
    config = yaml.safe_load((root / PROMETHEUS_RELPATH).read_text(encoding="utf-8")) or {}
    jobs: dict[str, dict[str, Any]] = {}
    for job in config.get("scrape_configs") or []:
        targets = [t for block in job.get("static_configs") or [] for t in block.get("targets") or []]
        keep = [
            re.compile(f"^(?:{rc['regex']})$")
            for rc in job.get("metric_relabel_configs") or []
            if rc.get("action") == "keep" and rc.get("source_labels") == ["__name__"]
        ]
        jobs[job["job_name"]] = {"targets": targets, "keep": keep}
    return jobs


def _passes_job_filter(job: dict[str, Any], series: list[str]) -> bool:
    return not job["keep"] or all(any(rx.match(s) for rx in job["keep"]) for s in series)


def _test_functions(root: Path, relpath: str) -> dict[str, str]:
    """Map 'func' or 'Class::func' to the source text of every function in a test file."""
    path = root / relpath
    if not path.is_file():
        return {}
    source = path.read_text(encoding="utf-8")
    lines = source.splitlines()
    found: dict[str, str] = {}

    def visit(body: list[ast.stmt], prefix: tuple[str, ...]) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                visit(node.body, (*prefix, node.name))
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                found["::".join((*prefix, node.name))] = "\n".join(lines[node.lineno - 1 : node.end_lineno])

    visit(ast.parse(source).body, ())
    return found


def _mentions(text: str, *words: str) -> bool:
    return any(re.search(rf"(?<![A-Za-z0-9_]){re.escape(w)}(?![A-Za-z0-9_])", text) for w in words if w)


def _collector_constructions(root: Path, scan: Any) -> list[tuple[str, int, str, bool]]:
    """(file, line, metric name, at module level) for each prometheus collector built outside metrics.py."""
    found: list[tuple[str, int, str, bool]] = []
    registry_file = (root / scan.METRICS_RELPATH).resolve()
    for path in sorted((root / scan.SRC_RELPATH).rglob("*.py")):
        if path.resolve() == registry_file:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):
            continue
        imported = {
            a.asname or a.name
            for n in ast.walk(tree)
            if isinstance(n, ast.ImportFrom) and (n.module or "").startswith("prometheus_client")
            for a in n.names
            if a.name in COLLECTOR_CONSTRUCTORS
        }
        if not imported:
            continue
        module_level = {
            id(n)
            for stmt in tree.body
            if not isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            for n in ast.walk(stmt)
        }
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if isinstance(node.func, ast.Name) and node.func.id in imported:
                first = node.args[0] if node.args else None
            elif (
                node.args and isinstance(node.args[0], ast.Name) and node.args[0].id in imported and len(node.args) > 1
            ):
                first = node.args[1]
            else:
                continue
            name = first.value if isinstance(first, ast.Constant) and isinstance(first.value, str) else "?"
            found.append((scan._rel(path, root), node.lineno, name, id(node) in module_level))
    return found


def _rule_exprs(root: Path) -> list[tuple[str, str, str, str]]:
    """(kind, name, severity, expr) for each active alert and recording rule under config/monitoring/alerts."""
    rules: list[tuple[str, str, str, str]] = []
    base = root / ALERT_DIR_RELPATH
    for path in sorted(base.glob("*.y*ml")):
        try:
            doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        except yaml.YAMLError:
            continue
        if not isinstance(doc, dict) or not isinstance(doc.get("groups"), list):
            continue
        for group in doc["groups"]:
            for rule in (group or {}).get("rules") or []:
                if not isinstance(rule, dict) or not isinstance(rule.get("expr"), str):
                    continue
                kind = "alert" if "alert" in rule else "record"
                severity = str((rule.get("labels") or {}).get("severity", ""))
                rules.append((kind, str(rule.get("alert") or rule.get("record")), severity, rule["expr"]))
    return rules


def _expr_series(expr: str) -> set[str]:
    """Metric and recorded-series names an expression reads, without labels, ranges, groupings or strings."""
    text = STRING.sub("", expr)
    text = BRACES.sub("", text)
    text = RANGE.sub("", text)
    text = GROUPING.sub("", text)
    return {t for t in IDENT.findall(text) if t not in PROMQL_WORDS}


def _inventory_names(token: str) -> set[str]:
    stems = {token}
    for suffix in ("_bucket", "_sum", "_count", "_created"):
        if token.endswith(suffix):
            stems.add(token[: -len(suffix)])
    return stems | {_collector_name(s) for s in stems}


def _critical_series(rules: list[tuple[str, str, str, str]]) -> dict[str, list[str]]:
    """Series each critical alert reads (one level through the recording rules it names), by series name."""
    recorded = {name: expr for kind, name, _sev, expr in rules if kind == "record"}
    found: dict[str, list[str]] = defaultdict(list)
    for kind, name, severity, expr in rules:
        if kind != "alert" or severity != "critical":
            continue
        for token in _expr_series(expr):
            sources = _expr_series(recorded[token]) if token in recorded else {token}
            for source in sources:
                found[source].append(name)
    return found


def _check_failure_modes(inventory: dict[str, Any]) -> tuple[list[Violation], set[str]]:
    out: list[Violation] = []
    metrics = inventory.get("metrics") or {}
    seen: set[str] = set()
    referenced: set[str] = set()
    for mode in inventory.get("failure_modes") or []:
        ident = str(mode.get("id", ""))
        if not ident or ident in seen:
            out.append(Violation("failure_mode_id", ident or "?", "missing or duplicate id"))
        seen.add(ident)
        if mode.get("domain") not in DOMAINS:
            out.append(Violation("failure_mode_domain", ident, f"domain {mode.get('domain')!r} not in {DOMAINS}"))
        if not str(mode.get("failure", "")).strip():
            out.append(Violation("failure_mode_text", ident, "no failure described"))
        listed, uncovered = mode.get("metrics"), mode.get("uncovered")
        if bool(listed) == bool(uncovered):
            out.append(Violation("failure_mode_mapping", ident, "needs exactly one of metrics or uncovered"))
        for name in listed or []:
            referenced.add(name)
            if name not in metrics:
                out.append(Violation("failure_mode_unknown_metric", ident, f"{name} has no entry under metrics"))
    return out, referenced


def _check_shape(inventory: dict[str, Any]) -> list[Violation]:
    out, referenced = _check_failure_modes(inventory)
    processes = inventory.get("processes") or {}
    for name, entry in (inventory.get("metrics") or {}).items():
        if name not in referenced:
            out.append(Violation("metric_without_failure_mode", name, "no failure mode names it"))
        if entry.get("process") not in processes:
            out.append(Violation("metric_process", name, f"process {entry.get('process')!r} is not declared"))
        if entry.get("registry", "registry") not in REGISTRY_KINDS:
            out.append(Violation("metric_registry", name, f"registry must be one of {REGISTRY_KINDS}"))
        if bool(entry.get("driven_by")) == bool(entry.get("undriven")):
            out.append(Violation("metric_driver", name, "needs exactly one of driven_by or undriven"))
        if not entry.get("consumers") and not entry.get("unconsumed"):
            out.append(Violation("metric_consumer", name, "no consumer and no unconsumed reason"))
        for ref in entry.get("consumers") or []:
            if str(ref).split(":", 1)[0] not in CONSUMER_KINDS:
                out.append(
                    Violation("metric_consumer", name, f"consumer {ref!r} must start with one of {CONSUMER_KINDS}")
                )
    return out


@functools.lru_cache(maxsize=4)
def _registry_facts(
    root: Path, scan: Any
) -> tuple[dict[str, Any], dict[str, list[Any]], list[tuple[str, int, str, bool]]]:
    """Definitions, traced writers and collectors built outside the registry; one scan of src/ per root."""
    defs = scan.parse_definitions(root / scan.METRICS_RELPATH)
    writers = scan.scan_writers(root / scan.SRC_RELPATH, root / scan.METRICS_RELPATH, defs, root)
    return defs, writers, _collector_constructions(root, scan)


def _check_definitions(root: Path, inventory: dict[str, Any], scan: Any) -> tuple[list[Violation], dict[str, Any]]:
    out: list[Violation] = []
    defs, writers, built = _registry_facts(root, scan)
    by_name = {d.name: d for d in defs.values()}
    built_names = {(file, name) for file, _line, name, _module_level in built}
    for entry_name, entry in (inventory.get("metrics") or {}).items():
        kind = entry.get("registry", "registry")
        for producer in entry.get("producers") or []:
            if not (root / producer).is_file():
                out.append(Violation("producer_missing", entry_name, f"{producer} does not exist"))
        if kind == "registry":
            definition = by_name.get(entry_name)
            if definition is None:
                out.append(Violation("metric_not_defined", entry_name, "not defined in MetricsRegistry"))
                continue
            sites = [w for w in writers.get(definition.attr, []) if not w.registry_init]
            if not sites:
                out.append(Violation("no_producer", entry_name, "no mutation traced outside the registry constructor"))
            traced = {w.file for w in sites}
            missing = [p for p in entry.get("producers") or [] if p not in traced]
            if not entry.get("producers") or missing:
                out.append(
                    Violation(
                        "producer_not_traced", entry_name, f"declared {missing or 'none'}; traced {sorted(traced)}"
                    )
                )
        elif kind == "lazy":
            where = entry.get("defined_in", "")
            if (where, entry_name) not in built_names:
                out.append(
                    Violation("lazy_collector_missing", entry_name, f"{where or '?'} builds no collector of that name")
                )
            if not entry.get("expose_with"):
                out.append(
                    Violation("lazy_collector_exposure", entry_name, "expose_with (module:callable) is required")
                )
        elif not str(entry.get("source", "")).strip():
            out.append(Violation("external_source", entry_name, "an external series names its source"))
    return out, {"defs": defs, "by_name": by_name, "writers": writers, "built": built}


def _check_collectors(inventory: dict[str, Any], built: list[tuple[str, int, str, bool]]) -> list[Violation]:
    out: list[Violation] = []
    known = set(inventory.get("metrics") or {}) | set(inventory.get("non_critical_collectors") or [])
    for file, line, name, module_level in built:
        if module_level:
            out.append(
                Violation(
                    "module_level_collector", f"{file}:{line}", f"{name} is built at import and is wiped at start"
                )
            )
        if name not in known:
            out.append(
                Violation(
                    "collector_not_inventoried", f"{file}:{line}", f"{name} is neither inventoried nor non_critical"
                )
            )
    return out


def _check_scrape(root: Path, inventory: dict[str, Any], by_name: dict[str, Any]) -> list[Violation]:
    out: list[Violation] = []
    jobs = _prometheus_jobs(root)
    processes = inventory.get("processes") or {}
    compose = yaml.safe_load((root / "docker-compose.yml").read_text(encoding="utf-8")) or {}
    services = set((compose.get("services") or {}))
    for pname, proc in processes.items():
        if proc.get("builtin"):
            continue
        job = jobs.get(proc.get("job"))
        if job is None:
            out.append(Violation("scrape_job_missing", pname, f"{PROMETHEUS_RELPATH} has no job {proc.get('job')!r}"))
        elif proc.get("target") and proc["target"] not in job["targets"]:
            out.append(Violation("scrape_target", pname, f"job {proc['job']} does not scrape {proc['target']}"))
        if proc.get("compose_service") and proc["compose_service"] not in services:
            out.append(
                Violation("compose_service", pname, f"docker-compose.yml has no service {proc['compose_service']}")
            )
        entry = proc.get("entrypoint")
        if entry and "start_resilient_metrics_server" not in (root / entry).read_text(encoding="utf-8"):
            out.append(Violation("metrics_endpoint", pname, f"{entry} never starts the metrics server"))
    for name, entry in (inventory.get("metrics") or {}).items():
        proc = processes.get(entry.get("process"))
        job = jobs.get((proc or {}).get("job", ""))
        if job is None:
            continue
        definition = by_name.get(name)
        kind = definition.kind if definition is not None else entry.get("kind", "Gauge")
        series = family_names(name, kind)
        if not _passes_job_filter(job, series):
            out.append(
                Violation(
                    "dropped_by_scrape_filter", name, f"job {proc['job']} keeps only {[r.pattern for r in job['keep']]}"
                )
            )
    return out


def _check_consumers(root: Path, inventory: dict[str, Any], scan: Any) -> list[Violation]:
    out: list[Violation] = []
    metrics = inventory.get("metrics") or {}
    names = set(metrics)
    rules = scan.scan_rule_consumers(root, names)
    dashboards = scan.scan_dashboard_consumers(root, names)
    for name, entry in metrics.items():
        for ref in entry.get("consumers") or []:
            kind, _, target = str(ref).partition(":")
            if kind in ("alert", "record"):
                ok = any(c.kind == kind and c.name == target for c in rules.get(name, []))
            elif kind == "dashboard":
                ok = any(c.name == target for c in dashboards.get(name, []))
            else:
                path = root / target
                ok = path.is_file() and _mentions(path.read_text(encoding="utf-8"), name, _collector_name(name))
            if not ok:
                out.append(Violation("consumer_not_reading", name, f"{ref} does not read it"))
    return out


def _check_drivers(root: Path, inventory: dict[str, Any], by_name: dict[str, Any]) -> list[Violation]:
    out: list[Violation] = []
    cache: dict[str, dict[str, str]] = {}
    for name, entry in (inventory.get("metrics") or {}).items():
        definition = by_name.get(name)
        words = (name, _collector_name(name), definition.attr if definition is not None else "")
        for node in entry.get("driven_by") or []:
            relpath, _, rest = str(node).partition("::")
            functions = cache.setdefault(relpath, _test_functions(root, relpath))
            if rest not in functions:
                out.append(Violation("driver_missing", name, f"{node} does not exist"))
            elif not _mentions(functions[rest], *words):
                out.append(Violation("driver_does_not_name_metric", name, f"{node} never names it"))
    return out


def _check_alert_population(root: Path, inventory: dict[str, Any], by_name: dict[str, Any]) -> list[Violation]:
    out: list[Violation] = []
    inventoried = set(inventory.get("metrics") or {})
    waived = set(inventory.get("not_a_metric") or [])
    for series, alerts in sorted(_critical_series(_rule_exprs(root)).items()):
        if series in waived or ":" in series or _inventory_names(series) & inventoried:
            continue
        kind = "registry metric" if any(n in by_name for n in _inventory_names(series)) else "series"
        out.append(
            Violation("critical_alert_series_not_inventoried", series, f"{kind} read by {sorted(set(alerts))[:3]}")
        )
    return out


EXPOSURE_PROGRAM = r"""
import importlib, json, sys
root, series, hooks = sys.argv[1], set(json.loads(sys.argv[2])), json.loads(sys.argv[3])
sys.path.insert(0, root + "/src")
from prometheus_client import REGISTRY
from hft_platform.observability.metrics import MetricsRegistry
MetricsRegistry()
for spec in hooks:
    module, _, attr = spec.partition(":")
    getattr(importlib.import_module(module), attr)()
families, samples = {}, []
for family in REGISTRY.collect():
    families[family.name] = family.type
    for sample in family.samples:
        if sample.name in series:
            samples.append([sample.name, dict(sample.labels), sample.value])
print(json.dumps({"families": families, "samples": samples}))
"""


def _operator_free_env() -> dict[str, str]:
    drop = ("HFT_", "SHIOAJI", "CLICKHOUSE", "PROMETHEUS")
    return {k: v for k, v in os.environ.items() if not k.startswith(drop) and k != "PYTHONPATH"}


def _check_exposure(root: Path, inventory: dict[str, Any], by_name: dict[str, Any]) -> list[Violation]:
    metrics = inventory.get("metrics") or {}
    hooks = sorted({e["expose_with"] for e in metrics.values() if e.get("expose_with")})
    series: list[str] = []
    for name, entry in metrics.items():
        if entry.get("zero_children"):
            definition = by_name.get(name)
            series += family_names(name, definition.kind if definition is not None else entry.get("kind", "Gauge"))
    run = subprocess.run(
        [sys.executable, "-I", "-c", EXPOSURE_PROGRAM, str(root), json.dumps(series), json.dumps(hooks)],
        capture_output=True,
        text=True,
        env=_operator_free_env(),
        cwd=root,
        timeout=180,
        check=False,
    )
    if run.returncode != 0 or not run.stdout.strip():
        tail = (run.stderr or run.stdout).strip().splitlines()[-3:]
        return [Violation("exposure_probe_failed", "registry", " | ".join(tail))]
    exposed = json.loads(run.stdout.strip().splitlines()[-1])
    out: list[Violation] = []
    for name, entry in metrics.items():
        if entry.get("registry", "registry") == "external":
            continue
        if _collector_name(name) not in exposed["families"]:
            out.append(Violation("not_exposed", name, "absent from the exposition of a built registry"))
        definition = by_name.get(name)
        kind = definition.kind if definition is not None else entry.get("kind", "Gauge")
        head = family_names(name, kind)[0]
        for labels in entry.get("zero_children") or []:
            if not any(
                s[0] == head and all(s[1].get(k) == str(v) for k, v in labels.items()) and s[2] == 0
                for s in exposed["samples"]
            ):
                out.append(Violation("zero_child_missing", name, f"no child {labels} at 0 right after start"))
    return out


def evaluate(
    root: Path, inventory: dict[str, Any] | None = None, exposure: bool = True
) -> tuple[list[Violation], dict[str, Any]]:
    scan = _load_scan(root)
    inventory = inventory if inventory is not None else load_inventory(root)
    violations = _check_shape(inventory)
    found, ctx = _check_definitions(root, inventory, scan)
    violations += found
    violations += _check_collectors(inventory, ctx["built"])
    violations += _check_scrape(root, inventory, ctx["by_name"])
    violations += _check_consumers(root, inventory, scan)
    violations += _check_drivers(root, inventory, ctx["by_name"])
    violations += _check_alert_population(root, inventory, ctx["by_name"])
    if exposure:
        violations += _check_exposure(root, inventory, ctx["by_name"])
    return violations, _summary(inventory, ctx, violations)


def _summary(inventory: dict[str, Any], ctx: dict[str, Any], violations: list[Violation]) -> dict[str, Any]:
    metrics = inventory.get("metrics") or {}
    modes = inventory.get("failure_modes") or []
    bad = {v.subject for v in violations}
    return {
        "defined_in_registry": len(ctx["defs"]),
        "failure_modes": len(modes),
        "failure_modes_uncovered": [m["id"] for m in modes if m.get("uncovered")],
        "metrics": len(metrics),
        "metrics_by_registry": {
            k: sum(1 for e in metrics.values() if e.get("registry", "registry") == k) for k in REGISTRY_KINDS
        },
        "metrics_clean": sum(1 for n in metrics if n not in bad),
        "unconsumed": sorted(n for n, e in metrics.items() if not e.get("consumers")),
        "undriven": sorted(n for n, e in metrics.items() if e.get("undriven")),
        "violations": len(violations),
    }


def run_drivers(
    root: Path, inventory: dict[str, Any], by_name: dict[str, Any], workers: int, out_dir: Path
) -> tuple[list[Violation], dict[str, Any]]:
    """Run every driver test under the probe; a metric passes when a passing driver wrote it from src/."""
    metrics = inventory.get("metrics") or {}
    nodes = sorted({n for e in metrics.values() for n in e.get("driven_by") or []})
    out_dir.mkdir(parents=True, exist_ok=True)
    probe_file = out_dir / "critical_metrics_probe.jsonl"
    probe_file.unlink(missing_ok=True)
    env = {
        **_operator_free_env(),
        PROBE_ENV: str(probe_file),
        "PYTHONPATH": os.pathsep.join([str(root / "scripts"), str(root / "src")]),
    }
    command = [
        sys.executable,
        "-m",
        "pytest",
        "-p",
        "critical_metrics_check",
        "--no-cov",
        "-q",
        "-p",
        "no:cacheprovider",
    ]
    command += ["-n", str(workers)] if workers > 1 else []
    run = subprocess.run([*command, *nodes], cwd=root, env=env, capture_output=True, text=True, check=False)
    runs: dict[str, list[dict[str, Any]]] = defaultdict(list)
    if probe_file.is_file():
        for line in probe_file.read_text(encoding="utf-8").splitlines():
            record = json.loads(line)
            runs[record["test"].split("[", 1)[0]].append(record)
    violations: list[Violation] = []
    proof: dict[str, Any] = {"pytest_exit": run.returncode, "tests": len(nodes)}
    for name, entry in metrics.items():
        drivers = entry.get("driven_by") or []
        if not drivers:
            continue
        definition = by_name.get(name)
        kind = definition.kind if definition is not None else entry.get("kind", "Gauge")
        series = family_names(name, kind)[0]
        best = None
        for node in drivers:
            for record in runs.get(node, []):
                row = record["writes"].get(series)
                if record["outcome"] == "passed" and row and row["src"] > 0:
                    best = {"test": node, "writes": row["src"], "values": row["values"], "labels": row["labels"]}
                    break
            if best:
                break
        if best:
            proof[name] = best
        else:
            ran = sorted({r["outcome"] for n in drivers for r in runs.get(n, [])}) or ["not run"]
            violations.append(Violation("driver_did_not_write", name, f"{drivers}: outcomes {ran}, no write from src/"))
    return violations, proof


_probe_state: dict[str, Any] = {"test": None, "writes": {}, "outcome": None}


def _probe_origin() -> str:
    frame = sys._getframe(3)
    while frame is not None and f"prometheus_client{os.sep}" in frame.f_code.co_filename:
        frame = frame.f_back
    if frame is None:
        return "other"
    filename = frame.f_code.co_filename
    if filename.endswith(os.sep.join(("observability", "metrics.py"))) and frame.f_code.co_name in (
        "__init__",
        "_init_collectors",
    ):
        return "init"
    if f"{os.sep}src{os.sep}hft_platform{os.sep}" in filename:
        return "src"
    return "test" if f"{os.sep}tests{os.sep}" in filename else "other"


def _probe_record(collector: Any, amount: Any) -> None:
    if _probe_state["test"] is None:
        return
    from prometheus_client.metrics import Counter

    family = collector._name + "_total" if isinstance(collector, Counter) else collector._name
    row = _probe_state["writes"].setdefault(
        family, {"src": 0, "test": 0, "other": 0, "init": 0, "values": [], "labels": []}
    )
    row[_probe_origin()] += 1
    value = amount if isinstance(amount, (int, float)) and amount == amount else None
    if len(row["values"]) < 6 and value not in row["values"]:
        row["values"].append(value)
    labels = dict(zip(collector._labelnames, collector._labelvalues, strict=False)) if collector._labelnames else {}
    if len(row["labels"]) < 6 and labels not in row["labels"]:
        row["labels"].append(labels)


def _probe_install() -> None:
    from prometheus_client import metrics as pm

    targets = (
        (pm.Counter, "inc", 1),
        (pm.Gauge, "inc", 1),
        (pm.Gauge, "dec", -1),
        (pm.Gauge, "set", None),
        (pm.Gauge, "set_to_current_time", None),
        (pm.Histogram, "observe", None),
        (pm.Summary, "observe", None),
    )
    for cls, method, default in targets:
        original = getattr(cls, method)

        def make(original: Any, default: Any) -> Any:
            def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
                _probe_record(self, args[0] if args else default)
                return original(self, *args, **kwargs)

            return wrapper

        setattr(cls, method, make(original, default))


def pytest_configure(config: Any) -> None:
    if os.environ.get(PROBE_ENV):
        _probe_install()


def pytest_runtest_setup(item: Any) -> None:
    _probe_state.update(test=item.nodeid, writes={}, outcome=None)


def pytest_runtest_logreport(report: Any) -> None:
    if report.when == "call":
        _probe_state["outcome"] = report.outcome


def pytest_runtest_teardown(item: Any) -> None:
    target = os.environ.get(PROBE_ENV)
    if target and _probe_state["test"] == item.nodeid:
        record = {"test": item.nodeid, "outcome": _probe_state["outcome"], "writes": _probe_state["writes"]}
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")
    _probe_state["test"] = None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--output-dir", type=Path, default=None, help="default: <root>/outputs/dead_scan")
    parser.add_argument("--strict", action="store_true", help="exit 1 when any violation is found")
    parser.add_argument("--drive", action="store_true", help="run the driver tests under the write probe")
    parser.add_argument("--workers", type=int, default=2, help="pytest-xdist workers for --drive")
    args = parser.parse_args(argv)

    root = args.root.resolve()
    out_dir = (args.output_dir or root / "outputs" / "dead_scan").resolve()
    inventory = load_inventory(root)
    violations, summary = evaluate(root, inventory)
    proof: dict[str, Any] = {}
    if args.drive:
        scan = _load_scan(root)
        by_name = {d.name: d for d in scan.parse_definitions(root / scan.METRICS_RELPATH).values()}
        found, proof = run_drivers(root, inventory, by_name, args.workers, out_dir)
        violations += found
        summary["violations"] = len(violations)
        summary["driven_proven"] = sum(1 for k in proof if k not in ("pytest_exit", "tests"))
    out_dir.mkdir(parents=True, exist_ok=True)
    report = out_dir / "critical_metrics_report.json"
    report.write_text(
        json.dumps(
            {"summary": summary, "violations": [asdict(v) for v in violations], "proof": proof},
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    for v in violations:
        sys.stdout.write(f"  {v.code}: {v.subject}: {v.detail}\n")
    sys.stdout.write(f"critical_metrics_check: {json.dumps(summary, sort_keys=True)}\n")
    return 1 if args.strict and violations else 0


if __name__ == "__main__":
    sys.exit(main())
