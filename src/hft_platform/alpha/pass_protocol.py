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
  **and** the days after the provisional PASS still show a positive edge on
  their own (``persistence_test``) **and**, if the candidate was registered
  when data already existed, the days after registration pass the judge on
  their own (``fresh``).

The two extra conditions answer the two threats. Days after the provisional
PASS were not what triggered it, so they test whether the edge is still there.
Days after registration cannot have been used to choose the candidate, so they
must carry the whole bar: evidence from before registration may be all luck.

Known limits, by design (ADR-008):

* the persistence test is run at every look after the provisional PASS, each
  time at ``PERSISTENCE_CONFIDENCE``; that level is per look, not for the
  whole sequence;
* when nothing existed at registration (``registered_day == 0``) the days
  after the provisional PASS need a positive mean, not the judge's whole bar;
* a loss that has not happened inside the sample cannot be seen by any rule
  that reads the sample.

No gate threshold lives here and none changes. Pure and versioned, like
``derive_verdict``: no I/O, no clock. Days are counted 1, 2, 3, ... on the
candidate's own trading-day axis. The caller must keep the state of a
candidate durably: a state rebuilt from scratch forgets a KILL and restarts
the looks.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Any

import numpy as np
from scipy.stats import t as student_t

from hft_platform.alpha._sub_gates.power import mean_standard_error
from hft_platform.alpha.outcomes import Verdict

PASS_PROTOCOL_VERSION = "v1"
# One-sided confidence, per look, that the days after a provisional PASS must reach for
# "mean daily net PnL > 0". Same level and same reason as a KILL: a candidate is looked at more than once.
PERSISTENCE_CONFIDENCE = 0.995
# Fewest days after a provisional PASS on which persistence is tested.
MIN_PERSISTENCE_DAYS = 40
# The most recent days of the persistence window must have a positive mean on their own.
RECENT_DAYS = 40
# Fewest lags (trading days) of serial correlation the standard error allows for; more on longer windows.
MIN_LAGS = 5


class Certification(StrEnum):
    OPEN = "OPEN"
    PROVISIONAL = "PROVISIONAL"
    CONFIRMED = "CONFIRMED"
    KILLED = "KILLED"


class ProtocolError(ValueError):
    """The looks or the evidence handed to the protocol cannot belong to a valid history of one candidate."""


@dataclass(frozen=True)
class ProtocolState:
    """Where one candidate stands.

    ``registered_day`` is the number of days that already existed when the
    candidate was registered. It has no default: 0 switches the selection
    condition off, so it must be a statement, not an omission.
    """

    registered_day: int
    certification: Certification = Certification.OPEN
    provisional_day: int | None = None
    decided_day: int | None = None
    last_day: int = 0
    looks: int = 0

    def __post_init__(self) -> None:
        if isinstance(self.registered_day, bool) or not isinstance(self.registered_day, int):
            raise ProtocolError(f"registered_day must be an int, got {self.registered_day!r}")
        if self.registered_day < 0:
            raise ProtocolError(f"registered_day must be >= 0, got {self.registered_day}")

    @property
    def final(self) -> bool:
        return self.certification in (Certification.CONFIRMED, Certification.KILLED)


@dataclass(frozen=True)
class WindowVerdict:
    """The judge's verdict on the days first_day..last_day taken alone."""

    first_day: int
    last_day: int
    verdict: Verdict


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


def persistence_lags(n_days: int) -> int:
    """Lags of serial correlation allowed for on a window of ``n_days`` days: max(MIN_LAGS, sqrt(n))."""
    return max(MIN_LAGS, int(round(math.sqrt(max(0, int(n_days))))))


