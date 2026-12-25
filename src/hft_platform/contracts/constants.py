"""Platform-wide constants for strategy identification and position attribution."""

# Strategy ID assigned to positions that originate from manual broker operations,
# reconciliation auto-corrections, or broker-only recovery (no checkpoint).
# Replaces the former "*" wildcard which caused recovery positions to leak
# into per-strategy queries via net_qty_for_symbol().
MANUAL_STRATEGY_ID: str = "MANUAL"

FLATTENER_STRATEGY_ID: str = "__flattener__"
LOSS_EXIT_REASON_PREFIX: str = "loss_exit:"

PLATFORM_EXIT_INTENT_ID_BASE: int = 1_900_000_000


def is_platform_exit_identity(strategy_id: str, intent_id: int, reason: str) -> bool:
    """Whether an intent is the platform's own exit, which closes the account's net and not one strategy's lots.

    ``StrategyRunner`` refuses a strategy's intent that carries any part of this identity.
    """
    if strategy_id == FLATTENER_STRATEGY_ID:
        return True
    return reason.startswith(LOSS_EXIT_REASON_PREFIX) and intent_id >= PLATFORM_EXIT_INTENT_ID_BASE
