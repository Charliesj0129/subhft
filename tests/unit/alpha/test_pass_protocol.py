"""PASS protocol v1 (ADR-008): state, windows, persistence test and the certification state machine."""

from __future__ import annotations

import math

import numpy as np
import pytest
from scipy.stats import t as student_t

from hft_platform.alpha import pass_protocol as pp
from hft_platform.alpha.outcomes import Verdict
from hft_platform.alpha.pass_protocol import Certification, ProtocolError, ProtocolState, WindowVerdict

# ------------------------------------------------------------------ helpers


def _provisional(registered_day: int = 0, provisional_day: int = 60) -> ProtocolState:
    return ProtocolState(
        registered_day=registered_day,
        certification=Certification.PROVISIONAL,
        provisional_day=provisional_day,
        last_day=provisional_day,
        looks=1,
    )


def _evidence(first_day: int, last_day: int, *, passed: bool = True) -> dict:
    return {"first_day": first_day, "last_day": last_day, "passed": passed}


def _fresh(first_day: int, last_day: int, verdict: Verdict = Verdict.PASS) -> WindowVerdict:
    return WindowVerdict(first_day, last_day, verdict)


def _positive_days(n: int, *, seed: int = 7, mean: float = 1.0) -> np.ndarray:
    return np.random.default_rng(seed).normal(mean, 1.0, n)


# ------------------------------------------------------------------ ProtocolState


def test_state_requires_registered_day_as_a_statement():
    with pytest.raises(TypeError):
        ProtocolState()  # type: ignore[call-arg]


@pytest.mark.parametrize("bad", [-1, True, False, 60.0, 0.5, "60", None])
def test_state_rejects_registered_day_that_is_negative_bool_or_not_an_int(bad):
    with pytest.raises(ProtocolError):
        ProtocolState(registered_day=bad)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("certification", "final"),
    [
        (Certification.OPEN, False),
        (Certification.PROVISIONAL, False),
        (Certification.CONFIRMED, True),
        (Certification.KILLED, True),
    ],
)
def test_state_is_final_only_when_confirmed_or_killed(certification, final):
    assert ProtocolState(registered_day=0, certification=certification).final is final


# ------------------------------------------------------------------ windows and lags


@pytest.mark.parametrize("certification", [Certification.OPEN, Certification.CONFIRMED, Certification.KILLED])
def test_persistence_window_is_none_unless_provisional(certification):
    state = ProtocolState(registered_day=0, certification=certification, provisional_day=60)
    assert pp.persistence_window(state, 500) is None


def test_persistence_window_is_none_for_provisional_state_without_a_provisional_day():
    state = ProtocolState(registered_day=0, certification=Certification.PROVISIONAL)
    assert pp.persistence_window(state, 500) is None


@pytest.mark.parametrize(
    ("day", "window"),
    [(61, None), (60 + pp.MIN_PERSISTENCE_DAYS - 1, None), (60 + pp.MIN_PERSISTENCE_DAYS, (61, 100)), (250, (61, 250))],
)
def test_persistence_window_opens_after_min_days_and_starts_the_day_after_the_provisional_look(day, window):
    assert pp.persistence_window(_provisional(provisional_day=60), day) == window


@pytest.mark.parametrize(
    ("registered_day", "day", "window"),
    [(0, 1, None), (0, 250, None), (60, 59, None), (60, 60, None), (60, 61, (61, 61)), (60, 140, (61, 140))],
)
def test_fresh_window_is_none_before_registration_and_otherwise_the_days_after_it(registered_day, day, window):
    assert pp.fresh_window(ProtocolState(registered_day=registered_day), day) == window


@pytest.mark.parametrize(("n_days", "lags"), [(0, 5), (16, 5), (25, 5), (40, 6), (100, 10), (250, 16)])
def test_persistence_lags_is_sqrt_of_days_with_a_floor(n_days, lags):
    assert pp.persistence_lags(n_days) == lags


# ------------------------------------------------------------------ persistence_test


@pytest.mark.parametrize("n_values", [10, 99])
def test_persistence_test_refuses_a_value_count_that_is_not_the_window_length(n_values):
    with pytest.raises(ProtocolError):
        pp.persistence_test(list(_positive_days(n_values)), first_day=1, last_day=50)


def _poisoned(value: float) -> np.ndarray:
    values = _positive_days(50)
    values[10] = value
    return values


