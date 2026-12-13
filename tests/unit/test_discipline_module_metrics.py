"""HFT-O001: a Prometheus collector built at import time is never exported.

``MetricsRegistry.__init__`` unregisters every non-default collector from the
default registry, so a Counter/Gauge/Histogram/Summary/Info/Enum constructed at
module level (or in a class body) keeps counting in-process but disappears from
/metrics, and every alert over it reads an empty series. Such collectors belong
in ``MetricsRegistry._init_collectors``; constructing one inside a function or
method body is fine because it runs after the registry exists.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("check_discipline", ROOT / "scripts" / "check_discipline.py")
assert _spec is not None and _spec.loader is not None
cd = importlib.util.module_from_spec(_spec)
sys.modules["check_discipline"] = cd
_spec.loader.exec_module(cd)

PLATFORM_FILE = "src/hft_platform/execution/example.py"


def _o001(tmp_path: Path, source: str, rel: str = PLATFORM_FILE) -> list:
    path = tmp_path / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source)
    return [v for v in cd.check_file(path) if v.rule_id == "HFT-O001"]


def test_bare_counter_at_module_scope_is_rejected(tmp_path):
    src = 'from prometheus_client import Counter\n\nORDERS = Counter("orders_total", "doc")\n'
    found = _o001(tmp_path, src)
    assert [v.line for v in found] == [3]
    assert found[0].severity == cd.Severity.HIGH


def test_attribute_gauge_at_module_scope_is_rejected(tmp_path):
    src = 'import prometheus_client\n\nDEPTH = prometheus_client.Gauge("depth", "doc")\n'
    assert [v.line for v in _o001(tmp_path, src)] == [3]


def test_aliased_import_at_module_scope_is_rejected(tmp_path):
    src = 'from prometheus_client import Counter as C\n\nORDERS = C("orders_total", "doc")\n'
    assert [v.line for v in _o001(tmp_path, src)] == [3]


def test_aliased_module_at_module_scope_is_rejected(tmp_path):
    src = 'import prometheus_client as pc\n\nORDERS = pc.Counter("orders_total", "doc")\n'
    assert [v.line for v in _o001(tmp_path, src)] == [3]


def test_class_body_collector_is_rejected(tmp_path):
    src = 'from prometheus_client import Histogram\n\nclass Adapter:\n    LATENCY = Histogram("latency", "doc")\n'
    assert [v.line for v in _o001(tmp_path, src)] == [4]


def test_collector_inside_a_method_is_accepted(tmp_path):
    src = (
        "from prometheus_client import Counter\n"
        "\n"
        "class Adapter:\n"
        "    def __init__(self):\n"
        '        self.orders = Counter("orders_total", "doc")\n'
    )
    assert _o001(tmp_path, src) == []


def test_collections_counter_at_module_scope_is_accepted(tmp_path):
    src = "from collections import Counter\n\nSEEN = Counter()\n"
    assert _o001(tmp_path, src) == []


def test_qualified_collections_counter_is_accepted(tmp_path):
    src = "import collections\n\nSEEN = collections.Counter()\n"
    assert _o001(tmp_path, src) == []


def test_collections_counter_imported_after_prometheus_counter_is_accepted(tmp_path):
    src = "from prometheus_client import Counter\nfrom collections import Counter\n\nSEEN = Counter()\n"
    assert _o001(tmp_path, src) == []


@pytest.mark.parametrize("kind", ["Counter", "Gauge", "Histogram", "Summary", "Info", "Enum"])
def test_every_collector_kind_is_rejected(tmp_path, kind):
    src = f'from prometheus_client import {kind}\n\nM = {kind}("m", "doc")\n'
    assert [v.line for v in _o001(tmp_path, src)] == [3]


@pytest.mark.parametrize("module", ["prometheus_client", "prometheus_client.metrics", "prometheus_client.core"])
def test_every_public_home_of_the_collectors_is_rejected(tmp_path, module):
    src = f'from {module} import Gauge\n\nM = Gauge("m", "doc")\n'
    assert [v.line for v in _o001(tmp_path, src)] == [3]


def test_submodule_attribute_chain_is_rejected(tmp_path):
    src = 'import prometheus_client.metrics\n\nM = prometheus_client.metrics.Counter("m", "doc")\n'
    assert [v.line for v in _o001(tmp_path, src)] == [3]


def test_star_import_is_rejected(tmp_path):
    src = 'from prometheus_client import *\n\nM = Counter("m", "doc")\n'
    assert [v.line for v in _o001(tmp_path, src)] == [3]


def test_try_except_import_guard_does_not_hide_the_collector(tmp_path):
    src = (
        "try:\n"
        "    from prometheus_client import Counter\n"
        '    CHECKS: Counter | None = Counter("checks_total", "doc", ["result"])\n'
        "except ImportError:\n"
        "    CHECKS = None\n"
    )
    assert [v.line for v in _o001(tmp_path, src)] == [3]


def test_alias_assigned_to_a_name_is_followed(tmp_path):
    src = 'from prometheus_client import Counter\n\nFactory = Counter\nM = Factory("m", "doc")\n'
    assert [v.line for v in _o001(tmp_path, src)] == [4]


def test_collector_nested_in_a_module_level_expression_is_rejected(tmp_path):
    src = 'from prometheus_client import Counter\n\nBY_SIDE = {s: Counter(f"{s}_total", "doc") for s in ("buy", "sell")}\n'
    assert [v.line for v in _o001(tmp_path, src)] == [3]


def test_collector_in_a_default_argument_is_rejected(tmp_path):
    src = 'from prometheus_client import Counter\n\ndef f(c=Counter("m", "doc")):\n    return c\n'
    assert [v.line for v in _o001(tmp_path, src)] == [3]


def test_collector_in_a_decorator_is_rejected(tmp_path):
    src = (
        "from prometheus_client import Counter\n"
        "\n"
        "def deco(c):\n"
        "    return lambda fn: fn\n"
        "\n"
        '@deco(Counter("m", "doc"))\n'
        "def f():\n"
        "    return 1\n"
    )
    assert [v.line for v in _o001(tmp_path, src)] == [6]


def test_collector_inside_a_function_with_a_local_import_is_accepted(tmp_path):
    src = 'def build():\n    from prometheus_client import Gauge\n    return Gauge("m", "doc")\n'
    assert _o001(tmp_path, src) == []


def test_collector_inside_a_nested_function_or_lambda_is_accepted(tmp_path):
    src = (
        "from prometheus_client import Counter\n"
        "\n"
        "def outer():\n"
        "    def inner():\n"
        '        return Counter("m", "doc")\n'
        "    return inner\n"
        "\n"
        'make = lambda: Counter("n", "doc")\n'
    )
    assert _o001(tmp_path, src) == []


def test_collector_inside_an_async_method_is_accepted(tmp_path):
    src = (
        "from prometheus_client import Counter\n"
        "\n"
        "class A:\n"
        "    async def run(self):\n"
        '        return Counter("m", "doc")\n'
    )
    assert _o001(tmp_path, src) == []


def test_import_and_type_use_without_a_call_is_accepted(tmp_path):
    src = (
        "from prometheus_client import Counter, Gauge\n"
        "\n"
        "def read(metric: Counter) -> bool:\n"
        "    return isinstance(metric, (Counter, Gauge))\n"
    )
    assert _o001(tmp_path, src) == []


def test_a_user_class_named_like_a_collector_is_accepted(tmp_path):
    src = "class Counter:\n    pass\n\nSEEN = Counter()\n"
    assert _o001(tmp_path, src) == []


def test_a_relative_import_named_like_a_collector_is_accepted(tmp_path):
    src = "from .counters import Counter\n\nSEEN = Counter()\n"
    assert _o001(tmp_path, src) == []


def test_code_outside_the_platform_package_is_out_of_scope(tmp_path):
    src = 'from prometheus_client import Counter\n\nM = Counter("m", "doc")\n'
    assert _o001(tmp_path, src, rel="scripts/exporter.py") == []


def test_test_files_are_out_of_scope(tmp_path):
    src = 'from prometheus_client import Counter\n\nM = Counter("m", "doc")\n'
    assert _o001(tmp_path, src, rel="src/hft_platform/execution/test_example.py") == []


def test_the_rule_is_blocking_in_the_default_ci_mode(tmp_path):
    src = 'from prometheus_client import Counter\n\nM = Counter("m", "doc")\n'
    found = _o001(tmp_path, src)
    assert "HFT-O001" in cd._BLOCKING_RULES
    assert cd.should_fail(found) is True
    assert cd.should_fail([]) is False


def test_ci_scan_exits_nonzero_on_a_bad_tree_and_zero_on_a_legal_one(tmp_path, monkeypatch):
    bad = tmp_path / "bad"
    good = tmp_path / "good"
    (bad / "src" / "hft_platform").mkdir(parents=True)
    (good / "src" / "hft_platform").mkdir(parents=True)
    (bad / "src" / "hft_platform" / "m.py").write_text('from prometheus_client import Gauge\n\nG = Gauge("g", "doc")\n')
    (good / "src" / "hft_platform" / "m.py").write_text(
        'from prometheus_client import Gauge\n\ndef build():\n    return Gauge("g", "doc")\n'
    )
    monkeypatch.chdir(bad)
    assert cd.main(["--ci"]) == 1
    monkeypatch.chdir(good)
    assert cd.main(["--ci"]) == 0


def test_files_mode_exits_nonzero_on_a_bad_file(tmp_path, monkeypatch):
    target = tmp_path / "src" / "hft_platform" / "m.py"
    target.parent.mkdir(parents=True)
    target.write_text('from prometheus_client import Counter\n\nC = Counter("c", "doc")\n')
    monkeypatch.chdir(tmp_path)
    assert cd.main(["--files", "src/hft_platform/m.py"]) == 1
