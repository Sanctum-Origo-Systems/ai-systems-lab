"""Tell a real difference from luck: exact McNemar, two intervals, a design effect and kappa.

Every interval is a two-sided 95% one.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction
from math import comb, sqrt
from statistics import NormalDist

Z = NormalDist().inv_cdf(0.975)


@dataclass(frozen=True)
class Interval:
    estimate: float
    low: float
    high: float


@dataclass(frozen=True)
class Kappa:
    value: float
    low: float
    high: float
    agreement: float


def mcnemar_exact(gained: int, lost: int) -> float:
    """The two-sided p-value that a change in paired answers is luck.

    ``gained`` questions went from fail to pass, ``lost`` from pass to fail.
    """
    _check_counts(gained, lost)
    n = gained + lost
    tail = sum(comb(n, i) for i in range(min(gained, lost) + 1))
    # One division of two integers: 2**n alone is too big for a float.
    return min(1.0, 2 * tail / 2**n)


def paired_difference(
    gained: int, lost: int, total: int, *, design_effect: float = 1.0
) -> Interval:
    """The new pass rate minus the old one on the same questions (Bonett-Price interval).

    ``design_effect`` widens the margin by its square root, for questions that come in groups
    whose changes go together: see ``design_effect``. 1 leaves it as it is.
    """
    _check_counts(gained, lost)
    _check_total(gained + lost, total)
    if not design_effect >= 1:
        raise ValueError(f"the design effect must be at least 1: {design_effect}")
    up = (gained + 1) / (total + 2)
    down = (lost + 1) / (total + 2)
    d = up - down
    margin = Z * sqrt((up + down - d * d) / (total + 2)) * sqrt(design_effect)
    return Interval((gained - lost) / total, max(-1.0, d - margin), min(1.0, d + margin))


def design_effect(clusters: Sequence[tuple[int, int]], gained: int, lost: int) -> float:
    """How many times larger the variance of a paired difference is because questions come in
    groups, such as a question and its noisy twin, whose changes go together. At least 1.

    ``clusters`` holds one ``(gained minus lost, questions)`` per group, and ``gained`` and
    ``lost`` count questions over all groups. The variance with groups is the cluster-robust
    one of a ratio estimator, the variance without is the same formula with every question its
    own group, and the result is their ratio (Rao and Scott, 1992). When every group is one
    question, or nothing changed, it is exactly 1. It is never less than 1: groups whose
    changes cancel don't narrow the interval.
    """
    _check_counts(gained, lost)
    total = sum(size for _, size in clusters)
    _check_total(gained + lost, total)
    if any(size < 1 for _, size in clusters):
        raise ValueError("every group must hold at least one question")
    if sum(change for change, _ in clusters) != gained - lost:
        raise ValueError("the groups' changes don't add up to gained minus lost")
    count = len(clusters)
    if count == total or count < 2 or gained + lost == 0:
        return 1.0
    mean = Fraction(gained - lost, total)
    grouped = Fraction(count, count - 1) * sum(
        (change - mean * size) ** 2 for change, size in clusters
    )
    single = Fraction(total, total - 1) * (
        gained * (1 - mean) ** 2 + lost * (-1 - mean) ** 2 + (total - gained - lost) * mean**2
    )
    return max(1.0, float(grouped / single))


def wilson(passed: int, total: int) -> Interval:
    """One pass rate (Wilson score interval, without continuity correction)."""
    _check_counts(passed)
    _check_total(passed, total)
    rate = passed / total
    scale = 1 + Z**2 / total
    center = (rate + Z**2 / (2 * total)) / scale
    margin = Z * sqrt(rate * (1 - rate) / total + Z**2 / (4 * total**2)) / scale
    # At the ends the limit is exactly 0 or 1, but rounding can miss it.
    low = 0.0 if passed == 0 else center - margin
    high = 1.0 if passed == total else center + margin
    return Interval(rate, low, high)


def cohens_kappa(table: Sequence[Sequence[int]]) -> Kappa | None:
    """Agreement between two graders beyond luck.

    ``table`` counts answers, with rows for one grader and columns for the other. None when both
    graders put everything in the same single category: kappa is undefined there. The standard
    error is the large-sample one for a kappa that isn't zero (Fleiss, Cohen and Everitt, 1969).
    """
    size = len(table)
    if size == 0 or any(len(row) != size for row in table):
        raise ValueError("the table must be square and not empty")
    for row in table:
        _check_counts(*row)
    n = sum(map(sum, table))
    if n == 0:
        raise ValueError("the table must count at least one answer")

    # Fractions, because A + B - C is often 0 and rounding could push it below.
    p = [[Fraction(count, n) for count in row] for row in table]
    r = [sum(row) for row in p]
    c = [sum(column) for column in zip(*p, strict=True)]
    categories = range(size)
    po = sum(p[i][i] for i in categories)
    pe = sum(r[i] * c[i] for i in categories)
    if pe == 1:
        return None
    k = (po - pe) / (1 - pe)

    a = sum(p[i][i] * (1 - (r[i] + c[i]) * (1 - k)) ** 2 for i in categories)
    b = (1 - k) ** 2 * sum(
        p[i][j] * (c[i] + r[j]) ** 2 for i in categories for j in categories if i != j
    )
    margin = Z * sqrt((a + b - (k - pe * (1 - k)) ** 2) / (n * (1 - pe) ** 2))
    value = float(k)
    return Kappa(value, max(-1.0, value - margin), min(1.0, value + margin), float(po))


def _check_counts(*counts: int) -> None:
    if any(count < 0 for count in counts):
        raise ValueError(f"counts can't be negative: {counts}")


def _check_total(part: int, total: int) -> None:
    if total <= 0:
        raise ValueError(f"the total must be positive: {total}")
    if part > total:
        raise ValueError(f"{part} questions counted, but the total is {total}")
