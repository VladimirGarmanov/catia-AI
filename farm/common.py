import hashlib
import json
import os
import re
from pathlib import Path

FILES = (
    "part.CATPart",
    "drawing.CATDrawing",
    "drawing.pdf",
    "drawing.png",
    "plan.json",
    "check.json",
    "meta.json",
)


class Reject(ValueError):
    def __init__(self, reason, detail=""):
        self.reason = reason
        self.detail = str(detail)
        super().__init__(f"{reason}: {detail}")


def require(condition, reason, detail=""):
    if not condition:
        raise Reject(reason, detail)


def identifier(value):
    require(
        isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", value),
        "invalid_identifier",
        value,
    )
    require(
        value.upper()
        not in {
            "CON",
            "PRN",
            "AUX",
            "NUL",
            *(f"{p}{i}" for p in ("COM", "LPT") for i in range(10)),
        },
        "invalid_identifier",
        value,
    )
    return value


def canonical(obj):
    return json.dumps(
        obj, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    ).encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def file_hash(path):
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def write_json(path, obj):
    import tempfile

    path = Path(path)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        temp.write(canonical(obj))
        temp.flush()
        os.fsync(temp.fileno())
    os.replace(temp.name, path)


def load(path):
    return json.loads(Path(path).read_bytes())


def sync_dir(path):
    if os.name == "posix":
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