def persistence_test(daily_pnl: Sequence[float], *, first_day: int, last_day: int) -> dict[str, Any]:
    """Do the days first_day..last_day still show a positive edge on their own?

    Passes when both hold:

    * the mean daily net PnL is above zero at ``PERSISTENCE_CONFIDENCE``,
      one-sided: Student-t with the standard error widened for serial
      correlation over ``persistence_lags`` lags (never narrowed by it);
    * the mean of the last ``RECENT_DAYS`` days is above zero, so a loss that
      set in late is not averaged away by the days before it.

    ``daily_pnl`` must hold exactly one value per day of the window
    (``ProtocolError`` otherwise). A window shorter than
    ``MIN_PERSISTENCE_DAYS``, a value that is not finite, or a series with no
    usable variance does not pass.
    """
    values = np.asarray(list(daily_pnl), dtype=np.float64)
    if values.size != last_day - first_day + 1:
        raise ProtocolError(f"{values.size} daily values for the window {first_day}..{last_day}")
    out: dict[str, Any] = {
        "first_day": int(first_day),
        "last_day": int(last_day),
        "n_days": int(values.size),
        "confidence": PERSISTENCE_CONFIDENCE,
        "passed": False,
    }
    if values.size < MIN_PERSISTENCE_DAYS:
        out["reason"] = f"need >= {MIN_PERSISTENCE_DAYS} days"
        return out
    if not np.all(np.isfinite(values)):
        out["reason"] = "every daily value must be finite"
        return out
    lags = persistence_lags(values.size)
    mean = float(values.mean())
    se = mean_standard_error(values, lags)
    if not se > 1e-9 * max(1.0, abs(mean)):
        out["reason"] = "daily pnl has no usable variance"
        return out
    critical = float(student_t.ppf(PERSISTENCE_CONFIDENCE, values.size - 1))
    recent_mean = float(values[-RECENT_DAYS:].mean())
    out.update(
        lags=lags,
        mean=mean,
        standard_error=se,
        t_stat=mean / se,
        critical=critical,
        recent_days=RECENT_DAYS,
        recent_mean=recent_mean,
        passed=bool(mean / se > critical and recent_mean > 0.0),
    )
    return out


def _evidence_window(evidence: Any) -> tuple[int, int]:
    if isinstance(evidence, Mapping):
        return int(evidence["first_day"]), int(evidence["last_day"])
    return int(evidence.first_day), int(evidence.last_day)


def advance(
    state: ProtocolState,
    *,
    day: int,
    whole: Verdict,
    persistence: Mapping[str, Any] | None = None,
    fresh: WindowVerdict | None = None,
) -> ProtocolState:
    """Apply one look and return the new state.

    ``whole`` is the judge's verdict on days 1..day. ``persistence`` is the
    result of ``persistence_test`` on ``persistence_window(state, day)`` and
    ``fresh`` the judge's verdict on ``fresh_window(state, day)``. Each
    carries its own window, which must be exactly the one the protocol
    defines for this look; evidence for any other window, a look that is out
    of order, earlier than the registration day or INVALID, and any look
    after a final decision raise ``ProtocolError``. Evidence that is not
    given counts as not passed.
    """
    whole = Verdict(whole)
    if state.final:
        raise ProtocolError(f"candidate is already {state.certification.value}; a final decision is final")
    if day <= state.last_day:
        raise ProtocolError(f"look at day {day} is not after the previous look (day {state.last_day})")
    if day < state.registered_day:
        raise ProtocolError(f"look at day {day} is before the registration day {state.registered_day}")
    if persistence is not None and _evidence_window(persistence) != persistence_window(state, day):
        raise ProtocolError(f"persistence evidence is not for the window {persistence_window(state, day)}")
    if fresh is not None and _evidence_window(fresh) != fresh_window(state, day):
        raise ProtocolError(f"fresh-days verdict is not for the window {fresh_window(state, day)}")
    fresh_verdict = None if fresh is None else Verdict(fresh.verdict)
    if whole is Verdict.INVALID or fresh_verdict is Verdict.INVALID:
        raise ProtocolError("an INVALID run is not a look; rerun it")

    seen = replace(state, last_day=day, looks=state.looks + 1)
    if whole is Verdict.KILL:
        return replace(seen, certification=Certification.KILLED, decided_day=day)
    if state.certification is Certification.OPEN:
        if whole is Verdict.PASS:
            return replace(seen, certification=Certification.PROVISIONAL, provisional_day=day)
        return seen
    persisted = persistence is not None and persistence.get("passed") is True
    selection_ok = state.registered_day == 0 or fresh_verdict is Verdict.PASS
    if whole is Verdict.PASS and persisted and selection_ok:
        return replace(seen, certification=Certification.CONFIRMED, decided_day=day)
    return seen
