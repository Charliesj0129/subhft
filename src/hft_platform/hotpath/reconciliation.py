"""Experimental reconciliation primitives; not wired to services."""

from numba import njit


@njit(nogil=True, cache=True)
def has_drift(local_qty: int, broker_qty: int) -> bool:
    return local_qty != broker_qty


@njit(nogil=True, cache=True)
def assert_reduce_only(state) -> None:
    state[0] = 1


@njit(nogil=True, cache=True)
def compare_snapshot(local, broker, differences) -> int:
    """Compare pre-aligned quantities and write one mismatch flag per symbol.

    The caller must supply equally sized arrays whose indices denote the same
    symbols. Snapshot acquisition, alignment and trust checks remain external.
    """
    count = 0
    for i in range(len(local)):
        different = local[i] != broker[i]
        differences[i] = different
        count += different
    return count


@njit(nogil=True, cache=True)
def activate_and_check_reduce_only(state, intent_type: int, opens_risk: bool) -> bool:
    """Activate local reduce-only and evaluate the controller's intent rule."""
    state[0] = 1
    return intent_type != 0 or not opens_risk
