"""Local rank certificate for line/circle/arc sketches at their authored coordinates.
Each explicit shared point contributes two variables. A free circle radius is checked separately.
An arc already enforces equal distances from its center to its two endpoints.
"""

from fractions import Fraction
from .common import require


class Basis:
    def __init__(self):
        self.rows = {}

    def add(self, entries):
        row = {}
        for key, x in entries:
            row[key] = row.get(key, 0) + Fraction(str(x))
        row = {k: x for k, x in row.items() if x}
        while row:
            pivot = min(row)
            if pivot not in self.rows:
                scale = row[pivot]
                self.rows[pivot] = {k: x / scale for k, x in row.items()}
                return True
            scale = row[pivot]
            for k, x in self.rows[pivot].items():
                row[k] = row.get(k, 0) - scale * x
                if not row[k]:
                    del row[k]
        return False


def intrinsic(points, curves):
    basis = Basis()
    for g in curves.values():
        if g["kind"] != "arc":
            continue
        a, b, c = (g[k] for k in ("start", "end", "center"))
        entries = []
        for i in range(2):
            x, y, z = (Fraction(str(points[k][i])) for k in (a, b, c))
            entries.extend([((a, i), x - z), ((b, i), z - y), ((c, i), y - x)])
        basis.add(entries)
    return basis


def constrain(points, curves):
    from .plan import Constraint

    basis = intrinsic(points, curves)
    out = []

    def emit(kind, target, value=None):
        out.append(Constraint(kind=kind, refs=[target], value=value, provenance="synthesized"))

    for k, g in curves.items():
        if g["kind"] == "line":
            a, b = g["start"], g["end"]
            require(a != b, "zero_length_line")
            for i, kind in enumerate(("vertical", "horizontal")):
                if points[a][i] == points[b][i] and basis.add([((a, i), 1), ((b, i), -1)]):
                    emit(kind, k)
        if g["kind"] == "circle":
            emit("radius", k, g["radius"])
    for k, xy in points.items():
        for i, kind in enumerate(("x", "y")):
            if basis.add([((k, i), 1)]):
                emit(kind, k, xy[i])
    require(len(basis.rows) == 2 * len(points), "sketch_rank_deficient")
    return out


def verify(s):
    curves = {k: g.model_dump() for k, g in s.curves.items()}
    require(
        all(g["kind"] in ("line", "circle", "arc") for g in curves.values()),
        "fully_constrained_unverified",
    )
    basis = intrinsic(s.points, curves)
    radii = set()
    for c in s.constraints:
        if not c.driving:
            continue
        k = c.refs[0]
        if c.kind in ("x", "y"):
            basis.add([((k, int(c.kind == "y")), 1)])
        elif c.kind in ("horizontal", "vertical"):
            g = curves[k]
            i = int(c.kind == "horizontal")
            basis.add([((g["start"], i), 1), ((g["end"], i), -1)])
        elif c.kind in ("radius", "diameter"):
            radii.add(k)
        else:
            raise ValueError("Unsupported constructive constraint proof: " + c.kind)
    require(
        len(basis.rows) == 2 * len(s.points)
        and all(k in radii for k, g in curves.items() if g["kind"] == "circle"),
        "fully_constrained_unverified",
        s.id,
    )
