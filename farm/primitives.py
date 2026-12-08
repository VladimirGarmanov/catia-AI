from .plan import Extrude, Frame, sketch
from .native import cross


def box_steps(length, width, height, centered, frame, sid, fid):
    if isinstance(centered, bool):
        centered = (centered,) * 3
    x = -length / 2 if centered[0] else 0
    y = -width / 2 if centered[1] else 0
    normal = cross(frame.x, frame.y)
    if centered[2]:
        frame = Frame(
            origin=[p - n * height / 2 for p, n in zip(frame.origin, normal)], x=frame.x, y=frame.y
        )
    pts = [(x, y), (x + length, y), (x + length, y + width), (x, y + width)]
    loop = [dict(kind="line", start=a, end=b) for a, b in zip(pts, pts[1:] + pts[:1])]
    return [
        sketch(sid, "b1", frame, [loop]),
        Extrude(
            op="extrude", id=fid, body="b1", sketch=sid, combine="new", mode="one", first=height
        ),
    ]
