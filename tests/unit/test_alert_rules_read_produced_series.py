"""Every series an alert or recording rule reads must be exported by this repository or by a named external exporter.

An alert over a series that nothing exports evaluates to an empty vector and never fires; Prometheus reports no error.
That is how the SLO alerts, loss_exit_orders_total and ExecFillDataLossDetected (it read exec_fill_data_loss while the
Counter exports exec_fill_data_loss_total) went dark. The exported series set is derived from the metric type, the way
prometheus_client and the text exposition format name them, not from any string that happens to mention the name.
"""

from __future__ import annotations

import ast
import posixpath
import re
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
RULE_DIR = REPO_ROOT / "config" / "monitoring" / "alerts"
PRODUCER_DIRS = ("src", "scripts")

EXTERNAL_SERIES = {
    "up": "Prometheus scrape status",
    "scrape_duration_seconds": "Prometheus scrape status",
    "node_filesystem_avail_bytes": "node-exporter",
    "node_filesystem_size_bytes": "node-exporter",
    "node_textfile_mtime_seconds": "node-exporter textfile collector (docker-compose.yml sets --collector.textfile.directory)",
    "alertmanager_notifications_failed_total": "Alertmanager, scraped by the prometheus.yml job alertmanager",
}
KNOWN_DARK_READS: dict[tuple[str, str], str] = {}

PROMQL_WORDS = frozenset(
    {
        "abs",
        "absent",
        "absent_over_time",
        "acos",
        "acosh",
        "and",
        "asin",
        "asinh",
        "atan",
        "atan2",
        "atanh",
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
        "cos",
        "cosh",
        "count",
        "count_over_time",
        "count_values",
        "day_of_month",
        "day_of_week",
        "day_of_year",
        "days_in_month",
        "deg",
        "delta",
        "deriv",
        "end",
        "exp",
        "floor",
        "group",
        "group_left",
        "group_right",
        "histogram_avg",
        "histogram_count",
        "histogram_fraction",
        "histogram_quantile",
        "histogram_stddev",
        "histogram_stdvar",
        "histogram_sum",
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
        "mad_over_time",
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
        "pi",
        "predict_linear",
        "present_over_time",
        "quantile",
        "quantile_over_time",
        "rad",
        "rate",
        "resets",
        "round",
        "scalar",
        "sgn",
        "sin",
        "sinh",
        "sort",
        "sort_by_label",
        "sort_by_label_desc",
        "sort_desc",
        "sqrt",
        "start",
        "stddev",
        "stddev_over_time",
        "stdvar",
        "stdvar_over_time",
        "sum",
        "sum_over_time",
        "tan",
        "tanh",
        "time",
        "timestamp",
        "topk",
        "unless",
        "vector",
        "without",
        "year",
    }
)

_COMMENT = re.compile(r"#[^\n]*")
_STRING = re.compile(r'"(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\'|`[^`]*`')
_NAME_MATCHER = re.compile(r'__name__\s*=\s*"([^"]+)"')
_QUOTED_SELECTOR = re.compile(r'\{\s*"([A-Za-z_:][A-Za-z0-9_:]*)"')
_BRACES = re.compile(r"\{[^}]*\}")
_RANGE = re.compile(r"\[[^\]]*\]")
_GROUPING = re.compile(r"\b(?:by|without|on|ignoring|group_left|group_right)\s*\([^)]*\)")
_DURATION_OR_NUMBER = re.compile(r"(?<![A-Za-z0-9_:])\d[\w.]*")
_IDENT = re.compile(r"[A-Za-z_:][A-Za-z0-9_:]*")
_TYPE_LINE = re.compile(r"# TYPE ([A-Za-z_:][A-Za-z0-9_:]*) (counter|gauge|histogram|summary|untyped|info|stateset)")
_COLLECTOR_KINDS = {
    "Counter": "counter",
    "Gauge": "gauge",
    "Histogram": "histogram",
    "Summary": "summary",
    "Info": "info",
    "Enum": "stateset",
}


def metric_names_in_expr(expr: str) -> set[str]:
    text = _COMMENT.sub(" ", expr)
    explicit = set(_NAME_MATCHER.findall(text)) | set(_QUOTED_SELECTOR.findall(text))
    text = _STRING.sub(" ", text)
    text = _BRACES.sub(" ", text)
    text = _RANGE.sub(" ", text)
    text = _GROUPING.sub(" ", text)
    text = _DURATION_OR_NUMBER.sub(" ", text)
    return explicit | {tok for tok in _IDENT.findall(text) if tok.lower() not in PROMQL_WORDS}


