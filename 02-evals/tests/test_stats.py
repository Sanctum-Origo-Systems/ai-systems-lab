"""The statistics reach published worked values, so a wrong formula can't go unnoticed."""

import pytest
from lab_evals.stats import (
    Interval,
    Kappa,
    cohens_kappa,
    design_effect,
    mcnemar_exact,
    paired_difference,
    wilson,
)


def close(expected: float, decimals: int = 4):
    """Equal to the decimals shown."""
    return pytest.approx(expected, abs=0.5 * 10**-decimals, rel=0)


def limits(result: Interval | Kappa) -> tuple[float, float]:
    return result.low, result.high


# mcnemar_exact


def test_mcnemar_reaches_the_published_values():
    assert mcnemar_exact(6, 16) == close(0.052479, 6)  # contingencytables, cavo_2012
    assert mcnemar_exact(1, 7) == 0.0703125  # 18/256, by hand


def test_mcnemar_without_any_disagreement_is_1():
    assert mcnemar_exact(0, 0) == 1.0


def test_mcnemar_is_the_same_when_gained_and_lost_are_swapped():
    assert mcnemar_exact(16, 6) == mcnemar_exact(6, 16)


def test_mcnemar_handles_large_counts():
    assert mcnemar_exact(5000, 5000) == 1.0
    assert 0 < mcnemar_exact(4000, 6000) < 1e-80


@pytest.mark.parametrize("counts", [(-1, 3), (3, -1)])
def test_mcnemar_refuses_negative_counts(counts):
    with pytest.raises(ValueError, match="negative"):
        mcnemar_exact(*counts)


# paired_difference


def test_paired_difference_reaches_the_published_values():
    # contingencytables, cavo_2012. The plain Wald interval would be -0.1184 to -0.0058.
    result = paired_difference(6, 16, 161)
    assert result.estimate == close(-0.0621)
    assert limits(result) == (close(-0.1195), close(-0.0032))


def test_paired_difference_without_any_disagreement_still_has_a_width():
    result = paired_difference(0, 0, 400)
    assert result.estimate == 0
    assert limits(result) == (close(-0.0069), close(0.0069))


def test_paired_difference_is_mirrored_when_gained_and_lost_are_swapped():
    result = paired_difference(6, 16, 161)
    mirrored = paired_difference(16, 6, 161)
    assert mirrored.estimate == -result.estimate
    assert limits(mirrored) == pytest.approx((-result.high, -result.low))


def test_paired_difference_limits_are_cut_to_minus_1_and_1():
    assert paired_difference(1, 0, 1).high == 1.0
    assert paired_difference(0, 1, 1).low == -1.0


@pytest.mark.parametrize(
    ("counts", "message"),
    [
        ((-1, 3, 10), "negative"),
        ((3, -1, 10), "negative"),
        ((0, 0, 0), "positive"),
        ((0, 0, -1), "positive"),
        ((6, 5, 10), "total is 10"),
    ],
)
def test_paired_difference_refuses_impossible_counts(counts, message):
    with pytest.raises(ValueError, match=message):
        paired_difference(*counts)


def test_paired_difference_accepts_a_change_in_every_question():
    assert paired_difference(6, 4, 10).estimate == 0.2


# wilson


@pytest.mark.parametrize(
    ("passed", "total", "estimate", "low", "high"),
    [
        (13, 16, 0.8125, 0.5699, 0.9341),  # contingencytables, ligarden_2010
        (81, 263, 0.3080, 0.2553, 0.3662),  # Newcombe 1998
    ],
)
def test_wilson_reaches_the_published_values(passed, total, estimate, low, high):
    result = wilson(passed, total)
    assert result.estimate == close(estimate)
    assert limits(result) == (close(low), close(high))


def test_wilson_ends_are_exact():
    for total in range(1, 200):
        none, every = wilson(0, total), wilson(total, total)
        assert (none.estimate, none.low) == (0.0, 0.0)
        assert (every.estimate, every.high) == (1.0, 1.0)
        assert 0 < none.high < 1
        assert 0 < every.low < 1


@pytest.mark.parametrize(
    ("counts", "message"),
    [((-1, 10), "negative"), ((0, 0), "positive"), ((11, 10), "total is 10")],
)
def test_wilson_refuses_impossible_counts(counts, message):
    with pytest.raises(ValueError, match=message):
        wilson(*counts)


# cohens_kappa


def test_kappa_reaches_the_published_values():
    # The SAS example used by statsmodels.
    result = cohens_kappa([[0, 4, 1], [0, 8, 0], [0, 1, 5]])
    assert result.value == close(0.4842)
    assert limits(result) == (close(0.2137), close(0.7547))
    assert result.agreement == close(13 / 19)


def test_kappa_reaches_the_textbook_value():
    result = cohens_kappa([[20, 5], [10, 15]])
    assert result.value == close(0.4000)
    assert result.agreement == 0.7


def test_kappa_of_a_grader_that_always_says_pass_is_0():
    result = cohens_kappa([[95, 0], [5, 0]])
    assert result.agreement == 0.95
    assert result.value == 0


