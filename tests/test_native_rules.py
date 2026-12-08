"""Offline rules ported from live MCP findings. They do not prove Windows CATIA behaviour."""

import math
from types import SimpleNamespace as NS

import pytest

from farm import native
from farm.common import Reject
from farm.plan import Frame, Hole, Pattern, Support, cube, sketch


def square(origin=(0, 0, 0)):
    corners = [(0, 0), (10, 0), (10, 10), (0, 10)]
    loop = [dict(kind="line", start=a, end=b) for a, b in zip(corners, corners[1:] + corners[:1])]
    return sketch("s1", "b1", Frame(origin=origin), [loop])


def test_cube_sketch_has_axis_constraints():
    s = cube().steps[0]
    assert any(c.kind in ("x", "y") for c in s.constraints)


def test_retained_origin_is_identity():
    s = square((5, 7, 0))
    assert native.sketch_shift(s, (5, 7, 0, 1, 0, 0, 0, 1, 0)) == (0, 0)


def test_dropped_in_plane_origin_is_compensated():
    # CATIA kept the axes but reset the origin to the plane origin (live 2026-12-04..06).
    s = square((5, 7, 0))
    shift = native.sketch_shift(s, (0, 0, 0, 1, 0, 0, 0, 1, 0))
    assert shift == (5, 7)
    points = native.local_points(s, shift)
    for key, (u, v) in s.points.items():
        assert points[key] == (u + 5, v + 7)
    for c in s.constraints:
        if c.kind in ("x", "y"):
            assert native.axis_value(c, shift) == c.value + shift[c.kind == "y"]


def test_changed_axes_or_plane_are_rejected():
    s = square((5, 7, 0))
    with pytest.raises(Reject, match="sketch_frame_mismatch"):
        native.sketch_shift(s, (5, 7, 0, 0, 1, 0, 1, 0, 0))
    with pytest.raises(Reject, match="sketch_plane_mismatch"):
        native.sketch_shift(s, (5, 7, 3, 1, 0, 0, 0, 1, 0))


class Param:
    def __init__(self):
        self.Value = None

    def ValuateFromString(self, text):
        number = float(text.rstrip("abcdefghijklmnopqrstuvwxyz"))
        self.Value = number


def hole(**kw):
    return Hole(
        op="hole",
        id="h1",
        body="b1",
        support=Support(kind="face", center=(0, 0, 0)),
        point=(0, 0, 0),
        direction=(0, 0, -1),
        diameter=6,
        **kw,
    )


def fake_hole():
    return NS(
        Type=None,
        CounterSunkMode=None,
        BottomType=None,
        BottomLimit=NS(LimitMode=None, Dimension=Param()),
        Diameter=Param(),
        HeadDiameter=Param(),
        HeadDepth=Param(),
        HeadAngle=Param(),
    )


def test_blind_depth_is_written_to_bottom_limit():
    h = fake_hole()
    native.configure_hole(h, hole(depth=5))
    assert (h.Type, h.BottomLimit.LimitMode, h.BottomLimit.Dimension.Value) == (0, 0, 5)
    assert h.Diameter.Value == 6


def test_through_hole_uses_up_to_last():
    h = fake_hole()
    native.configure_hole(h, hole())
    assert h.BottomLimit.LimitMode == 2 and h.BottomLimit.Dimension.Value is None


def test_countersink_uses_countersunk_mode_not_mode():
    h = fake_hole()
    native.configure_hole(h, hole(head_diameter=12, head_angle=math.radians(90)))
    assert (h.Type, h.CounterSunkMode) == (3, 2)
    assert h.HeadAngle.Value == pytest.approx(90)


def test_counterbore_and_unsupported_heads():
    h = fake_hole()
    native.configure_hole(h, hole(depth=8, head_diameter=10, head_depth=3))
    assert h.Type == 2 and h.CounterSunkMode is None
    with pytest.raises(Reject, match="hole_head_unsupported"):
        native.hole_spec(hole(head_depth=3))


def test_hole_depth_readback_mismatch_fails():
    h = fake_hole()

    class Stuck(Param):
        def ValuateFromString(self, text):
            self.Value = 10  # CATIA default observed live

    h.BottomLimit.Dimension = Stuck()
    with pytest.raises(Reject, match="hole_value_mismatch"):
        native.configure_hole(h, hole(depth=5))


def repartition():
    return NS(InstancesCount=NS(Value=None), Spacing=Param(), AngularSpacing=Param())


def test_circular_pattern_requires_rotated_copies():
    step = Pattern(
        op="circular_pattern",
        id="p1",
        body="b1",
        seed="h1",
        origin=(0, 0, 0),
        direction=(0, 0, 1),
        count=6,
        spacing=math.radians(60),
    )
    p = NS(
        CircularPatternParameters=None,
        RadialRepartition=repartition(),
        AngularRepartition=repartition(),
        RadialAlignment=True,
    )
    native.configure_pattern(p, step)
    native.check_pattern(p, step)
    p.RadialAlignment = False
    with pytest.raises(Reject, match="pattern_parameter_mismatch"):
        native.check_pattern(p, step)


def test_rectangular_pattern_readback():
    step = Pattern(
        op="linear_pattern",
        id="p1",
        body="b1",
        seed="h1",
        origin=(0, 0, 0),
        direction=(1, 0, 0),
        count=3,
        spacing=12,
        second_direction=(0, 1, 0),
        second_count=2,
        second_spacing=14,
    )
    p = NS(
        FirstRectangularPatternParameters=None,
        SecondRectangularPatternParameters=None,
        FirstDirectionRepartition=repartition(),
        SecondDirectionRepartition=repartition(),
    )
    native.configure_pattern(p, step)
    native.check_pattern(p, step)
    assert p.FirstDirectionRepartition.Spacing.Value == 12
    assert p.SecondDirectionRepartition.Spacing.Value == 14
    p.FirstDirectionRepartition.Spacing.Value = 14
    with pytest.raises(Reject, match="pattern_parameter_mismatch"):
        native.check_pattern(p, step)
