"""Translate author records. Refuse any material operation that cannot be represented."""

import math
import json

from .common import Reject, require
from .plan import Constraint, Extrude, Frame, Plan, Refine, Revolve, Support, sketch


def vec(v, scale=1, axes="xyz"):
    return tuple(float(v[k]) * scale for k in axes)


def xy(v, factor):
    if isinstance(v, dict):
        require(abs(v.get("z", 0) * factor) < 1e-6, "nonplanar_profile")
        return vec(v, factor, "xy")
    require(len(v) == 2, "invalid_xy")
    return tuple(i * factor for i in v)


def curve(raw, factor):
    typ = raw["type"].replace("2D", "").replace("3D", "")
    if typ == "Line":
        return dict(
            kind="line", start=xy(raw["start_point"], factor), end=xy(raw["end_point"], factor)
        )
    if typ == "Circle":
        return dict(
            kind="circle", center=xy(raw["center_point"], factor), radius=raw["radius"] * factor
        )
    if typ == "Arc":
        a, b = xy(raw["start_point"], factor), xy(raw["end_point"], factor)
        if "midpoint" in raw:
            m = xy(raw["midpoint"], factor)
            ax, ay = a
            ux, uy = m[0] - ax, m[1] - ay
            vx, vy = b[0] - ax, b[1] - ay
            det = 2 * (ux * vy - uy * vx)
            require(abs(det) > 1e-14, "degenerate_arc")
            c = [
                ax + ((ux * ux + uy * uy) * vy - (vx * vx + vy * vy) * uy) / det,
                ay + ((vx * vx + vy * vy) * ux - (ux * ux + uy * uy) * vx) / det,
            ]
            ccw = det > 0
        else:
            c = xy(raw["center_point"], factor)
            sweep = raw["end_angle"] - raw["start_angle"]
            require(
                0 < abs(sweep) < 2 * math.pi and abs(abs(raw["normal"]["z"]) - 1) < 1e-6,
                "unsupported_arc",
            )
            ccw = (sweep * raw["normal"]["z"]) > 0
            actual = (
                math.atan2(b[1] - c[1], b[0] - c[0]) - math.atan2(a[1] - c[1], a[0] - c[0])
            ) % (2 * math.pi)
            require(
                abs((actual if ccw else 2 * math.pi - actual) - abs(sweep)) < 1e-5,
                "arc_sweep_mismatch",
            )
        return dict(kind="arc", start=a, end=b, center=c, ccw=ccw)
    if typ == "Ellipse":
        return dict(
            kind="ellipse",
            center=xy(raw["center_point"], factor),
            axis=xy(raw["major_axis"], 1),
            major=raw["major_axis_radius"] * factor,
            minor=raw["minor_axis_radius"] * factor,
        )
    if typ == "NurbsCurve":
        require(not raw.get("periodic"), "spline_periodic_unsupported")
        return dict(
            kind="spline",
            representation="control",
            degree=raw["degree"],
            points=[xy(p, factor) for p in raw["control_points"]],
            knots=raw["knots"],
            weights=raw["weights"] if raw["rational"] else [],
        )
    if "Spline" in typ and "interpolated_points" in raw:
        return dict(
            kind="spline",
            representation="interpolated",
            points=[xy(p, factor) for p in raw["interpolated_points"]],
        )
    raise Reject("unsupported_curve", typ)


