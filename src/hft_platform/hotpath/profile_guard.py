"""Refuse hot-path settings that leave the R47 lockstep without a Python counterpart.

shadow and enforce compare every compiled-kernel decision with the decision the Python R47 strategy made for
the same quote. That pairing needs two things: an R47_MAKER_TMF strategy the kernel can bind to and a
StrategyRunner that actually runs it. Sharded market data (HFT_MD_WORKERS>=1) is allowed: the tap sequence
rides with each quote through its owning MD worker (services/_md_sharded.py). HFT_ORDER_MODE=disabled starts the
quote-only service plane, which never starts the StrategyRunner, so with an active hot path every kernel
decision ages out and the comparator reports missing_decision once a second for as long as the process runs.

hotpath_profile_problems is the one statement of which combinations are refused. The bootstrap calls it
before building the assembly, and scripts/check_hotpath_profiles.py applies it to every shipped profile.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

HOTPATH_MODES = ("off", "shadow", "enforce")
ACTIVE_HOTPATH_MODES = ("shadow", "enforce")
ORDER_MODES = ("sim", "live", "disabled")
R47_STRATEGY_ID = "R47_MAKER_TMF"


def r47_pairable_ids(entries: Iterable[Mapping[str, object]]) -> list[str]:
    """Ids of registry entries a running StrategyRunner would load: enabled, with an id."""
    ids = []
    for entry in entries:
        if not isinstance(entry, Mapping) or entry.get("enabled", True) is not True:
            continue
        sid = entry.get("id")
        if isinstance(sid, str) and sid:
            if sid == R47_STRATEGY_ID and not entry.get("contract_families"):
                continue
            ids.append(sid)
    return ids


def hotpath_profile_problems(
    *,
    hotpath_mode: str,
    order_mode: str,
    strategy_ids: Iterable[str],
    md_workers: int = 0,
    broker: str = "shioaji",
    hft_mode: str = "",
) -> list[str]:
    """Every reason this combination cannot run the hot path; empty when it can (or the hot path is off).

    md_workers is accepted so callers can pass the whole deployment profile; no worker count is refused.
    enforce runs with HFT_ORDER_MODE=live, or with HFT_ORDER_MODE=sim only when HFT_MODE=sim puts the
    broker session on Shioaji's simulation server; an unset HFT_MODE is refused for sim.
    """
    mode = str(hotpath_mode).strip().lower()
    if mode not in HOTPATH_MODES:
        return [f"hotpath mode {hotpath_mode!r} is not one of {list(HOTPATH_MODES)}"]
    if mode == "off":
        return []
    problems = []
    orders = str(order_mode).strip().lower()
    ids = list(strategy_ids)
    if orders not in ORDER_MODES:
        problems.append(f"HFT_ORDER_MODE {order_mode!r} is not one of {list(ORDER_MODES)}")
    if orders == "disabled":
        problems.append(
            f"hotpath.mode={mode} with HFT_ORDER_MODE=disabled: the quote-only plane never starts the"
            " StrategyRunner, so kernel decisions have no Python counterpart (lockstep missing_decision)"
        )
    if R47_STRATEGY_ID not in ids:
        problems.append(
            f"hotpath.mode={mode} needs an enabled {R47_STRATEGY_ID} with contract_families to pair with the"
            f" kernel; the registry has {ids}"
        )
    if mode == "enforce":
        if orders == "sim":
            if str(hft_mode).strip().lower() != "sim":
                problems.append(
                    "hotpath.mode=enforce with HFT_ORDER_MODE=sim needs HFT_MODE=sim (simulation server),"
                    f" got {hft_mode!r}"
                )
        elif orders != "live":
            problems.append(f"hotpath.mode=enforce needs HFT_ORDER_MODE=live or sim, got {order_mode!r}")
        if ids != [R47_STRATEGY_ID]:
            problems.append(f"hotpath.mode=enforce needs the registry to be exactly [{R47_STRATEGY_ID}], got {ids}")
        if str(broker).strip().lower() != "shioaji":
            problems.append(f"hotpath.mode=enforce supports only the shioaji broker, got {broker!r}")
    return problems