def exported_series(name: str, kind: str, *, client_library: bool) -> set[str]:
    if kind == "counter":
        if not client_library:
            return {name}
        base = name[: -len("_total")] if name.endswith("_total") else name
        return {f"{base}_total", f"{base}_created"}
    if kind == "histogram":
        return {f"{name}_bucket", f"{name}_count", f"{name}_sum", f"{name}_created"}
    if kind == "summary":
        return {name, f"{name}_count", f"{name}_sum", f"{name}_created"}
    if kind == "info":
        return {f"{name}_info"} if client_library else {name}
    return {name}


def _literal_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Call) and node.args and isinstance(node.func, ast.Name) and node.func.id == "_pn":
        return _literal_name(node.args[0])
    return None


def _collector_series(source: str) -> set[str]:
    series: set[str] = set()
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return series
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        func = node.func
        ctor = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
        if ctor not in _COLLECTOR_KINDS:
            continue
        name = _literal_name(node.args[0])
        if name:
            series |= exported_series(name, _COLLECTOR_KINDS[ctor], client_library=True)
    return series


def produced_series(root: Path) -> set[str]:
    series: set[str] = set()
    for top in PRODUCER_DIRS:
        for path in sorted((root / top).rglob("*")):
            if not path.is_file() or path.suffix not in {".py", ".sh"}:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            for name, kind in _TYPE_LINE.findall(text):
                series |= exported_series(name, kind, client_library=False)
            if path.suffix == ".py":
                series |= _collector_series(text)
    return series


def _rules(rule_dir: Path) -> list[dict]:
    rules = []
    for path in sorted(rule_dir.glob("*.y*ml")):
        if path.name.endswith("_test.yaml"):
            continue
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for group in doc.get("groups", []) or []:
            for rule in group.get("rules", []) or []:
                rules.append({**rule, "_file": path.name})
    return rules


def unproduced_reads(rules: list[dict], produced: set[str]) -> list[str]:
    available = produced | set(EXTERNAL_SERIES) | {r["record"] for r in rules if "record" in r}
    findings = []
    for rule in rules:
        label = rule.get("alert") or rule.get("record")
        for name in sorted(metric_names_in_expr(str(rule.get("expr", "")))):
            if name not in available and (label, name) not in KNOWN_DARK_READS:
                findings.append(f"{rule['_file']}:{label} reads {name}, which nothing exports")
    return findings


def test_every_rule_reads_only_exported_series() -> None:
    rules = _rules(RULE_DIR)
    assert len(rules) > 50
    assert unproduced_reads(rules, produced_series(REPO_ROOT)) == []


def test_known_dark_reads_are_still_dark_and_still_read() -> None:
    rules = _rules(RULE_DIR)
    produced = produced_series(REPO_ROOT)
    reads = {(r.get("alert") or r.get("record"), n) for r in rules for n in metric_names_in_expr(str(r["expr"]))}
    for label, name in KNOWN_DARK_READS:
        assert (label, name) in reads, f"{label} no longer reads {name}: drop it from KNOWN_DARK_READS"
        assert name not in produced, f"{name} is exported now: drop it from KNOWN_DARK_READS"
        assert name not in EXTERNAL_SERIES, f"{name} is listed as external now: drop it from KNOWN_DARK_READS"


def test_a_listed_dark_read_is_exempt_from_the_finding(monkeypatch: pytest.MonkeyPatch) -> None:
    rules = [{"alert": "Dark", "expr": "hft_dark_gauge > 1", "_file": "rules.yaml"}]
    assert unproduced_reads(rules, set()) == ["rules.yaml:Dark reads hft_dark_gauge, which nothing exports"]

    monkeypatch.setitem(KNOWN_DARK_READS, ("Dark", "hft_dark_gauge"), "exporter not deployed yet")

    assert unproduced_reads(rules, set()) == []


