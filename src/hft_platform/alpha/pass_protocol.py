"""When may a sample PASS be certified? PASS protocol v1 (ADR-008).

The judge's PASS (``outcomes.derive_verdict``) describes one sample. Two things
make a sample pass without an edge that lasts:

* **selection**: the candidate was kept because that sample looked good;
* **repeated looks**: the judge was asked again and again until one look passed.

This module turns a sequence of looks at one registered candidate into a
certification. A look judges every day up to ``day``:

* a KILL on the whole sample is final;
* the first whole-sample PASS is only ``PROVISIONAL``;
* it becomes ``CONFIRMED`` at a later look when the whole sample still passes
  **and** the days after the provisional PASS show a positive mean on their
  own (``persistence_test``) **and**, if the candidate was registered when
  data already existed, the days after registration pass the judge on their
  own (``fresh``).

The two extra conditions answer the two threats. Days after the provisional
PASS were not what triggered it, so they test whether the edge persisted.
Days after registration cannot have been used to choose the candidate, so they
must carry the whole bar: evidence from before registration may be all luck.

No gate threshold lives here and none changes. Pure and versioned, like
``derive_verdict``: no I/O, no clock. Days are counted 1, 2, 3, ... on the
candidate's own trading-day axis.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Any

import numpy as np
from scipy.stats import t as student_t

from hft_platform.alpha._sub_gates.power import mean_standard_error
from hft_platform.alpha.outcomes import Verdict

PASS_PROTOCOL_VERSION = "v1"
# One-sided confidence the days after a provisional PASS must reach for "mean daily net PnL > 0".
PERSISTENCE_CONFIDENCE = 0.975
# Fewest days after a provisional PASS on which persistence is tested.
MIN_PERSISTENCE_DAYS = 40
# Lags (trading days) of serial correlation the standard error allows for (the strict profile's block size).
DEFAULT_LAGS = 5


class Certification(StrEnum):
    OPEN = "OPEN"
    PROVISIONAL = "PROVISIONAL"
    CONFIRMED = "CONFIRMED"
    KILLED = "KILLED"


class ProtocolError(ValueError):
    """The looks handed to the protocol cannot be a valid history of one candidate."""


@dataclass(frozen=True)
class ProtocolState:
    """Where one candidate stands. ``registered_day``: days that existed when it was registered."""

    registered_day: int = 0
    certification: Certification = Certification.OPEN
    provisional_day: int | None = None
    decided_day: int | None = None
    last_day: int = 0
    looks: int = 0

    def __post_init__(self) -> None:
        if self.registered_day < 0:
            raise ProtocolError(f"registered_day must be >= 0, got {self.registered_day}")

    @property
    def final(self) -> bool:
        return self.certification in (Certification.CONFIRMED, Certification.KILLED)


def persistence_window(state: ProtocolState, day: int) -> tuple[int, int] | None:
    """(first_day, last_day) of the days after the provisional PASS, once there are enough of them."""
    if state.certification is not Certification.PROVISIONAL or state.provisional_day is None:
        return None
    if day - state.provisional_day < MIN_PERSISTENCE_DAYS:
        return None
    return state.provisional_day + 1, day


def fresh_window(state: ProtocolState, day: int) -> tuple[int, int] | None:
    """(first_day, last_day) of the days after registration; None when nothing existed at registration."""
    if state.registered_day <= 0 or day <= state.registered_day:
        return None
    return state.registered_day + 1, day


def persistence_test(daily_pnl: Sequence[float], *, lags: int = DEFAULT_LAGS) -> dict[str, Any]:
    """Is the mean daily net PnL of these days above zero at ``PERSISTENCE_CONFIDENCE``, one-sided?

    Student-t on the mean with the standard error widened for serial correlation
    (never narrowed). Fewer than ``MIN_PERSISTENCE_DAYS`` finite values, or a
    series without variance, does not pass.
    """
    values = np.asarray(list(daily_pnl), dtype=np.float64)
    out: dict[str, Any] = {
        "confidence": PERSISTENCE_CONFIDENCE,
        "n_days": int(values.size),
        "passed": False,
    }
    if values.size < MIN_PERSISTENCE_DAYS or not np.all(np.isfinite(values)):
        out["reason"] = f"need >= {MIN_PERSISTENCE_DAYS} finite daily values"
        return out
    se = mean_standard_error(values, max(1, int(lags)))
    if not se > 0.0:
        out["reason"] = "daily pnl has no variance"
        return out
    mean = float(values.mean())
    critical = float(student_t.ppf(PERSISTENCE_CONFIDENCE, values.size - 1))
    out.update(mean=mean, standard_error=se, t_stat=mean / se, critical=critical, passed=bool(mean / se > critical))
    return out


def advance(
    state: ProtocolState,
    *,
    day: int,
    whole: Verdict,
    persistence_passed: bool | None = None,
    fresh: Verdict | None = None,
) -> ProtocolState:
    """Apply one look and return the new state.

    ``whole`` is the judge's verdict on days 1..day. ``persistence_passed`` is
    ``persistence_test`` on ``persistence_window(state, day)`` and ``fresh`` the
    judge's verdict on ``fresh_window(state, day)``; give each only when its
    window exists. Evidence for a window the protocol does not define, a look
    that is out of order, earlier than the registration day or INVALID, and any
    look after a final decision raise ``ProtocolError``.
    """
    whole, fresh = Verdict(whole), (None if fresh is None else Verdict(fresh))
    if state.final:
        raise ProtocolError(f"candidate is already {state.certification.value}; a final decision is final")
    if day <= state.last_day:
        raise ProtocolError(f"look at day {day} is not after the previous look (day {state.last_day})")
    if day < state.registered_day:
        raise ProtocolError(f"look at day {day} is before the registration day {state.registered_day}")
    if whole is Verdict.INVALID or fresh is Verdict.INVALID:
        raise ProtocolError("an INVALID run is not a look; rerun it")
    if persistence_passed is not None and persistence_window(state, day) is None:
        raise ProtocolError("persistence evidence given for a window the protocol does not define")
    if fresh is not None and fresh_window(state, day) is None:
        raise ProtocolError("fresh-days verdict given although no days follow the registration day")

    seen = replace(state, last_day=day, looks=state.looks + 1)
    if whole is Verdict.KILL:
        return replace(seen, certification=Certification.KILLED, decided_day=day)
    if state.certification is Certification.OPEN:
        if whole is Verdict.PASS:
            return replace(seen, certification=Certification.PROVISIONAL, provisional_day=day)
        return seen
    selection_ok = state.registered_day == 0 or fresh is Verdict.PASS
    if whole is Verdict.PASS and persistence_passed is True and selection_ok:
        return replace(seen, certification=Certification.CONFIRMED, decided_day=day)
    return seen
