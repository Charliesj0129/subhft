"""A failed position query at boot needs no person when the platform's own book was read in full."""

from __future__ import annotations

import pytest

from hft_platform.risk import manual_latches
from tests.unit.test_cov_services_system_run import (
    _drive,
    _engage,
    _full_plane,
    _Recovery,
    _Runner,
    _Verifier,
    harness,  # noqa: F401
)


@pytest.mark.asyncio
async def test_an_outage_does_not_latch_a_book_the_checkpoint_gave_in_full(harness, monkeypatch):  # noqa: F811
    verifier = _Verifier(result=_Recovery(halted=True, source="checkpoint_only"))
    system = _full_plane(harness, startup_verifier=verifier)
    _engage(monkeypatch, _Runner())

    started = await _drive(system)

    assert "auto_recovery" in started
    assert manual_latches.active() == {}
