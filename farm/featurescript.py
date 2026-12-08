"""CADFS formatted FeatureScript 1913 subset: datum sketches, single regions, blind extrusion.
All body statements are consumed. Symbolic Onshape imprint queries fail explicitly.
"""

import json
import re
from .common import Reject, require
from .plan import Extrude, Frame, Plan, sketch
from .hist import loops as closed_chains
from .adapters import curve

NUM = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?"


def fields(text):
    pattern = rf"\bv\(\s*({NUM})\s*,\s*({NUM})\s*\)\s*\*\s*mm"
    text = re.sub(pattern, r"[\1,\2]", text)
    text = re.sub(rf"({NUM})\s*\*\s*mm\b", r"\1", text)
    text = re.sub(
        r"qUnion\(\s*\[(Q\d+(?:\s*,\s*Q\d+)*)\]\s*\)",
        lambda m: json.dumps(m.group(1).replace(" ", "").split(",")),
        text,
    )
    text = re.sub(r"\b(?:BoundingType|NewBodyOperationType)\.(\w+)", r'"\1"', text)
    return json.loads(text)


def parse_fs(source):
    head, sep, body = source.partition("precondition")
    require(
        sep
        and re.search(r"FeatureScript\s+\d+\s*;", head)
        and re.search(r"function\s+v\(x,\s*y\)\s*\{\s*return vector\(x,\s*y\);\s*\}", head),
        "unsupported_featurescript_preamble",
    )
    body = re.sub(r"^\s*\{\s*\}\s*", "", body).strip()
    require(body.endswith("});"), "featurescript_syntax")
    statements = body[:-3].split(";")
    queries = {}
    sketches = {}
    steps = []
    active = None
    current = None
    axes = {
        "Top": Frame(),
        "Front": Frame(x=(1, 0, 0), y=(0, 0, 1)),
        "Right": Frame(x=(0, 1, 0), y=(0, 0, 1)),
    }
    for stmt in statements:
        text = stmt.strip().strip("{} \t\r\n")
        if not text or re.fullmatch(r"var Q\d+", text):
            continue
        plane = re.fullmatch(
            r'(Q\d+)\s*=\s*qCreatedBy\(\s*makeId\("(Top|Front|Right)\.planeOp"\)\s*,\s*FACE\s*\)',
            text,
        )
        if plane:
            queries[plane[1]] = ("plane", axes[plane[2]])
            continue
        region = re.fullmatch(
            r'(Q\d+)\s*=\s*qSketchRegion\(\s*id\s*\+\s*"([^"]+)"\s*,\s*true\s*\)', text
        )
        if region:
            queries[region[1]] = ("region", region[2])
            continue
        new = re.fullmatch(
            r'var sketch\s*=\s*newSketch\(context,\s*id\s*\+\s*"([^"]+)",\s*(\{.*\})\s*\)',
            text,
            re.S,
        )
        if new:
            config = fields(new[2])
            (key,) = config["sketchPlane"]
            require(
                set(config) == {"sketchPlane"} and queries[key][0] == "plane",
                "unsupported_sketch_support",
            )
            active = (new[1], queries[key][1], [])
            continue
        entity = re.fullmatch(
            r'sk(LineSegment|Circle|Arc|Point)\(sketch,\s*"([^"]+)",\s*(\{.*\})\s*\)', text, re.S
        )
        if entity:
            require(active, "missing_sketch")
            typ, props = entity[1], fields(entity[3])
            if typ == "LineSegment" and set(props) == {"start", "end"}:
                raw = dict(kind="line", **props)
            elif typ == "Circle" and set(props) == {"center", "radius"}:
                raw = dict(kind="circle", **props)
            elif typ == "Arc" and set(props) == {"start", "mid", "end"}:
                raw = curve(
                    dict(
                        type="Arc2D",
                        start_point=props["start"],
                        midpoint=props["mid"],
                        end_point=props["end"],
                    ),
                    1,
                )
            else:
                raise Reject("unsupported_sketch_entity", entity[2])
            active[2].append(raw)
            continue
        if text == "skSolve(sketch)":
            require(active, "missing_sketch")
            k, frame, curves = active
            s = sketch(k, "b1", frame, [curves])
            s.loops = closed_chains({cid: g.model_dump() for cid, g in s.curves.items()}, s.points)
            require(len(s.loops) == 1, "nested_region_selection_unverified")
            sketches[k] = s
            active = None
            continue
        ext = re.fullmatch(r'extrude\(context,\s*id\s*\+\s*"([^"]+)",\s*(\{.*\})\s*\)', text, re.S)
        if ext:
            p = fields(ext[2])
            require(
                set(p)
                <= {
                    "entities",
                    "depth",
                    "offsetDistance",
                    "endBound",
                    "oppositeDirection",
                    "operationType",
                },
                "unsupported_featurescript_extent",
                set(p),
            )
            # In the blind/symmetric definitions admitted here hasOffset is absent (false).
            # offsetDistance is stored by Onshape even when this optional limit is inactive.
            (key,) = p["entities"]
            require(queries[key][0] == "region", "profile_region_ambiguous")
            s = sketches.pop(queries[key][1])
            comb = {"NEW": "new", "ADD": "join", "REMOVE": "cut", "INTERSECT": "intersect"}[
                p.get("operationType", "NEW")
            ]
            require(current is None or comb != "new", "ambiguous_target_body")
            bound = p.get("endBound", "BLIND")
            require(bound in ("BLIND", "SYMMETRIC"), "unsupported_featurescript_extent", bound)
            a = p["depth"] * (-1 if p.get("oppositeDirection") else 1)
            if bound == "SYMMETRIC":
                a /= 2
            steps.extend(
                [
                    s,
                    Extrude(
                        op="extrude",
                        id=ext[1],
                        sketch=s.id,
                        body="b1",
                        combine=comb,
                        mode="symmetric" if bound == "SYMMETRIC" else "one",
                        first=a,
                    ),
                ]
            )
            current = ext[1]
            continue
        raise Reject("featurescript_statement_unsupported", text[:120])
    require(not sketches and active is None, "unconsumed_sketch")
    return Plan(kind="parametric_part", steps=steps)
