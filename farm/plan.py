"""Typed, versioned build instructions. Lengths in mm, angles in radians."""

import math
from typing import Annotated, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, model_validator
from .common import require

XY = tuple[float, float]
XYZ = tuple[float, float, float]


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Frame(Model):
    origin: XYZ = (0, 0, 0)
    x: XYZ = (1, 0, 0)
    y: XYZ = (0, 1, 0)

    @model_validator(mode="after")
    def orthonormal(self):
        require(
            max(abs(math.hypot(*v) - 1) for v in (self.x, self.y)) < 1e-7
            and abs(sum(a * b for a, b in zip(self.x, self.y))) < 1e-7,
            "invalid_frame",
        )
        return self


class Line(Model):
    kind: Literal["line"]
    start: str
    end: str


class Arc(Model):
    kind: Literal["arc"]
    start: str
    end: str
    center: str
    ccw: bool


class Circle(Model):
    kind: Literal["circle"]
    center: str
    radius: float = Field(gt=0)


class Ellipse(Model):
    kind: Literal["ellipse"]
    center: str
    axis: XY
    major: float = Field(gt=0)
    minor: float = Field(gt=0)


class Spline(Model):
    kind: Literal["spline"]
    points: list[str] = Field(min_length=2)
    representation: Literal["interpolated", "control"]
    degree: int | None = None
    knots: list[float] = []
    weights: list[float] = []


Curve = Annotated[Union[Line, Arc, Circle, Ellipse, Spline], Field(discriminator="kind")]


class Constraint(Model):
    kind: Literal[
        "x",
        "y",
        "radius",
        "diameter",
        "coincident",
        "horizontal",
        "vertical",
        "parallel",
        "perpendicular",
        "tangent",
        "distance",
        "length",
        "angle",
        "concentric",
        "equal_length",
    ]
    refs: list[str]
    value: float | None = None
    driving: bool = True
    provenance: Literal["source", "synthesized"] = "source"


class Sketch(Model):
    op: Literal["sketch"]
    id: str
    body: str
    frame: Frame
    points: dict[str, XY]
    curves: dict[str, Curve]
    loops: list[list[str]] = Field(min_length=1)
    construction: list[str] = []
    constraints: list[Constraint] = []
    fully_defined_required: bool = False


class Extrude(Model):
    op: Literal["extrude"]
    id: str
    body: str
    sketch: str
    combine: Literal["new", "join", "cut", "intersect"]
    mode: Literal["one", "two", "symmetric"]
    first: float
    second: float = 0


class Support(Model):
    kind: Literal["edge", "face"]
    center: XYZ | None = None
    point_on: XYZ | None = None
    geometry: str | None = None
    size: float | None = None
    midpoint: XYZ | None = None
    direction: XYZ | None = None
    adjacent: list[str] = []


class Refine(Model):
    op: Literal["fillet", "chamfer", "shell"]
    id: str
    body: str
    after: str
    supports: list[Support] = Field(min_length=1)
    value: float


class Revolve(Model):
    op: Literal["revolve"]
    id: str
    body: str
    sketch: str
    combine: Literal["new", "join", "cut"]
    axis: tuple[XYZ, XYZ]  # part-frame point and direction
    first: float
    second: float = 0


class Boolean(Model):
    op: Literal["boolean"]
    id: str
    body: str
    tool_body: str
    combine: Literal["join", "cut", "intersect"]


class Mirror(Model):
    op: Literal["mirror"]
    id: str
    body: str
    point: XYZ
    normal: XYZ


class Hole(Model):
    op: Literal["hole"]
    id: str
    body: str
    support: Support
    point: XYZ
    direction: XYZ
    diameter: float = Field(gt=0)
    depth: float | None = Field(default=None, gt=0)
    head_diameter: float | None = Field(default=None, gt=0)
    head_depth: float | None = Field(default=None, gt=0)
    head_angle: float | None = Field(default=None, gt=0)


class ProfileFeature(Model):
    op: Literal["loft", "sweep"]
    id: str
    body: str
    sections: list[str] = Field(min_length=1)
    spine: str | None = None
    combine: Literal["new", "join", "cut"]


class Pattern(Model):
    op: Literal["linear_pattern", "circular_pattern"]
    id: str
    body: str
    seed: str
    origin: XYZ
    direction: XYZ
    count: int = Field(ge=2)
    spacing: float
    second_direction: XYZ | None = None
    second_count: int = Field(default=1, ge=1)
    second_spacing: float = 1


Step = Annotated[
    Union[Sketch, Extrude, Revolve, Refine, Boolean, Mirror, Hole, ProfileFeature, Pattern],
    Field(discriminator="op"),
]


