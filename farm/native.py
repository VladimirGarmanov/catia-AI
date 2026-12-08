"""CATIA automation, confined to the runner's dedicated interactive STA."""

import math
import time
from pathlib import Path

from .common import Reject, require
from .plan import (
    Boolean,
    Hole,
    Mirror,
    Pattern,
    ProfileFeature,
    Arc,
    Circle,
    Ellipse,
    Extrude,
    Line,
    Refine,
    Revolve,
    Sketch,
    Spline,
)


def array_out(obj, member, count):
    import pythoncom
    from win32com.client import VARIANT

    out = VARIANT(
        pythoncom.VT_ARRAY | pythoncom.VT_VARIANT | pythoncom.VT_BYREF, [float("nan")] * count
    )
    disp = obj._oleobj_
    result = disp.Invoke(disp.GetIDsOfNames(0, member), 0, pythoncom.DISPATCH_METHOD, True, out)
    values = tuple(result if isinstance(result, (tuple, list)) else out.value)
    require(
        len(values) == count and all(math.isfinite(v) for v in values), "native_readback", member
    )
    return values


def bind(nonce, seconds):
    import pythoncom
    import win32com.client as com

    until = time.monotonic() + seconds
    while time.monotonic() < until:
        try:
            rot = pythoncom.GetRunningObjectTable()
            candidates = [lambda: com.GetActiveObject("CATIA.Application")]
            for moniker in rot.EnumRunning():
                candidates.append(
                    lambda m=moniker: (
                        com.Dispatch(
                            rot.GetObject(m).QueryInterface(pythoncom.IID_IDispatch)
                        ).Application
                    )
                )
            for getter in candidates:
                try:
                    app = getter()
                    if str(app.SystemService.Environ("CADFARM_SESSION")) == nonce:
                        require(int(app.Documents.Count) == 0, "session_not_empty")
                        app.DisplayFileAlerts = False
                        app.RefreshDisplay = False
                        return app
                except Exception:
                    continue
        except Exception:
            pass
        time.sleep(1)
    raise Reject(
        "catia_start_unavailable", "No CATIA automation object returned the private launch nonce"
    )


def cross(a, b):
    return tuple(
        a[(i + 1) % 3] * b[(i + 2) % 3] - a[(i + 2) % 3] * b[(i + 1) % 3] for i in range(3)
    )


def members(collection):
    return [collection.Item(i) for i in range(1, int(collection.Count) + 1)]


def dot(a, b):
    return sum(x * y for x, y in zip(a, b))


def sketch_shift(s, actual):
    """In-plane offset (du, dv) of the plan origin in the sketch frame CATIA actually kept.

    Live MCP journal 2026-12-04..06 (catia_create_sketch, POSTCONDITION_FRAME_MISMATCH):
    SetAbsoluteAxisData keeps the requested axes but not a translated in-plane origin.
    Only that translation is compensated; changed axes or a different plane are failures.
    """
    f = s.frame
    require(
        max(abs(a - b) for a, b in zip(tuple(actual[3:9]), tuple(f.x) + tuple(f.y))) < 1e-6,
        "sketch_frame_mismatch",
        s.id,
    )
    shift = [a - b for a, b in zip(f.origin, actual[:3])]
    require(abs(dot(shift, cross(f.x, f.y))) < 1e-6, "sketch_plane_mismatch", s.id)
    return dot(shift, f.x), dot(shift, f.y)


def local_points(s, shift):
    du, dv = shift
    return {k: (u + du, v + dv) for k, (u, v) in s.points.items()}


def axis_value(c, shift):
    """A driving x/y constraint is the signed coordinate of its single point."""
    require(len(c.refs) == 1 and c.value is not None, "constraint_arity", c.kind)
    return c.value + shift[0 if c.kind == "x" else 1]


