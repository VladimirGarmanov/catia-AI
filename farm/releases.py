"""Build an Ed25519-signed worker source release; the signing key stays offline."""

import argparse
import base64
import os
import zipfile
from pathlib import Path
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from .common import canonical, file_hash


def main():
    p = argparse.ArgumentParser()
    p.add_argument("action", choices=["keygen", "build"])
    p.add_argument("key", type=Path)
    p.add_argument("out", type=Path)
    p.add_argument("--revision", type=int)
    a = p.parse_args()
    if a.action == "keygen":
        key = Ed25519PrivateKey.generate()
        with os.fdopen(os.open(a.key, os.O_EXCL | os.O_CREAT | os.O_WRONLY, 0o600), "wb") as f:
            f.write(key.private_bytes_raw())
        with a.out.open("xb") as f:
            f.write(base64.b64encode(key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)))
        return
    if not a.revision or a.revision <= 0:
        p.error("--revision must be positive")
    key = Ed25519PrivateKey.from_private_bytes(a.key.read_bytes())
    a.out.mkdir(parents=True, exist_ok=False)
    root = Path(__file__).parent
    with zipfile.ZipFile(a.out / "worker.zip", "x", zipfile.ZIP_DEFLATED) as z:
        for src in sorted(root.glob("*.py")):
            z.write(src, "farm/" + src.name)
    data = canonical({"revision": a.revision, "sha256": file_hash(a.out / "worker.zip"), "abi": 1})
    (a.out / "manifest.json").write_bytes(data)
    (a.out / "manifest.sig").write_bytes(key.sign(data))


if __name__ == "__main__":
    main()
