"""Post-validator Greeks limit check for RiskEngine."""

from __future__ import annotations

import math
from numbers import Real
from typing import Any, Protocol

from structlog import get_logger

from hft_platform.options.greeks import AggregatedGreeks

logger = get_logger("risk.greeks_limit")


def _finite_number(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, Real) and math.isfinite(value)


class GreeksProvider(Protocol):
    def current_portfolio_greeks(self) -> AggregatedGreeks: ...
    def simulated_greeks_after(self, intent: Any) -> AggregatedGreeks: ...


class GreeksLimitValidator:
    __slots__ = (
        "_provider",
        "_enabled",
        "_valid_limits",
        "_delta_limit",
        "_gamma_limit",
        "_vega_limit",
        "_theta_limit",
    )

    def __init__(self, config: dict, greeks_provider: GreeksProvider | None) -> None:
        limits = config.get("greeks_limits", {})
        self._provider = greeks_provider
        self._enabled = bool(limits.get("enabled", False))
        self._delta_limit = limits.get("net_delta_lots", 999999)
        self._gamma_limit = limits.get("net_gamma_lots", 999999)
        self._vega_limit = limits.get("net_vega_ntd", 999999999)
        self._theta_limit = limits.get("net_theta_ntd", -999999999)
        self._valid_limits = (
            _finite_number(self._delta_limit)
            and _finite_number(self._gamma_limit)
            and _finite_number(self._vega_limit)
            and _finite_number(self._theta_limit)
        )

    def check(self, intent: Any) -> tuple[bool, str]:
        if not self._enabled:
            return (True, "")
        if self._provider is None or not self._valid_limits:
            return (False, "GREEKS_UNAVAILABLE")
        try:
            sim = self._provider.simulated_greeks_after(intent)
            delta = sim.net_delta
            gamma = sim.net_gamma
            vega = sim.net_vega_ntd
            theta = sim.net_theta_ntd
            if not (_finite_number(delta) and _finite_number(gamma) and _finite_number(vega) and _finite_number(theta)):
                return (False, "GREEKS_UNAVAILABLE")
        except Exception as exc:
            logger.warning("greeks_provider_error", error_type=type(exc).__name__)
            return (False, "GREEKS_UNAVAILABLE")
        if abs(delta) > self._delta_limit:
            return (False, "GREEKS_DELTA_LIMIT")
        if abs(gamma) > self._gamma_limit:
            return (False, "GREEKS_GAMMA_LIMIT")
        if abs(vega) > self._vega_limit:
            return (False, "GREEKS_VEGA_LIMIT")
        if theta < self._theta_limit:
            return (False, "GREEKS_THETA_LIMIT")
        return (True, "")