def make_sketch(part, body, s):
    n = cross(s.frame.x, s.frame.y)
    h = part.HybridShapeFactory
    # The CAA equation is Ax + By + Cz = D.
    offset = sum(a * b for a, b in zip(n, s.frame.origin))
    if offset == 0 and n == (0, 0, 1):
        plane = part.OriginElements.PlaneXY
    else:
        plane = h.AddNewPlaneEquation(*n, offset)
        body.InsertHybridShape(plane)
        part.UpdateObject(plane)
    sk = body.Sketches.Add(part.CreateReferenceFromObject(plane))
    sk.Name = s.id
    sk.SetAbsoluteAxisData(tuple(s.frame.origin + s.frame.x + s.frame.y))
    part.UpdateObject(sk)
    shift = sketch_shift(s, array_out(sk, "GetAbsoluteAxisData", 9))
    xy_of = local_points(s, shift)
    factory = sk.OpenEdition()
    pts = {k: factory.CreatePoint(*xy) for k, xy in xy_of.items()}
    for key, p in pts.items():
        p.Construction = True
        p.Name = "Point_" + key
    objects = dict(pts)
    for k, g in s.curves.items():
        if isinstance(g, Line):
            curve = factory.CreateLine(*xy_of[g.start], *xy_of[g.end])
            curve.StartPoint, curve.EndPoint = pts[g.start], pts[g.end]
        elif isinstance(g, Circle):
            curve = factory.CreateClosedCircle(*xy_of[g.center], g.radius)
            curve.CenterPoint = pts[g.center]
        elif isinstance(g, Arc):
            center = xy_of[g.center]
            a, b = (g.start, g.end) if g.ccw else (g.end, g.start)

            def angle(p):
                return math.atan2(xy_of[p][1] - center[1], xy_of[p][0] - center[0]) % (
                    2 * math.pi
                )

            begin, end = angle(a), angle(b)
            if end <= begin:
                end += 2 * math.pi
            curve = factory.CreateCircle(*center, math.dist(center, xy_of[a]), begin, end)
            curve.CenterPoint, curve.StartPoint, curve.EndPoint = pts[g.center], pts[a], pts[b]
        elif isinstance(g, Ellipse):
            curve = factory.CreateClosedEllipse(*xy_of[g.center], *g.axis, g.major, g.minor)
            curve.CenterPoint = pts[g.center]
        elif isinstance(g, Spline):
            require(
                g.representation == "control"
                and (not g.weights or len(set(g.weights)) == 1)
                and (
                    (not g.knots and g.degree is None)
                    or (g.degree is not None and len(g.knots) == len(g.points) + g.degree + 1)
                ),
                "spline_basis_unsupported",
            )
            poles = [factory.CreateControlPoint(*xy_of[p]) for p in g.points]
            curve = factory.CreateSpline(tuple(poles))
            for key, pole in zip(g.points, poles):
                sk.Constraints.AddBiEltCst(
                    2,
                    part.CreateReferenceFromObject(pole),
                    part.CreateReferenceFromObject(pts[key]),
                )
        curve.Name = "Curve_" + k
        curve.Construction = k in s.construction
        objects[k] = curve
    refs = {k: part.CreateReferenceFromObject(obj) for k, obj in objects.items()}
    axes = {
        key: part.CreateReferenceFromObject(axis)
        for key, axis in (
            ("x", sk.AbsoluteAxis.VerticalReference),
            ("y", sk.AbsoluteAxis.HorizontalReference),
        )
    }
    enum = {
        "radius": 14,
        "diameter": 14,
        "coincident": 2,
        "horizontal": 10,
        "vertical": 13,
        "parallel": 8,
        "perpendicular": 11,
        "tangent": 4,
        "distance": 1,
        "length": 5,
        "angle": 6,
        "concentric": 3,
    }
    for item in s.constraints:
        require(item.kind != "equal_length", "unsupported_constraint", "equal_length")
        targets = [refs[k] for k in item.refs]
        value = item.value
        if item.kind == "diameter" and value is not None:
            value /= 2
        if item.kind in axes:
            require(value is not None, "dimension_missing")
            targets.append(axes[item.kind])
            value = axis_value(item, shift)
            on_axis = abs(value) < 1e-12
            code = 2 if on_axis else 1
            value = None if on_axis else abs(value)
        else:
            code = enum[item.kind]
        require(len(targets) in (1, 2), "constraint_arity", item.kind)
        method = sk.Constraints.AddMonoEltCst if len(targets) == 1 else sk.Constraints.AddBiEltCst
        c = method(code, *targets)
        c.Mode = 0 if item.driving else 1
        if value is not None and item.driving:
            unit = "rad" if item.kind == "angle" else "mm"
            c.Dimension.ValuateFromString(f"{value:.17g}{unit}")
    sk.CloseEdition()
    part.Update()
    check_sketch(part, sk, s)
    return sk