def test_expression_parser_keeps_metrics_and_drops_promql_syntax() -> None:
    expr = (
        'sum by (strategy) (increase(hft_orders_total{status="rejected",sym=~"TX.*"}[5m])) '
        "/ on(strategy) group_left max_over_time(hft_order_rate:5m[1h:1m] offset -1d) > bool 1e3 "
        "and histogram_quantile(0.99, rate(hft_latency_seconds_bucket[5m] @ end())) unless absent(up) "
        '# don\'t page: see runbook\n+ {__name__="hft_named_total"} + {"hft_quoted_total"}'
    )
    assert metric_names_in_expr(expr) == {
        "hft_orders_total",
        "hft_order_rate:5m",
        "hft_latency_seconds_bucket",
        "up",
        "hft_named_total",
        "hft_quoted_total",
    }


def test_exported_series_follow_the_metric_type() -> None:
    assert exported_series("hft_x", "counter", client_library=True) == {"hft_x_total", "hft_x_created"}
    assert exported_series("hft_x_total", "counter", client_library=True) == {"hft_x_total", "hft_x_created"}
    assert exported_series("hft_g", "gauge", client_library=True) == {"hft_g"}
    assert "hft_h_bucket" in exported_series("hft_h", "histogram", client_library=True)
    assert exported_series("hft_t", "counter", client_library=False) == {"hft_t"}


def test_rule_reading_a_series_nobody_exports_is_reported(tmp_path: Path) -> None:
    (tmp_path / "rules.yaml").write_text(
        "groups:\n- name: g\n  rules:\n"
        "  - record: job:ok:rate5m\n    expr: rate(hft_exported_total[5m])\n"
        "  - alert: BareCounter\n    expr: increase(hft_exported[5m]) > 0\n"
        "  - alert: GaugeAsCounter\n    expr: hft_level_total > 0\n"
        "  - alert: Recorded\n    expr: job:ok:rate5m > 1 and hft_level > 0\n"
        "  - alert: Node\n    expr: node_filesystem_avail_bytes < 1\n"
        "  - alert: AnyNodeName\n    expr: node_made_up_metric > 1\n",
        encoding="utf-8",
    )
    produced = {"hft_exported_total", "hft_exported_created", "hft_level"}
    assert unproduced_reads(_rules(tmp_path), produced) == [
        "rules.yaml:BareCounter reads hft_exported, which nothing exports",
        "rules.yaml:GaugeAsCounter reads hft_level_total, which nothing exports",
        "rules.yaml:AnyNodeName reads node_made_up_metric, which nothing exports",
    ]


def test_producer_scan_counts_constructors_and_exposition_lines_only(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "scripts").mkdir()
    (tmp_path / "src" / "m.py").write_text(
        'self.fills = Counter(_pn("hft_fills"), "help")\n'
        'self.lag = prometheus_client.Gauge("hft_lag", "help")\n'
        'log.info("hft_log_only_total")\n'
        'EXPECTED = {"hft_dict_only_total": 1}\n',
        encoding="utf-8",
    )
    (tmp_path / "scripts" / "t.py").write_text('lines = ["# TYPE hft_textfile_pct gauge"]\n', encoding="utf-8")
    (tmp_path / "scripts" / "b.sh").write_text(
        "cat <<EOF\n# TYPE hft_backup_rc gauge\nhft_backup_rc $rc\nEOF\ncurl -s x | grep hft_consumer_only\n",
        encoding="utf-8",
    )
    produced = produced_series(tmp_path)
    assert {"hft_fills_total", "hft_lag", "hft_textfile_pct", "hft_backup_rc"} <= produced
    assert not {"hft_fills", "hft_log_only_total", "hft_dict_only_total", "hft_consumer_only"} & produced


def test_collector_scan_matches_the_live_metrics_registry() -> None:
    from prometheus_client import REGISTRY

    from hft_platform.observability.metrics import MetricsRegistry

    MetricsRegistry.get()
    live = {
        sample.name
        for collector in set(REGISTRY._names_to_collectors.values())
        for metric in collector.collect()
        for sample in metric.samples
    }
    live |= {
        name
        for collector in set(REGISTRY._names_to_collectors.values())
        for metric in collector.collect()
        if metric.type in {"counter", "histogram", "summary", "gauge"}
        for name in exported_series(metric.name, metric.type, client_library=True)
    }
    scanned = _collector_series((REPO_ROOT / "src/hft_platform/observability/metrics.py").read_text(encoding="utf-8"))
    assert scanned
    assert scanned - live == set()


_SERIES_NAME = re.compile(r"^\s*([A-Za-z_:][A-Za-z0-9_:]*)")


