"""Prepare one analytic acceptance record for a connected Windows worker."""

import argparse
import json
from pathlib import Path

import cadquery as cq
from .common import write_json
from .plan import cube


def prepare(output):
    output.mkdir(parents=True, exist_ok=False)
    write_json(output / "cube.json", cube().model_dump(mode="json"))
    shape = cq.Workplane("XY").box(10, 10, 10, centered=(False, False, False))
    cq.exporters.export(shape, str(output / "cube.step"))
    record = dict(
        dataset="plan",
        id="acceptance_cube",
        license="synthetic acceptance fixture",
        split="test_only",
        source="cube.json",
        reference="cube.step",
    )
    (output / "records.jsonl").write_text(json.dumps(record) + "\n", encoding="utf8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    prepare(parser.parse_args().output)
