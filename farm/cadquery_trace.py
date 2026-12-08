"""Offline Zero-to-CAD preprocessing. Program execution is confined to a disposable container."""

import argparse
import ast
import inspect
import math
import shutil
import subprocess
import tempfile
from pathlib import Path

from .common import canonical, Reject, file_hash, load, require, write_json
from .plan import (
    Boolean,
    Hole,
    Pattern,
    Mirror,
    ProfileFeature,
    Revolve,
    Extrude,
    Frame,
    Plan,
    Refine,
    Support,
    sketch,
)

PROFILE = {
    "rect",
    "circle",
    "ellipse",
    "polygon",
    "polyline",
    "move",
    "moveTo",
    "center",
    "line",
    "lineTo",
    "hLine",
    "vLine",
    "hLineTo",
    "vLineTo",
    "threePointArc",
    "radiusArc",
    "close",
    "slot2D",
    "pushPoints",
    "wire",
    "workplane",
    "faces",
    "edges",
    "vertices",
    "tag",
    "workplaneFromTagged",
    "end",
    "transformed",
    "rarray",
    "polarArray",
    "val",
}
SOLID = {
    "extrude",
    "cutBlind",
    "fillet",
    "chamfer",
    "shell",
    "box",
    "hole",
    "cboreHole",
    "cskHole",
    "revolve",
    "loft",
    "sweep",
    "mirror",
    "union",
    "cut",
    "intersect",
}


def consume(path, refhash):
    d = load(path)
    require(
        d.get("kind") == "cadquery_trace"
        and d["author_step_sha256"] == refhash
        and d["replay_check"]["passed"] is True,
        "unverified_cadquery_trace",
    )
    return Plan.model_validate(d["plan"])


def local_loop(wire, plane):
    from .adapters import curve

    out = []
    for edge in wire.Edges():

        def pt(v):
            q = plane.toLocalCoords(v)
            require(abs(q.z) < 1e-6, "nonplanar_wire")
            return [q.x, q.y]

        typ = edge.geomType()
        if typ == "LINE":
            out.append(dict(kind="line", start=pt(edge.startPoint()), end=pt(edge.endPoint())))
        elif typ == "CIRCLE":
            if edge.IsClosed():
                out.append(dict(kind="circle", center=pt(edge.arcCenter()), radius=edge.radius()))
            else:
                out.append(
                    curve(
                        dict(
                            type="Arc2D",
                            start_point=pt(edge.startPoint()),
                            end_point=pt(edge.endPoint()),
                            midpoint=pt(edge.positionAt(0.5)),
                        ),
                        1,
                    )
                )
        else:
            raise Reject("unsupported_cadquery_edge", typ)
    return out


