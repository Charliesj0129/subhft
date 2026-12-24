from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest


def _load_module():
    script_path = Path(__file__).resolve().parents[2] / "scripts" / "dead_metrics_scan.py"
    spec = importlib.util.spec_from_file_location("dead_metrics_scan", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


mod = _load_module()

METRICS_PY = """
from prometheus_client import Counter, Gauge, Histogram


def _pn(name):
    return name


class MetricsRegistry:
    def __init__(self):
        self.used = Counter(_pn("used_total"), "used by a service")
        self.dead = Counter(_pn("dead_total"), "nothing touches it")
        self.dead_alerted = Counter(_pn("dead_alerted_total"), "only an alert reads it")
        self.dead_latency = Histogram(_pn("dead_latency_ns"), "no one observes it")
        self.dyn = Gauge(_pn("dyn_gauge"), "reached through getattr")
        self.stringy = Gauge(_pn("stringy_gauge"), "named in a table")
        self.helper_used = Counter(_pn("helper_used_total"), "bumped inside the registry")
        self.not_a_metric = dict()

    def bump(self):
        self.helper_used.inc()
"""

SERVICE_PY = """
def run(metrics):
    metrics.used.labels(kind="x").inc()
    gauge = getattr(metrics, "dyn", None)
    if gauge is not None:
        gauge.set(1)


TABLE = {"stringy": "stringy"}
"""

RULES_YAML = """\
groups:
  - name: g
    rules:
      - alert: DeadAlert
        expr: increase(dead_alerted_total[1h]) > 0
      - alert: LiveAlert
        expr: rate(used_total[5m]) > 0
      - alert: LatencyAlert
        expr: histogram_quantile(0.99, rate(dead_latency_ns_bucket[5m])) > 1
      - alert: NearMiss
        expr: increase(my_dead_alerted_total[1h]) + dead_alerted_total_other > 0
  # - alert: CommentedOut
  #   expr: increase(dead_total[1h]) > 0
"""


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    _write(tmp_path, "src/hft_platform/observability/metrics.py", METRICS_PY)
    _write(tmp_path, "src/hft_platform/service.py", SERVICE_PY)
    _write(tmp_path, "config/monitoring/alerts/rules.yaml", RULES_YAML)
    return tmp_path


def _by_category(findings, category: str) -> list[str]:
    return [f.detail.split(" ")[0] for f in findings if f.category == category]


def test_a_metric_nothing_touches_is_reported_as_unreferenced(tree):
    findings, summary = mod.evaluate(tree)

    assert sorted(_by_category(findings, "unreferenced_metric")) == [
        "dead_alerted_total",
        "dead_latency_ns",
        "dead_total",
    ]
    assert summary["defined"] == 7


def test_a_metric_used_inside_the_registry_itself_is_not_dead(tree):
    findings, _ = mod.evaluate(tree)

    assert "helper_used_total" not in " ".join(f.detail for f in findings)


def test_a_metric_reached_only_through_getattr_is_dynamic_not_dead(tree):
    findings, _ = mod.evaluate(tree)

    assert _by_category(findings, "dynamic_only_metric") == ["dyn_gauge"]
    assert "dyn_gauge" not in _by_category(findings, "unreferenced_metric")
    dyn = next(f for f in findings if f.detail.startswith("dyn_gauge"))
    assert "only 1 getattr and 0 string reference(s)" in dyn.detail  # the getattr argument is not counted twice
    assert "written at src/hft_platform/service.py:" in dyn.detail


def test_a_string_literal_in_another_module_is_a_reference_but_not_a_writer(tree):
    findings, _ = mod.evaluate(tree)

    stringy = [f for f in findings if f.detail.startswith("stringy_gauge")]
    assert [f.category for f in stringy] == ["unwritten_metric"]
    assert "0 attribute, 0 getattr and 2 string reference(s)" in stringy[0].detail  # the key and the value


def test_the_name_list_inside_the_registry_is_not_a_reference(tree):
    _write(
        tree,
        "src/hft_platform/observability/metrics.py",
        METRICS_PY + '\n\nNAMES = ["dead", "dead_alerted"]\n',
    )

    findings, _ = mod.evaluate(tree)

    assert "dead_total" in _by_category(findings, "unreferenced_metric")


def test_an_active_alert_on_a_dead_metric_is_reported_with_its_line(tree):
    findings, _ = mod.evaluate(tree)

    alerts = [f for f in findings if f.category == "alert_on_unreferenced_metric"]
    assert sorted(f.detail.split(" uses ")[0] for f in alerts) == ["alert DeadAlert", "alert LatencyAlert"]
    dead = next(f for f in alerts if "DeadAlert" in f.detail)
    assert dead.file == "config/monitoring/alerts/rules.yaml"
    assert dead.line == 4  # the line of ``- alert: DeadAlert``


def test_an_alert_on_a_live_metric_is_not_reported(tree):
    findings, _ = mod.evaluate(tree)

    assert "LiveAlert" not in " ".join(f.detail for f in findings)


def test_a_commented_out_alert_does_not_count(tree):
    findings, _ = mod.evaluate(tree)

    assert "CommentedOut" not in " ".join(f.detail for f in findings)
    dead_total = next(f for f in findings if f.detail.startswith("dead_total "))
    assert "no alert, rule or dashboard" in dead_total.detail


def test_series_suffixes_fold_but_longer_names_do_not_match(tree):
    findings, _ = mod.evaluate(tree)

    latency = [f for f in findings if f.category == "alert_on_unreferenced_metric" and "dead_latency_ns" in f.detail]
    assert [f.detail.split(" uses ")[0] for f in latency] == ["alert LatencyAlert"]  # via _bucket
    near_miss = [f for f in findings if "NearMiss" in f.detail]
    assert near_miss == []  # my_dead_alerted_total / dead_alerted_total_other are other series


def test_a_dashboard_that_reads_a_dead_metric_is_named_in_the_finding(tree):
    _write(tree, "config/monitoring/dashboards/ops.json", '{"expr": "rate(dead_total[5m])"}')

    findings, _ = mod.evaluate(tree)

    dead_total = next(f for f in findings if f.detail.startswith("dead_total "))
    assert "dashboard ops" in dead_total.detail
    assert [f for f in findings if f.category == "alert_on_unreferenced_metric" and "dead_total" in f.detail] == []


def test_a_recording_rule_on_a_dead_metric_is_reported_as_a_rule(tree):
    _write(
        tree,
        "config/monitoring/recording_rules/slo.yaml",
        "groups:\n  - name: slo\n    rules:\n      - record: slo:dead:rate5m\n        expr: rate(dead_total[5m])\n",
    )

    findings, _ = mod.evaluate(tree)

    rules = [f for f in findings if f.category == "alert_on_unreferenced_metric" and "record" in f.detail]
    assert [(f.file, f.detail.split(" uses ")[0]) for f in rules] == [
        ("config/monitoring/recording_rules/slo.yaml", "record slo:dead:rate5m")
    ]


def test_the_exported_name_not_the_attribute_is_what_alerts_are_matched_against(tmp_path):
    _write(
        tmp_path,
        "src/hft_platform/observability/metrics.py",
        'class R:\n    def __init__(self):\n        self.renamed = Counter(_pn("exported_other_total"), "x")\n',
    )
    _write(tmp_path, "src/hft_platform/service.py", "X = 1\n")
    _write(
        tmp_path,
        "config/monitoring/alerts/rules.yaml",
        "groups:\n  - name: g\n    rules:\n      - alert: Exported\n        expr: rate(exported_other_total[1m]) > 0\n"
        "      - alert: Attr\n        expr: rate(renamed[1m]) > 0\n",
    )

    findings, _ = mod.evaluate(tmp_path)

    assert [f.detail.split(" uses ")[0] for f in findings if f.category == "alert_on_unreferenced_metric"] == [
        "alert Exported"
    ]


def test_a_file_that_does_not_parse_is_skipped(tree):
    _write(tree, "src/hft_platform/broken.py", "def (:\n")

    findings, summary = mod.evaluate(tree)

    assert summary["unreferenced_metric"] == 3
    assert findings


def test_report_mode_exits_zero_and_writes_the_json(tree, capsys):
    out = tree / "report"

    code = mod.main(["--root", str(tree), "--output-dir", str(out)])

    assert code == 0
    payload = json.loads((out / "dead_metrics_report.json").read_text(encoding="utf-8"))
    assert payload["summary"]["unreferenced_metric"] == 3
    assert {f["category"] for f in payload["findings"]} == set(mod.CATEGORIES)
    printed = capsys.readouterr().out
    assert "dead_alerted_total" in printed and "dyn_gauge" not in printed  # dynamic rows are opt-in on the console


def test_show_dynamic_lists_the_dynamic_rows(tree, capsys):
    mod.main(["--root", str(tree), "--output-dir", str(tree / "r"), "--show-dynamic"])

    assert "dyn_gauge" in capsys.readouterr().out


def test_strict_mode_exits_one_when_anything_is_found(tree):
    assert mod.main(["--root", str(tree), "--output-dir", str(tree / "r"), "--strict"]) == 1


def test_strict_mode_exits_zero_on_a_clean_tree(tmp_path):
    _write(tmp_path, "src/hft_platform/observability/metrics.py", METRICS_PY)
    _write(
        tmp_path,
        "src/hft_platform/service.py",
        "def run(m):\n    for name in ('used', 'dead', 'dead_alerted', 'dead_latency', 'dyn', 'stringy'):\n"
        "        pass\n    m.used.inc(); m.dead.inc(); m.dead_alerted.inc(); m.dead_latency.observe(1)\n"
        "    m.dyn.set(1); m.stringy.set(1)\n",
    )

    assert mod.main(["--root", str(tmp_path), "--output-dir", str(tmp_path / "r"), "--strict"]) == 0


def test_strict_mode_does_not_fail_on_metrics_that_are_only_reached_dynamically(tmp_path):
    _write(tmp_path, "src/hft_platform/observability/metrics.py", METRICS_PY)
    _write(
        tmp_path,
        "src/hft_platform/service.py",
        "def run(m):\n    m.used.inc(); m.dead.inc(); m.dead_alerted.inc(); m.dead_latency.observe(1)\n"
        "    m.stringy.set(1)\n    getattr(m, 'dyn').set(1)\n",
    )
    out = tmp_path / "r"

    assert mod.main(["--root", str(tmp_path), "--output-dir", str(out), "--strict"]) == 0

    summary = json.loads((out / "dead_metrics_report.json").read_text(encoding="utf-8"))["summary"]
    assert summary["dynamic_only_metric"] == 1 and summary["unreferenced_metric"] == 0


@pytest.mark.timeout(60)
def test_the_real_registry_parses_and_defines_many_metrics():
    findings, summary = mod.evaluate(Path(__file__).resolve().parents[2])

    assert summary["defined"] > 200
    assert {f.category for f in findings} <= set(mod.CATEGORIES)


TRACE_METRICS_PY = """
from prometheus_client import Counter, Gauge, Histogram


def _pn(name):
    return name


class MetricsRegistry:
    def __init__(self):
        self.child_cached = Counter(_pn("child_cached_total"), "child kept on self", ["k"])
        self.dict_cached = Counter(_pn("dict_cached_total"), "children kept in a dict", ["k"])
        self.tuple_cached = Gauge(_pn("tuple_cached"), "returned in a tuple and stored in a list")
        self.by_helper_name = Counter(_pn("by_helper_name_total"), "bumped by name through a helper")
        self.by_helper_arg = Counter(_pn("by_helper_arg_total"), "passed to a helper that mutates it")
        self.only_labels = Counter(_pn("only_labels_total"), "children made, never mutated", ["k"])
        self.only_read = Gauge(_pn("only_read"), "value read, never set")
        self.init_only = Gauge(_pn("init_only"), "set once while the registry is built")
        self.init_only.set(1)
        self.cast_sink = Counter(_pn("cast_sink_total"), "passed through cast into a sink")
"""

TRACE_SERVICE_PY = """
from typing import cast


def _inc_metric(metrics, name):
    getattr(metrics, name).inc()


def _bump(counter):
    counter.inc()


class Service:
    def __init__(self, metrics):
        self._child = metrics.child_cached.labels(k="a")
        self._children = {}
        self._children["x"] = metrics.dict_cached.labels(k="x")
        self._sink = cast(object, metrics.cast_sink)
        self._executors = []
        self._executors.append(self._build(metrics))

    def _build(self, metrics):
        gauge = metrics.tuple_cached
        return (gauge, 1)

    def run(self, metrics):
        self._child.inc()
        self._children["x"].inc()
        self._sink.inc()
        for gauge, _ in self._executors:
            gauge.set(1)
        _inc_metric(metrics, "by_helper_name")
        _bump(metrics.by_helper_arg)
        metrics.only_labels.labels(k="b")
        return metrics.only_read._value.get()
"""


@pytest.fixture
def trace_tree(tmp_path: Path) -> Path:
    _write(tmp_path, "src/hft_platform/observability/metrics.py", TRACE_METRICS_PY)
    _write(tmp_path, "src/hft_platform/service.py", TRACE_SERVICE_PY)
    return tmp_path


def test_a_mutation_is_traced_through_every_alias_shape_the_services_use(trace_tree):
    metrics_py = trace_tree / mod.METRICS_RELPATH
    defs = mod.parse_definitions(metrics_py)

    writers = mod.scan_writers(trace_tree / mod.SRC_RELPATH, metrics_py, defs, trace_tree)

    for attr in ("child_cached", "dict_cached", "tuple_cached", "by_helper_name", "by_helper_arg", "cast_sink"):
        assert attr in writers, attr
    assert {w.via for w in writers["by_helper_name"]} == {"helper:_inc_metric"}
    assert {w.via for w in writers["by_helper_arg"]} == {"helper:_bump"}


def test_creating_a_child_or_reading_a_value_is_not_a_write(trace_tree):
    findings, _ = mod.evaluate(trace_tree)

    assert _by_category(findings, "unwritten_metric") == ["only_labels_total", "only_read"]


def test_a_write_made_while_the_registry_is_built_is_marked_as_init(trace_tree):
    metrics_py = trace_tree / mod.METRICS_RELPATH
    defs = mod.parse_definitions(metrics_py)

    writers = mod.scan_writers(trace_tree / mod.SRC_RELPATH, metrics_py, defs, trace_tree)

    assert [w.registry_init for w in writers["init_only"]] == [True]
    assert not any(w.registry_init for w in writers["child_cached"])


def test_an_alert_on_a_metric_that_is_referenced_but_never_written_is_reported(trace_tree):
    _write(
        trace_tree,
        "config/monitoring/alerts/rules.yaml",
        "groups:\n  - name: g\n    rules:\n      - alert: Frozen\n        expr: only_read > 0\n",
    )

    findings, summary = mod.evaluate(trace_tree)

    alerts = [f for f in findings if f.category == "alert_on_unreferenced_metric"]
    assert [f.detail.split(" uses ")[0] for f in alerts] == ["alert Frozen"]
    assert summary["unwritten_metric"] == 2 and summary["written"] == summary["defined"] - 2


@pytest.mark.timeout(60)
def test_the_real_registry_has_no_metric_without_a_traced_writer():
    findings, summary = mod.evaluate(Path(__file__).resolve().parents[2])

    assert [f.detail for f in findings if f.category in ("unreferenced_metric", "unwritten_metric")] == []
    assert summary["written"] == summary["defined"]
