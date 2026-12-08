import pytest
from farm import adapters as a
from farm.common import Reject


def test_deep_original_json_asymmetric_negative():
    def xyz(x, y, z):
        return dict(x=x, y=y, z=z)

    tf = dict(origin=xyz(1, 0, 0), x_axis=xyz(0, 1, 0), y_axis=xyz(0, 0, 1), z_axis=xyz(1, 0, 0))
    s = dict(
        type="Sketch",
        transform=tf,
        profiles={
            "p": {
                "loops": [
                    {
                        "is_outer": True,
                        "profile_curves": [
                            dict(type="Circle3D", center_point=xyz(1, 2, 0), radius=1)
                        ],
                    }
                ]
            }
        },
    )
    f = dict(
        type="ExtrudeFeature",
        operation="NewBodyFeatureOperation",
        profiles=[dict(sketch="s", profile="p")],
        start_extent=dict(type="ProfilePlaneStartDefinition"),
        extent_type="TwoSidesFeatureExtentType",
        extent_one=dict(distance=dict(value=-2)),
        extent_two=dict(distance=dict(value=4)),
    )
    raw = dict(entities=dict(s=s, f=f), sequence=[dict(entity="s"), dict(entity="f")])
    plan = a.deep(raw, 10)
    assert plan.steps[0].frame.origin == (10, 0, 0)
    assert plan.steps[1].first == -20 and plan.steps[1].second == 40
    f["extent_one"]["taper_angle"] = {"value": 0.1}
    with pytest.raises(Reject):
        a.deep(raw, 10)


def test_cadfs_and_rejection():
    from farm.featurescript import parse_fs

    program = """FeatureScript 1913;
    function v(x, y){return vector(x, y);}
    export const myFeature=defineFeature(function(context is Context,id is Id,definition is map)
    precondition{} { {var Q0; Q0=qCreatedBy(makeId("Top.planeOp"),FACE);
    var sketch = newSketch(context, id + "F0", {"sketchPlane":qUnion([Q0])});
    skCircle(sketch, "E0", {"center":v(0,0)*mm,"radius":3*mm});skSolve(sketch);}
    {var Q0; Q0=qSketchRegion(id+"F0",true);
    extrude(context, id + "F1", {"entities":qUnion([Q0]),"depth":2*mm});} });"""
    assert parse_fs(program).steps[-1].first == 2
    with pytest.raises(Reject):
        parse_fs(program.replace("skSolve(sketch);", "unknownEdit();skSolve(sketch);"))


@pytest.mark.parametrize(
    "suffix,last",
    [
        (".edges().fillet(0.5)", "fillet"),
        ('.faces(">Z").workplane().hole(2)', "hole"),
        (".edges().chamfer(0.5)", "chamfer"),
        ('.mirror("YZ",union=True)', "mirror"),
    ],
)
def test_cq_trace_exact_features(suffix, last):
    from farm.cadquery_trace import traced

    plan, result = traced(
        'import cadquery as cq\nresult=cq.Workplane("XY").box(5,5,5)' + suffix, "result"
    )
    assert plan.steps[-1].op == last
    assert result.val().isValid()


def test_cadquery_boolean_keeps_both_operands():
    from farm.cadquery_trace import traced

    p, _ = traced(
        'import cadquery as cq\na=cq.Workplane("XY").box(10,10,5)\nb=cq.Workplane("XY").circle(1).extrude(8)\nresult=a.cut(b)',
        "result",
    )
    assert [s.op for s in p.steps] == ["sketch", "extrude", "sketch", "extrude", "boolean"]
    assert p.steps[-1].tool_body != p.steps[-1].body


def test_topology_vertex_is_ambiguous():
    import cadquery as cq
    from farm.topology import match
    from farm.plan import Support

    shape = cq.Workplane("XY").box(2, 2, 2).val()
    assert match(shape, Support(kind="edge", point_on=(1, 1, 0)), 1e-6).size == 2
    with pytest.raises(Reject, match="edge_match_ambiguous"):
        match(shape, Support(kind="edge", point_on=(1, 1, 1)), 1e-6)


def test_spline_basis_rejects_wrong_pole():
    import cadquery as cq
    from farm.plan import Frame, Spline, Sketch
    from farm.spline import same_basis

    points = {"a": (0, 0), "b": (1, 2), "c": (2, 2), "d": (3, 0)}
    g = Spline(
        kind="spline",
        points=list(points),
        representation="control",
        degree=3,
        knots=[0] * 4 + [1] * 4,
    )
    s = Sketch(
        op="sketch",
        id="s",
        body="b",
        frame=Frame(),
        points=points,
        curves={"arc": g},
        loops=[["arc"]],
    )
    edge = cq.Edge.makeBezier([cq.Vector(x, y, 7) for x, y in points.values()])
    assert same_basis(edge, g, s, 7)
    assert not same_basis(edge, g, s, 0)
    s.points["b"] = (1, 3)
    assert not same_basis(edge, g, s, 7)


