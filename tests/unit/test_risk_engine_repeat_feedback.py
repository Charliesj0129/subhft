"""A repeat of an intent RiskEngine already handled must not release a pending slot again.

The strategy increments its pending counter once per intent and ``on_risk_feedback``
decrements on the feedback alone. When RiskEngine rejects a repeat of a NEW it already
approved (a live order) or already fed back, the feedback frees a slot that belongs to
the original order or releases the same slot twice.
"""

from __future__ import annotations

import asyncio
from unittest.mock import patch

import pytest

from hft_platform.contracts.strategy import (
    TIF,
    IntentType,
    OrderIntent,
    RiskDecision,
    RiskFeedback,
    Side,
)
from hft_platform.risk.engine import RiskEngine


@pytest.fixture
def engine(tmp_path):
    cfg = tmp_path / "risk.yaml"
    cfg.write_text("risk:\n  max_order_size: 10\n  max_position: 20\n  max_notional: 1000000\n")
    built = RiskEngine(str(cfg), asyncio.Queue(), asyncio.Queue(), position_provider=lambda *_: 0)
    built._rejection_sink = asyncio.Queue()
    return built


def _intent(intent_id: int = 1, key: str = "k-1", intent_type: IntentType = IntentType.NEW) -> OrderIntent:
    return OrderIntent(
        intent_id=intent_id,
        strategy_id="r47_maker",
        symbol="TMFD6",
        intent_type=intent_type,
        side=Side.BUY,
        price=1_000_000,
        qty=1,
        tif=TIF.LIMIT,
        idempotency_key=key,
    )


def _drain(sink: asyncio.Queue) -> list[RiskFeedback]:
    out: list[RiskFeedback] = []
    while not sink.empty():
        out.append(sink.get_nowait())
    return out


async def _run_until_all_evaluated(engine: RiskEngine, verdicts: list[bool], before_each=None) -> None:
    """Feed one verdict per queued intent, then stop the loop after the last one."""
    calls = {"n": 0}

    def evaluate(intent):
        index = calls["n"]
        calls["n"] += 1
        if before_each is not None:
            before_each(index)
        if index == len(verdicts) - 1:
            engine.running = False
        return RiskDecision(
            approved=verdicts[index], intent=intent, reason_code="OK" if verdicts[index] else "TEST_REJECT"
        )

    with patch.object(engine, "evaluate", side_effect=evaluate):
        await asyncio.wait_for(engine.run(), timeout=2)
    assert calls["n"] == len(verdicts)


@pytest.mark.asyncio
async def test_rejection_of_a_fresh_new_still_releases_its_slot_once(engine):
    engine.intent_queue.put_nowait(_intent())

    await _run_until_all_evaluated(engine, [False])

    feedbacks = _drain(engine._rejection_sink)
    assert [(f.intent_id, f.reason_code, f.was_approved) for f in feedbacks] == [(1, "TEST_REJECT", False)]


@pytest.mark.asyncio
async def test_rejection_of_a_repeat_of_an_approved_new_releases_nothing(engine):
    engine.intent_queue.put_nowait(_intent())
    engine.intent_queue.put_nowait(_intent())

    await _run_until_all_evaluated(engine, [True, False])

    assert engine.order_queue.qsize() == 1
    assert _drain(engine._rejection_sink) == []


@pytest.mark.asyncio
async def test_rejection_of_the_same_new_twice_releases_its_slot_once(engine):
    engine.intent_queue.put_nowait(_intent())
    engine.intent_queue.put_nowait(_intent())

    await _run_until_all_evaluated(engine, [False, False])

    feedbacks = _drain(engine._rejection_sink)
    assert [(f.intent_id, f.was_approved) for f in feedbacks] == [(1, False)]
    assert engine.order_queue.empty()


@pytest.mark.asyncio
async def test_rejection_of_a_different_new_after_an_approved_one_still_releases(engine):
    engine.intent_queue.put_nowait(_intent(intent_id=1, key="k-1"))
    engine.intent_queue.put_nowait(_intent(intent_id=2, key="k-2"))

    await _run_until_all_evaluated(engine, [True, False])

    feedbacks = _drain(engine._rejection_sink)
    assert [(f.intent_id, f.reason_code) for f in feedbacks] == [(2, "TEST_REJECT")]


@pytest.mark.asyncio
async def test_halt_block_of_a_repeat_of_an_approved_new_releases_nothing(engine):
    engine.intent_queue.put_nowait(_intent())
    engine.intent_queue.put_nowait(_intent())

    def halt_before_the_repeat(index: int) -> None:
        if index == 1:
            engine.storm_guard.trigger_halt("test")

    await _run_until_all_evaluated(engine, [True, True], before_each=halt_before_the_repeat)

    assert engine.order_queue.qsize() == 1
    assert _drain(engine._rejection_sink) == []


@pytest.mark.asyncio
async def test_halt_block_of_a_fresh_new_still_releases_its_slot(engine):
    engine.intent_queue.put_nowait(_intent())

    def halt_first(index: int) -> None:
        engine.storm_guard.trigger_halt("test")

    await _run_until_all_evaluated(engine, [True], before_each=halt_first)

    feedbacks = _drain(engine._rejection_sink)
    assert [(f.intent_id, f.reason_code) for f in feedbacks] == [(1, "HALT_BLOCKED_POST_APPROVE")]
    assert engine.order_queue.empty()


@pytest.mark.asyncio
async def test_cancel_rejection_is_not_filtered_by_the_new_ledger(engine):
    engine.intent_queue.put_nowait(_intent(intent_type=IntentType.CANCEL))
    engine.intent_queue.put_nowait(_intent(intent_type=IntentType.CANCEL))

    await _run_until_all_evaluated(engine, [False, False])

    assert len(_drain(engine._rejection_sink)) == 2
