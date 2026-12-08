"""Certify nonperiodic rational B-splines by their coefficients after native export."""

import math
from OCP.BRepAdaptor import BRepAdaptor_Curve
from OCP.GeomAbs import GeomAbs_BSplineCurve, GeomAbs_BezierCurve
from .common import require


def normalized(values):
    low, high = values[0], values[-1]
    require(high > low, "invalid_spline_domain")
    return [(v - low) / (high - low) for v in values]


def same_basis(edge, spline, sketch, offset_mm):
    adaptor = BRepAdaptor_Curve(edge.wrapped)
    if adaptor.GetType() == GeomAbs_BSplineCurve:
        curve = adaptor.BSpline()
        knots = [
            curve.Knot(i)
            for i in range(1, 1 + curve.NbKnots())
            for _ in range(curve.Multiplicity(i))
        ]
    elif adaptor.GetType() == GeomAbs_BezierCurve:
        curve = adaptor.Bezier()
        knots = [0] * (curve.Degree() + 1) + [1] * (curve.Degree() + 1)
    else:
        return False
    n = curve.NbPoles()
    if (
        spline.degree != curve.Degree()
        or len(spline.points) != n
        or len(spline.knots) != len(knots)
    ):
        return False
    if not math.isclose(adaptor.FirstParameter(), knots[0], abs_tol=1e-10) or not math.isclose(
        adaptor.LastParameter(), knots[-1], abs_tol=1e-10
    ):
        return False
    from .native import cross

    x, y = sketch.frame.x, sketch.frame.y
    normal = cross(x, y)
    expected = []
    for key in spline.points:
        u, v = sketch.points[key]
        expected.append(
            [
                p + u * a + v * b + offset_mm * c
                for p, a, b, c in zip(sketch.frame.origin, x, y, normal)
            ]
        )
    poles = [curve.Pole(i).Coord() for i in range(1, n + 1)]
    weights = [curve.Weight(i) for i in range(1, n + 1)]
    actual_knots = normalized(knots)
    input_knots = normalized(spline.knots)
    source_weights = spline.weights or [1] * n
    for reverse in (False, True):
        ps = poles[::-1] if reverse else poles
        ws = weights[::-1] if reverse else weights
        ks = [1 - k for k in reversed(actual_knots)] if reverse else actual_knots
        if (
            all(math.dist(p, q) <= 1e-7 for p, q in zip(expected, ps))
            and all(abs(a - b) <= 1e-10 for a, b in zip(input_knots, ks))
            and all(
                abs(a / source_weights[0] - b / ws[0]) <= 1e-10 for a, b in zip(source_weights, ws)
            )
        ):
            return True
    return False


def verify_export(doc, sketch, feature, folder):
    from tempfile import TemporaryDirectory
    from pathlib import Path
    from .geometry import read
    from .plan import Spline

    curves = [g for g in sketch.curves.values() if isinstance(g, Spline) and g.knots]
    if not curves:
        return
    require(feature.combine == "new", "spline_boundary_unverified")
    with TemporaryDirectory(dir=folder) as temp:
        path = Path(temp) / "spline.step"
        doc.ExportData(str(path), "stp")
        edges = read(path).Edges()
        for spline in curves:
            offsets = [
                feature.first,
                -(feature.first if feature.mode == "symmetric" else feature.second),
            ]
            for offset in offsets:
                hits = sum(same_basis(e, spline, sketch, offset) for e in edges)
                require(
                    hits == 1,
                    "spline_basis_unverified",
                    f"{feature.id} offset={offset} matches={hits}",
                )