def check_sketch(part, sk, s):
    shift = sketch_shift(s, array_out(sk, "GetAbsoluteAxisData", 9))
    require(
        part.IsUpToDate(sk) and all(c.Status == 0 for c in members(sk.Constraints)),
        "sketch_constraint_failed",
        s.id,
    )
    for key, xy in local_points(s, shift).items():
        p = sk.GeometricElements.Item("Point_" + key)
        require(math.dist(array_out(p, "GetCoordinates", 2), xy) < 1e-5, "sketch_point_moved", key)
    for key, g in s.curves.items():
        curve = sk.GeometricElements.Item("Curve_" + key)
        for field, native in (
            ("center", "CenterPoint"),
            ("start", "StartPoint"),
            ("end", "EndPoint"),
        ):
            if not hasattr(g, field):
                continue
            if isinstance(g, Arc) and not g.ccw and field in ("start", "end"):
                native = "EndPoint" if field == "start" else "StartPoint"
            expected = sk.GeometricElements.Item("Point_" + getattr(g, field))
            require(
                getattr(curve, native)._oleobj_ == expected._oleobj_, "point_link_unverified", key
            )
    native_constraints = members(sk.Constraints)
    for i, c in enumerate(s.constraints):
        actual = native_constraints[len(native_constraints) - len(s.constraints) + i]
        require(int(actual.Mode) == (0 if c.driving else 1), "constraint_mode_mismatch")
        value = axis_value(c, shift) if c.kind in ("x", "y") else c.value
        if (
            value is not None
            and c.kind not in ("angle",)
            and not (c.kind in ("x", "y") and abs(value) < 1e-12)
        ):
            expected = abs(value) / 2 if c.kind == "diameter" else abs(value)
            require(
                math.isclose(abs(actual.Dimension.Value), expected, abs_tol=1e-6, rel_tol=1e-8),
                "constraint_value_mismatch",
                s.id,
            )
    if s.fully_defined_required:
        # Constructive certificate for the supported point-defined basis. CATIA must retain
        # each driving constraint and shared endpoint identity, and solve at the requested coordinates.
        require(
            all(isinstance(c, (Line, Circle, Arc)) for c in s.curves.values()),
            "fully_constrained_unverified",
        )
        from .sketch_rank import verify

        require(sk.Constraints.Count == len(s.constraints), "constraint_count_mismatch")
        verify(s)


def resolve(doc, body, support, tol):
    sel = doc.Selection
    sel.Clear()
    sel.Add(body)
    sel.Search("Topology.CGM" + ("Edge" if support.kind == "edge" else "Face") + ",sel")
    spa = doc.GetWorkbench("SPAWorkbench")
    refs = []
    # Reject any discriminator that cannot be measured here, rather than weakening the selector.
    require(support.center is not None, "unresolved_topology")
    for i in range(1, sel.Count2 + 1):
        ref = sel.Item2(i).Reference
        m = spa.GetMeasurable(ref)
        types = {
            2: "volume",
            3: "surface",
            4: "cylinder",
            5: "sphere",
            6: "cone",
            7: "plane",
            8: "curve",
            9: "circle",
            10: "line",
            11: "point",
        }
        if support.geometry and types.get(int(m.GeometryName)) != support.geometry:
            continue
        if math.dist(array_out(m, "GetCOG", 3), support.center) > tol:
            continue
        if support.size is not None:
            size = m.Length if support.kind == "edge" else m.Area * 1e6
            if abs(size - support.size) > tol:
                continue
        if (
            support.geometry != "circle"
            and support.midpoint
            and math.dist(array_out(m, "GetPointsOnCurve", 9)[3:6], support.midpoint) > tol
        ):
            continue
        if support.direction:
            v = array_out(m, "GetDirection", 3)
            if (
                min(
                    math.dist(v, support.direction),
                    math.dist(tuple(-x for x in v), support.direction),
                )
                > 1e-6
            ):
                continue
        refs.append(ref)
    sel.Clear()
    require(refs, support.kind + "_match_missing")
    require(len(refs) == 1, support.kind + "_match_ambiguous", len(refs))
    return refs[0]


