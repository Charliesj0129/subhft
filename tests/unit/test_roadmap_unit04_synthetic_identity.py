"""Synthetic identities and their events must use the same timestamp."""

from unittest.mock import patch

from hft_platform.execution.normalizer import ExecutionNormalizer, RawExecEvent


def test_synthetic_fill_identity_missing_timestamp_matches_event():
    normalizer = ExecutionNormalizer()
    raw = RawExecEvent(
        "deal",
        {
            "ordno": "order",
            "code": "TEST",
            "action": "Buy",
            "price": 100,
            "quantity": 1,
            "account_id": "test",
            "custom_field": "strategy",
        },
        1,
    )
    with patch.object(normalizer, "_normalize_ts_ns", side_effect=[101, 102]) as normalize_ts:
        fill = normalizer.normalize_fill(raw)
    assert fill is not None
    assert fill.fill_id.endswith(f"|{fill.match_ts_ns}")
    normalize_ts.assert_called_once_with(None, reject_nonfinite=True)