@pytest.mark.parametrize("table", [[[7, 0], [0, 0]], [[0, 0], [0, 7]], [[7]]])
def test_kappa_is_undefined_when_everything_is_in_one_category(table):
    assert cohens_kappa(table) is None


def test_kappa_of_full_agreement_is_exactly_1():
    # With floats, the variance of some of these lands just below 0 and has no square root.
    for first in range(1, 30):
        for second in range(1, 30):
            assert cohens_kappa([[first, 0], [0, second]]) == Kappa(1.0, 1.0, 1.0, 1.0)


def test_kappa_limits_are_cut_to_minus_1_and_1():
    assert cohens_kappa([[3, 1], [1, 3]]).high == 1.0
    assert cohens_kappa([[1, 3], [3, 1]]).low == -1.0


@pytest.mark.parametrize(
    ("table", "message"),
    [
        ([], "square"),
        ([[]], "square"),
        ([[1, 2]], "square"),
        ([[1, 2], [3]], "square"),
        ([[1, 2], [3, 4], [5, 6]], "square"),
        ([[5, -1], [0, 5]], "negative"),
        ([[0, 0], [0, 0]], "at least one"),
    ],
)
def test_kappa_refuses_a_malformed_table(table, message):
    with pytest.raises(ValueError, match=message):
        cohens_kappa(table)


# --- design effect ----------------------------------------------------------------------------


def test_groups_of_one_question_have_no_design_effect():
    groups = [(1, 1)] * 3 + [(-1, 1)] * 2 + [(0, 1)] * 95
    assert design_effect(groups, 3, 2) == 1.0


def test_nothing_changed_has_no_design_effect():
    assert design_effect([(0, 2)] * 50, 0, 0) == 1.0


def test_twins_that_always_change_together_double_the_variance():
    # 10 pairs gained both, 10 lost both, 180 pairs unchanged: like 20 independent changes
    # counted twice, so the variance is about twice what 40 independent changes would give.
    groups = [(2, 2)] * 10 + [(-2, 2)] * 10 + [(0, 2)] * 180
    assert design_effect(groups, 20, 20) == pytest.approx(2 * (399 / 400) * (200 / 199))


def test_twins_that_change_apart_have_about_no_design_effect():
    # Every pair that changed, changed in one twin only.
    groups = [(1, 2)] * 20 + [(-1, 2)] * 20 + [(0, 2)] * 160
    assert design_effect(groups, 20, 20) == pytest.approx(1.0, abs=0.01)


def test_twins_that_cancel_never_narrow_the_interval():
    groups = [(0, 2)] * 20 + [(0, 2)] * 180
    assert design_effect(groups, 20, 20) == 1.0


def test_a_design_effect_widens_the_bonett_price_margin_by_its_square_root():
    plain = paired_difference(12, 30, 400)
    wide = paired_difference(12, 30, 400, design_effect=2.0)
    centre = (plain.low + plain.high) / 2
    assert (wide.low + wide.high) / 2 == pytest.approx(centre)
    assert (wide.high - wide.low) == pytest.approx((plain.high - plain.low) * 2**0.5)
    assert wide.estimate == plain.estimate


@pytest.mark.parametrize(
    ("groups", "gained", "lost", "message"),
    [
        ([(1, 1), (0, 1)], 2, 0, "don't add up"),
        ([(1, 1), (0, 0)], 1, 0, "at least one question"),
        ([(1, 1)], 2, 0, "the total is 1"),
    ],
)
def test_a_design_effect_of_groups_that_dont_fit_the_counts_is_refused(
    groups, gained, lost, message
):
    with pytest.raises(ValueError, match=message):
        design_effect(groups, gained, lost)


def test_a_design_effect_below_1_is_refused():
    with pytest.raises(ValueError, match="at least 1"):
        paired_difference(1, 1, 10, design_effect=0.5)


def test_a_design_effect_centres_each_group_on_the_mean_change_times_its_size():
    # 10 pairs gained both twins, 190 pairs didn't change: 20 gained of 400, a mean of 0.05.
    # Worked by hand: grouped = 200/199 * (10 * (2 - 0.1)**2 + 190 * (0 - 0.1)**2) = 200/199 * 38,
    # single = 400/399 * (20 * 0.95**2 + 380 * 0.05**2) = 400/399 * 19.
    groups = [(2, 2)] * 10 + [(0, 2)] * 190
    assert design_effect(groups, 20, 0) == pytest.approx((200 / 199 * 38) / (400 / 399 * 19))


def test_a_design_effect_with_groups_of_different_sizes():
    # 5 pairs lost both, 10 single questions gained, 90 pairs and 10 single questions unchanged:
    # N = 210, K = 115, mean = (10 - 10) / 210 = 0, so each group counts its change squared.
    groups = [(-2, 2)] * 5 + [(1, 1)] * 10 + [(0, 2)] * 90 + [(0, 1)] * 10
    grouped = 115 / 114 * (5 * 4 + 10 * 1)
    single = 210 / 209 * (10 + 10)
    assert design_effect(groups, 10, 10) == pytest.approx(grouped / single)
