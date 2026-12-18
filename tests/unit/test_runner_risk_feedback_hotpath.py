"""Every RiskFeedback the runner hands a strategy must also reach the hot path.

The compiled R47 keeps its own pending counters. A feedback that releases the
Python strategy's pending slot but never reaches the kernel leaves the kernel
blocked, and the shadow lockstep then logs "Python quotes, kernel does not"
until the next reseed. Two such paths existed: the TrackGate session filter and
the inline fallback when the rejection sink is full.
"""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from hft_platform.contracts.strategy import RiskFeedback, Side
from hft_platform.ops.session_governor import SessionPhase, TrackGate

SRC = Path(__file__).resolve().parents[2] / "src" / "hft_platform"

# The only places allowed to call `.on_risk_feedback(...)` directly.
# StrategyRunner._deliver_risk_feedback is the shared delivery point;
# HotpathAssembly._apply_kernel_release tells the Python strategy about a
# kernel-side release and pushes the kernel feedback itself.
ALLOWED_DIRECT_CALLERS = {
    ("strategy/runner.py", "_deliver_risk_feedback"),
    ("hotpath/assembly.py", "_apply_kernel_release"),
}


def _make_bus():
    bus = MagicMock()

    async def _gen():
        if False:
            yield None

    bus.consume.return_value = _gen()
    return bus


class _FeedbackStrategy:
    def __init__(self, sid: str = "s1", symbol: str = "TSMC") -> None:
        self.strategy_id = sid
        self.symbols = {symbol}
        self.enabled = True
        self.required_features: list = []
        self.required_feature_profile = None
        self.feedback: list[RiskFeedback] = []
        self._return_value: list = []

    def handle_event(self, ctx, event):
        return self._return_value

    def on_risk_feedback(self, feedback: RiskFeedback) -> None:
        self.feedback.append(feedback)


def _fake_hotpath() -> MagicMock:
    hotpath = MagicMock()
    hotpath.before_event.return_value = None
    hotpath.after_strategy.return_value = False
    return hotpath


@pytest.fixture(autouse=True)
def _patch_env(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_STRATEGY_CONFIG", str(tmp_path / "empty.yaml"))
    (tmp_path / "empty.yaml").write_text("strategies: []\n")
    monkeypatch.setenv("HFT_STRATEGY_FEATURE_COMPAT_FAIL_FAST", "0")


@pytest.fixture()
def runner():
    m = MagicMock()
    m.strategy_latency_ns.labels.return_value = MagicMock()
    m.strategy_intents_total.labels.return_value = MagicMock()
    with patch("hft_platform.strategy.runner.MetricsRegistry") as mr:
        mr.get.return_value = m
        with patch("hft_platform.strategy.runner.LatencyRecorder") as lr:
            lr.get.return_value = MagicMock()
            from hft_platform.strategy.runner import StrategyRunner

            rq = MagicMock(spec=["put_nowait"])
            yield StrategyRunner(bus=_make_bus(), risk_queue=rq)


def _feedback(reason: str = "REJECTED") -> RiskFeedback:
    return RiskFeedback(
        intent_id=7,
        strategy_id="s1",
        symbol="TSMC",
        reason_code=reason,
        timestamp_ns=0,
        side=Side.BUY,
        was_approved=False,
    )


def test_deliver_risk_feedback_reaches_strategy_then_hotpath(runner):
    calls: list[str] = []
    strat = _FeedbackStrategy()
    strat.on_risk_feedback = lambda fb: calls.append("strategy")  # type: ignore[method-assign]
    hotpath = MagicMock()
    hotpath.on_risk_feedback.side_effect = lambda fb: calls.append("hotpath")
    runner.hotpath_assembly = hotpath
    fb = _feedback()

    runner._deliver_risk_feedback((strat,), fb)

    assert calls == ["strategy", "hotpath"]
    hotpath.on_risk_feedback.assert_called_once_with(fb)


def test_deliver_risk_feedback_without_hotpath_only_reaches_strategy(runner):
    strat = _FeedbackStrategy()
    fb = _feedback()

    runner._deliver_risk_feedback((strat,), fb)

    assert strat.feedback == [fb]


@pytest.mark.asyncio
async def test_track_gate_filtered_new_intent_notifies_hotpath(runner):
    strat = _FeedbackStrategy()
    typed_new = ("typed_intent_v1", 1, "s1", "TSMC", 1, 1, 1000000, 1, 0, "", 0, 0, "", "", "", 0)
    strat._return_value = [typed_new]
    runner.register(strat)
    runner._typed_intent_fastpath = True
    runner._risk_submit_typed = MagicMock()
    gate = TrackGate()
    gate.register_symbol("TSMC", "stock")
    gate.set_track_phase("stock", SessionPhase.CLOSE_ONLY)
    runner.track_gate = gate
    hotpath = _fake_hotpath()
    runner.hotpath_assembly = hotpath

    await runner.process_event(SimpleNamespace(symbol="TSMC", ts=0))

    runner._risk_submit_typed.assert_not_called()
    assert [fb.reason_code for fb in strat.feedback] == ["TRACK_GATE_SESSION_FILTERED"]
    sent = [c.args[0] for c in hotpath.on_risk_feedback.call_args_list]
    assert [fb.reason_code for fb in sent] == ["TRACK_GATE_SESSION_FILTERED"]
    assert sent[0] is strat.feedback[0]


@pytest.mark.asyncio
async def test_rejection_consumer_notifies_hotpath_once_per_feedback(runner):
    strat = _FeedbackStrategy()
    runner.register(strat)
    hotpath = MagicMock()
    runner.hotpath_assembly = hotpath
    queue: asyncio.Queue = asyncio.Queue()
    runner._rejection_queue = queue
    fb = _feedback()
    await queue.put(fb)

    task = asyncio.create_task(runner._run_rejection_consumer())
    await asyncio.wait_for(queue.join(), timeout=2)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)

    assert strat.feedback == [fb]
    hotpath.on_risk_feedback.assert_called_once_with(fb)


def _direct_on_risk_feedback_calls() -> list[tuple[str, str, int]]:
    found: list[tuple[str, str, int]] = []
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))
        stack: list[str] = []

        class _Visitor(ast.NodeVisitor):
            def _visit_func(self, node):
                stack.append(node.name)
                self.generic_visit(node)
                stack.pop()

            visit_FunctionDef = _visit_func
            visit_AsyncFunctionDef = _visit_func

            def visit_Call(self, node):
                func = node.func
                if isinstance(func, ast.Attribute) and func.attr == "on_risk_feedback":
                    found.append((rel, stack[-1] if stack else "<module>", node.lineno))
                self.generic_visit(node)

        _Visitor().visit(tree)
    return found


def test_every_risk_feedback_caller_goes_through_the_shared_delivery_point():
    """A new direct `.on_risk_feedback(` call would skip the hot path; route it via _deliver_risk_feedback."""
    offenders = [
        (rel, func, line)
        for rel, func, line in _direct_on_risk_feedback_calls()
        if (rel, func) not in ALLOWED_DIRECT_CALLERS
    ]
    assert offenders == []


def test_shared_delivery_point_still_exists():
    """Guard the allowlist itself: renaming the delivery point must update this test, not silently pass."""
    callers = {(rel, func) for rel, func, _line in _direct_on_risk_feedback_calls()}
    assert ("strategy/runner.py", "_deliver_risk_feedback") in callers