def gallery_constraints(s, source, raws, scale):
    # Map constraints only if EVERY original entity survives without trimming.
    mapped = {}
    point_ids = {xy: k for k, xy in s.points.items()}
    for key, p in source["points"].items():
        if xy(p, scale) in point_ids:
            mapped[key] = point_ids[xy(p, scale)]
    for raw, cid in zip(raws, s.curves):
        key = raw["curve"]
        require(key not in mapped, "trimmed_profile_constraint", key)
        original = source["curves"][key]
        require(
            not any(original.get(k) for k in ("fixed", "reference", "construction_geom")),
            "unsupported_sketch_dependency",
            key,
        )
        if s.curves[cid].kind == "line":
            g = s.curves[cid]
            require(
                {mapped.get(original["start_point"]), mapped.get(original["end_point"])}
                == {g.start, g.end},
                "trimmed_profile_constraint",
                key,
            )
        if s.curves[cid].kind == "spline":
            require(
                original.get("type") == "SketchFittedSpline"
                and all(
                    raw.get(field) == original.get(field)
                    for field in (
                        "degree",
                        "knots",
                        "control_points",
                        "rational",
                        "periodic",
                        "weights",
                    )
                ),
                "trimmed_profile_constraint",
                key,
            )
        mapped[key] = cid
    require(set(source["curves"]) <= mapped.keys(), "unused_source_geometry")
    result = []
    # Each type lists the accepted key layouts. Fusion r1.0.1 stores a coincidence as
    # point + entity (dataset probe 2026-12-08); entity_one/entity_two is kept for others.
    rules = {
        "HorizontalConstraint": ("horizontal", [["line"]]),
        "VerticalConstraint": ("vertical", [["line"]]),
        "CoincidentConstraint": ("coincident", [["point", "entity"], ["entity_one", "entity_two"]]),
        "ParallelConstraint": ("parallel", [["line_one", "line_two"]]),
        "PerpendicularConstraint": ("perpendicular", [["line_one", "line_two"]]),
        "TangentConstraint": ("tangent", [["curve_one", "curve_two"]]),
        "ConcentricConstraint": ("concentric", [["entity_one", "entity_two"]]),
    }

    def refs(item, layouts):
        keys = next((k for k in layouts if all(x in item for x in k)), None)
        require(keys, "unsupported_constraint_shape", f"{item['type']}: {sorted(item)}")
        require(all(item[k] in mapped for k in keys), "unmapped_constraint_reference", item["type"])
        return [mapped[item[k]] for k in keys]

    for item in source.get("constraints", {}).values():
        require(item["type"] in rules, "unsupported_constraint", item["type"])
        kind, layouts = rules[item["type"]]
        result.append(Constraint(kind=kind, refs=refs(item, layouts)))
    for item in source.get("dimensions", {}).values():
        typ = item["type"]
        require(not item["parameter"].get("expression"), "unsupported_parameter_expression")
        types = {
            "SketchLinearDimension": "distance",
            "SketchDiameterDimension": "diameter",
            "SketchRadialDimension": "radius",
        }
        require(typ in types, "unsupported_dimension", typ)
        if typ == "SketchLinearDimension":
            require(
                item["orientation"] == "AlignedDimensionOrientation",
                "unsupported_dimension_orientation",
            )
            layouts = [["entity_one", "entity_two"]]
        else:
            layouts = [[k] for k in ("entity", "curve", "circle", "arc")]
        result.append(
            Constraint(
                kind=types[typ],
                refs=refs(item, layouts),
                value=item["parameter"]["value"] * scale,
                driving=item["is_driving"],
            )
        )
    s.constraints = result
    s.fully_defined_required = False


def deep(data, scale, fusion=False):
    timeline = data.get("timeline") if fusion else data.get("sequence")
    require(timeline is not None, "missing_timeline")
    entities = data["entities"]
    steps = []
    body = None
    body_count = 0
    used = set()
    for entry in timeline:
        feat = entities[entry["entity"]]
        if feat["type"] == "Sketch":
            continue
        require(feat["type"] == "ExtrudeFeature", "unsupported_operation", feat["type"])
        require(
            feat["start_extent"]["type"] == "ProfilePlaneStartDefinition",
            "unsupported_start_extent",
        )
        comb = {
            "NewBodyFeatureOperation": "new",
            "CutFeatureOperation": "cut",
            "JoinFeatureOperation": "join",
            "IntersectFeatureOperation": "intersect",
        }[feat["operation"]]
        if comb == "new":
            body_count += 1
            body = f"b{body_count}"
        else:
            require(body_count == 1, "ambiguous_target_body")
        profile_refs = feat["profiles"]
        require(len({r["sketch"] for r in profile_refs}) == 1, "multi_sketch_profile")
        sid = profile_refs[0]["sketch"]
        require(sid not in used, "shared_sketch_requires_profile_support", sid)
        used.add(sid)
        source = entities[sid]
        if fusion:
            plane = source.get("reference_plane", {})
            require(
                plane.get("type") == "ConstructionPlane", "associative_support_unresolved", plane
            )
        tf = source["transform"]
        frame = Frame(origin=vec(tf["origin"], scale), x=vec(tf["x_axis"]), y=vec(tf["y_axis"]))
        from .native import cross

        require(math.dist(cross(frame.x, frame.y), vec(tf["z_axis"])) < 1e-6, "invalid_frame")
        loops = []
        raws = []
        for r in profile_refs:
            for loop in source["profiles"][r["profile"]]["loops"]:
                part = loop["profile_curves"]
                loops.append([curve(v, scale) for v in part])
                raws.extend(part)
        s = sketch(f"s{len(steps) + 1}", body, frame, loops)
        if fusion:
            gallery_constraints(s, source, raws, scale)
        mode = {
            "OneSideFeatureExtentType": "one",
            "TwoSidesFeatureExtentType": "two",
            "SymmetricFeatureExtentType": "symmetric",
        }[feat["extent_type"]]

        def distance(ext):
            require(
                ext.get("type", "DistanceExtentDefinition") == "DistanceExtentDefinition"
                and ext.get("taper_angle", {}).get("value", 0) == 0,
                "unsupported_extrude_extent",
            )
            require(not ext["distance"].get("expression"), "unsupported_parameter_expression")
            return scale * ext["distance"]["value"]

        length = distance(feat["extent_one"])
        if mode == "symmetric" and feat["extent_one"].get("is_full_length"):
            length /= 2
        steps.extend(
            [
                s,
                Extrude(
                    op="extrude",
                    id=f"e{len(steps) + 2}",
                    body=body,
                    sketch=s.id,
                    combine=comb,
                    mode=mode,
                    first=length,
                    second=distance(feat["extent_two"]) if mode == "two" else 0,
                ),
            ]
        )
    require(used == {k for k, v in entities.items() if v["type"] == "Sketch"}, "unconsumed_sketch")
    return Plan(kind="parametric_part", steps=steps)


