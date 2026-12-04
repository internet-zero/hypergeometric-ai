"""Statistics: Wilson intervals, exact McNemar, hypergeometric bounds, and FWER control."""

from __future__ import annotations

import math
from collections.abc import Sequence

from hypergeometric.schemas import ArmStats


def wilson_interval(passed: int, total: int, z: float = 1.96) -> tuple[float, float]:
    if total == 0:
        return 0.0, 1.0
    p = passed / total
    denom = 1 + z * z / total
    centre = p + z * z / (2 * total)
    margin = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total))
    return max(0.0, (centre - margin) / denom), min(1.0, (centre + margin) / denom)


def mcnemar_exact(b: int, c: int) -> float:
    """Two-sided exact McNemar p-value on discordant pair counts b, c."""
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    tail = sum(math.comb(n, i) for i in range(k + 1)) * (0.5**n)
    return min(1.0, 2 * tail)


def _binom_cdf(k: int, n: int, p: float) -> float:
    """Exact P(X <= k) for X ~ Binomial(n, p)."""
    if p <= 0.0:
        return 1.0
    if p >= 1.0:
        return 1.0 if k >= n else 0.0
    q = 1.0 - p
    total = 0.0
    for i in range(k + 1):
        total += math.comb(n, i) * (p**i) * (q ** (n - i))
    return min(1.0, total)


def clopper_pearson_upper(failures: int, total: int, alpha: float = 0.05) -> float:
    """One-sided exact (1 - alpha) Clopper-Pearson upper bound on violation rate."""
    if total <= 0:
        return 1.0
    if failures >= total:
        return 1.0
    if failures == 0:
        return 1.0 - (alpha ** (1.0 / total))
    lo, hi = failures / total, 1.0
    for _ in range(60):
        mid = 0.5 * (lo + hi)
        if _binom_cdf(failures, total, mid) > alpha:
            lo = mid
        else:
            hi = mid
    return hi


def rule_of_three_bound(n: int) -> float:
    """Rule-of-three 95% upper violation bound when 0 failures occur in n probes."""
    return min(1.0, 3.0 / n) if n > 0 else 1.0


def hypergeometric_miss_prob(population: int, defects: int, sample: int) -> float:
    """Exact probability of observing 0 defects when drawing `sample` from `population`
    without replacement containing `defects` bad items: C(N-K, n) / C(N, n).
    """
    if population <= 0 or sample <= 0 or defects <= 0:
        return 1.0
    if sample > population - defects:
        return 0.0
    return math.comb(population - defects, sample) / math.comb(population, sample)


def binomial_miss_prob(defect_rate: float, sample: int) -> float:
    """Probability of observing 0 defects in `sample` i.i.d. draws at rate p: (1 - p)^n."""
    if sample <= 0 or defect_rate <= 0.0:
        return 1.0
    if defect_rate >= 1.0:
        return 0.0
    return (1.0 - defect_rate) ** sample


def min_probes_binomial(defect_rate: float, max_miss_prob: float) -> int:
    """Smallest n such that (1 - defect_rate)^n <= max_miss_prob."""
    if defect_rate <= 0.0 or max_miss_prob <= 0.0:
        raise ValueError("defect_rate and max_miss_prob must be > 0")
    if defect_rate >= 1.0:
        return 1
    return max(1, math.ceil(math.log(max_miss_prob) / math.log(1.0 - defect_rate)))


def min_probes_hypergeometric(population: int, defects: int, max_miss_prob: float) -> int:
    """Smallest n <= N such that C(N-K, n) / C(N, n) <= max_miss_prob."""
    if population <= 0 or defects <= 0:
        raise ValueError("population and defects must be > 0")
    for n in range(1, population + 1):
        if hypergeometric_miss_prob(population, defects, n) <= max_miss_prob:
            return n
    return population


def holm_bonferroni(p_values: Sequence[float]) -> list[float]:
    """Step-down Holm-Bonferroni adjusted p-values controlling FWER <= alpha."""
    m = len(p_values)
    if m == 0:
        return []
    indexed = sorted(enumerate(p_values), key=lambda pair: pair[1])
    adjusted = [0.0] * m
    running_max = 0.0
    for rank, (orig_idx, p) in enumerate(indexed):
        val = min(1.0, p * (m - rank))
        running_max = max(running_max, val)
        adjusted[orig_idx] = running_max
    return adjusted


def benjamini_hochberg(p_values: Sequence[float]) -> list[float]:
    """Step-up Benjamini-Hochberg adjusted q-values controlling FDR <= alpha."""
    m = len(p_values)
    if m == 0:
        return []
    indexed = sorted(enumerate(p_values), key=lambda pair: pair[1], reverse=True)
    adjusted = [0.0] * m
    running_min = 1.0
    for rev_rank, (orig_idx, p) in enumerate(indexed):
        rank = m - rev_rank
        val = min(1.0, p * m / rank)
        running_min = min(running_min, val)
        adjusted[orig_idx] = running_min
    return adjusted


def unpaired_two_proportion_p(pass_a: int, n_a: int, pass_b: int, n_b: int) -> float:
    """Two-sided pooled z-test p-value for unpaired proportions."""
    if n_a <= 0 or n_b <= 0:
        return 1.0
    p_a = pass_a / n_a
    p_b = pass_b / n_b
    p_pool = (pass_a + pass_b) / (n_a + n_b)
    se = math.sqrt(max(0.0, p_pool * (1.0 - p_pool) * (1.0 / n_a + 1.0 / n_b)))
    if se == 0.0:
        return 1.0
    z = abs(p_a - p_b) / se
    return math.erfc(z / math.sqrt(2.0))


def classify(with_stats: ArmStats, without_stats: ArmStats, threshold: float) -> tuple[str, bool]:
    """Return (verdict, borderline). Cells per DESIGN.md §2.7."""
    if with_stats.total == 0 or without_stats.total == 0:
        return "NO-DATA", True
    w_lo, w_hi = wilson_interval(with_stats.passed, with_stats.total)
    wo_lo, wo_hi = wilson_interval(without_stats.passed, without_stats.total)
    borderline = (w_lo < threshold < w_hi) or (wo_lo < threshold < wo_hi)
    complies_with = with_stats.rate >= threshold
    complies_without = without_stats.rate >= threshold
    if complies_with and complies_without:
        return "DELETE", borderline
    if complies_with:
        return "KEEP", borderline
    if complies_without:
        return "FIX-URGENT", borderline
    return "REWRITE", borderline
