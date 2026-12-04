"""Branch test for order/circuit_breaker.py: idle eviction makes room under the cap."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from hft_platform.order.circuit_breaker import StrategyCircuitBreakerManager


def _manager(**kwargs) -> StrategyCircuitBreakerManager:
    with patch("hft_platform.order.circuit_breaker.MetricsRegistry") as registry:
        registry.get.return_value = MagicMock()
        return StrategyCircuitBreakerManager(default_threshold=3, default_timeout_s=30, **kwargs)


def test_get_breaker_evicts_idle_breakers_then_creates_real_breaker_at_cap():
    manager = _manager(max_strategies=2, strategy_limits={"fresh": {"cb_threshold": 9, "cb_timeout_s": 77}})
    idle_a = manager.get_breaker("idle_a")
    idle_b = manager.get_breaker("idle_b")

    fresh = manager.get_breaker("fresh")

    assert fresh is not idle_a
    assert fresh is not idle_b
    assert set(manager._breakers) == {"fresh"}
    assert manager.get_breaker("fresh") is fresh
    assert fresh.threshold == 9
    assert fresh.timeout_s == 77
    assert fresh.is_open() is False


def test_get_breaker_keeps_failing_breaker_and_returns_open_temp_when_no_room():
    manager = _manager(max_strategies=1)
    assert manager.record_failure("hot") is False
    manager.record_failure("hot")
    assert manager.record_failure("hot") is True
    assert manager.is_open("hot") is True

    overflow = manager.get_breaker("newcomer")

    assert overflow is not manager.get_breaker("hot")
    assert manager.is_open("hot") is True
    assert overflow.record_failure() is True