def traced(code, result_name):
    import cadquery as cq

    tree = ast.parse(code)
    # Limit accepted source vocabulary. The execution security boundary is the container.
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            require(all(a.name in {"cadquery", "math"} for a in node.names), "unsupported_import")
        if isinstance(node, ast.ImportFrom):
            require(node.module in {"math", "cadquery"}, "unsupported_import")
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            name = node.func.attr
            require(
                name
                in PROFILE
                | SOLID
                | {"Workplane", "Plane", "Vector", "sin", "cos", "tan", "radians", "sqrt", "pi"},
                "unsupported_cadquery_call",
                name,
            )
    steps = []
    modified = []
    level = 0
    previous = None
    created = []
    consumed = set()
    body_count = 0
    arrays = {}

    def install(name):
        original = getattr(cq.Workplane, name)

        def record(self, *args, **kw):
            nonlocal level, previous, body_count
            if level:
                return original(self, *args, **kw)
            bound = inspect.signature(original).bind(self, *args, **kw)
            bound.apply_defaults()
            p = bound.arguments
            existing = None
            try:
                existing = self.findSolid()
            except ValueError:
                pass

            def owner(solid):
                if solid is None:
                    return None
                same = lambda shape: (
                    solid.isSame(shape)
                    or (
                        len(solid.Solids()) == len(shape.Solids()) == 1
                        and solid.Solids()[0].isSame(shape.Solids()[0])
                    )
                )
                seen = set()
                for shape, body in reversed(created):
                    if same(shape):
                        require(body not in seen, "branched_cadquery_history")
                        return body
                    seen.add(body)
                return None

            body = owner(existing)
            require(existing is None or body is not None, "untraced_input_body")
            if body is None:
                body_count += 1
                body = f"b{body_count}"
            require(body not in consumed, "consumed_body")
            previous = existing
            sid = f"s{len(steps) + 1}"
            fid = f"f{len(steps) + 1}"
            frame = Frame(
                origin=self.plane.origin.toTuple(),
                x=self.plane.xDir.toTuple(),
                y=self.plane.yDir.toTuple(),
            )
            if name not in ("hole", "cboreHole", "cskHole"):
                parent = self
                while parent is not None:
                    require(id(parent) not in arrays, "unsupported_sketch_array")
                    if parent.vals() and isinstance(parent.val(), cq.Solid):
                        break
                    parent = parent.parent
            if name in ("extrude", "cutBlind"):
                dist = p.get("until", p.get("distance"))
                require(
                    isinstance(dist, (float, int)) and not p.get("taper"),
                    "unsupported_cadquery_extent",
                )
                loops = [local_loop(w, self.plane) for w in self.ctx.pendingWires]
                s = sketch(sid, body, frame, loops)
                combine = (
                    "cut"
                    if name == "cutBlind" or p.get("combine") in ("cut", "s")
                    else ("join" if previous is not None else "new")
                )
                require(
                    previous is None or p.get("combine") is not False, "branched_cadquery_history"
                )
                steps.extend(
                    [
                        s,
                        Extrude(
                            op="extrude",
                            id=fid,
                            body=body,
                            sketch=sid,
                            combine=combine,
                            mode="symmetric" if p.get("both") else "one",
                            first=dist,
                        ),
                    ]
                )
            elif name == "box":
                from .primitives import box_steps

                require(previous is None, "unsupported_box_combine")
                centers = self.vals()
                require(
                    len(centers) <= 1
                    and (
                        not centers
                        or isinstance(centers[0], cq.Vector)
                        and centers[0].sub(self.plane.origin).Length < 1e-8
                    ),
                    "unsupported_box_placement",
                )
                created_steps = box_steps(
                    p["length"], p["width"], p["height"], p["centered"], frame, sid, fid
                )
                for step in created_steps:
                    step.body = body
                steps.extend(created_steps)
            elif name in ("union", "cut", "intersect"):
                other = p[{"union": "toUnion", "cut": "toCut", "intersect": "toIntersect"}[name]]
                if isinstance(other, cq.Workplane):
                    other = other.findSolid()
                tool = owner(other)
                require(
                    tool
                    and tool != body
                    and tool not in consumed
                    and not p.get("tol")
                    and not p.get("glue"),
                    "unresolved_boolean_operand",
                )
                consumed.add(tool)
                steps.append(
                    Boolean(
                        op="boolean",
                        id=fid,
                        body=body,
                        tool_body=tool,
                        combine="join" if name == "union" else name,
                    )
                )
            elif name == "revolve":
                require(
                    p["axisStart"] is not None or p["axisEnd"] is None, "unsupported_revolve_axis"
                )
                require(previous is None or p["combine"] is not False, "branched_cadquery_history")
                a = self.plane.toWorldCoords(p["axisStart"] or (0, 0))
                require(
                    p["axisStart"] is None or p["axisEnd"] is not None, "unsupported_revolve_axis"
                )
                b = self.plane.toWorldCoords(p["axisEnd"] or (0, 1))
                s = sketch(
                    sid, body, frame, [local_loop(w, self.plane) for w in self.ctx.pendingWires]
                )
                comb = (
                    "cut"
                    if p["combine"] in ("s", "cut")
                    else ("join" if previous is not None else "new")
                )
                steps.extend(
                    [
                        s,
                        Revolve(
                            op=name,
                            id=fid,
                            body=body,
                            sketch=sid,
                            combine=comb,
                            axis=(a.toTuple(), b.sub(a).normalized().toTuple()),
                            first=math.radians(p["angleDegrees"]),
                        ),
                    ]
                )
            elif name == "mirror":
                plane = p["mirrorPlane"]
                require(p["union"] and isinstance(plane, str), "unsupported_mirror_copy")
                normal = {"XY": (0, 0, 1), "YZ": (1, 0, 0), "XZ": (0, 1, 0)}["".join(sorted(plane))]
                steps.append(
                    Mirror(
                        op=name,
                        id=fid,
                        body=body,
                        point=p["basePointVector"] or (0, 0, 0),
                        normal=normal,
                    )
                )
            elif name in ("hole", "cboreHole", "cskHole"):
                require(previous is not None, "missing_hole_body")
                points = self.vals() or [self.plane.origin]
                holes = []
                for pt in points:
                    if isinstance(pt, cq.Vertex):
                        pt = pt.Center()
                    if isinstance(pt, cq.Location):
                        pt = self.plane.toWorldCoords(pt.toTuple()[0])
                    require(isinstance(pt, cq.Vector), "unsupported_hole_point")
                    faces = [
                        f
                        for f in previous.Faces()
                        if f.geomType() == "PLANE"
                        and abs(f.normalAt().dot(self.plane.zDir)) > 1 - 1e-7
                        and f.distance(cq.Vertex.makeVertex(*pt.toTuple())) < 1e-6
                    ]
                    require(len(faces) == 1, "face_match_ambiguous")
                    f = faces[0]
                    holes.append(
                        Hole(
                            op="hole",
                            id=fid,
                            body=body,
                            point=pt.toTuple(),
                            direction=self.plane.zDir.multiply(-1).toTuple(),
                            diameter=p["diameter"],
                            depth=p["depth"],
                            head_diameter=p.get("cboreDiameter", p.get("cskDiameter")),
                            head_depth=p.get("cboreDepth"),
                            head_angle=math.radians(p["cskAngle"]) if "cskAngle" in p else None,
                            support=Support(
                                kind="face",
                                geometry="plane",
                                center=f.Center().toTuple(),
                                size=f.Area(),
                            ),
                        )
                    )
                steps.append(holes[0])
                if len(holes) > 1:
                    require(
                        all(h.support == holes[0].support for h in holes) and id(self) in arrays,
                        "hole_array_requires_pattern",
                    )
                    method, params = arrays[id(self)]
                    common = dict(id=fid + "pattern", body=body, seed=fid, origin=frame.origin)
                    if method == "polarArray":
                        n = params["count"]
                        ang = params["angle"]
                        span = ang / n if abs(ang) % 360 == 0 else ang / (n - 1)
                        steps.append(
                            Pattern(
                                op="circular_pattern",
                                direction=self.plane.zDir.toTuple(),
                                count=n,
                                spacing=math.radians(span if params["fill"] else ang),
                                **common,
                            )
                        )
                    else:
                        nx, ny = params["xCount"], params["yCount"]
                        if nx == 1:
                            steps.append(
                                Pattern(
                                    op="linear_pattern",
                                    direction=frame.y,
                                    count=ny,
                                    spacing=params["ySpacing"],
                                    **common,
                                )
                            )
                        else:
                            steps.append(
                                Pattern(
                                    op="linear_pattern",
                                    direction=frame.x,
                                    count=nx,
                                    spacing=params["xSpacing"],
                                    second_direction=frame.y,
                                    second_count=ny,
                                    second_spacing=params["ySpacing"],
                                    **common,
                                )
                            )
            elif name in ("loft", "sweep"):
                comb = (
                    "cut"
                    if p["combine"] in ("s", "cut")
                    else ("join" if previous is not None else "new")
                )
                require(previous is None or p["combine"] is not False, "branched_cadquery_history")
                require(
                    not any(
                        p.get(k)
                        for k in ("ruled", "isFrenet", "auxSpine", "normal", "multisection")
                    ),
                    "unsupported_sweep_law",
                )
                require(p.get("makeSolid", True), "non_solid_sweep")
                wires = list(self.ctx.pendingWires)
                sections = []
                for j, w in enumerate(wires):
                    # Parallel section planes; compute each signed offset along the declared normal.
                    point = w.Edges()[0].startPoint()
                    offset = point.sub(self.plane.origin).dot(self.plane.zDir)
                    origin = self.plane.origin.add(self.plane.zDir.multiply(offset))
                    local = cq.Plane(origin, self.plane.xDir, self.plane.zDir)
                    f = Frame(origin=origin.toTuple(), x=frame.x, y=frame.y)
                    sk = sketch(sid + str(j), body, f, [local_loop(w, local)])
                    steps.append(sk)
                    sections.append(sk.id)
                spine = None
                if name == "sweep":
                    path = p["path"]
                    require(isinstance(path, cq.Workplane), "unsupported_sweep_path")
                    w = path.val()
                    if isinstance(w, cq.Edge):
                        w = cq.Wire.assembleEdges([w])
                    f = Frame(
                        origin=path.plane.origin.toTuple(),
                        x=path.plane.xDir.toTuple(),
                        y=path.plane.yDir.toTuple(),
                    )
                    sk = sketch(sid + "path", body, f, [local_loop(w, path.plane)])
                    spine = sk.id
                    steps.append(sk)
                steps.append(
                    ProfileFeature(
                        op=name, id=fid, body=body, sections=sections, spine=spine, combine=comb
                    )
                )
            elif name in ("fillet", "shell", "chamfer"):
                require(previous is not None and not p.get("length2"), "unsupported_refinement")
                if name == "shell":
                    require(p.get("kind") == "intersection", "unsupported_shell_join")
                picks = []
                for obj in self.vals():
                    face = name == "shell"
                    require(isinstance(obj, cq.Face if face else cq.Edge), "unsupported_selection")
                    from .topology import signature

                    picks.append(signature(previous, obj, "face" if face else "edge"))
                value = (
                    p["radius"]
                    if name == "fillet"
                    else (p["length"] if name == "chamfer" else -p["thickness"])
                )
                steps.append(
                    Refine(
                        op=name,
                        id=fid,
                        body=body,
                        after=next(s.id for s in reversed(steps) if s.body == body),
                        value=value,
                        supports=picks,
                    )
                )
            else:
                raise Reject("unsupported_cadquery_operation", name)
            level += 1
            try:
                result = original(self, *args, **kw)
            finally:
                level -= 1
            previous = result.val()
            created.append((previous, body))
            return result

        modified.append((name, original))
        setattr(cq.Workplane, name, record)

    namespace = {"show_object": lambda *a, **k: None}
    try:

        def watch_array(name):
            original = getattr(cq.Workplane, name)

            def observed(self, *args, **kwargs):
                b = inspect.signature(original).bind(self, *args, **kwargs)
                b.apply_defaults()
                result = original(self, *args, **kwargs)
                arrays[id(result)] = (name, b.arguments)
                return result

            modified.append((name, original))
            setattr(cq.Workplane, name, observed)

        for name in ("polarArray", "rarray"):
            watch_array(name)
        for name in SOLID:
            install(name)
        exec(compile(tree, "input.py", "exec"), namespace)
        result = namespace[result_name]
        shape = result.val() if isinstance(result, cq.Workplane) else result
        require(
            previous is not None
            and shape.isSame(previous)
            and len({body for _, body in created} - consumed) == 1,
            "untraced_result",
        )
        return Plan(kind="parametric_part", steps=steps), result
    finally:
        for name, original in modified:
            setattr(cq.Workplane, name, original)


