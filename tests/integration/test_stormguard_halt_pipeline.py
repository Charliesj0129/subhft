"""Integration tests for the HALT policy at the gateway and for feature recovery."""

from unittest.mock import MagicMock, patch

import pytest

from hft_platform.contracts.strategy import (
    IntentType,
    OrderCommand,
    OrderIntent,
    Side,
    StormGuardState,
)
from hft_platform.risk.storm_guard import StormGuard

pytestmark = pytest.mark.usefixtures("order_rtt_single_sample")

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_metrics():
    with patch("hft_platform.risk.storm_guard.MetricsRegistry.get") as mock_get:
        registry = MagicMock()
        registry.stormguard_mode.labels.return_value = MagicMock()
        registry.stormguard_transitions_total.labels.return_value = MagicMock()
        mock_get.return_value = registry
        yield registry


def _make_intent(
    strategy_id: str = "default_strat",
    intent_type: IntentType = IntentType.NEW,
    symbol: str = "TXFD6",
    reason: str = "",
) -> OrderIntent:
    return OrderIntent(
        intent_id=1,
        strategy_id=strategy_id,
        symbol=symbol,
        intent_type=intent_type,
        side=Side.BUY,
        price=200000000,
        qty=1,
        reason=reason,
    )


def _make_command(
    intent: OrderIntent,
    sg_state: StormGuardState = StormGuardState.HALT,
) -> OrderCommand:
    return OrderCommand(
        cmd_id=1,
        intent=intent,
        deadline_ns=0,
        storm_guard_state=sg_state,
    )


# ---------------------------------------------------------------------------
# 2. GatewayPolicy
# ---------------------------------------------------------------------------


class TestGatewayPolicyHalt:
    def test_gateway_policy_halt_blocks_non_cancel(self, mock_metrics):
        from hft_platform.gateway.policy import GatewayPolicy, GatewayPolicyMode

        policy = GatewayPolicy()
        policy.set_halt()
        assert policy.mode == GatewayPolicyMode.HALT

        intent = _make_intent(strategy_id="other_strat")
        allowed, reason = policy.gate(intent, StormGuardState.HALT)
        assert allowed is False
        assert reason == "HALT"

    def test_gateway_policy_cancel_passes_in_halt(self, mock_metrics):
        from hft_platform.gateway.policy import GatewayPolicy

        policy = GatewayPolicy()
        policy.set_halt()
        intent = _make_intent(intent_type=IntentType.CANCEL)
        allowed, reason = policy.gate(intent, StormGuardState.HALT)
        assert allowed is True

    def test_gateway_policy_recovery_degrade_to_normal(self, mock_metrics):
        """GatewayPolicy auto-recovers from DEGRADE to NORMAL when storm clears."""
        from hft_platform.gateway.policy import GatewayPolicy, GatewayPolicyMode

        policy = GatewayPolicy()
        # Enter DEGRADE via storm
        intent = _make_intent()
        policy.gate(intent, StormGuardState.STORM)
        assert policy.mode == GatewayPolicyMode.DEGRADE

        # Storm clears -> NORMAL
        policy.gate(intent, StormGuardState.NORMAL)
        assert policy.mode == GatewayPolicyMode.NORMAL

    def test_gateway_policy_set_normal_after_halt(self, mock_metrics):
        """set_normal() recovers GatewayPolicy from HALT (manual recovery path)."""
        from hft_platform.gateway.policy import GatewayPolicy, GatewayPolicyMode

        policy = GatewayPolicy()
        policy.set_halt()
        assert policy.mode == GatewayPolicyMode.HALT

        policy.set_normal()
        assert policy.mode == GatewayPolicyMode.NORMAL

        intent = _make_intent()
        allowed, _ = policy.gate(intent, StormGuardState.NORMAL)
        assert allowed is True


# ---------------------------------------------------------------------------
# 4. Feature recovery bypass when latency is elevated
# ---------------------------------------------------------------------------


class TestFeatureRecoveryBypass:
    def test_feature_recovery_does_not_deescalate_when_latency_elevated(self, mock_metrics):
        """report_feature_recovery() clears flag but does NOT de-escalate state.

        The regular update() cycle handles de-escalation so that other active
        STORM conditions (latency, drawdown) are respected.
        """
        guard = StormGuard()
        # Enter STORM via latency
        guard.update(latency_us=25000)
        assert guard.state == StormGuardState.STORM

        # Simulate feature failure escalation (additive)
        guard.report_feature_failure(10)
        assert guard.state == StormGuardState.STORM
        assert guard._feature_failure_active is True

        # Wait past recovery hold
        guard._feature_failure_storm_ts -= 10.0

        # Feature recovers — flag cleared but state stays STORM
        # because report_feature_recovery() delegates de-escalation to update()
        guard.report_feature_recovery()
        assert guard._feature_failure_active is False
        # State remains STORM — latency is still elevated
        assert guard.state == StormGuardState.STORM

    def test_feature_recovery_anti_flap_suppresses_fast_recovery(self, mock_metrics):
        """Recovery within hold period is suppressed."""
        guard = StormGuard()
        guard.report_feature_failure(10)
        assert guard._feature_failure_active is True

        # Immediately try recovery — should be suppressed
        guard.report_feature_recovery()
        assert guard._feature_failure_active is True  # Still active
        assert guard.state == StormGuardState.STORM


# ---------------------------------------------------------------------------
# 6. order_halt_skip_total metric has strategy_id label
# ---------------------------------------------------------------------------


class TestOrderHaltSkipMetricLabel:
    def test_order_halt_skip_total_exists(self):
        """order_halt_skip_total counter is defined in MetricsRegistry."""
        from hft_platform.observability.metrics import MetricsRegistry

        registry = MetricsRegistry.get()
        assert hasattr(registry, "order_halt_skip_total"), "order_halt_skip_total not found in MetricsRegistry"
