"""Non-dominated (Pareto) frontier selection.

Sign convention: ALL axes are "higher is better" by contract. Callers that
want to minimize an axis (token usage, latency) must negate or invert at the
point of collection. This convention is load-bearing — if a caller passes a
"lower-is-better" axis without inverting, the frontier silently picks the wrong
points. See SPEC.md §4 ("Pareto axes") for the justification for each axis in
this daemon and the inversion formula.

Reference: Hermes uses a weighted composite (hermes-gepa/evolution/core/fitness.py:23-31).
This module intentionally does NOT compose axes — it keeps them separate and
returns the full non-dominated set. See SPEC.md §1 and §2 for the rationale.

Pure logic. No I/O, no subprocess, no external deps.
"""

from __future__ import annotations

from typing import Callable, Iterable, TypeVar, Sequence

T = TypeVar("T")


def dominates(a: dict[str, float], b: dict[str, float]) -> bool:
    """Return True iff point `a` Pareto-dominates point `b`.

    Definition (maximization, higher=better on every axis):
        a dominates b  iff
            (∀ axis k in a.keys() ∪ b.keys(): a[k] >= b[k])
            ∧ (∃ axis k: a[k] > b[k])

    Missing axes in either point default to -infinity — a point that omits an
    axis is treated as worst-possible on that axis, so it cannot dominate a
    point that provides a finite value. This is the safer default: mutations
    that fail to produce an axis score are not allowed to "dominate by default".

    Args:
        a: dict mapping axis name -> float (higher is better)
        b: dict mapping axis name -> float (higher is better)

    Returns:
        True iff a strictly dominates b.
    """
    axes = set(a.keys()) | set(b.keys())
    if not axes:
        # Two empty dicts: no axes to compare, nobody dominates.
        return False

    strictly_better_on_any = False
    for k in axes:
        av = a.get(k, float("-inf"))
        bv = b.get(k, float("-inf"))
        if av < bv:
            return False
        if av > bv:
            strictly_better_on_any = True
    return strictly_better_on_any


def non_dominated(points: Sequence[dict[str, float]]) -> list[int]:
    """Return indices of points on the non-dominated frontier.

    A point is on the frontier iff no other point dominates it. Ties (two
    points with identical axis values) are BOTH kept — neither dominates the
    other under strict dominance.

    Complexity: O(n^2). Acceptable because populations are ≤ ~20 in this daemon.

    Args:
        points: sequence of axis dicts.

    Returns:
        Sorted list of indices (ascending) that are on the frontier.
    """
    n = len(points)
    on_frontier: list[int] = []
    for i in range(n):
        dominated = False
        for j in range(n):
            if i == j:
                continue
            if dominates(points[j], points[i]):
                dominated = True
                break
        if not dominated:
            on_frontier.append(i)
    return on_frontier


def frontier(
    candidates: Sequence[T],
    key: Callable[[T], dict[str, float]],
) -> list[T]:
    """Apply `non_dominated` to a list of rich objects via a key function.

    Args:
        candidates: list of arbitrary objects.
        key: callable mapping each object to its axis dict.

    Returns:
        The candidates (in input order) that are on the frontier.
    """
    axis_dicts = [key(c) for c in candidates]
    keep = set(non_dominated(axis_dicts))
    return [candidates[i] for i in range(len(candidates)) if i in keep]


def invert_minimize(value: float, scale: float = 1.0) -> float:
    """Helper: convert a "lower is better" value to a higher-is-better score.

    Uses `scale / (scale + value)` so the output is in (0, 1] for value >= 0.
    This is monotone-decreasing in `value`, suitable for plugging into the
    dominates() framework without changing sign conventions.

    Example:
        Candidate body has 4000 chars (latency proxy).
        invert_minimize(4000, scale=1000.0) -> 0.2 (longer = lower score)
    """
    if value < 0:
        raise ValueError(f"invert_minimize requires non-negative value, got {value}")
    return scale / (scale + value)
