"""HistCAD v0.1 profile features, in the authors' Rx Ry Rz convention."""

import math
import re
from .adapters import curve
from .common import Reject, require
from .plan import Constraint, Extrude, Frame, Plan, Revolve, Sketch, Refine, Support


def loops(curves, points):
    """Recover only uniquely closed chains. Refuse branch/intersection selections."""
    out = []
    pending = set(curves)
    while pending:
        k = min(pending)
        pending.remove(k)
        ring = [k]
        g = curves[k]
        if g["kind"] not in ("circle", "ellipse"):
            start = points[g["start"]]
            end = points[g["end"]]
            while start != end:
                candidates = []
                for cid in sorted(pending):
                    obj = curves[cid]
                    if "start" not in obj:
                        continue
                    ends = [points[obj[x]] for x in ("start", "end")]
                    if end in ends:
                        candidates.append((cid, ends[1 - ends.index(end)]))
                require(len(candidates) == 1, "profile_region_ambiguous")
                cid, end = candidates[0]
                pending.remove(cid)
                ring.append(cid)
        out.append(ring)
    return out


def dimension(value):
    if isinstance(value, str):
        m = re.fullmatch(r"\s*([-+0-9.eE]+)\s*mm\s*", value)
        require(m, "dimension_unit_unresolved", value)
        return float(m.group(1))
    return float(value)


def decode(data, options):
    require(isinstance(data, list), "invalid_histcad")
    steps = []
    nb = 0
    for i, f in enumerate(data):
        op = f["operation"]
        if op in ("Fillet", "Chamfer"):
            require(nb == 1, "ambiguous_target_body")
            if op == "Chamfer":
                require(
                    "direction" not in f and f.get("angle", 45) == 45, "unsupported_chamfer_angle"
                )
            val = f["radius"] if op == "Fillet" else f["distance"]
            steps.append(
                Refine(
                    op=op.lower(),
                    id=f"f{i}",
                    body="b1",
                    after=steps[-1].id,
                    value=val,
                    supports=[Support(kind="edge", point_on=p) for p in f["near_points"]],
                )
            )
            continue
        require(op in ("NewBody", "Join", "Cut", "Intersect"), "unsupported_operation", op)
        if op == "NewBody":
            nb += 1
        else:
            require(nb == 1, "ambiguous_target_body")
        body = f"b{nb}"
        tf = f["coordinate_system"]
        a, b, c = map(math.radians, tf["Euler Angles"])
        ca, cb, cc = map(math.cos, (a, b, c))
        sa, sb, sc = map(math.sin, (a, b, c))
        frame = Frame(
            origin=tf["Translation Vector"],
            x=(cb * cc, ca * sc + sa * sb * cc, sa * sc - ca * sb * cc),
            y=(-cb * sc, ca * cc - sa * sb * sc, sa * cc + ca * sb * sc),
        )
        points = {}
        curves = {}
        refs = {}
        constraints = []
        for name, g in f["sketch"].items():
            if name.startswith("line_"):
                obj = dict(kind="line", start=g["start"], end=g["end"])
            elif name.startswith("circle_"):
                require(not g.get("taper"), "unsupported_taper")
                obj = dict(kind="circle", center=g["center"], radius=g["radius"])
            elif name.startswith("arc_"):
                obj = curve(
                    dict(
                        type="Arc2D",
                        start_point=g["start"],
                        end_point=g["end"],
                        midpoint=g["middle"],
                    ),
                    1,
                )
            elif name.startswith("ellipse_"):
                t = math.radians(g["angle"])
                obj = dict(
                    kind="ellipse",
                    center=g["center"],
                    axis=(math.cos(t), math.sin(t)),
                    major=g["major"],
                    minor=g["minor"],
                )
            else:
                raise Reject("unsupported_curve", name)
            for key in ("start", "end", "center"):
                if key in obj:
                    ref = name + "." + key
                    points[ref] = tuple(obj[key])
                    obj[key] = ref
                    refs[ref] = ref
            refs[name] = name
            curves[name] = obj
        for kind, entries in f["constraints"].items():
            allowed = {
                "Horizontal",
                "Vertical",
                "Length",
                "Diameter",
                "Radius",
                "Coincident",
                "Concentric",
                "Parallel",
                "Perpendicular",
                "Tangent",
                "Distance",
            }
            require(kind in allowed, "unsupported_constraint", kind)
            for entry in entries:
                tokens = list(entry) if isinstance(entry, list) else [entry]
                value = None
                if kind in ("Length", "Diameter", "Radius"):
                    value = dimension(tokens.pop())
                if kind == "Distance":
                    spec = tokens.pop()
                    require(
                        spec.get("direction", "MINIMUM") == "MINIMUM",
                        "unsupported_dimension_orientation",
                    )
                    value = dimension(spec["length"])
                require(
                    kind not in ("Horizontal", "Vertical") or len(tokens) == 1,
                    "unsupported_point_alignment",
                )
                constraints.append(
                    Constraint(kind=kind.lower(), refs=[refs[k] for k in tokens], value=value)
                )
        s = Sketch(
            op="sketch",
            id=f"s{i}",
            body=body,
            frame=frame,
            curves=curves,
            points=points,
            loops=loops(curves, points),
            constraints=constraints,
        )
        comb = {"NewBody": "new", "Join": "join", "Cut": "cut", "Intersect": "intersect"}[op]
        common = dict(id=f"f{i}", body=body, sketch=s.id, combine=comb)
        if "towards" in f:
            a, b = f["towards"], f["opposite"]
            if a == 0:
                a, b = -b, 0
            feat = Extrude(op="extrude", first=a, second=b, mode="two" if b else "one", **common)
        else:
            require(
                "axis" in f and f["start"] == 0 and "pitch" not in f, "unsupported_revolve_extent"
            )
            angle = f["angle"] if "angle" in f else f["end"]
            feat = Revolve(op="revolve", axis=f["axis"], first=math.radians(angle), **common)
        steps.extend([s, feat])
    return Plan(kind="parametric_part", steps=steps)