@pytest.mark.parametrize(
    "values",
    [
        pytest.param(_positive_days(pp.MIN_PERSISTENCE_DAYS - 1, mean=5.0), id="too_few_days"),
        pytest.param(_poisoned(float("nan")), id="nan"),
        pytest.param(_poisoned(float("inf")), id="inf"),
        pytest.param(_poisoned(float("-inf")), id="minus_inf"),
        pytest.param(np.full(50, 1.0), id="constant"),
        pytest.param(np.array([1.0] * 49 + [1.0 + 1e-12]), id="near_constant"),
    ],
)
def test_persistence_test_does_not_pass_unusable_series_and_says_why(values):
    out = pp.persistence_test(list(values), first_day=11, last_day=10 + len(values))
    assert out["passed"] is False and out["reason"]
    assert (out["first_day"], out["last_day"], out["n_days"]) == (11, 10 + len(values), len(values))
    assert out["confidence"] == pp.PERSISTENCE_CONFIDENCE


def test_persistence_test_passes_a_clearly_positive_series_and_reports_its_window():
    out = pp.persistence_test(list(_positive_days(60)), first_day=21, last_day=80)
    assert out["passed"] is True and "reason" not in out
    assert (out["first_day"], out["last_day"], out["n_days"], out["lags"]) == (21, 80, 60, pp.persistence_lags(60))
    assert out["confidence"] == pp.PERSISTENCE_CONFIDENCE
    assert out["t_stat"] > out["critical"] and out["recent_mean"] > 0.0


def test_persistence_test_does_not_pass_a_zero_mean_series():
    values = _positive_days(60, mean=0.0)
    out = pp.persistence_test(list(values - values.mean()), first_day=1, last_day=60)
    assert out["passed"] is False and out["t_stat"] < out["critical"]


def test_persistence_test_does_not_pass_a_series_that_turned_negative_late_despite_a_significant_mean():
    rng = np.random.default_rng(5)
    values = np.concatenate([rng.normal(3.0, 1.0, 80), rng.normal(-0.5, 1.0, pp.RECENT_DAYS)])
    out = pp.persistence_test(list(values), first_day=1, last_day=120)
    assert out["t_stat"] > out["critical"] and out["mean"] > 0.0
    assert out["recent_mean"] < 0.0 and out["passed"] is False


def _reference(values: np.ndarray) -> tuple[float, float, float, float]:
    """t statistic, critical value, standard error and inflation, written out independently of the module."""
    n = len(values)
    lags = max(pp.MIN_LAGS, round(math.sqrt(n)))
    centered = values - values.mean()
    inflation = 1.0
    for k in range(1, lags + 1):
        autocorr = float(np.sum(centered[k:] * centered[:-k]) / np.sum(centered * centered))
        inflation += 2.0 * (1.0 - k / (lags + 1)) * autocorr
    inflation = max(1.0, inflation)
    se = math.sqrt(values.var(ddof=1) * inflation / n)
    return float(values.mean()) / se, float(student_t.ppf(pp.PERSISTENCE_CONFIDENCE, n - 1)), se, inflation


def test_persistence_test_statistic_matches_an_independent_serial_correlation_adjusted_t():
    rng = np.random.default_rng(3)
    noise, values = rng.normal(0.0, 1.0, 80), np.zeros(80)
    for i in range(1, 80):
        values[i] = 0.6 * values[i - 1] + noise[i]
    values += 0.4
    t_stat, critical, se, inflation = _reference(values)
    assert inflation > 1.5  # the adjustment is doing work in this series
    out = pp.persistence_test(list(values), first_day=1, last_day=80)
    assert out["lags"] == max(pp.MIN_LAGS, round(math.sqrt(80)))
    assert out["standard_error"] == pytest.approx(se, rel=1e-9)
    assert out["t_stat"] == pytest.approx(t_stat, rel=1e-9)
    assert out["critical"] == pytest.approx(critical, rel=1e-9)
    assert out["passed"] is bool(t_stat > critical and values[-pp.RECENT_DAYS :].mean() > 0.0)


def test_persistence_test_false_pass_rate_on_zero_mean_noise_is_small():
    rng = np.random.default_rng(20261115)
    passes = sum(
        pp.persistence_test(list(rng.normal(0.0, 1.0, 60)), first_day=1, last_day=60)["passed"] for _ in range(4000)
    )
    assert passes / 4000 < 0.02


# ------------------------------------------------------------------ advance: looks that are not final


def test_first_whole_pass_is_only_provisional_and_never_confirmed_at_that_look():
    state = pp.advance(ProtocolState(registered_day=0), day=60, whole=Verdict.PASS)
    assert state.certification is Certification.PROVISIONAL
    assert (state.provisional_day, state.last_day, state.looks, state.decided_day) == (60, 60, 1, None)


def test_first_whole_pass_with_fresh_pass_after_registration_is_still_only_provisional():
    state = pp.advance(ProtocolState(registered_day=60), day=100, whole=Verdict.PASS, fresh=_fresh(61, 100))
    assert state.certification is Certification.PROVISIONAL and state.provisional_day == 100