HOLE_SIMPLE, HOLE_COUNTERBORED, HOLE_COUNTERSUNK = 0, 2, 3
LIMIT_BLIND, LIMIT_UP_TO_LAST = 0, 2
# CatCSHoleMode: which two of depth/angle/diameter drive a countersink.
COUNTERSINK_MODE = {
    frozenset({"depth", "angle"}): 0,
    frozenset({"depth", "diameter"}): 1,
    frozenset({"angle", "diameter"}): 2,
}


def hole_spec(step):
    head = {
        k
        for k, v in (
            ("diameter", step.head_diameter),
            ("depth", step.head_depth),
            ("angle", step.head_angle),
        )
        if v is not None
    }
    if not head:
        return HOLE_SIMPLE, None
    if "angle" in head:
        require(frozenset(head) in COUNTERSINK_MODE, "hole_head_unsupported", sorted(head))
        return HOLE_COUNTERSUNK, COUNTERSINK_MODE[frozenset(head)]
    require(head == {"diameter", "depth"}, "hole_head_unsupported", sorted(head))
    return HOLE_COUNTERBORED, None


def configure_hole(hole, step):
    """Same order as the live-verified MCP hole_options.apply.

    Type precedes head parameters; CounterSunkMode selects the driving pair. The
    constructor depth is not applied reliably (live CAPCHECK 2026-11-28: 5 mm requested,
    native 10 mm), so a blind depth is written to BottomLimit and read back.
    """
    kind, mode = hole_spec(step)
    hole.Type = kind
    if mode is not None:
        hole.CounterSunkMode = mode
    for value, attribute, unit in (
        (step.head_diameter, "HeadDiameter", "mm"),
        (step.head_depth, "HeadDepth", "mm"),
        (None if step.head_angle is None else math.degrees(step.head_angle), "HeadAngle", "deg"),
    ):
        if value is not None:
            getattr(hole, attribute).ValuateFromString(f"{value:.15g}{unit}")
    hole.BottomType = 0
    hole.BottomLimit.LimitMode = LIMIT_BLIND if step.depth else LIMIT_UP_TO_LAST
    if step.depth:
        hole.BottomLimit.Dimension.ValuateFromString(f"{step.depth:.15g}mm")
    hole.Diameter.ValuateFromString(f"{step.diameter:.15g}mm")
    readback = [
        (int(hole.Type), kind),
        (int(hole.BottomLimit.LimitMode), LIMIT_BLIND if step.depth else LIMIT_UP_TO_LAST),
    ]
    require(all(a == b for a, b in readback), "hole_option_mismatch", step.id)
    for value, actual in (
        (step.diameter, hole.Diameter.Value),
        (step.depth, hole.BottomLimit.Dimension.Value if step.depth else None),
        (step.head_diameter, hole.HeadDiameter.Value if step.head_diameter else None),
        (step.head_depth, hole.HeadDepth.Value if step.head_depth else None),
    ):
        if value is not None:
            require(
                math.isclose(float(actual), value, abs_tol=1e-6), "hole_value_mismatch", step.id
            )


def configure_pattern(pattern, step):
    """Write counts and spacings explicitly, like the live-verified MCP pattern tools.

    A new pattern must not inherit a previous unequal-spacing or complete-crown setting.
    """
    if step.op == "circular_pattern":
        pattern.CircularPatternParameters = 0  # instances and angular spacing
        pattern.RadialRepartition.InstancesCount.Value = 1
        pattern.AngularRepartition.InstancesCount.Value = step.count
        spacing = f"{math.degrees(step.spacing):.15g}deg"
        pattern.AngularRepartition.AngularSpacing.ValuateFromString(spacing)
        return
    for native, count, spacing in (
        ("First", step.count, step.spacing),
        ("Second", step.second_count, step.second_spacing),
    ):
        setattr(pattern, native + "RectangularPatternParameters", 0)
        repartition = getattr(pattern, native + "DirectionRepartition")
        repartition.InstancesCount.Value = count
        if count > 1:
            repartition.Spacing.ValuateFromString(f"{spacing:.15g}mm")


