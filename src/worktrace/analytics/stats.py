"""Small, dependency-free statistics used by the flow tools. All deterministic."""

from __future__ import annotations

import math
from collections.abc import Sequence


def percentile(values: Sequence[float], p: float) -> float | None:
    """Linear interpolation between closest ranks (same as DuckDB quantile_cont)."""
    if not values:
        return None
    v = sorted(values)
    k = (len(v) - 1) * p / 100
    lo, hi = math.floor(k), math.ceil(k)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


def summarize(values: Sequence[float], percentiles: Sequence[int] = (50, 75, 90)) -> dict:
    if not values:
        return {"n": 0}
    return {
        "n": len(values),
        "mean_h": round(sum(values) / len(values), 2),
        **{f"p{p}_h": round(percentile(values, p), 2) for p in percentiles},
    }


def _p_two_sided(z: float) -> float:
    return math.erfc(abs(z) / math.sqrt(2))


def mann_whitney_u(a: Sequence[float], b: Sequence[float]) -> float | None:
    """Two-sided p-value, normal approximation with tie and continuity correction.

    Distribution-free, which suits skewed duration data. Returns None when either sample has
    fewer than 8 values (approximation unreliable).
    """
    n1, n2 = len(a), len(b)
    if n1 < 8 or n2 < 8:
        return None
    combined = sorted([(x, 0) for x in a] + [(x, 1) for x in b])
    ranks = [0.0] * len(combined)
    ties = 0.0
    i = 0
    while i < len(combined):
        j = i
        while j + 1 < len(combined) and combined[j + 1][0] == combined[i][0]:
            j += 1
        avg = (i + j) / 2 + 1
        for k in range(i, j + 1):
            ranks[k] = avg
        t = j - i + 1
        ties += t**3 - t
        i = j + 1
    r1 = sum(r for r, (_, g) in zip(ranks, combined) if g == 0)
    u1 = r1 - n1 * (n1 + 1) / 2
    n = n1 + n2
    sigma = math.sqrt(n1 * n2 / 12 * ((n + 1) - ties / (n * (n - 1))))
    if sigma == 0:
        return 1.0
    mu = n1 * n2 / 2
    z = (abs(u1 - mu) - 0.5) / sigma
    return round(_p_two_sided(max(z, 0.0)), 4)


def poisson_rate_test(count_a: int, exposure_a: float, count_b: int, exposure_b: float) -> float | None:
    """Two-sided p-value that two Poisson rates are equal (conditional binomial, normal approx)."""
    total = count_a + count_b
    if total < 10:
        return None
    p0 = exposure_a / (exposure_a + exposure_b)
    z = (count_a - total * p0) / math.sqrt(total * p0 * (1 - p0))
    return round(_p_two_sided(z), 4)


def two_proportion_test(x1: int, n1: int, x2: int, n2: int) -> float | None:
    if min(n1, n2) < 10:
        return None
    pooled = (x1 + x2) / (n1 + n2)
    se = math.sqrt(pooled * (1 - pooled) * (1 / n1 + 1 / n2))
    if se == 0:
        return 1.0
    return round(_p_two_sided((x1 / n1 - x2 / n2) / se), 4)
