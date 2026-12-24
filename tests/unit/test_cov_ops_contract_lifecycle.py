"""Coverage tests for hft_platform.ops.contract_lifecycle.register_expiry."""

from __future__ import annotations

from datetime import date
from unittest.mock import AsyncMock, MagicMock

import pytest

from hft_platform.notifications.alert import AlertSeverity
from hft_platform.ops.contract_lifecycle import ContractLifecycleManager


def _manager(alert_callback: AsyncMock) -> ContractLifecycleManager:
    return ContractLifecycleManager(contracts_runtime=MagicMock(), alert_callback=alert_callback)


@pytest.mark.asyncio
async def test_registered_expiry_is_monitored_and_alerts_at_warn_threshold() -> None:
    callback = AsyncMock()
    manager = _manager(callback)
    manager.register_expiry("TXFL6", date(2026, 12, 16))

    await manager.check_expiries(date(2026, 12, 15))

    callback.assert_awaited_once()
    alert = callback.call_args.args[0]
    assert alert.severity == AlertSeverity.WARN
    assert alert.metadata == {"symbol": "TXFL6", "expiry": "2026-12-16", "days_until": 1}
    assert alert.dedup_key == "expiry:TXFL6:1"


@pytest.mark.asyncio
async def test_register_expiry_overwrites_previous_date() -> None:
    callback = AsyncMock()
    manager = _manager(callback)
    manager.register_expiry("TXFL6", date(2026, 12, 16))
    manager.register_expiry("TXFL6", date(2026, 12, 30))

    await manager.check_expiries(date(2026, 12, 15))

    callback.assert_not_awaited()
    assert manager._known_expiries == {"TXFL6": date(2026, 12, 30)}


@pytest.mark.asyncio
async def test_unregistered_symbol_never_alerts() -> None:
    callback = AsyncMock()
    manager = _manager(callback)

    await manager.check_expiries(date(2026, 12, 15))

    callback.assert_not_awaited()
