from __future__ import annotations

from pathlib import Path

import pytest

from hft_platform.risk import manual_latches


def test_manual_latch_rejects_stale_token_when_activation_timestamp_repeats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(manual_latches.timebase, "now_ns", lambda: 123)
    name = manual_latches.DAILY_LOSS
    assert manual_latches.activate(name, "loss", actor="engine", directory=tmp_path)
    old_token = manual_latches.tokens(tmp_path)[name]
    assert manual_latches.release(name, token=old_token, reason="reviewed", actor="operator", directory=tmp_path)
    assert manual_latches.activate(name, "loss", actor="engine", directory=tmp_path)
    new_token = manual_latches.tokens(tmp_path)[name]
    with pytest.raises(ValueError, match="does not match"):
        manual_latches.release(name, token=old_token, reason="reviewed", actor="operator", directory=tmp_path)
    assert name in manual_latches.active(tmp_path)
    assert new_token != old_token