def container_main(stage):
    import contextlib
    import os
    import sys
    import cadquery as cq

    source = Path("/input/program.py")
    name = Path("/input/result-name").read_text()
    code = source.read_text()
    with open(os.devnull, "w") as discard, contextlib.redirect_stdout(discard):
        if stage == "reference":
            namespace = {"show_object": lambda *a, **k: None}
            exec(compile(code, "input.py", "exec"), namespace)
            step = Path("/work/replay.step")
            cq.exporters.export(namespace[name], str(step))
        else:
            plan, _ = traced(code, name)
    if stage == "reference":
        with step.open("rb") as stream:
            shutil.copyfileobj(stream, sys.stdout.buffer)
    else:
        sys.stdout.buffer.write(canonical(plan.model_dump(mode="json")))


def isolated(input_root, image, stage, output):
    from threading import Thread
    from uuid import uuid4

    name = "cadfarm-" + uuid4().hex
    args = [
        "docker",
        "run",
        "--name",
        name,
        "--pull=never",
        "--rm",
        "--network",
        "none",
        "--read-only",
        "--user",
        "65534:65534",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--memory",
        "3g",
        "--cpus",
        "2",
        "--pids-limit",
        "128",
        "--log-driver",
        "none",
        "--ulimit",
        "fsize=268435456:268435456",
        "--tmpfs",
        "/work:rw,noexec,size=256m",
        "--tmpfs",
        "/tmp:rw,noexec,size=256m",
        "--mount",
        f"type=bind,src={input_root},dst=/input,readonly",
        image,
        "python",
        "-m",
        "farm.cadquery_trace",
        "--inside",
        stage,
    ]
    error = []

    def copy_bounded(stream, dest, limit):
        try:
            with dest.open("xb") as f:
                while chunk := stream.read(65536):
                    if f.tell() + len(chunk) > limit:
                        error.append("container output limit")
                        proc.kill()
                        return
                    f.write(chunk)
        finally:
            stream.close()

    proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    stderr = output.with_suffix(".stderr")
    readers = [
        Thread(target=copy_bounded, args=(proc.stdout, output, 256 * 1024**2)),
        Thread(target=copy_bounded, args=(proc.stderr, stderr, 1024**2)),
    ]
    for thread in readers:
        thread.start()
    try:
        status = proc.wait(timeout=180)
    finally:
        if proc.poll() is None:
            proc.kill()
        subprocess.run(
            ["docker", "rm", "-f", name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=20,
        )
        proc.wait(timeout=10)
        for thread in readers:
            thread.join(10)
    require(
        not error and status == 0,
        "cadquery_" + stage + "_failed",
        stderr.read_bytes()[-1400:].decode(errors="replace"),
    )


def prepare(source, reference, out, result_name, image):
    from .geometry import compare

    require(not out.exists(), "output_exists", out)
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        inputs = root / "inputs"
        inputs.mkdir(mode=0o755)
        shutil.copyfile(source, inputs / "program.py")
        (inputs / "program.py").chmod(0o644)
        (inputs / "result-name").write_text(result_name)
        (inputs / "result-name").chmod(0o644)
        replay = root / "actual.step"
        isolated(inputs, image, "reference", replay)
        comparison = compare(reference, replay)
        require(comparison["passed"], "cadquery_reference_mismatch", comparison)
        trace = root / "trace.json"
        isolated(inputs, image, "trace", trace)
        plan = Plan.model_validate(load(trace))
        write_json(
            out,
            dict(
                kind="cadquery_trace",
                source_sha256=file_hash(source),
                author_step_sha256=file_hash(reference),
                replay_check=comparison,
                plan=plan.model_dump(mode="json"),
            ),
        )


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--inside", choices=("reference", "trace"))
    for key in ("source", "reference", "out"):
        p.add_argument("--" + key, type=Path)
    p.add_argument("--result", default="result")
    p.add_argument("--image", default="cadfarm-cq:1")
    a = p.parse_args()
    if a.inside:
        container_main(a.inside)
    else:
        prepare(a.source, a.reference, a.out, a.result, a.image)