@pytest.mark.parametrize("verdict", [Verdict.INCONCLUSIVE, Verdict.NEEDS_MORE_DAYS])
def test_open_candidate_stays_open_on_a_non_decisive_look_and_counts_the_look(verdict):
    state = pp.advance(ProtocolState(registered_day=0), day=60, whole=verdict)
    state = pp.advance(state, day=80, whole=verdict)
    assert state.certification is Certification.OPEN
    assert (state.last_day, state.looks, state.provisional_day, state.decided_day) == (80, 2, None, None)


@pytest.mark.parametrize("start", [ProtocolState(registered_day=0), _provisional()])
def test_whole_kill_is_final_from_open_and_from_provisional_and_records_the_day(start):
    state = pp.advance(start, day=70, whole=Verdict.KILL)
    assert (state.certification, state.decided_day, state.last_day, state.final) == (
        Certification.KILLED,
        70,
        70,
        True,
    )


@pytest.mark.parametrize("verdict", [Verdict.INCONCLUSIVE, Verdict.NEEDS_MORE_DAYS])
def test_whole_non_pass_after_provisional_pass_keeps_the_provisional_day(verdict):
    state = pp.advance(_provisional(provisional_day=60), day=100, whole=verdict, persistence=_evidence(61, 100))
    assert state.certification is Certification.PROVISIONAL
    assert (state.provisional_day, state.last_day, state.looks) == (60, 100, 2)


def test_whole_pass_before_the_persistence_window_opens_keeps_the_original_provisional_day():
    state = pp.advance(_provisional(provisional_day=60), day=80, whole=Verdict.PASS)
    assert state.certification is Certification.PROVISIONAL and state.provisional_day == 60


# ------------------------------------------------------------------ advance: the confirmation truth table

# (whole PASS, persistence passed, expected CONFIRMED): nothing existed at registration, no fresh evidence exists.
_ROWS_REGISTERED_AT_ZERO = [
    (True, True, True),
    (True, False, False),
    (False, True, False),
    (False, False, False),
]
# (whole PASS, persistence passed, fresh PASS, expected CONFIRMED)
_ROWS_REGISTERED_AT_60 = [
    (True, True, True, True),
    (True, True, False, False),
    (True, False, True, False),
    (True, False, False, False),
    (False, True, True, False),
    (False, True, False, False),
    (False, False, True, False),
    (False, False, False, False),
]


@pytest.mark.parametrize(("whole", "persisted", "confirmed"), _ROWS_REGISTERED_AT_ZERO)
def test_confirmation_when_nothing_existed_at_registration_needs_whole_pass_and_persistence(
    whole, persisted, confirmed
):
    state = pp.advance(
        _provisional(registered_day=0, provisional_day=60),
        day=100,
        whole=Verdict.PASS if whole else Verdict.INCONCLUSIVE,
        persistence=_evidence(61, 100, passed=persisted),
    )
    assert (state.certification is Certification.CONFIRMED) is confirmed
    assert state.decided_day == (100 if confirmed else None)


@pytest.mark.parametrize(("whole", "persisted", "fresh_pass", "confirmed"), _ROWS_REGISTERED_AT_60)
def test_confirmation_after_registration_needs_whole_pass_persistence_and_fresh_pass(
    whole, persisted, fresh_pass, confirmed
):
    state = pp.advance(
        _provisional(registered_day=60, provisional_day=100),
        day=140,
        whole=Verdict.PASS if whole else Verdict.INCONCLUSIVE,
        persistence=_evidence(101, 140, passed=persisted),
        fresh=_fresh(61, 140, Verdict.PASS if fresh_pass else Verdict.NEEDS_MORE_DAYS),
    )
    assert (state.certification is Certification.CONFIRMED) is confirmed
    assert state.decided_day == (140 if confirmed else None)


def test_persistence_evidence_not_given_counts_as_not_passed():
    state = pp.advance(_provisional(), day=100, whole=Verdict.PASS)
    assert state.certification is Certification.PROVISIONAL


def test_fresh_verdict_not_given_counts_as_not_passed_when_data_existed_at_registration():
    state = pp.advance(
        _provisional(registered_day=60, provisional_day=100),
        day=140,
        whole=Verdict.PASS,
        persistence=_evidence(101, 140),
    )
    assert state.certification is Certification.PROVISIONAL


@pytest.mark.parametrize("passed", [1, "yes", None])
def test_persistence_evidence_counts_as_passed_only_when_passed_is_literally_true(passed):
    evidence = {"first_day": 61, "last_day": 100, "passed": passed}
    assert pp.advance(_provisional(), day=100, whole=Verdict.PASS, persistence=evidence).final is False
    missing = {"first_day": 61, "last_day": 100}
    assert pp.advance(_provisional(), day=100, whole=Verdict.PASS, persistence=missing).final is False


