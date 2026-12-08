"""Stable bootstrap. Check a signed release, switch only after a successful import."""

import base64
import hashlib
import io
import json
import logging
import os
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

root = Path(__file__).resolve().parent
cfg = json.loads((root / "worker.json").read_bytes())
logging.basicConfig(filename=root / "bootstrap.log", level=logging.INFO)
marker = root / "active"
active = int(marker.read_text()) if marker.exists() else 0
versions = root / "versions"
if cfg.get("update_public_key"):
    try:
        with httpx.Client(
            base_url=cfg["coordinator"],
            verify=cfg.get("ca_file") or True,
            timeout=30,
            headers={"X-Worker": cfg["name"], "Authorization": "Bearer " + cfg["key"]},
        ) as client:

            def fetch(name):
                response = client.get("/release-files/" + name)
                response.raise_for_status()
                return response.content

            data = fetch("manifest.json")
            Ed25519PublicKey.from_public_bytes(base64.b64decode(cfg["update_public_key"])).verify(
                fetch("manifest.sig"), data
            )
            manifest = json.loads(data)
            revision = manifest["revision"]
            if manifest["abi"] == 1 and isinstance(revision, int) and revision > active:
                package = fetch("worker.zip")
                if hashlib.sha256(package).hexdigest() != manifest["sha256"]:
                    raise ValueError("wrong release hash")
                with tempfile.TemporaryDirectory(dir=versions) as d:
                    temp = Path(d) / "code"
                    with zipfile.ZipFile(io.BytesIO(package)) as z:
                        for member in z.namelist():
                            path = Path(member)
                            if (
                                len(path.parts) != 2
                                or path.parts[0] != "farm"
                                or path.suffix != ".py"
                            ):
                                raise ValueError(member)
                        z.extractall(temp)
                    subprocess.run(
                        [
                            sys.executable,
                            "-c",
                            "from farm.worker import main; from farm.runner import run_part",
                        ],
                        cwd=temp,
                        check=True,
                        timeout=30,
                    )
                    if not (versions / str(revision)).exists():
                        temp.rename(versions / str(revision))
                    (root / "active.new").write_text(str(revision))
                    os.replace(root / "active.new", marker)
                    active = revision
    except Exception:
        logging.exception("Release check; starting installed version")
sys.exit(
    subprocess.call(
        [sys.executable, "-m", "farm.worker", str(root / "worker.json")], cwd=versions / str(active)
    )
)