class Plan(Model):
    schema_version: Literal["1.0"] = "1.0"
    units: Literal["mm,rad"] = "mm,rad"
    kind: Literal["parametric_part", "reference_solid"]
    steps: list[Step]
    reference_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def semantics(self):
        if self.kind == "reference_solid":
            require(not self.steps and self.reference_sha256, "invalid_reference")
            return self
        require(self.reference_sha256 is None, "unexpected_reference")
        names, sketches, bodies = set(), {}, {}
        for s in self.steps:
            require(s.id not in names, "duplicate_step", s.id)
            names.add(s.id)
            if isinstance(s, Sketch):
                require(set(s.points).isdisjoint(s.curves), "duplicate_element")
                used = [cid for loop in s.loops for cid in loop]
                require(
                    all(s.loops)
                    and len(used) == len(set(used))
                    and set(used).isdisjoint(s.construction)
                    and set(used + s.construction) == set(s.curves),
                    "invalid_profile",
                )
                for g in s.curves.values():
                    refs = [getattr(g, k) for k in ("center", "start", "end") if hasattr(g, k)]
                    if isinstance(g, Spline):
                        refs += g.points
                    require(all(r in s.points for r in refs), "missing_sketch_point")
                for c in s.constraints:
                    require(
                        all(r in s.curves or r in s.points for r in c.refs),
                        "invalid_constraint_reference",
                    )
                sketches[s.id] = s.body
            else:
                if isinstance(s, Refine):
                    require(bodies.get(s.body) == s.after, "stale_topology")
                elif isinstance(s, Boolean):
                    require(
                        s.body in bodies and s.tool_body in bodies and s.tool_body != s.body,
                        "invalid_boolean",
                    )
                    del bodies[s.tool_body]
                elif isinstance(s, (Mirror, Hole, Pattern)):
                    require(s.body in bodies, "missing_body")
                    if isinstance(s, Pattern):
                        require(bodies[s.body] == s.seed, "stale_pattern_seed")
                elif isinstance(s, ProfileFeature):
                    require(all(sketches.get(k) == s.body for k in s.sections), "missing_section")
                    require((s.combine == "new") == (s.body not in bodies), "ambiguous_body")
                    require(
                        (len(s.sections) >= 2 and not s.spine)
                        if s.op == "loft"
                        else (len(s.sections) == 1 and sketches.get(s.spine) == s.body),
                        "invalid_profile_feature",
                    )
                else:
                    require(sketches.get(s.sketch) == s.body, "missing_sketch", s.sketch)
                    require(
                        (s.body not in bodies) == (s.combine == "new"), "ambiguous_body", s.body
                    )
                    if isinstance(s, Extrude):
                        require(
                            s.first != 0 and (s.mode == "two" or s.second == 0), "invalid_extent"
                        )
                bodies[s.body] = s.id
        require(bodies, "empty_part")
        intersections = [
            s for s in self.steps if isinstance(s, Extrude) and s.combine == "intersect"
        ]
        if intersections:
            steps = list(self.steps)
            used_bodies = {s.body for s in steps}
            for step in intersections:
                pos = next(i for i, s in enumerate(steps) if s.id == step.sketch)
                require(
                    sum(
                        getattr(s, "sketch", None) == step.sketch
                        or step.sketch in getattr(s, "sections", [])
                        or step.sketch == getattr(s, "spine", None)
                        for s in steps
                    )
                    == 1,
                    "shared_intersect_sketch",
                    step.sketch,
                )
                body_name = step.id + "_tool"
                pad_name = step.id + "_pad"
                require(
                    body_name not in used_bodies and pad_name not in names,
                    "generated_name_conflict",
                )
                used_bodies.add(body_name)
                names.add(pad_name)
                steps[pos] = steps[pos].model_copy(update={"body": body_name})
                i = steps.index(step)
                steps[i : i + 1] = [
                    step.model_copy(update={"combine": "new", "body": body_name, "id": pad_name}),
                    Boolean(
                        op="boolean",
                        id=step.id,
                        body=step.body,
                        tool_body=body_name,
                        combine="intersect",
                    ),
                ]
            self.steps = steps
        return self


def sketch(id, body, frame, loops):
    """Construct a jointly located sketch. Sorted coordinates make shared endpoints stable."""
    points, curves, profiles = {}, {}, []

    def pt(xy):
        xy = tuple(float(v) for v in xy)
        key = points.get(xy)
        if key is None:
            key = f"p{len(points) + 1}"
            points[xy] = key
        return key

    for loop in loops:
        ids = []
        for raw in loop:
            curve = dict(raw)
            for k in ("start", "end", "center"):
                if k in curve:
                    curve[k] = pt(curve[k])
            if "points" in curve:
                curve["points"] = [pt(x) for x in curve["points"]]
            cid = f"c{len(curves) + 1}"
            curves[cid] = curve
            ids.append(cid)
        profiles.append(ids)
    from .sketch_rank import constrain

    coords = {v: k for k, v in points.items()}
    dim = constrain(coords, curves)
    return Sketch(
        op="sketch",
        id=id,
        body=body,
        frame=frame,
        points=coords,
        curves=curves,
        loops=profiles,
        constraints=dim,
        fully_defined_required=True,
    )


def cube():
    corners = [(0, 0), (10, 0), (10, 10), (0, 10)]
    loop = [dict(kind="line", start=a, end=b) for a, b in zip(corners, corners[1:] + corners[:1])]
    return Plan(
        kind="parametric_part",
        steps=[
            sketch("s1", "b1", Frame(), [loop]),
            Extrude(
                op="extrude", id="e1", body="b1", sketch="s1", combine="new", first=10, mode="one"
            ),
        ],
    )
