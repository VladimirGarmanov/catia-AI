"""Independent Open CASCADE checks in part coordinates, deterministic point-to-surface estimates."""

import math
import numpy as np
import cadquery as cq

from .common import require

DEFAULT = dict(
    volume_rel=1e-5,
    area_rel=1e-5,
    volume_abs_mm3=1e-5,
    area_abs_mm2=1e-5,
    bbox_mm=0.02,
    hausdorff_mm=0.03,
    samples=512,
    mesh_mm=0.02,
    seed=42,
)


def read(path):
    roots = cq.importers.importStep(str(path)).vals()
    require(roots, "invalid_solid")
    shape = roots[0] if len(roots) == 1 else cq.Compound.makeCompound(roots)
    require(shape is not None and shape.isValid() and shape.Solids(), "invalid_solid")
    return shape


def metrics(s):
    box = s.BoundingBox()
    return dict(
        solids=len(s.Solids()),
        volume_mm3=sum(k.Volume() for k in s.Solids()),
        area_mm2=s.Area(),
        bbox_mm=[box.xmin, box.ymin, box.zmin, box.xmax, box.ymax, box.zmax],
    )


def samples(s, cfg):
    rng = np.random.default_rng(cfg["seed"])
    coords = [np.array(v.Center().toTuple()) for v in s.Vertices()]
    coords.extend(np.array(e.positionAt(0.5).toTuple()) for e in s.Edges() if e.Length() > 1e-10)
    total = s.Area()
    for face in s.Faces():
        verts, tri = face.tessellate(cfg["mesh_mm"])
        require(tri, "tessellation_failed")
        xyz = np.array([v.toTuple() for v in verts])[np.asarray(tri)]
        area = np.linalg.norm(np.cross(xyz[:, 1] - xyz[:, 0], xyz[:, 2] - xyz[:, 0]), axis=1)
        require(area.sum() > 0, "degenerate_mesh")
        n = max(1, math.ceil(cfg["samples"] * face.Area() / total))
        selected = xyz[rng.choice(len(tri), n, p=area / area.sum())]
        u, v = rng.random((2, n, 1))
        a = np.sqrt(u)
        coords.extend(
            (1 - a) * selected[:, 0] + a * (1 - v) * selected[:, 1] + a * v * selected[:, 2]
        )
    return coords


def directed(a, b, cfg):
    # Distance to the boundary, including points lying inside the other solid.
    shell = cq.Compound.makeCompound(b.Faces())
    return max(shell.distance(cq.Vertex.makeVertex(*p)) for p in samples(a, cfg))


def compare(ref, actual, options=None):
    cfg = DEFAULT | dict(options or {})
    require(
        set(cfg) == set(DEFAULT)
        and all(isinstance(x, (int, float)) and math.isfinite(x) and x >= 0 for x in cfg.values())
        and cfg["samples"] >= 1
        and cfg["mesh_mm"] > 0,
        "invalid_tolerance",
    )
    a, b = read(ref), read(actual)
    m, n = metrics(a), metrics(b)
    dv = abs(m["volume_mm3"] - n["volume_mm3"])
    da = abs(m["area_mm2"] - n["area_mm2"])
    db = max(abs(x - y) for x, y in zip(m["bbox_mm"], n["bbox_mm"]))
    ab, ba = directed(a, b, cfg), directed(b, a, cfg)
    ok = (
        m["solids"] == n["solids"]
        and dv <= cfg["volume_abs_mm3"] + cfg["volume_rel"] * m["volume_mm3"]
        and da <= cfg["area_abs_mm2"] + cfg["area_rel"] * m["area_mm2"]
        and db <= cfg["bbox_mm"]
        and max(ab, ba) <= cfg["hausdorff_mm"]
    )
    return dict(
        passed=bool(ok),
        reference=m,
        actual=n,
        volume_error_mm3=dv,
        area_error_mm2=da,
        bbox_error_mm=db,
        directed_sampled_mm=[ab, ba],
        tolerances=cfg,
    )