def check_pattern(pattern, step):
    """Read native parameters after Update; requested values are never evidence.

    Live 2026-11-29: RadialAlignment=True rotates copies (an ordinary circular pattern),
    False leaves them parallel.
    """
    if step.op == "circular_pattern":
        pairs = [
            (int(pattern.CircularPatternParameters), 0),
            (pattern.RadialRepartition.InstancesCount.Value, 1),
            (pattern.AngularRepartition.InstancesCount.Value, step.count),
            (pattern.AngularRepartition.AngularSpacing.Value, math.degrees(step.spacing)),
            (bool(pattern.RadialAlignment), True),
        ]
    else:
        pairs = []
        for native, count, spacing in (
            ("First", step.count, step.spacing),
            ("Second", step.second_count, step.second_spacing),
        ):
            repartition = getattr(pattern, native + "DirectionRepartition")
            pairs.append((int(getattr(pattern, native + "RectangularPatternParameters")), 0))
            pairs.append((repartition.InstancesCount.Value, count))
            if count > 1:
                pairs.append((repartition.Spacing.Value, spacing))
    for actual, wanted in pairs:
        ok = (
            actual == wanted
            if isinstance(wanted, bool)
            else math.isclose(float(actual), wanted, rel_tol=1e-9, abs_tol=1e-7)
        )
        require(ok, "pattern_parameter_mismatch", f"{step.id}: {actual} vs {wanted}")


def body_volume(doc, part, body):
    """SPA volume of one body, or None when the measurement is unavailable."""
    try:
        reference = part.CreateReferenceFromObject(body)
        return float(doc.GetWorkbench("SPAWorkbench").GetMeasurable(reference).Volume)
    except Exception:
        return None


def axis_line(part, body, point, direction):
    factory = part.HybridShapeFactory
    p = factory.AddNewPointCoord(*point)
    body.InsertHybridShape(p)
    d = factory.AddNewDirectionByCoord(*direction)
    line = factory.AddNewLinePtDir(part.CreateReferenceFromObject(p), d, 0, 10, False)
    body.InsertHybridShape(line)
    part.Update()
    part.InWorkObject = body
    return part.CreateReferenceFromObject(p), part.CreateReferenceFromObject(line)


