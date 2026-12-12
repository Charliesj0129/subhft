"""Drain ordering contracts: feedback budget and after-event gating on the real hot-path engine."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from hft_platform.hotpath import layout as L
from hft_platform.hotpath.engine import HotPathEngine
from hft_platform.hotpath.ingest import QuotePacker
from hft_platform.hotpath.r47 import ST_CTX_POS
from hft_platform.hotpath.ring import TAIL
from tests.unit.hotpath._r47_lockstep import clear_engine_env
from tests.unit.hotpath.test_hotpath_assembly import LIVE_PARAMS

pytestmark = [pytest.mark.usefixtures("compiled_kernels"), pytest.mark.timeout(func_only=True)]


def _tick(code="TMFL6", volume=1):
    return SimpleNamespace(code=code, ts=0, close=100.15, volume=volume)


@pytest.fixture
def engine(monkeypatch):
    clear_engine_env(monkeypatch)
    eng = HotPathEngine(["TMFL6"], [10000], LIVE_PARAMS, manual_clock=True)
    yield eng
    eng.stop()


def test_drain_processes_event_when_feedback_is_gated_behind_a_later_event(engine):
    """A feedback record whose after_event lies beyond the queued event must not block that event."""
    packer = QuotePacker(engine.events, engine.symbol_ids, engine.scales, control=engine.ctl)
    assert packer.push_payload(_tick())
    assert engine.push_feedback(L.FBK_CTX_POS, 0, v0=7, after_event=2)
    assert engine.drain() == 1
    assert int(engine.events.cursors[TAIL]) == 1
    assert engine.events.depth() == 0
    assert engine.total_events == 1
    assert engine.feedback.depth() == 1
    assert engine.state["st"][0, ST_CTX_POS] == 0


def test_feedback_budget_exhaustion_defers_event_until_next_drain(engine):
    """Once max_feedback is spent with records still due, drain returns before the event and keeps the rest queued."""
    packer = QuotePacker(engine.events, engine.symbol_ids, engine.scales, control=engine.ctl)
    assert engine.push_feedback(L.FBK_CTX_POS, 0, v0=1)
    assert engine.push_feedback(L.FBK_CTX_POS, 0, v0=2)
    assert packer.push_payload(_tick())
    assert engine.drain(1, 1) == 0
    assert engine.events.depth() == 1
    assert engine.feedback.depth() == 1
    assert engine.state["st"][0, ST_CTX_POS] == 1
    assert engine.total_events == 0
    assert engine.drain() == 1
    assert engine.events.depth() == 0
    assert engine.feedback.depth() == 0
    assert engine.state["st"][0, ST_CTX_POS] == 2
    assert engine.total_events == 1
