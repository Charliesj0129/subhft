"""Branch tests for order/shadow.py: the metrics registry is optional.

A ShadowOrderSink must keep intercepting (counter, record, writer) when the
metrics registry is missing or lacks the shadow gauges; a metrics problem must
never swallow a shadow record.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from hft_platform.contracts.strategy import IntentType, OrderIntent, Side
from hft_platform.order.shadow import ShadowOrderSink


def _intent(intent_id: int = 7) -> OrderIntent:
    return OrderIntent(
        intent_id=intent_id,
        strategy_id="r47",
        symbol="TMFL6",
        intent_type=IntentType.NEW,
        side=Side.SELL,
        price=215_000_000,
        qty=2,
    )


@pytest.mark.parametrize("metrics", [None, SimpleNamespace()], ids=["no_registry", "registry_without_gauges"])
def test_shadow_sink_init_survives_missing_shadow_gauge(metrics):
    with patch("hft_platform.order.shadow._get_metrics", return_value=metrics):
        sink = ShadowOrderSink(enabled=True)

    assert sink.enabled is True
    assert sink.counter == 0


@pytest.mark.parametrize("metrics", [None, SimpleNamespace()], ids=["no_registry", "registry_without_counter"])
def test_shadow_intercept_records_order_when_metrics_unavailable(metrics):
    writer = MagicMock()
    with patch("hft_platform.order.shadow._get_metrics", return_value=metrics):
        sink = ShadowOrderSink(enabled=True, writer=writer)
        record = sink.intercept(_intent(intent_id=11))

    assert sink.counter == 1
    assert record["shadow"] is True
    assert record["intent_id"] == "11"
    assert record["price"] == 215_000_000
    assert record["qty"] == 2
    assert record["side"] == "SELL"
    assert record["intent_type"] == "NEW"
    writer.add.assert_called_once_with(record)


def test_shadow_intercept_increments_counter_per_intent_without_writer():
    with patch("hft_platform.order.shadow._get_metrics", return_value=None):
        sink = ShadowOrderSink(enabled=True)
        first = sink.intercept(_intent(intent_id=1))
        second = sink.intercept(_intent(intent_id=2))

    assert sink.counter == 2
    assert first["intent_id"] == "1"
    assert second["intent_id"] == "2"
    assert second["ts_ns"] >= first["ts_ns"]