def test_intersection_lowers_to_editable_tool_body():
    from farm.plan import cube, Plan

    candidate = cube()
    sketch, feature = candidate.steps
    extra = sketch.model_copy(update={"id": "intersect_sketch"})
    cut = feature.model_copy(update={"id": "common", "combine": "intersect", "sketch": extra.id})
    result = Plan(kind="parametric_part", steps=[sketch, feature, extra, cut])
    assert [s.op for s in result.steps] == ["sketch", "extrude", "sketch", "extrude", "boolean"]
    assert result.steps[-3].body == result.steps[-2].body == result.steps[-1].tool_body
    assert result == Plan.model_validate(result.model_dump())


def test_cadfs_array_crosses_chunk_boundary(tmp_path):
    import json
    from farm.cadfs_records import array_items, export

    src = tmp_path / "authors.json"
    rows = [
        dict(cad_file_id=str(i), messages=[dict(role="assistant", content="a" * 80000)])
        for i in range(4)
    ]
    src.write_text(json.dumps(rows))
    assert list(array_items(src)) == rows
    refs = tmp_path / "refs"
    refs.mkdir()
    out = tmp_path / "selected"
    export(src, refs, out, "fixture", "train", 2, "seed")
    assert json.loads((out / "population.json").read_text()) == {"cadfs": 4}
    assert len((out / "records.jsonl").read_text().splitlines()) == 2


def test_parquet_selected_offsets(tmp_path):
    import pyarrow as pa
    import pyarrow.parquet as pq
    from farm.parquet import rows

    path = tmp_path / "data.parquet"
    pq.write_table(pa.table({"id": [str(x) for x in range(20)]}), path, row_group_size=4)
    result = list(rows([path], ["id"], {path: {11, 18}}))
    assert [(offset, r["id"]) for _, offset, r in result] == [(11, "11"), (18, "18")]


def test_fusion_r101_point_entity_coincidence_without_dimensions():
    """Layout seen in the real r1.0.1 release by the dataset probe (2026-12-08)."""

    def xyz(x, y, z=0.0):
        return dict(type="Point3D", x=x, y=y, z=z)

    def vec(x, y, z):
        return dict(type="Vector3D", x=x, y=y, z=z)

    corners = [(0, 0), (1, 0), (1, 1), (0, 1)]
    points = {f"p{i}": xyz(*c) for i, c in enumerate(corners)}
    curves, profile = {}, []
    for i in range(4):
        a_, b_ = f"p{i}", f"p{(i + 1) % 4}"
        curves[f"l{i}"] = dict(type="SketchLine", start_point=a_, end_point=b_)
        profile.append(dict(type="Line3D", start_point=points[a_], end_point=points[b_],
                            curve=f"l{i}"))
    sketch = dict(
        type="Sketch", points=points, curves=curves,
        constraints={"h": dict(type="HorizontalConstraint", line="l0"),
                     "c": dict(type="CoincidentConstraint", point="p1", entity="l1")},
        profiles={"pr": {"loops": [{"is_outer": True, "profile_curves": profile}]}},
        transform=dict(origin=xyz(0, 0), x_axis=vec(1, 0, 0), y_axis=vec(0, 1, 0),
                       z_axis=vec(0, 0, 1)),
        reference_plane=dict(type="ConstructionPlane"),
    )
    feature = dict(
        type="ExtrudeFeature", operation="NewBodyFeatureOperation",
        profiles=[dict(sketch="s", profile="pr")],
        start_extent=dict(type="ProfilePlaneStartDefinition"),
        extent_type="OneSideFeatureExtentType",
        extent_one=dict(type="DistanceExtentDefinition", distance=dict(value=2.0),
                        taper_angle=dict(value=0.0)),
    )
    raw = dict(entities=dict(s=sketch, f=feature), timeline=[dict(entity="s"), dict(entity="f")])
    plan = a.deep(raw, 10, True)
    kinds = [c.kind for c in plan.steps[0].constraints]
    assert kinds == ["horizontal", "coincident"] and plan.steps[1].first == 20
    sketch["constraints"]["c"] = dict(type="CoincidentConstraint", odd="p1")
    with pytest.raises(Reject, match="unsupported_constraint_shape"):
        a.deep(raw, 10, True)
