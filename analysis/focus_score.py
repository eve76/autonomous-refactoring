"""Signed dynamic score and total score of the dynamic-focus experiment.

For one case and metric, with ``r = candidate_mean / baseline_mean``::

    d = 100 * (1 - 1 / r)

Improvements are negative, regressions positive, and ``r == 1`` is zero.
Every case has equal weight inside a metric; metrics are combined with the
profile's dynamic weights.  Totals are::

    T_before = 0.1 * P_static(S) + D(S | S)      (D(S | S) == 0)
    T_after  = 0.1 * P_static(C) + 1.0 * D(C | S)

Nothing is clipped, rounded, or given an epsilon.  The legacy penalty
functions in ``analysis.penalty`` are deliberately left unchanged.
"""

from __future__ import annotations

import math
from typing import Iterable, Mapping

from config import FOCUS_DYNAMIC_WEIGHT, FOCUS_STATIC_WEIGHT


PROFILE_METRICS = {
    "mongodb-query": ("mongodb_real_time",),
    "ferretdb": ("ferretdb_ns_per_op", "ferretdb_bytes_per_op"),
}


class FocusScoreError(ValueError):
    """A score input cannot produce a finite, defined dynamic score."""


def case_score(ratio: float) -> float:
    value = float(ratio)
    if not math.isfinite(value) or value <= 0:
        raise FocusScoreError(f"ratio must be finite and positive (got {ratio!r})")
    return 100.0 * (1.0 - 1.0 / value)


def comparison_ratios(profile: str, comparison: Mapping | None) -> dict[str, list[float]]:
    """Extract per-case ratios from a runner comparison dict (``to_dict``)."""
    if not isinstance(comparison, Mapping):
        raise FocusScoreError("dynamic comparison is missing")
    cases = [
        case for case in comparison.get("comparisons", [])
        if isinstance(case, Mapping) and case.get("status") == "available"
    ]
    if profile == "mongodb-query":
        ratios = {"mongodb_real_time": [case.get("ratio") for case in cases]}
    elif profile == "ferretdb":
        ratios = {
            "ferretdb_ns_per_op": [case.get("ns_per_op_ratio") for case in cases],
            "ferretdb_bytes_per_op": [case.get("bytes_per_op_ratio") for case in cases],
        }
    else:
        raise FocusScoreError(f"unsupported dynamic-focus profile {profile!r}")
    if not cases or any(r is None for values in ratios.values() for r in values):
        raise FocusScoreError("dynamic comparison has no complete matched cases")
    return {metric: [float(r) for r in values] for metric, values in ratios.items()}


def dynamic_score(
    profile: str,
    ratios: Mapping[str, Iterable[float]],
    weights: Mapping[str, float],
) -> tuple[float, dict[str, float]]:
    """Return ``(D, per-metric equal-case means)`` at full precision."""
    if profile not in PROFILE_METRICS:
        raise FocusScoreError(f"unsupported dynamic-focus profile {profile!r}")
    total = 0.0
    breakdown: dict[str, float] = {}
    for metric in PROFILE_METRICS[profile]:
        values = [case_score(r) for r in ratios.get(metric, [])]
        if not values:
            raise FocusScoreError(f"no cases for dynamic metric {metric}")
        mean = math.fsum(values) / len(values)
        breakdown[metric] = mean
        total += float(weights.get(metric, 0.0)) * mean
    if not math.isfinite(total):
        raise FocusScoreError("dynamic score is not finite")
    return total, breakdown


def total_before(static_penalty: float, self_dynamic: float = 0.0) -> float:
    return FOCUS_STATIC_WEIGHT * float(static_penalty) + float(self_dynamic)


def total_after(static_penalty: float, dynamic: float) -> float:
    return FOCUS_STATIC_WEIGHT * float(static_penalty) + FOCUS_DYNAMIC_WEIGHT * float(dynamic)


def select_winner(candidates: Iterable[Mapping]) -> Mapping | None:
    """Minimum ``(T_after, candidate_id)`` among eligible candidates."""
    eligible = [c for c in candidates if c.get("eligible") is True]
    if not eligible:
        return None
    return min(eligible, key=lambda c: (float(c["total_after"]), str(c["candidate_id"])))
