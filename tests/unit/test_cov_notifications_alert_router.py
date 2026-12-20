"""Coverage tests for notifications/alert_router.py severity routing fall-through."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from hft_platform.notifications.alert import Alert
from hft_platform.notifications.alert_router import AlertRouter


@pytest.mark.asyncio
async def test_alert_with_severity_below_info_is_neither_sent_batched_nor_escalated(tmp_path):
    telegram = AsyncMock()
    webhook = AsyncMock()
    router = AlertRouter(
        telegram_sender=telegram,
        webhook_sender=webhook,
        silence_config_path=tmp_path / "absent_silence.yaml",
    )
    alert = Alert(
        alert_id="odd",
        severity=-1,
        category="ops",
        source="test",
        title="Unclassified",
        detail="severity outside the enum",
        ts_ns=1,
        dedup_key=None,
        metadata=None,
    )

    await router.emit(alert)

    telegram.send.assert_not_awaited()
    webhook.send.assert_not_awaited()
    assert router.active_alerts() == []
    await router.flush_info_batch()
    telegram.send.assert_not_awaited()
