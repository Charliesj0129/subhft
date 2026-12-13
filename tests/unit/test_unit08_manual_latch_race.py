from __future__ import annotations

import threading
from pathlib import Path

import pytest

from hft_platform.risk import manual_latches


def test_manual_latch_new_activation_survives_concurrent_conditional_release(tmp_path: Path) -> None:
    name = manual_latches.RECONCILIATION_MISMATCH
    manual_latches.activate(name, "old discrepancy", actor="engine", directory=tmp_path)
    started = threading.Event()
    finished = threading.Event()

    def reactivate() -> None:
        started.set()
        try:
            manual_latches.activate(name, "new discrepancy", actor="engine", directory=tmp_path)
        finally:
            finished.set()

    thread = threading.Thread(target=reactivate, daemon=True)

    def condition(_record: object) -> bool:
        thread.start()
        assert started.wait(1)

        finished.wait(0.05)
        return True

    assert manual_latches.release_when(name, condition, reason="books matched", actor="engine", directory=tmp_path)
    thread.join(1)
    assert not thread.is_alive()
    assert manual_latches.active(tmp_path) == {name: "new discrepancy"}


def test_manual_latch_conditional_release_preserves_latch_when_audit_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = manual_latches.RECONCILIATION_MISMATCH
    manual_latches.activate(name, "discrepancy", actor="engine", directory=tmp_path)

    def fail_audit(*_args, **_kwargs):
        raise OSError("audit unavailable")

    monkeypatch.setattr(manual_latches.release_audit, "append", fail_audit)
    with pytest.raises(OSError, match="audit unavailable"):
        manual_latches.release_when(name, lambda _record: True, reason="matched", actor="engine", directory=tmp_path)
    assert manual_latches.active(tmp_path) == {name: "discrepancy"}


def test_manual_latch_conditional_release_rejects_unmet_condition(tmp_path: Path) -> None:
    name = manual_latches.RECONCILIATION_MISMATCH
    manual_latches.activate(name, "discrepancy", actor="engine", directory=tmp_path)
    assert not manual_latches.release_when(
        name, lambda _record: False, reason="not matched", actor="engine", directory=tmp_path
    )
    assert manual_latches.active(tmp_path) == {name: "discrepancy"}
    assert not (tmp_path / manual_latches.AUDIT_FILE).exists()
