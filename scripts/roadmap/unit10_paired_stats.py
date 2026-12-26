"""Statistics of the paired performance gate: no process, clock or file access.

A block pair is one baseline block and one candidate block run next to each
other on one CPU; its value is ln(candidate / baseline). A replicate is one
pair of fresh worker processes and gives one value per benchmark: the median
of its block pairs. Only replicates are treated as independent, because a
process keeps its own memory layout for its whole life. The estimate over
replicates is the 20% trimmed mean with the Tukey-McLaughlin standard error.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

from scipy import stats

TOLERANCE = 0.01
TRIM = 0.2
CONFIDENCE = 0.95


@dataclass(frozen=True)
class Interval:
    """A change in cost as a fraction: 0.01 is 1% slower."""

    estimate: float
    low: float
    high: float

    @property
    def half_width(self) -> float:
        return (self.high - self.low) / 2


def median(values: Sequence[float]) -> float:
    if not values:
        raise ValueError("no values")
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2


def pair_value(baseline: float, candidate: float) -> float:
    if not (math.isfinite(baseline) and math.isfinite(candidate) and baseline > 0 and candidate > 0):
        raise ValueError(f"invalid block times: {baseline}, {candidate}")
    return math.log(candidate / baseline)


def interval(replicates: Sequence[float], confidence: float = CONFIDENCE, trim: float = TRIM) -> Interval:
    """Trimmed-mean t interval over replicate log ratios, returned as fractional changes."""
    n = len(replicates)
    cut = int(trim * n)
    kept = n - 2 * cut
    if kept < 3:
        raise ValueError(f"{n} replicates leave {kept} after trimming; at least 3 are needed")
    if not all(math.isfinite(value) for value in replicates):
        raise ValueError("replicate value is not finite")
    ordered = sorted(replicates)
    center = sum(ordered[cut : n - cut]) / kept
    winsorized = [min(max(value, ordered[cut]), ordered[n - cut - 1]) for value in ordered]
    mean = sum(winsorized) / n
    spread = math.sqrt(sum((value - mean) ** 2 for value in winsorized) / (n - 1))
    error = spread * math.sqrt(n - 1) / math.sqrt(kept * (kept - 1))
    half = float(stats.t.ppf((1 + confidence) / 2, kept - 1)) * error
    return Interval(math.expm1(center), math.expm1(center - half), math.expm1(center + half))


def is_regression(result: Interval, tolerance: float = TOLERANCE) -> bool:
    """Fail closed: pass only when the whole interval is within the tolerance."""
    return result.high > tolerance


def disjoint_groups(values: Sequence[float], size: int) -> list[Sequence[float]]:
    """Consecutive groups of size replicates; a remainder is left out."""
    if size < 1:
        raise ValueError("group size must be positive")
    return [values[start : start + size] for start in range(0, len(values) - size + 1, size)]


@dataclass(frozen=True)
class Performance:
    """What the rule did over independent comparisons of one benchmark at one injected level."""

    comparisons: int
    flagged: int
    median_estimate: float
    median_half_width: float
    max_half_width: float


def changes(groups: Sequence[Sequence[float]]) -> int:
    return sum(is_change(interval(group)) for group in groups)


def performance(groups: Sequence[Sequence[float]], tolerance: float = TOLERANCE) -> Performance:
    results = [interval(group) for group in groups]
    if not results:
        raise ValueError("no comparisons")
    return Performance(
        len(results),
        sum(is_regression(result, tolerance) for result in results),
        median([result.estimate for result in results]),
        median([result.half_width for result in results]),
        max(result.half_width for result in results),
    )


def is_change(result: Interval) -> bool:
    """The weaker rule reported beside the gate's: the whole interval is above no change."""
    return result.low > 0


def replicate_spread(replicates: Sequence[float]) -> float:
    """Standard deviation of one replicate, as a fraction, from the median absolute deviation."""
    middle = median(replicates)
    return math.expm1(1.4826 * median([abs(value - middle) for value in replicates]))


def smallest_detectable(null_groups: Sequence[Sequence[float]], power_quantile: float = 0.05) -> float:
    """Smallest slowdown a zero-false-alarm threshold on the estimate would still catch.

    The threshold is the largest estimate seen on identical code; a slowdown is
    caught in 95% of comparisons when the low 5% quantile of the identical-code
    estimates, shifted by it, stays above that threshold.
    """
    estimates = sorted(math.log1p(interval(group).estimate) for group in null_groups)
    if len(estimates) < 2:
        raise ValueError("at least two identical-code comparisons are needed")
    low = estimates[int(power_quantile * (len(estimates) - 1))]
    return math.expm1(max(estimates[-1] - low, 0.0))
