"""Tests for Pareto frontier selection. Pure logic, no fixtures needed."""

import pytest

from hermes.evolution.pareto import (
    dominates,
    non_dominated,
    frontier,
    invert_minimize,
)


# ---------------------------------------------------------------------------
# dominates() — basic
# ---------------------------------------------------------------------------

def test_dominates_strict_on_all_axes_two():
    a = {"x": 0.9, "y": 0.8}
    b = {"x": 0.5, "y": 0.4}
    assert dominates(a, b)
    assert not dominates(b, a)


def test_dominates_strict_on_one_equal_on_other():
    # a ties on y, wins on x → dominates
    a = {"x": 0.9, "y": 0.5}
    b = {"x": 0.5, "y": 0.5}
    assert dominates(a, b)
    assert not dominates(b, a)


def test_dominates_identical_points_none():
    a = {"x": 0.5, "y": 0.5}
    b = {"x": 0.5, "y": 0.5}
    assert not dominates(a, b)
    assert not dominates(b, a)


def test_dominates_mixed_better_worse():
    # a wins on x, loses on y → no domination either direction
    a = {"x": 0.9, "y": 0.2}
    b = {"x": 0.5, "y": 0.8}
    assert not dominates(a, b)
    assert not dominates(b, a)


def test_dominates_strict_better_on_one_worse_on_none_three_axes():
    a = {"x": 0.5, "y": 0.5, "z": 0.6}
    b = {"x": 0.5, "y": 0.5, "z": 0.5}
    assert dominates(a, b)


def test_dominates_four_axes():
    a = {"w": 1.0, "x": 0.9, "y": 0.8, "z": 0.7}
    b = {"w": 0.5, "x": 0.4, "y": 0.3, "z": 0.2}
    assert dominates(a, b)
    assert not dominates(b, a)


def test_dominates_missing_axis_treated_as_neg_inf():
    # a has axis `y`, b does not → b's y is -inf, a dominates on y and
    # ties/wins on x → a dominates.
    a = {"x": 0.5, "y": 0.5}
    b = {"x": 0.5}
    assert dominates(a, b)
    # The inverse: a missing `y` cannot dominate b that has y=0.5.
    assert not dominates(b, a)


def test_dominates_both_empty_dicts():
    # Two empty dicts: no axes to compare, nobody dominates.
    assert not dominates({}, {})


def test_dominates_single_axis_strict():
    a = {"score": 0.9}
    b = {"score": 0.5}
    assert dominates(a, b)
    assert not dominates(b, a)


def test_dominates_single_axis_tie():
    a = {"score": 0.5}
    b = {"score": 0.5}
    assert not dominates(a, b)


# ---------------------------------------------------------------------------
# non_dominated() — frontier selection
# ---------------------------------------------------------------------------

def test_non_dominated_empty_list():
    assert non_dominated([]) == []


def test_non_dominated_single_point():
    assert non_dominated([{"x": 0.5}]) == [0]


def test_non_dominated_two_points_one_dominates():
    points = [{"x": 0.9, "y": 0.9}, {"x": 0.5, "y": 0.5}]
    assert non_dominated(points) == [0]


def test_non_dominated_two_points_no_domination():
    # classic trade-off
    points = [{"x": 0.9, "y": 0.1}, {"x": 0.1, "y": 0.9}]
    assert non_dominated(points) == [0, 1]


def test_non_dominated_three_points_frontier_of_two():
    points = [
        {"x": 0.9, "y": 0.1},  # extreme on x
        {"x": 0.5, "y": 0.5},  # middle
        {"x": 0.1, "y": 0.9},  # extreme on y
    ]
    # middle is dominated iff some point is >= on both; neither extreme is.
    # so all three survive.
    assert non_dominated(points) == [0, 1, 2]