def unexported_test_inputs(alerts_dir: Path, produced: set[str], recorded: set[str]) -> list[str]:
    findings = []
    for path in sorted(alerts_dir.glob("*_test.yaml")):
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for group in doc.get("tests", []) or []:
            for item in group.get("input_series", []) or []:
                match = _SERIES_NAME.match(str(item.get("series", "")))
                if match is None:
                    findings.append(f"{path.name}: input series {item.get('series')!r} has no metric name")
                    continue
                name = match.group(1)
                if name not in produced and name not in recorded and name not in EXTERNAL_SERIES:
                    findings.append(f"{path.name}: input series {name} is not exported by anything")
    return sorted(set(findings))


def test_promtool_inputs_use_only_exported_series() -> None:
    rules = _rules(RULE_DIR)
    recorded = {r["record"] for r in rules if "record" in r}
    assert unexported_test_inputs(RULE_DIR, produced_series(REPO_ROOT), recorded) == []


def test_promtool_input_check_reports_a_phantom_series(tmp_path: Path) -> None:
    (tmp_path / "area_test.yaml").write_text(
        "tests:\n- input_series:\n"
        "  - series: 'hft_real_total{a=\"1\"}'\n    values: '0'\n"
        "  - series: hft_phantom_total\n    values: '0'\n",
        encoding="utf-8",
    )
    assert unexported_test_inputs(tmp_path, {"hft_real_total"}, set()) == [
        "area_test.yaml: input series hft_phantom_total is not exported by anything"
    ]


METRICS_MODULE = REPO_ROOT / "src" / "hft_platform" / "observability" / "metrics.py"


def registry_collectors(source: str) -> dict[str, set[str]]:
    """MetricsRegistry attribute name -> the series its collector exports, from ``self.x = Counter("name", ...)``."""
    collectors: dict[str, set[str]] = {}
    for node in ast.walk(ast.parse(source)):
        if not (isinstance(node, ast.Assign) and isinstance(node.value, ast.Call) and node.value.args):
            continue
        target = node.targets[0]
        func = node.value.func
        ctor = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
        name = _literal_name(node.value.args[0])
        if ctor in _COLLECTOR_KINDS and isinstance(target, ast.Attribute) and name:
            collectors[target.attr] = exported_series(name, _COLLECTOR_KINDS[ctor], client_library=True)
    return collectors


def attribute_uses(sources: list[str]) -> set[str]:
    """Attribute names read anywhere (``x.attr`` or ``getattr(x, "attr")``); assignment targets do not count."""
    used: set[str] = set()
    for source in sources:
        try:
            tree = ast.parse(source)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
                used.add(node.attr)
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "getattr"
                and len(node.args) > 1
                and isinstance(node.args[1], ast.Constant)
                and isinstance(node.args[1].value, str)
            ):
                used.add(node.args[1].value)
    return used


def unwritten_alert_reads(rules: list[dict], collectors: dict[str, set[str]], used: set[str]) -> list[str]:
    read_by: dict[str, set[str]] = {}
    for rule in rules:
        if "alert" in rule:
            for name in metric_names_in_expr(str(rule.get("expr", ""))):
                read_by.setdefault(name, set()).add(rule["alert"])
    findings = []
    for attr, series in sorted(collectors.items()):
        alerts = sorted({alert for name in series & set(read_by) for alert in read_by[name]})
        if alerts and attr not in used:
            findings.append(f"MetricsRegistry.{attr} is read by {', '.join(alerts)} but no code ever touches it")
    return findings


def test_every_alerted_registry_collector_has_a_writer() -> None:
    sources = [path.read_text(encoding="utf-8") for path in sorted((REPO_ROOT / "src").rglob("*.py"))]
    collectors = registry_collectors(METRICS_MODULE.read_text(encoding="utf-8"))
    assert len(collectors) > 100
    assert unwritten_alert_reads(_rules(RULE_DIR), collectors, attribute_uses(sources)) == []


