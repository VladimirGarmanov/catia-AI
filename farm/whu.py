"""WHUCAD original HDF5 vector adapter using the authors' pinned numeric decoder."""

import hashlib
import os
import sys
from pathlib import Path
from .common import require
from .plan import Extrude, Frame, Plan, sketch
from .adapters import curve

FILES = {
    "CAD_Class.py": "afe076f03f54af15b5127377af844318e8dcd8f2",
    "Geometry_utils.py": "fd4eb114d16438085d0a4ee011ef343edd32e88d",
    "macro.py": "6680da32caadd0e2edfbe586c75243a888440e4b",
}


def prepare_decoder(folder):
    import urllib.request

    folder = Path(folder) / "cadlib"
    folder.mkdir(exist_ok=True, parents=True)
    for name, blob in FILES.items():
        import base64, json

        req = urllib.request.Request(
            f"https://api.github.com/repos/fazhihe/WHUCAD/git/blobs/{blob}",
            headers={"User-Agent": "cadfarm"},
        )
        with urllib.request.urlopen(req, timeout=30) as response:
            raw = base64.b64decode(json.load(response)["content"])
        require(
            hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest() == blob,
            "decoder_hash_mismatch",
        )
        (folder / name).write_bytes(raw)
    (folder / "__init__.py").touch()


def decode(path, options):
    import h5py

    scale = options.get("mm_per_unit", 0)
    require(scale > 0, "source_unit_missing")
    root = Path(os.getenv("WHU_DECODER", "/data/whu-decoder"))
    for name, sha in FILES.items():
        raw = (root / "cadlib" / name).read_bytes()
        require(
            hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest() == sha,
            "decoder_hash_mismatch",
        )
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from cadlib.CAD_Class import Macro_Seq

    with h5py.File(path, "r") as f:
        vec = f["vec"][:]
    from cadlib.macro import ALL_COMMANDS

    for num in set(vec[:, 0]):
        require(
            0 <= num < len(ALL_COMMANDS)
            and ALL_COMMANDS[int(num)] in ("Ext", "Pocket", "Line", "Arc", "Circle", "SOL", "EOS"),
            "unsupported_vector_opcode",
            int(num),
        )
    ops = Macro_Seq.from_vector(vec, is_numerical=True, n=256).extrude_operation
    n_arcs = sum(
        type(curve).__name__ == "Arc"
        for op in ops
        for ring in op.sketch_profile.children
        for curve in ring.children
    )
    require(n_arcs == sum(vec[:, 0] == ALL_COMMANDS.index("Arc")), "degenerate_source_arc")
    steps = []
    for i, op in enumerate(ops):
        kind = type(op).__name__
        require(
            kind in ("Extrude", "Pocket")
            and not op.select_list
            and op.extent_type1 == "OffsetLimit"
            and op.extent_type2 == "OffsetLimit",
            "unsupported_feature_limit",
        )
        frame = Frame(
            origin=[float(v) * scale for v in op.sketch_pos],
            x=op.sketch_plane.x_axis,
            y=op.sketch_plane.y_axis,
        )
        profile = op.sketch_profile
        profile.denormalize(op.sketch_size, size=256)
        loops = []
        for loop in profile.children:
            curves = []
            for g in loop.children:
                t = type(g).__name__
                if t == "Circle":
                    raw = dict(type="Circle2D", center_point=g.center, radius=g.radius)
                else:
                    raw = dict(type=t + "2D", start_point=g.start_point, end_point=g.end_point)
                    if t == "Arc":
                        raw["midpoint"] = g.mid_point
                curves.append(curve(raw, scale))
            loops.append(curves)
        s = sketch(f"s{i}", "b1", frame, loops)
        if kind == "Pocket":
            comb = "cut"
        else:
            comb = (
                "new"
                if i == 0
                else {
                    "AddFeatureOperation": "join",
                    "CutFeatureOperation": "cut",
                    "IntersectFeatureOperation": "intersect",
                }[op.operation]
            )
        sign = (-1 if op.isInverse else 1) * (-1 if kind == "Pocket" else 1)
        mode = "symmetric" if op.isSymmetric else ("two" if op.extent_two else "one")
        steps.extend(
            [
                s,
                Extrude(
                    op="extrude",
                    id=f"f{i}",
                    body="b1",
                    combine=comb,
                    sketch=s.id,
                    mode=mode,
                    first=op.extent_one * sign * scale,
                    second=op.extent_two * sign * scale if mode == "two" else 0,
                ),
            ]
        )
    return Plan(kind="parametric_part", steps=steps)