def build(app, plan, ref, folder, cfg):
    volumes = []
    if plan.kind == "reference_solid":
        doc = app.Documents.Open(str(ref))
        try:
            part = doc.Part
        except Exception as exc:
            raise Reject("step_not_single_part", exc) from exc
    else:
        doc = app.Documents.Add("Part")
        part = doc.Part
        bodies, sketches = {}, {}
        definitions = {s.id: s for s in plan.steps if isinstance(s, Sketch)}
        for sk in definitions.values():
            if any(isinstance(g, Spline) and g.knots for g in sk.curves.values()):
                consumers = [s for s in plan.steps if getattr(s, "sketch", None) == sk.id]
                require(
                    len(consumers) == 1
                    and isinstance(consumers[0], Extrude)
                    and consumers[0].combine == "new",
                    "spline_boundary_unverified",
                    sk.id,
                )
        sf = part.ShapeFactory
        for step in plan.steps:
            if step.body not in bodies:
                bodies[step.body] = part.MainBody if not bodies else part.Bodies.Add()
                bodies[step.body].Name = step.body
            body = bodies[step.body]
            part.InWorkObject = body
            if isinstance(step, Sketch):
                sketches[step.id] = make_sketch(part, body, step)
                continue
            before = body_volume(doc, part, body)
            if isinstance(step, Extrude):
                create = sf.AddNewPocket if step.combine == "cut" else sf.AddNewPad
                # A CATIA Pocket grows opposite the sketch normal at its default orientation.
                sign = -1 if step.combine == "cut" else 1
                feature = create(sketches[step.sketch], step.first * sign)
                if step.mode == "symmetric":
                    feature.IsSymmetric = True
                if step.mode == "two":
                    feature.SecondLimit.Dimension.Value = step.second * sign
            elif isinstance(step, Revolve):
                p, d = step.axis
                line = part.HybridShapeFactory
                a = line.AddNewPointCoord(*p)
                body.InsertHybridShape(a)
                direction = line.AddNewDirectionByCoord(*d)
                axis = line.AddNewLinePtDir(
                    part.CreateReferenceFromObject(a), direction, 0, 10, False
                )
                body.InsertHybridShape(axis)
                part.Update()
                part.InWorkObject = body
                create = sf.AddNewGroove if step.combine == "cut" else sf.AddNewShaft
                feature = create(sketches[step.sketch])
                feature.RevoluteAxis = part.CreateReferenceFromObject(axis)
                feature.FirstAngle.Value = math.degrees(step.first)
                feature.SecondAngle.Value = math.degrees(step.second)
            elif isinstance(step, Boolean):
                constructor = {
                    "cut": sf.AddNewRemove,
                    "join": sf.AddNewAdd,
                    "intersect": sf.AddNewIntersect,
                }[step.combine]
                feature = constructor(bodies[step.tool_body])
            elif isinstance(step, Mirror):
                plane = part.HybridShapeFactory.AddNewPlaneEquation(
                    *step.normal, sum(a * b for a, b in zip(step.normal, step.point))
                )
                body.InsertHybridShape(plane)
                part.Update()
                part.InWorkObject = body
                feature = sf.AddNewMirror(part.CreateReferenceFromObject(plane))
            elif isinstance(step, Hole):
                ref_face = resolve(doc, body, step.support, cfg.get("edge_tolerance_mm", 1e-4))
                feature = sf.AddNewHoleFromPoint(*step.point, ref_face, step.depth or 1)
                configure_hole(feature, step)
                axis = array_out(feature, "GetDirection", 3)
                along = dot(axis, step.direction)
                require(abs(abs(along) - 1) < 1e-5, "hole_direction_unverified")
                if along < 0:
                    feature.Reverse()
            elif isinstance(step, ProfileFeature):
                if step.op == "loft":
                    feature = sf.AddNewRemovedLoft() if step.combine == "cut" else sf.AddNewLoft()
                    for sid in step.sections:
                        feature.HybridShape.AddSectionToLoft(
                            part.CreateReferenceFromObject(sketches[sid]), 1, None
                        )
                else:
                    ctor = sf.AddNewSlot if step.combine == "cut" else sf.AddNewRib
                    feature = ctor(sketches[step.sections[0]], sketches[step.spine])
            elif isinstance(step, Pattern):
                seed = body.Shapes.Item(step.seed)
                point, axis = axis_line(part, body, step.origin, step.direction)
                if step.op == "circular_pattern":
                    feature = sf.AddNewCircPattern(
                        seed,
                        1,
                        step.count,
                        0,
                        math.degrees(step.spacing),
                        1,
                        1,
                        point,
                        axis,
                        True,
                        0,
                        True,
                        False,
                    )
                else:
                    perp = cross(step.direction, (1, 0, 0))
                    if math.hypot(*perp) < 1e-8:
                        perp = cross(step.direction, (0, 1, 0))
                    _, second_axis = axis_line(
                        part, body, step.origin, step.second_direction or perp
                    )
                    feature = sf.AddNewRectPattern(
                        seed,
                        step.count,
                        step.second_count,
                        step.spacing,
                        step.second_spacing,
                        1,
                        1,
                        axis,
                        second_axis,
                        True,
                        True,
                        0,
                    )
                configure_pattern(feature, step)
            elif isinstance(step, Refine):
                from .geometry import read
                from .topology import match
                from tempfile import TemporaryDirectory

                tol = cfg.get("edge_tolerance_mm", 1e-4)
                with TemporaryDirectory(dir=folder) as d:
                    interim = Path(d) / "intermediate.step"
                    doc.ExportData(str(interim), "stp")
                    shape = read(interim)
                    refs = [resolve(doc, body, match(shape, s, tol), tol) for s in step.supports]
                if step.op == "fillet":
                    feature = sf.AddNewEdgeFilletWithConstantRadius(refs[0], 0, step.value)
                    add = feature.AddObjectToFillet
                elif step.op == "chamfer":
                    feature = sf.AddNewChamfer(refs[0], 1, 1, 0, step.value, 45)
                    add = feature.AddElementToChamfer
                else:
                    feature = sf.AddNewShell(refs[0], max(step.value, 0), max(-step.value, 0))
                    add = feature.AddFaceToRemove
                for obj in refs[1:]:
                    add(obj)
            feature.Name = step.id
            part.Update()
            require(part.IsUpToDate(feature), "feature_update_failed", step.id)
            if isinstance(step, Pattern):
                check_pattern(feature, step)
            after = body_volume(doc, part, body)
            # Diagnostic only: a redundant source feature may legitimately change nothing,
            # and the final STEP comparison is the acceptance oracle. Live 2026-12-04..06
            # showed Pockets that were created but removed no material.
            volumes.append(
                dict(
                    id=step.id,
                    native_volume_before=before,
                    native_volume_after=after,
                    unchanged=None
                    if before is None or after is None
                    else math.isclose(before, after, rel_tol=1e-10, abs_tol=1e-15),
                )
            )
            if isinstance(step, Extrude):
                from .spline import verify_export

                verify_export(doc, definitions[step.sketch], step, folder)
    target = folder / "part.CATPart"
    doc.SaveAs(str(target))
    doc.Close()
    doc = app.Documents.Open(str(target))
    part = doc.Part
    observed = []

    def native_type(feature):
        return str(feature._oleobj_.GetTypeInfo().GetDocumentation(-1)[0]).lower()

    for step in plan.steps:
        # Boolean tool bodies can become nested under their boolean feature.
        try:
            body = part.Bodies.Item(step.body)
        except Exception:
            sel = doc.Selection
            sel.Clear()
            sel.Add(part)
            sel.Search("Name=" + step.body + ",sel")
            require(sel.Count2 == 1, "tree_body_unverified", step.body)
            body = sel.Item2(1).Value
            sel.Clear()
        if isinstance(step, Sketch):
            check_sketch(part, body.Sketches.Item(step.id), step)
        else:
            feature = body.Shapes.Item(step.id)
            require(part.IsUpToDate(feature), "tree_readback", step.id)
            actual = native_type(feature)
            expected = {
                "hole": "hole",
                "mirror": "mirror",
                "fillet": "constradedgefillet",
                "shell": "shell",
                "chamfer": "chamfer",
                "linear_pattern": "rectpattern",
                "circular_pattern": "circpattern",
            }.get(step.op)
            if isinstance(step, Extrude):
                expected = {"cut": "pocket", "intersect": "intersect"}.get(step.combine, "pad")
            if isinstance(step, Revolve):
                expected = "groove" if step.combine == "cut" else "shaft"
            if isinstance(step, Boolean):
                expected = {"join": "add", "intersect": "intersect", "cut": "remove"}[step.combine]
            if isinstance(step, ProfileFeature):
                expected = (
                    ("removedloft" if step.combine == "cut" else "loft")
                    if step.op == "loft"
                    else ("slot" if step.combine == "cut" else "rib")
                )
            require(
                actual == expected,
                "native_feature_type_mismatch",
                f"{step.id}: {actual} vs {expected}",
            )
            measured = {}
            if isinstance(step, Extrude):
                require(
                    bool(feature.IsSymmetric) == (step.mode == "symmetric"),
                    "native_extent_mode_mismatch",
                    step.id,
                )
                for key, expected_value in (
                    [("FirstLimit", step.first), ("SecondLimit", step.second)]
                    if step.mode == "two"
                    else [("FirstLimit", step.first)]
                ):
                    value = float(getattr(feature, key).Dimension.Value)
                    require(
                        math.isclose(abs(value), abs(expected_value), abs_tol=1e-6, rel_tol=1e-9),
                        "native_limit_mismatch",
                        step.id,
                    )
                    measured[key + "_mm"] = value
            observed.append(dict(id=step.id, body=step.body, type=actual, parameters=measured))
    doc.ExportData(str(folder / "actual.step"), "stp")
    return doc, {
        "passed": True,
        "kind": plan.kind,
        "features": observed,
        "constraint_proof": "point-and-radius rank plus native readback",
        "volume_trace": volumes,
        "verified_steps": [s.id for s in plan.steps],
    }


