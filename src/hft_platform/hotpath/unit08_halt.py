"""One-way HALT on the kernel's risk control word.

raise_halt raises ctl[K_SG_STATE] to SG_HALT with an atomic signed max, so it
never lowers a state that is already HALT (or out of range, which the kernel
also reads as HALT) and is not lost to a concurrent store. The next
risk_check_new on any thread that observes the word rejects every NEW with
R_STORM_HALT, and emit_intents refuses an approved NEW with
R_HALT_POST_APPROVE.

The word mirrors StormGuard: RiskPublisher installs a StormGuard state sink
that writes every transition synchronously and re-publishes the state every
cycle, so a raise_halt that StormGuard does not also hold is lowered again
by the next StormGuard transition or publish cycle. For a durable halt call
StormGuard.trigger_halt, which reaches this word before it returns; this
function is the kernel-side signal for local experiments and for the window
before the publisher runs. It does not replace the StormGuard lock, dispatch
tickets, callbacks, or the durable kill switch.
"""

from numba import njit

from hft_platform.hotpath._intrinsics import atomic_max, load_acquire
from hft_platform.hotpath.risk import K_SG_STATE, SG_HALT, SG_NORMAL


@njit(cache=True, nogil=True)
def raise_halt(control):
    atomic_max(control, K_SG_STATE, SG_HALT)


@njit(cache=True, nogil=True)
def is_halted(control):
    state = load_acquire(control, K_SG_STATE)
    return state >= SG_HALT or state < SG_NORMAL


@njit(cache=True, nogil=True)
def raise_and_observe_halt(control):
    atomic_max(control, K_SG_STATE, SG_HALT)
    state = load_acquire(control, K_SG_STATE)
    return state >= SG_HALT or state < SG_NORMAL