def future(data):
    from .native import cross

    features = data["features"]
    steps = []
    last = None
    used = set()
    for seq in data["sequence"]:
        op = seq["type"]
        f = features[seq["feature_id"]]
        require(f["type"] == op, "timeline_type_mismatch")
        if op == "sketch":
            continue
        p = f["parameters"]
        id = f"f{len(steps) + 1}"
        if op in ("fillet", "chamfer", "shell"):
            key, kind = ("faces", "face") if op == "shell" else ("edges", "edge")
            points = f["CoM"][key]
            require(not f["CoM"].get("edges" if key == "faces" else "faces"), "mixed_support_types")
            value = p[{"fillet": "radius", "chamfer": "width", "shell": "thickness"}[op]]
            steps.append(
                Refine(
                    op=op,
                    id=id,
                    after=last,
                    body="b1",
                    value=value,
                    supports=[Support(kind=kind, center=x) for x in points],
                )
            )
        else:
            require(op in ("extrude", "revolve"), "unsupported_operation", op)
            source = features[f["sketch_id"]]
            require(f["sketch_id"] not in used, "shared_sketch_requires_profile_support")
            used.add(f["sketch_id"])
            plane = source["plane"]
            frame = Frame(
                origin=plane["origin"], x=plane["x"], y=cross(plane["normal"], plane["x"])
            )
            loops = [
                [curve(c, 1) for c in loop["loop_curves"]]
                for profile in source["profiles"].values()
                for loop in profile["loops"]
            ]
            s = sketch(id + "s", "b1", frame, loops)
            steps.append(s)
            combine = {"NEW": "new", "ADD": "join", "REMOVE": "cut", "INTERSECT": "intersect"}[
                p["operationType"]
            ]
            if last is None and combine == "join":
                combine = "new"
            common = dict(id=id, sketch=s.id, body="b1", combine=combine)
            if op == "extrude":
                a, b = p["depthOne"], p["depthTwo"]
                if a == 0:
                    a, b = -b, 0
                steps.append(
                    Extrude(op=op, mode="two" if b else "one", first=a, second=b, **common)
                )
            else:
                steps.append(
                    Revolve(
                        op=op,
                        first=math.radians(p["angleOne"]),
                        second=math.radians(p["angleTwo"]),
                        axis=(p["axis"]["point"], p["axis"]["direction"]),
                        **common,
                    )
                )
        last = id
    return Plan(kind="parametric_part", steps=steps)


def parse(dataset, path, refhash, options):
    if dataset in ("abc", "nist"):
        return Plan(kind="reference_solid", steps=[], reference_sha256=refhash)
    if dataset == "sldprtnet" and path.suffix.lower() != ".json":
        raise Reject("no_json_history")
    if dataset == "cadfs":
        from .featurescript import parse_fs

        return parse_fs(path.read_text())
    if dataset == "zero":
        from .cadquery_trace import consume

        return consume(path, refhash)
    if dataset == "whucad":
        from .whu import decode

        return decode(path, options)
    data = json.loads(path.read_bytes())
    if dataset == "plan":
        return Plan.model_validate(data)
    if dataset == "deepcad":
        require(options.get("mm_per_unit", 0) > 0, "source_unit_missing")
        return deep(data, options["mm_per_unit"])
    if dataset == "fusion":
        return deep(data, 10, True)
    if dataset == "futurecad":
        return future(data)
    if dataset == "cadparser":
        from .cadparser import decode

        return decode(data, options)
    if dataset == "histcad":
        from .hist import decode

        return decode(data, options)
    raise Reject("source_schema_unverified", dataset)