def drawing(app, part_doc, folder, plan, geometry, cfg):
    import pypdfium2 as pdfium

    doc = app.Documents.Add("Drawing")
    third = cfg.get("third_angle", False)
    # Live 2026-11-27: a new Automation drawing has no format (PaperSize 13) and PaperSize
    # fails until Standard is set. Same order as the MCP initialize_drawing, with readback.
    wanted = [
        ("Standard", {"iso": 1, "ansi": 0}[cfg.get("standard", "iso")]),
        ("PaperSize", 5),  # A3
        ("Orientation", 1),
        ("ProjectionMethod", 1 if third else 0),
    ]
    sheet = doc.Sheets.Item(1)
    for name, value in wanted:
        target = doc if name == "Standard" else sheet
        try:
            setattr(target, name, value)
        except Exception as exc:
            raise Reject("drawing_setup_failed", f"{name}: {exc}") from exc
    for name, value in wanted:
        actual = int(getattr(doc if name == "Standard" else sheet, name))
        require(actual == value, "drawing_setup_mismatch", f"{name}: {actual} vs {value}")
    box = geometry["actual"]["bbox_mm"]
    diameter = math.dist(box[:3], box[3:])
    scale = min(2, 80 / max(diameter, 1e-6))
    fx, fy = (290, 100) if third else (110, 200)
    coords = [
        (fx, fy),
        (fx, 200 if third else 90),
        (110 if third else 290, fy),
        (110 if third else 290, 200 if third else 90),
    ]
    names = ("Front", "Top", "Left", "Isometric")
    behaviors = []
    for idx, (name, (x, y)) in enumerate(zip(names, coords)):
        v = sheet.Views.Add(name)
        gb = v.GenerativeBehavior
        if idx in (0, 3):
            gb.Document = part_doc
            if idx == 0:
                gb.DefineFrontView(1, 0, 0, 0, 0, 1)
            else:
                gb.DefineIsometricView(1, -1, 0, 1, 1, 2)
        else:
            gb.Document = behaviors[0].Document
            gb.DefineProjectionView(behaviors[0], 2 if idx == 1 else 1)
            sheet.Views.Item(names[0]).GenerativeLinks.CopyLinksTo(v.GenerativeLinks)
        behaviors.append(gb)
        v.Scale = scale
        v.x = x
        v.y = y
        gb.Update()
    if plan.kind == "parametric_part":
        sheet.GenerateDimensions()
    sheet.Update()
    values = []
    bounds = []
    for name in names:
        view = sheet.Views.Item(name)
        require(view.IsGenerative(), "non_generative_view", name)
        require(
            int(view.ViewType) == {"Front": 1, "Top": 4, "Left": 2, "Isometric": 8}[name],
            "drawing_view_type_mismatch",
            name,
        )
        xmin, xmax, ymin, ymax = array_out(view, "Size", 4)
        require(0 <= xmin < xmax <= 420 and 0 <= ymin < ymax <= 297, "drawing_outside_sheet", name)
        for a, b, c, d in bounds:
            require(xmax <= a or b <= xmin or ymax <= c or d <= ymin, "overlapping_views", name)
        bounds.append([xmin, xmax, ymin, ymax])
        for dim in members(view.Dimensions):
            val = dim.GetValue()
            require(
                int(val.FakeDimType) == 0 and math.isfinite(float(val.Value)),
                "invalid_drawing_dimension",
                name,
            )
            values.append(float(val.Value))
    dims = len(values)
    require(plan.kind == "reference_solid" or dims > 0, "drawing_dimensions_missing")
    doc.SaveAs(str(folder / "drawing.CATDrawing"))
    doc.ExportData(str(folder / "drawing.pdf"), "pdf")
    doc.Close()
    part_doc.Close()
    with pdfium.PdfDocument(str(folder / "drawing.pdf")) as pdf:
        require(len(pdf) == 1, "invalid_pdf")
        img = pdf[0].render(scale=cfg.get("dpi", 180) / 72).to_pil().convert("RGB")
        require(any(lo != hi for lo, hi in img.getextrema()), "empty_drawing")
        img.save(folder / "drawing.png")
    return dict(
        passed=True,
        views=list(names),
        dimensions=dims,
        generated_values=values,
        bounds_mm=bounds,
        scale=scale,
    )


def relocated(app, folder):
    import shutil

    with __import__("tempfile").TemporaryDirectory(dir=folder.parent) as temp:
        alt = Path(temp)
        # Move both original documents out of reach before asking CATIA to resolve links.
        for name in ("part.CATPart", "drawing.CATDrawing"):
            shutil.move(folder / name, alt / name)
        source = app.Documents.Open(str(alt / "part.CATPart"))
        doc = app.Documents.Open(str(alt / "drawing.CATDrawing"))
        sheet = doc.Sheets.Item(1)
        sheet.Update()
        for name in ("Front", "Top", "Left", "Isometric"):
            view = sheet.Views.Item(name)
            linked = view.GenerativeBehavior.Document
            for _ in range(6):
                try:
                    if Path(str(linked.FullName)).resolve() == (alt / "part.CATPart").resolve():
                        break
                except Exception:
                    pass
                linked = linked.Parent
            else:
                raise Reject("drawing_link_broken", name)
        doc.Close()
        source.Close()
        for name in ("part.CATPart", "drawing.CATDrawing"):
            shutil.move(alt / name, folder / name)