def test_advance_accepts_verdict_strings_for_the_whole_sample_verdict():
    assert pp.advance(ProtocolState(registered_day=0), day=60, whole="PASS").provisional_day == 60  # type: ignore[arg-type]
    assert pp.advance(_provisional(), day=70, whole="KILL").certification is Certification.KILLED  # type: ignore[arg-type]
    assert pp.advance(ProtocolState(registered_day=0), day=60, whole="NEEDS-MORE-DAYS").looks == 1  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        pp.advance(ProtocolState(registered_day=0), day=60, whole="MAYBE")  # type: ignore[arg-type]


def test_real_persistence_test_result_confirms_a_provisional_candidate_end_to_end():
    start = pp.advance(ProtocolState(registered_day=0), day=60, whole=Verdict.PASS)
    window = pp.persistence_window(start, 100)
    assert window == (61, 100)
    evidence = pp.persistence_test(list(_positive_days(40)), first_day=window[0], last_day=window[1])
    done = pp.advance(start, day=100, whole=Verdict.PASS, persistence=evidence)
    assert (done.certification, done.decided_day) == (Certification.CONFIRMED, 100)


# ------------------------------------------------------------------ advance: fail closed


@pytest.mark.parametrize("certification", [Certification.CONFIRMED, Certification.KILLED])
def test_look_after_a_final_decision_is_refused(certification):
    final = ProtocolState(registered_day=0, certification=certification, decided_day=100, last_day=100, looks=3)
    with pytest.raises(ProtocolError):
        pp.advance(final, day=120, whole=Verdict.PASS)


@pytest.mark.parametrize("day", [60, 59, 1])
def test_look_not_after_the_previous_look_is_refused(day):
    state = pp.advance(ProtocolState(registered_day=0), day=60, whole=Verdict.INCONCLUSIVE)
    with pytest.raises(ProtocolError):
        pp.advance(state, day=day, whole=Verdict.INCONCLUSIVE)


def test_look_before_the_registration_day_is_refused_but_the_registration_day_itself_is_allowed():
    start = ProtocolState(registered_day=60)
    with pytest.raises(ProtocolError):
        pp.advance(start, day=59, whole=Verdict.INCONCLUSIVE)
    assert pp.advance(start, day=60, whole=Verdict.INCONCLUSIVE).last_day == 60


@pytest.mark.parametrize("whole", [Verdict.INVALID, "INVALID"])
def test_whole_invalid_is_not_a_look(whole):
    with pytest.raises(ProtocolError):
        pp.advance(ProtocolState(registered_day=0), day=60, whole=whole)  # type: ignore[arg-type]


def test_fresh_invalid_is_not_a_look():
    with pytest.raises(ProtocolError):
        pp.advance(
            _provisional(registered_day=60, provisional_day=100),
            day=140,
            whole=Verdict.PASS,
            persistence=_evidence(101, 140),
            fresh=_fresh(61, 140, Verdict.INVALID),
        )


@pytest.mark.parametrize(
    ("start", "day", "window"),
    [
        pytest.param(_provisional(provisional_day=60), 100, (62, 100), id="wrong_first_day"),
        pytest.param(_provisional(provisional_day=60), 100, (61, 99), id="wrong_last_day"),
        pytest.param(_provisional(provisional_day=60), 100, (1, 100), id="whole_sample_window"),
        pytest.param(_provisional(provisional_day=60), 90, (61, 90), id="window_not_open_yet"),
        pytest.param(ProtocolState(registered_day=0), 100, (1, 100), id="no_provisional_pass"),
    ],
)
def test_persistence_evidence_for_a_window_the_protocol_does_not_define_is_refused(start, day, window):
    with pytest.raises(ProtocolError):
        pp.advance(start, day=day, whole=Verdict.PASS, persistence=_evidence(*window))


@pytest.mark.parametrize(
    ("registered_day", "day", "window"),
    [
        pytest.param(60, 100, (62, 100), id="wrong_first_day"),
        pytest.param(60, 100, (61, 99), id="wrong_last_day"),
        pytest.param(60, 100, (1, 100), id="whole_sample_window"),
        pytest.param(0, 100, (1, 100), id="nothing_existed_at_registration"),
        pytest.param(60, 60, (61, 60), id="look_on_the_registration_day"),
    ],
)
def test_fresh_verdict_for_a_window_the_protocol_does_not_define_is_refused(registered_day, day, window):
    with pytest.raises(ProtocolError):
        pp.advance(ProtocolState(registered_day=registered_day), day=day, whole=Verdict.PASS, fresh=_fresh(*window))


def test_refused_look_leaves_the_caller_state_unchanged():
    state = pp.advance(ProtocolState(registered_day=0), day=60, whole=Verdict.PASS)
    with pytest.raises(ProtocolError):
        pp.advance(state, day=100, whole=Verdict.PASS, persistence=_evidence(62, 100))
    assert (state.certification, state.last_day, state.looks) == (Certification.PROVISIONAL, 60, 1)
