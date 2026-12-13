"""Every series an alert or recording rule reads must have a producer in this repository or a named external exporter.

An alert over a series that nothing exports evaluates to an empty vector and never fires; Prometheus reports no error.
That is how the SLO alerts and loss_exit_orders_total went dark on production. This test fails when a rule reads a
metric name that appears in no string literal under src/ or scripts/ and is not from an allowlisted exporter.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
RULE_DIR = REPO_ROOT / "config" / "monitoring" / "alerts"
PRODUCER_DIRS = ("src", "scripts")
PRODUCER_SUFFIXES = {".py", ".sh"}

EXTERNAL_EXPORTER_PREFIXES = (
    "node_",
    "process_",
    "python_",
    "go_",
    "prometheus_",
    "promhttp_",
    "container_",
    "ClickHouse",
    "clickhouse_",
    "redis_",
)
EXTERNAL_EXPORTER_NAMES = frozenset({"up", "scrape_duration_seconds", "scrape_samples_scraped"})
SERIES_SUFFIXES = ("_total", "_bucket", "_count", "_sum", "_created", "_info")

PROMQL_WORDS = frozenset(
    {
        "abs",
        "absent",
        "absent_over_time",
        "and",
        "avg",
        "avg_over_time",
        "bool",
        "bottomk",
        "by",
        "ceil",
        "changes",
        "clamp",
        "clamp_max",
        "clamp_min",
        "count",
        "count_over_time",
        "count_values",
        "day_of_month",
        "day_of_week",
        "days_in_month",
        "delta",
        "deriv",
        "exp",
        "floor",
        "group",
        "group_left",
        "group_right",
        "histogram_quantile",
        "holt_winters",
        "hour",
        "idelta",
        "ignoring",
        "increase",
        "inf",
        "irate",
        "label_join",
        "label_replace",
        "last_over_time",
        "ln",
        "log10",
        "log2",
        "max",
        "max_over_time",
        "min",
        "min_over_time",
        "minute",
        "month",
        "nan",
        "offset",
        "on",
        "or",
        "predict_linear",
        "present_over_time",
        "quantile",
        "quantile_over_time",
        "rate",
        "resets",
        "round",
        "scalar",
        "sgn",
        "sort",
        "sort_desc",
        "sqrt",
        "stddev",
        "stddev_over_time",
        "stdvar",
        "sum",
        "sum_over_time",
        "time",
        "timestamp",
        "topk",
        "unless",
        "vector",
        "without",
        "year",
    }
)

_STRING = re.compile(r'"(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\'')
_BRACES = re.compile(r"\{[^}]*\}")
_RANGE = re.compile(r"\[[^\]]*\]")
_GROUPING = re.compile(r"\b(?:by|without|on|ignoring|group_left|group_right)\s*\([^)]*\)")
_DURATION_OR_NUMBER = re.compile(r"(?<![A-Za-z0-9_:])\d[\w.]*")
_IDENT = re.compile(r"[A-Za-z_:][A-Za-z0-9_:]*")
_EXPOSITION = re.compile(r"# (?:TYPE|HELP) ([A-Za-z_:][A-Za-z0-9_:]*)")
_LITERAL = re.compile(r"[\"']([A-Za-z_:][A-Za-z0-9_:]*)[\"']")


def metric_names_in_expr(expr: str) -> set[str]:
    text = _STRING.sub(" ", expr)
    text = _BRACES.sub(" ", text)
    text = _RANGE.sub(" ", text)
    text = _GROUPING.sub(" ", text)
    text = _DURATION_OR_NUMBER.sub(" ", text)
    return {tok for tok in _IDENT.findall(text) if tok.lower() not in PROMQL_WORDS}


def _rules(rule_dir: Path) -> list[dict]:
    rules = []
    for path in sorted(rule_dir.glob("*.y*ml")):
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for group in doc.get("groups", []) or []:
            for rule in group.get("rules", []) or []:
                rules.append({**rule, "_file": path.name})
    return rules


def produced_names(root: Path) -> set[str]:
    names: set[str] = set()
    for top in PRODUCER_DIRS:
        for path in (root / top).rglob("*"):
            if path.suffix in PRODUCER_SUFFIXES and path.is_file():
                text = path.read_text(encoding="utf-8", errors="replace")
                names.update(_LITERAL.findall(text))
                names.update(_EXPOSITION.findall(text))
                if path.suffix == ".sh":
                    names.update(_IDENT.findall(path.read_text(encoding="utf-8", errors="replace")))
    return names


def _has_producer(name: str, produced: set[str], recorded: set[str]) -> bool:
    if name in recorded or name in EXTERNAL_EXPORTER_NAMES or name.startswith(EXTERNAL_EXPORTER_PREFIXES):
        return True
    if name in produced:
        return True
    return any(name.endswith(s) and name[: -len(s)] in produced for s in SERIES_SUFFIXES)


def unproduced_reads(rules: list[dict], produced: set[str]) -> list[str]:
    recorded = {r["record"] for r in rules if "record" in r}
    findings = []
    for rule in rules:
        label = rule.get("alert") or rule.get("record")
        for name in sorted(metric_names_in_expr(str(rule.get("expr", "")))):
            if not _has_producer(name, produced, recorded):
                findings.append(f"{rule['_file']}:{label} reads {name}, which nothing produces")
    return findings


def test_every_rule_reads_only_produced_series() -> None:
    rules = [r for r in _rules(RULE_DIR) if not r["_file"].endswith("_test.yaml")]
    assert len(rules) > 50
    assert unproduced_reads(rules, produced_names(REPO_ROOT)) == []


def test_expression_parser_keeps_metrics_and_drops_promql_syntax() -> None:
    expr = (
        'sum by (strategy) (increase(hft_orders_total{status="rejected",sym=~"TX.*"}[5m])) '
        "/ on(strategy) group_left max_over_time(hft_order_rate:5m[1h] offset 1d) > 0.5 "
        "and histogram_quantile(0.99, rate(hft_latency_seconds_bucket[5m])) unless absent(up)"
    )
    assert metric_names_in_expr(expr) == {
        "hft_orders_total",
        "hft_order_rate:5m",
        "hft_latency_seconds_bucket",
        "up",
    }


def test_rule_reading_an_unexported_metric_is_reported(tmp_path: Path) -> None:
    (tmp_path / "rules.yaml").write_text(
        "groups:\n- name: g\n  rules:\n"
        "  - record: job:ok:rate5m\n    expr: rate(hft_exported_total[5m])\n"
        "  - alert: Dark\n    expr: increase(hft_nobody_exports_this_total[5m]) > 0\n"
        "  - alert: Recorded\n    expr: job:ok:rate5m > 1\n"
        "  - alert: Node\n    expr: node_filesystem_avail_bytes < 1\n",
        encoding="utf-8",
    )
    findings = unproduced_reads(_rules(tmp_path), {"hft_exported"})
    assert findings == ["rules.yaml:Dark reads hft_nobody_exports_this_total, which nothing produces"]


def test_producer_scan_finds_python_literals_and_shell_textfile_names(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "scripts").mkdir()
    (tmp_path / "src" / "m.py").write_text('self.x = Counter(_pn("hft_fills"), "help")\n', encoding="utf-8")
    (tmp_path / "scripts" / "t.py").write_text(
        'lines = ["# TYPE hft_textfile_pct gauge", f"hft_textfile_pct {v}"]\n', encoding="utf-8"
    )
    (tmp_path / "scripts" / "b.sh").write_text("echo hft_backup_last_exit_code $rc > $OUT\n", encoding="utf-8")
    produced = produced_names(tmp_path)
    assert _has_producer("hft_fills_total", produced, set())
    assert _has_producer("hft_backup_last_exit_code", produced, set())
    assert _has_producer("hft_textfile_pct", produced, set())
    assert not _has_producer("hft_ghost_total", produced, set())
