"""A slow journal confirmation refuses one command, not every command until the next restart."""

from __future__ import annotations

import asyncio
import time

import pytest

from hft_platform.contracts.strategy import IntentType, OrderCommand, OrderIntent, Side, StormGuardState
from hft_platform.risk.admission import SharedAdmission
from hft_platform.risk.admission_journal import AdmissionJournal


def _command(number: int) -> OrderCommand:
    intent = OrderIntent(number, "S", "TMFA7", IntentType.NEW, Side.BUY, 100, 1)
    return OrderCommand(number, intent, 0, StormGuardState.NORMAL)


def _shared(journal) -> SharedAdmission:
    return SharedAdmission(lambda: "acc", lambda *_: 0, lambda _: 5, lambda _: False, journal=journal)


@pytest.mark.asyncio
async def test_a_frozen_loop_does_not_end_admission(tmp_path):
    journal = AdmissionJournal(tmp_path)
    await journal.start()
    shared = _shared(journal)
    first, second = _command(1), _command(2)
    try:
        assert shared.admit(first)[0] and shared.admit(second)[0]
        sending = asyncio.create_task(shared.authorize_send(first, lambda: True))
        await asyncio.sleep(0)
        time.sleep(1.2)
        await sending
        assert await shared.authorize_send(second, lambda: True) is True
        assert shared.admit(_command(3)) == (True, "OK")
    finally:
        journal.close()
