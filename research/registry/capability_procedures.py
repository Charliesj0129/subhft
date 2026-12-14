"""Procedures for spec ``judge_oc_v2``: how the strict Gate C judge is used on one project over time.

A procedure receives a ``ProjectView`` and returns "PASS", "KILL" or "OPEN". It never sets the decision
day: the harness reads ``view.max_day_seen`` (PASS / KILL) or records None (OPEN). The sha256 of this module
is recorded in every run, so a new procedure is added here (``register``), not in the spec.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from hft_platform.alpha import pass_protocol
from hft_platform.alpha.outcomes import Verdict
from research.registry.capability_streams import OUTCOMES, SpecV2, Stream, window_payload
from research.registry.capability_worlds import SpecError

JudgeFn = Callable[[dict[str, Any]], tuple[list[dict[str, Any]], str, Sequence[str]]]
Procedure = Callable[["ProjectView"], str]

EXTRA_PROCEDURES: dict[str, Procedure] = {}


@dataclass(frozen=True, eq=False)
class Look:
    """One judge call on days first_day..last_day."""

    first_day: int
    last_day: int
    verdict: str
    failing: tuple[str, ...]
    entries: list[dict[str, Any]]


@dataclass(frozen=True)
class Outcome:
    outcome: str
    decision_day: int | None
    n_calls: int
    failing: tuple[str, ...] = ()


class Project:
    """One candidate: its stream, the horizon, the day it was registered and a judge-result memo.

    The memo (keyed by (first_day, last_day)) is shared by every procedure scored on the project, so a
    window judged twice is one judge call. ``judge_fn`` maps a payload to (advisory entries, verdict value such
    as "PASS", failing blocking gates).
    """

    def __init__(
        self,
        stream: Stream,
        horizon_days: int,
        judge_fn: JudgeFn,
        *,
        registered_day: int = 0,
        cost_pts_per_trip: float = 2.0,
        label: str = "project",
    ) -> None:
        self.stream = stream
        self.horizon_days = horizon_days
        self.registered_day = registered_day
        self.judge_fn = judge_fn
        self.cost_pts_per_trip = cost_pts_per_trip
        self.label = label
        self.memo: dict[tuple[int, int], Look] = {}

    def payload(self, first_day: int, last_day: int) -> dict[str, Any]:
        return window_payload(self.stream, first_day, last_day, self.cost_pts_per_trip, self.label)

    def look(self, first_day: int, last_day: int) -> Look:
        key = (first_day, last_day)
        found = self.memo.get(key)
        if found is None:
            entries, verdict, failing = self.judge_fn(self.payload(first_day, last_day))
            found = self.memo[key] = Look(first_day, last_day, str(verdict), tuple(failing), entries)
        return found


class ProjectView:
    """What one procedure sees of a project; records the largest day it asked about and its distinct windows."""

    def __init__(self, project: Project) -> None:
        self._project = project
        self._windows: set[tuple[int, int]] = set()
        self.max_day_seen = 0
        self.last_look: Look | None = None

    @property
    def horizon_days(self) -> int:
        return self._project.horizon_days

    @property
    def registered_day(self) -> int:
        """How many days already existed when the candidate was registered (the system's own record)."""
        return self._project.registered_day

    @property
    def n_calls(self) -> int:
        return len(self._windows)

    def _check(self, last_day: int, first_day: int) -> None:
        if first_day < 1 or first_day > last_day or last_day > self._project.horizon_days:
            raise ValueError(f"bad window {first_day}..{last_day} for horizon {self._project.horizon_days}")

    def judge(self, last_day: int, first_day: int = 1) -> Look:
        self._check(last_day, first_day)
        self.max_day_seen = max(self.max_day_seen, last_day)
        self._windows.add((first_day, last_day))
        self.last_look = self._project.look(first_day, last_day)
        return self.last_look

    def payload(self, last_day: int, first_day: int = 1) -> dict[str, Any]:
        self._check(last_day, first_day)
        self.max_day_seen = max(self.max_day_seen, last_day)
        return self._project.payload(first_day, last_day)


def _decided(look: Look) -> str:
    return look.verdict if look.verdict in ("PASS", "KILL") else "OPEN"


def single_look(day: int) -> Procedure:
    """One judge call on days 1..day; PASS / KILL as judged, anything else OPEN."""

    def procedure(view: ProjectView) -> str:
        return _decided(view.judge(day))

    return procedure


def sequential_looks(days: Sequence[int]) -> Procedure:
    """Look on each listed day in order; stop at the first PASS or KILL, else OPEN."""
    listed = tuple(days)

    def procedure(view: ProjectView) -> str:
        for day in listed:
            outcome = _decided(view.judge(day))
            if outcome != "OPEN":
                return outcome
        return "OPEN"

    return procedure


def baseline_procedures(spec: SpecV2) -> dict[str, Procedure]:
    out: dict[str, Procedure] = {f"single_look@{d}": single_look(d) for d in spec.single_look_days}
    if spec.sequential_days:
        out["sequential_looks"] = sequential_looks(spec.sequential_days)
    return out


def confirmed_pass(days: Sequence[int]) -> Procedure:
    """PASS protocol v1 (``hft_platform.alpha.pass_protocol``) on the listed look days.

    Looks start at the registration day. A whole-sample KILL is final; the first whole-sample PASS is
    provisional; PASS is returned only once the protocol confirms it. The fresh-days judge call is made
    only when the other two conditions already hold (it cannot change the outcome otherwise).
    """
    listed = tuple(days)

    def procedure(view: ProjectView) -> str:
        state = pass_protocol.ProtocolState(registered_day=view.registered_day)
        for day in listed:
            if day < state.registered_day:
                continue
            whole = Verdict(view.judge(day).verdict)
            if whole is Verdict.INVALID:
                return "OPEN"
            persistence: dict[str, Any] | None = None
            fresh: pass_protocol.WindowVerdict | None = None
            window = pass_protocol.persistence_window(state, day)
            if window is not None:
                rows = view.payload(day, first_day=window[0])["daily_pnl"]
                persistence = pass_protocol.persistence_test(
                    [row["pnl_pts"] for row in rows], first_day=window[0], last_day=window[1]
                )
            window = pass_protocol.fresh_window(state, day)
            if window is not None and whole is Verdict.PASS and persistence is not None and persistence["passed"]:
                verdict = Verdict(view.judge(day, first_day=window[0]).verdict)
                if verdict is Verdict.INVALID:
                    return "OPEN"
                fresh = pass_protocol.WindowVerdict(window[0], window[1], verdict)
            state = pass_protocol.advance(state, day=day, whole=whole, persistence=persistence, fresh=fresh)
            if state.certification is pass_protocol.Certification.CONFIRMED:
                return "PASS"
            if state.certification is pass_protocol.Certification.KILLED:
                return "KILL"
        return "OPEN"

    return procedure


def protocol_procedures(spec: SpecV2) -> dict[str, Procedure]:
    """Procedures under development, scored on the spec's sequential look days; not baselines."""
    return {"confirmed_pass": confirmed_pass(spec.sequential_days)} if spec.sequential_days else {}


SEALED_LOOK_DAYS = (60, 80, 100, 120, 140, 160, 180, 200, 220, 240, 250)


def sealed_procedure(name: str) -> Procedure:
    """Entry point of the sealed evaluation contract v2: the named procedure on ``SEALED_LOOK_DAYS``.

    ``SEALED_LOOK_DAYS`` are the contract's look days (docs/research): every 20 trading days from 60, and the horizon.

    The returned callable needs only the view the contract describes (``registered_day``,
    ``judge(last_day, first_day=1)``, ``payload(last_day, first_day=1)``); it does not need this module's
    ``Project`` or a dev spec.
    """
    table = {
        "confirmed_pass": confirmed_pass(SEALED_LOOK_DAYS),
        "sequential_looks": sequential_looks(SEALED_LOOK_DAYS),
    }
    if name not in table:
        raise SpecError(f"unknown sealed procedure {name!r}; known: {sorted(table)}")
    return table[name]


def register(name: str) -> Callable[[Procedure], Procedure]:
    """Decorator adding a procedure to ``EXTRA_PROCEDURES`` (scorable by name)."""

    def deco(fn: Procedure) -> Procedure:
        if name in EXTRA_PROCEDURES:
            raise ValueError(f"procedure {name!r} is already registered")
        EXTRA_PROCEDURES[name] = fn
        return fn

    return deco


def resolve_procedures(spec: SpecV2, names: Sequence[str] | None = None) -> dict[str, Procedure]:
    """The baselines when ``names`` is None, else the named baselines / registered procedures (SpecError if unknown)."""
    known = {**baseline_procedures(spec), **protocol_procedures(spec), **EXTRA_PROCEDURES}
    if names is None:
        return baseline_procedures(spec)
    unknown = [n for n in names if n not in known]
    if unknown:
        raise SpecError(f"unknown procedure(s) {unknown}; known: {sorted(known)}")
    return {n: known[n] for n in dict.fromkeys(names)}


def run_procedure(name: str, procedure: Procedure, project: Project) -> Outcome:
    """Run one procedure on a fresh view; the harness (not the procedure) sets the decision day."""
    view = ProjectView(project)
    outcome = procedure(view)
    if outcome not in OUTCOMES:
        raise ValueError(f"procedure {name!r} returned {outcome!r}; expected one of {OUTCOMES}")
    failing = view.last_look.failing if name.startswith("single_look@") and view.last_look is not None else ()
    decision_day = view.max_day_seen if outcome != "OPEN" else None
    return Outcome(outcome=outcome, decision_day=decision_day, n_calls=view.n_calls, failing=failing)