def test_non_dominated_middle_point_dominated():
    points = [
        {"x": 0.9, "y": 0.1},
        {"x": 0.5, "y": 0.5},
        {"x": 0.1, "y": 0.9},
        {"x": 0.4, "y": 0.4},  # dominated by the middle-point {0.5, 0.5}
    ]
    assert non_dominated(points) == [0, 1, 2]


def test_non_dominated_identical_points_both_kept():
    points = [{"x": 0.5, "y": 0.5}, {"x": 0.5, "y": 0.5}]
    # Neither dominates the other (strict dominance requires > on at least one).
    assert non_dominated(points) == [0, 1]


def test_non_dominated_three_axes():
    points = [
        {"a": 1.0, "b": 0.1, "c": 0.1},
        {"a": 0.1, "b": 1.0, "c": 0.1},
        {"a": 0.1, "b": 0.1, "c": 1.0},
        {"a": 0.5, "b": 0.5, "c": 0.5},  # middle — not dominated
        {"a": 0.05, "b": 0.05, "c": 0.05},  # dominated by all
    ]
    keep = non_dominated(points)
    assert 4 not in keep  # dominated
    assert 0 in keep and 1 in keep and 2 in keep and 3 in keep


def test_non_dominated_four_axes_all_extremes_kept():
    points = [
        {"w": 1.0, "x": 0.1, "y": 0.1, "z": 0.1},
        {"w": 0.1, "x": 1.0, "y": 0.1, "z": 0.1},
        {"w": 0.1, "x": 0.1, "y": 1.0, "z": 0.1},
        {"w": 0.1, "x": 0.1, "y": 0.1, "z": 1.0},
    ]
    assert non_dominated(points) == [0, 1, 2, 3]


def test_non_dominated_all_dominated_except_one():
    points = [
        {"x": 1.0, "y": 1.0},  # dominates everything else
        {"x": 0.5, "y": 0.5},
        {"x": 0.3, "y": 0.4},
        {"x": 0.9, "y": 0.1},  # dominated? x=0.9<1.0, y=0.1<1.0 → yes
    ]
    assert non_dominated(points) == [0]


def test_non_dominated_preserves_input_order():
    points = [
        {"x": 0.1, "y": 0.9},
        {"x": 0.9, "y": 0.1},
        {"x": 0.5, "y": 0.5},
    ]
    result = non_dominated(points)
    assert result == sorted(result)


# ---------------------------------------------------------------------------
# frontier() — key-based wrapper
# ---------------------------------------------------------------------------

def test_frontier_with_objects():
    class Obj:
        def __init__(self, name, axes):
            self.name = name
            self.axes = axes

    objs = [
        Obj("A", {"x": 0.9, "y": 0.1}),
        Obj("B", {"x": 0.1, "y": 0.9}),
        Obj("C", {"x": 0.4, "y": 0.4}),  # dominated by D
        Obj("D", {"x": 0.5, "y": 0.5}),
    ]
    survivors = frontier(objs, key=lambda o: o.axes)
    names = [o.name for o in survivors]
    assert "C" not in names
    assert set(names) == {"A", "B", "D"}


def test_frontier_empty():
    assert frontier([], key=lambda o: {}) == []


def test_frontier_single():
    obj = object()
    assert frontier([obj], key=lambda o: {"x": 1.0}) == [obj]


# ---------------------------------------------------------------------------
# invert_minimize()
# ---------------------------------------------------------------------------

def test_invert_minimize_monotone_decreasing():
    # Shorter string (lower value) → higher score
    short = invert_minimize(100, scale=1000.0)
    long = invert_minimize(10000, scale=1000.0)
    assert short > long


def test_invert_minimize_zero():
    # value=0 → scale / scale = 1.0
    assert invert_minimize(0, scale=1000.0) == 1.0


def test_invert_minimize_in_zero_to_one_range():
    for v in [0, 1, 100, 1000, 10000]:
        s = invert_minimize(v, scale=1000.0)
        assert 0 < s <= 1.0


def test_invert_minimize_negative_raises():
    with pytest.raises(ValueError):
        invert_minimize(-1, scale=1000.0)
