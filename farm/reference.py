"""Independent raw DeepCAD extrusion replay for datasets lacking author STEP solids."""

import math
import cadquery as cq
from .common import require


def deepcad_reference(data, path, scale):
    entities = data["entities"]
    bodies = []
    for entry in data["sequence"]:
        f = entities[entry["entity"]]
        if f["type"] == "Sketch":
            continue
        require(
            f["type"] == "ExtrudeFeature"
            and f["start_extent"]["type"] == "ProfilePlaneStartDefinition",
            "reference_operation",
        )
        first = f["extent_one"]["distance"]["value"] * scale
        mode = f["extent_type"]
        require(
            mode
            in (
                "OneSideFeatureExtentType",
                "TwoSidesFeatureExtentType",
                "SymmetricFeatureExtentType",
            ),
            "reference_extent",
        )
        second = (
            f["extent_two"]["distance"]["value"] * scale
            if mode == "TwoSidesFeatureExtentType"
            else 0
        )
        if mode == "SymmetricFeatureExtentType":
            if f["extent_one"].get("is_full_length"):
                first /= 2
            second = first
        pieces = []
        for use in f["profiles"]:
            sk = entities[use["sketch"]]
            tf = sk["transform"]

            def vector(p):
                return cq.Vector(*[p[k] for k in "xyz"])

            n = vector(tf["z_axis"])
            plane = cq.Plane(vector(tf["origin"]) * scale, vector(tf["x_axis"]), n)

            def pt(p):
                return plane.toWorldCoords((p["x"] * scale, p["y"] * scale)) - n * second

            outer = []
            holes = []
            for loop in sk["profiles"][use["profile"]]["loops"]:
                edges = []
                for g in loop["profile_curves"]:
                    typ = g["type"]
                    if typ == "Line3D":
                        e = cq.Edge.makeLine(pt(g["start_point"]), pt(g["end_point"]))
                    elif typ == "Circle3D":
                        e = cq.Edge.makeCircle(scale * g["radius"], pt(g["center_point"]), n)
                    elif typ == "Arc3D":
                        require(abs(abs(g["normal"]["z"]) - 1) < 1e-6, "reference_arc")
                        start = g["start_point"]
                        center = g["center_point"]
                        t = (g["end_angle"] - g["start_angle"]) * g["normal"]["z"] / 2
                        dx, dy = start["x"] - center["x"], start["y"] - center["y"]
                        mid = dict(
                            x=center["x"] + dx * math.cos(t) - dy * math.sin(t),
                            y=center["y"] + dx * math.sin(t) + dy * math.cos(t),
                        )
                        e = cq.Edge.makeThreePointArc(pt(start), pt(mid), pt(g["end_point"]))
                    else:
                        raise ValueError("Unsupported reference curve " + typ)
                    edges.append(e)
                wire = cq.Wire.assembleEdges(edges)
                require(wire.IsClosed(), "reference_open_wire")
                (outer if loop["is_outer"] is True else holes).append(wire)
            require(len(outer) == 1, "reference_profile_ambiguous")
            pieces.append(cq.Solid.extrudeLinear(outer[0], holes, n * (first + second)))
        solid = pieces[0]
        for piece in pieces[1:]:
            solid = solid.fuse(piece)
        op = f["operation"]
        if op == "NewBodyFeatureOperation":
            bodies.append(solid)
        else:
            require(len(bodies) == 1, "ambiguous_reference_body")
            if op == "CutFeatureOperation":
                bodies[0] = bodies[0].cut(solid)
            elif op == "JoinFeatureOperation":
                bodies[0] = bodies[0].fuse(solid)
            elif op == "IntersectFeatureOperation":
                bodies[0] = bodies[0].intersect(solid)
            else:
                raise ValueError("Unsupported reference boolean " + op)
    require(bodies and all(b.isValid() for b in bodies), "invalid_reference")
    cq.exporters.export(cq.Compound.makeCompound(bodies), str(path))
