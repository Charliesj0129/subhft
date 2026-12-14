"""Collector failure isolation must never suppress execution work."""

import ast
from pathlib import Path

import pytest


def _single_write(node: ast.With) -> bool:
    if len(node.items) != 1 or len(node.body) != 1 or not isinstance(node.body[0], ast.Expr):
        return False
    call = node.body[0].value
    if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
        return False
    if call.func.attr not in {"inc", "set", "observe"}:
        return False
    target = call.func.value
    if isinstance(target, ast.Call) and isinstance(target.func, ast.Attribute) and target.func.attr == "labels":
        target = target.func.value
    if ast.unparse(target) not in {"self._drop_metric", "self._error_metric"} and (
        not isinstance(target, ast.Attribute)
        or ast.unparse(target.value)
        not in {
            "self.metrics",
            "MetricsRegistry.get()",
        }
    ):
        return False
    for expr in ast.walk(call):
        if isinstance(expr, (ast.Await, ast.Yield, ast.YieldFrom, ast.NamedExpr)):
            return False
        if isinstance(expr, ast.Call) and expr is not call and expr is not call.func.value:
            if ast.unparse(expr.func) not in {"len", "timebase.now_s", "OrderStatus", "MetricsRegistry.get"}:
                return False
    return True


def _violations(source: str) -> list[int]:
    tree = ast.parse(source)
    protected = set()
    errors = []
    for node in ast.walk(tree):
        if isinstance(node, ast.With) and any(ast.unparse(item.context_expr) == "metric_write" for item in node.items):
            if not _single_write(node):
                errors.append(node.lineno)
            protected.update(ast.walk(node))
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "recover_fill_gaps":
            protected.update(
                x
                for x in ast.walk(node)
                if isinstance(x, ast.Call) and ast.unparse(x) == "self.metrics.execution_router_errors_total.inc()"
            )
        if isinstance(node, ast.Call) and node not in protected and isinstance(node.func, ast.Attribute):
            if ast.unparse(node.func).startswith(
                ("self.metrics.", "MetricsRegistry.get().", "self._drop_metric.", "self._error_metric.")
            ):
                errors.append(node.lineno)
    return errors


@pytest.mark.parametrize(
    "module", ["execution/router", "execution/normalizer", "execution/fill_dlq", "diagnostics/trace"]
)
def test_execution_metric_scopes(module):
    path = Path(__file__).resolve().parents[2] / "src/hft_platform" / f"{module}.py"
    assert _violations(path.read_text()) == []


@pytest.mark.parametrize(
    "code",
    [
        "self.metrics.counter.inc()",
        "with metric_write: self.position_store.on_fill(fill)",
        "with metric_write: self.metrics.counter.inc(self.commit())",
        "with metric_write: self.metrics.counter.inc(); self.commit()",
        "with metric_write: self.metrics.counter.inc(await pending)",
        "with metric_write: self.metrics.counter.labels(x=mutate()).inc()",
        "with metric_write: self.metrics.counter.reset()",
    ],
)
def test_reject_unsafe_scope(code):
    assert _violations(code)


def test_allow_scoped_label_and_counter():
    assert not _violations("with metric_write: self.metrics.events.labels(topic=topic).inc(len(rows))")
