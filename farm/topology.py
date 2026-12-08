"""Resolve a reference in the intermediate B-rep before binding its native CATIA counterpart."""

import math
import cadquery as cq
from .common import require
from .plan import Support


def signature(shape, entity, kind):
    typ = entity.geomType().lower()
    data = dict(
        kind=kind,
        geometry=typ,
        center=entity.Center().toTuple(),
        size=entity.Length() if kind == "edge" else entity.Area(),
    )
    if kind == "edge":
        data["midpoint"] = entity.positionAt(0.5).toTuple()
        if typ == "line":
            data["direction"] = entity.tangentAt(0.5).normalized().toTuple()
        data["adjacent"] = sorted(
            f.geomType().lower() for f in entity.ancestors(shape, "Face").Faces()
        )
    return Support(**data)


def match(shape, wanted, tol):
    hits = []
    entities = shape.Edges() if wanted.kind == "edge" else shape.Faces()
    for obj in entities:
        if (
            wanted.point_on is not None
            and obj.distance(cq.Vertex.makeVertex(*wanted.point_on)) > tol
        ):
            continue
        if wanted.center is not None and math.dist(obj.Center().toTuple(), wanted.center) > tol:
            continue
        actual = signature(shape, obj, wanted.kind)
        if wanted.geometry and wanted.geometry != actual.geometry:
            continue
        if wanted.size is not None and abs(wanted.size - actual.size) > tol:
            continue
        if wanted.midpoint and math.dist(wanted.midpoint, actual.midpoint) > tol:
            continue
        if wanted.direction:
            if not actual.direction:
                continue
            if (
                min(
                    math.dist(actual.direction, tuple(k * v for v in wanted.direction))
                    for k in (-1, 1)
                )
                > 1e-6
            ):
                continue
        if wanted.adjacent and sorted(wanted.adjacent) != actual.adjacent:
            continue
        hits.append(actual)
    require(hits, wanted.kind + "_match_missing")
    require(len(hits) == 1, wanted.kind + "_match_ambiguous", len(hits))
    return hits[0]
