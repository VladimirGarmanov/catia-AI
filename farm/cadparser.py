"""CADParser author archive (Sketch, Revolution/RevCut, ExtrusionBoss/Cut)."""

import math
from .adapters import curve, xy
from .common import require
from .plan import Extrude, Frame, Plan, Revolve, sketch


def decode(data, options):
    scale = options.get("mm_per_unit", 0)
    layout = options.get("rotation_axes")
    require(scale > 0 and layout in ("rows", "columns"), "source_frame_config_required")
    bodies = 0
    steps = []
    used = set()
    for entry in data["sequence"]:
        f = data["entities"][entry["entity"]]
        typ = f["type"]
        if typ == "Sketch":
            continue
        require(
            typ in ("Revolution", "RevCut", "ExtrusionBoss", "ExtrusionCut"),
            "unsupported_operation",
            typ,
        )
        ref = f["Profiles"]
        require(len({r["sketch"] for r in ref}) == 1, "multi_sketch_profile")
        sid = ref[0]["sketch"]
        require(sid not in used, "shared_sketch_requires_profile_support")
        used.add(sid)
        src = data["entities"][sid]
        tf = src["transform"]
        rotation = tf["Rotation"]
        axes = rotation if layout == "rows" else list(zip(*rotation))
        frame = Frame(origin=[v * scale for v in tf["origin"]], x=axes[0], y=axes[1])
        loops = []
        for r in ref:
            matches = [
                src[k][r["profile"]]
                for k in ("contours", "profiles", "defaultProfiles")
                if r["profile"] in src.get(k, {})
            ]
            require(matches and all(v == matches[0] for v in matches), "profile_region_ambiguous")
            for loop in matches[0]["loops"]:
                curves = []
                for g in loop["curves"]:
                    if g["type"] == "Arc3D":
                        require(abs(abs(g["normal_vec"]["z"]) - 1) < 1e-6, "nonplanar_profile")
                        curves.append(
                            dict(
                                kind="arc",
                                center=xy(g["center_point"], scale),
                                start=xy(g["start_point"], scale),
                                end=xy(g["end_point"], scale),
                                ccw=g["normal_vec"]["z"] > 0,
                            )
                        )
                    else:
                        curves.append(curve(g, scale))
                loops.append(curves)
        if typ in ("RevCut", "ExtrusionCut"):
            comb = "cut"
        elif typ == "Revolution":
            comb = "join" if bodies and f["Merge"] else "new"
        else:
            comb = {"JoinFeatureOperation": "join", "NewBodyFeatureOperation": "new"}[
                f["operation"]
            ]
        if not bodies and comb == "join":
            comb = "new"
        if comb == "new":
            bodies += 1
        else:
            require(bodies == 1, "ambiguous_target_body")
        s = sketch(f"s{len(steps) + 1}", f"b{bodies}", frame, loops)
        common = dict(id=f"f{len(steps) + 2}", sketch=s.id, body=s.body, combine=comb)
        if typ.startswith("Extrusion"):
            require(
                f["start_extent"]["type"] == "ProfilePlaneStartDefinition",
                "unsupported_start_extent",
            )
            extent = f["extent_one"]["distance"]
            require(
                extent["forward condition"] == extent["reverse condition"] == "Blind",
                "unsupported_extrude_extent",
            )
            sign = -1 if extent["IsReversed"] else 1
            mode = {"BothSidesFeatureExtentType": "two", "OneSideFeatureExtentType": "one"}[
                f["extent_type"]
            ]
            feat = Extrude(
                op="extrude",
                mode=mode,
                first=extent["forward distance"] * scale * sign,
                second=extent["reverse distance"] * scale * sign if mode == "two" else 0,
                **common,
            )
        else:
            axis = f["Axis"]
            require(axis["type"] == "SketchSegment", "unsupported_revolve_axis")

            def world(p):
                a, b = xy(p, scale)
                return tuple(v + a * x + b * y for v, x, y in zip(frame.origin, frame.x, frame.y))

            a, b = world(axis["start_point"]), world(axis["end_point"])
            direction = tuple((y - x) / math.dist(a, b) for x, y in zip(a, b))
            feat = Revolve(op="revolve", axis=(a, direction), first=f["Angle"], **common)
        steps.extend([s, feat])
    return Plan(kind="parametric_part", steps=steps)
