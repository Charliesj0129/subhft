"""manual_latches: release paths that must change nothing.

A release that finds no latch reports False and writes no audit line; an engine
release without a reason raises and leaves the latch on disk. Both leave the
stop exactly as it was.
"""

from __future__ import annotations

import pytest

from hft_platform.risk import manual_latches


def test_release_returns_false_and_writes_no_audit_when_latch_is_absent(tmp_path):
    released = manual_latches.release(
        manual_latches.DAILY_LOSS, token="whatever", reason="books agree", actor="op", directory=tmp_path
    )

    assert released is False
    assert not (tmp_path / manual_latches.AUDIT_FILE).exists()
    assert manual_latches.active(tmp_path) == {}


def test_release_when_returns_false_without_evaluating_the_condition_when_latch_is_absent(tmp_path):
    evaluated: list[object] = []

    released = manual_latches.release_when(
        manual_latches.DAILY_LOSS,
        lambda record: evaluated.append(record) or True,
        reason="trading day rolled",
        actor="engine",
        directory=tmp_path,
    )

    assert released is False
    assert evaluated == []
    assert not (tmp_path / manual_latches.AUDIT_FILE).exists()


def test_release_with_blank_reason_raises_even_when_latch_is_absent(tmp_path):
    with pytest.raises(ValueError, match="needs a reason"):
        manual_latches.release(manual_latches.DAILY_LOSS, token="t", reason="   ", actor="op", directory=tmp_path)


def test_release_when_condition_true_but_reason_blank_keeps_the_latch(tmp_path):
    manual_latches.activate(manual_latches.DAILY_LOSS, "DAILY_LOSS_LIMIT", actor="engine", directory=tmp_path)

    with pytest.raises(ValueError, match="needs a reason"):
        manual_latches.release_when(
            manual_latches.DAILY_LOSS,
            lambda record: True,
            reason="  ",
            actor="engine",
            directory=tmp_path,
        )

    assert manual_latches.active(tmp_path) == {"daily_loss": "DAILY_LOSS_LIMIT"}
    assert not (tmp_path / manual_latches.AUDIT_FILE).exists()


def test_release_when_condition_true_with_reason_audits_then_removes(tmp_path):
    manual_latches.activate(manual_latches.DAILY_LOSS, "DAILY_LOSS_LIMIT", actor="engine", directory=tmp_path)

    released = manual_latches.release_when(
        manual_latches.DAILY_LOSS,
        lambda record: record["reason"] == "DAILY_LOSS_LIMIT",
        reason="trading day rolled",
        actor="engine",
        directory=tmp_path,
    )

    assert released is True
    assert manual_latches.active(tmp_path) == {}
    audit_lines = (tmp_path / manual_latches.AUDIT_FILE).read_text(encoding="utf-8").splitlines()
    assert len(audit_lines) == 1
    assert '"reason": "trading day rolled"' in audit_lines[0]


def test_release_when_condition_false_keeps_the_latch_and_writes_no_audit(tmp_path):
    manual_latches.activate(manual_latches.RECONCILIATION_MISMATCH, "drift", actor="engine", directory=tmp_path)

    released = manual_latches.release_when(
        manual_latches.RECONCILIATION_MISMATCH,
        lambda record: False,
        reason="books agree",
        actor="engine",
        directory=tmp_path,
    )

    assert released is False
    assert manual_latches.active(tmp_path) == {"reconciliation_mismatch": "drift"}
    assert not (tmp_path / manual_latches.AUDIT_FILE).exists()