def test_unwritten_collector_check_reports_a_registered_but_untouched_counter() -> None:
    registry = (
        "class MetricsRegistry:\n"
        "    def __init__(self):\n"
        "        self.used_total = Counter(_pn('used_total'), 'd')\n"
        "        self.orphan_total = Counter(_pn('orphan_total'), 'd')\n"
        "        self.quiet_gauge = Gauge('quiet_gauge', 'd')\n"
    )
    writer = "def f(m):\n    m.used_total.inc()\n    getattr(m, 'quiet_gauge').set(1)\n"
    rules = [
        {"alert": "A", "expr": "increase(used_total[5m]) > 0 and increase(orphan_total[5m]) > 0"},
        {"alert": "B", "expr": "quiet_gauge > 0"},
        {"record": "r", "expr": "orphan_total"},
    ]
    collectors = registry_collectors(registry)
    assert collectors["orphan_total"] == {"orphan_total", "orphan_created"}
    assert unwritten_alert_reads(rules, collectors, attribute_uses([registry, writer])) == [
        "MetricsRegistry.orphan_total is read by A but no code ever touches it"
    ]


COMPOSE_FILES = ("docker-compose.yml",)
_TEXTFILE_FLAG = "--collector.textfile.directory="
_TEXTFILE_SELECTOR = re.compile(r"node_textfile_mtime_seconds\s*\{([^}]*)\}")
_FILE_MATCHER = re.compile(r'\bfile\s*(=~|!~|!=|=)\s*"([^"]*)"')


def textfile_directory(compose: Path) -> str:
    command = yaml.safe_load(compose.read_text(encoding="utf-8"))["services"]["node-exporter"]["command"]
    directories = [arg[len(_TEXTFILE_FLAG) :] for arg in command if str(arg).startswith(_TEXTFILE_FLAG)]
    assert len(directories) == 1, f"{compose.name}: node-exporter must set {_TEXTFILE_FLAG} exactly once"
    return directories[0]


def textfile_label_findings(source: str, text: str, directory: str) -> list[str]:
    findings = []
    for selector in _TEXTFILE_SELECTOR.findall(text):
        for operator, value in _FILE_MATCHER.findall(selector):
            if operator != "=" or posixpath.dirname(value) != directory or posixpath.basename(value) == "":
                findings.append(
                    f"{source}: node_textfile_mtime_seconds file{operator}{value!r} is not an exact path directly under {directory}"
                )
    return findings


def textfile_selector_texts(alerts_dir: Path) -> list[tuple[str, str]]:
    texts = [
        (f"{rule['_file']}:{rule.get('alert') or rule.get('record')}", str(rule.get("expr", "")))
        for rule in _rules(alerts_dir)
    ]
    for path in sorted(alerts_dir.glob("*_test.yaml")):
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for group in doc.get("tests", []) or []:
            for item in group.get("input_series", []) or []:
                texts.append((f"{path.name}:{group.get('name')}", str(item.get("series", ""))))
    return texts


def test_both_compose_files_give_node_exporter_the_same_textfile_directory() -> None:
    directories = {name: textfile_directory(REPO_ROOT / name) for name in COMPOSE_FILES}
    assert len(set(directories.values())) == 1, directories
    assert next(iter(directories.values())).startswith("/")


def test_textfile_mtime_selectors_name_the_full_path_node_exporter_reports() -> None:
    directory = textfile_directory(REPO_ROOT / "docker-compose.yml")
    texts = textfile_selector_texts(RULE_DIR)
    selectors = [source for source, text in texts if _TEXTFILE_SELECTOR.search(text)]
    assert any(source.startswith("replay_parity_alert.yml:") for source in selectors)
    assert any(source.startswith("replay_parity_gap_test.yaml:") for source in selectors)
    findings = [finding for source, text in texts for finding in textfile_label_findings(source, text, directory)]
    assert findings == []


def test_a_textfile_label_that_is_not_the_full_path_is_reported() -> None:
    directory = "/var/lib/node-exporter/textfile"
    good = 'time() - node_textfile_mtime_seconds{file="/var/lib/node-exporter/textfile/a.prom"} > 1'
    assert textfile_label_findings("good", good, directory) == []
    for bad in (
        'node_textfile_mtime_seconds{file="a.prom"}',
        'node_textfile_mtime_seconds{file="/var/lib/node_exporter/textfile_collector/a.prom"}',
        'node_textfile_mtime_seconds{file="/var/lib/node-exporter/textfile/sub/a.prom"}',
        'node_textfile_mtime_seconds{file="/var/lib/node-exporter/textfile/"}',
        'node_textfile_mtime_seconds{file=~".*a.prom"}',
        'node_textfile_mtime_seconds{job="x", file!="/var/lib/node-exporter/textfile/a.prom"}',
    ):
        assert len(textfile_label_findings("bad", bad, directory)) == 1, bad
