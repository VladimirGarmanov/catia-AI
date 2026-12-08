"""Local Windows acceptance test, no coordinator or farm credentials required."""

import argparse
import multiprocessing as mp
import time
from pathlib import Path
from .common import file_hash, load, require, write_json
from .plan import cube
from .runner import runner
from .session import Session


def main():
    p = argparse.ArgumentParser()
    p.add_argument("output", type=Path)
    p.add_argument("--config", type=Path)
    a = p.parse_args()
    cfg = load(a.config) if a.config else {}
    folder = a.output.resolve()
    folder.mkdir(parents=True, exist_ok=False)
    import cadquery as cq

    step = folder / "reference.step"
    cq.exporters.export(
        cq.Workplane("XY").box(10, 10, 10, centered=(False, False, False)), str(step)
    )
    write_json(folder / "plan.json", cube().model_dump(mode="json"))
    cfg.setdefault("tolerances", {"samples": 64})
    j = dict(
        item="cube",
        dataset="smoke",
        source="analytic cube 10 mm",
        license="fixture",
        split="test_only",
        ref_hash=file_hash(step),
        input_hash=file_hash(folder / "plan.json"),
        worker="local-smoke",
    )
    start = time.monotonic()
    cad = Session(cfg)
    child_proc = None
    try:
        parent, child = mp.Pipe()
        child_proc = mp.Process(target=runner, args=(child, cad.nonce, cfg), daemon=True)
        child_proc.start()
        child.close()
        require(parent.poll(cfg.get("startup_seconds", 100) + 10), "catia_start_timeout")
        ready = parent.recv()
        require(ready.get("ready"), "catia_unavailable", ready)
        parent.send((j, str(folder)))
        require(parent.poll(cfg.get("timeout_seconds", 120)), "smoke_timeout", cad.dialogs())
        result = parent.recv()
        require(result.get("ok"), "smoke_failed", result)
        check = load(folder / "check.json")
        require(
            abs(check["geometry"]["actual"]["volume_mm3"] - 1000) < 1e-3, "cube_volume_mismatch"
        )
        print(
            f"PASS: cube 10 mm, four views, relocation, {time.monotonic() - start:.1f}s, {folder}"
        )
    finally:
        cad.close()
        if child_proc:
            child_proc.terminate()
            child_proc.join(5)


if __name__ == "__main__":
    main()
