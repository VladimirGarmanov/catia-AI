"""Stream selected columns only. Sample row IDs before materialising geometry or invoking Docker."""

import argparse
import heapq
import json
from pathlib import Path

from .cadquery_trace import prepare
from .common import canonical, digest, identifier, require, write_json


def rows(files, columns, selected_positions=None):
    import pyarrow.parquet as pq

    for path in files:
        offset = 0
        reader = pq.ParquetFile(path)
        positions = selected_positions.get(path, set()) if selected_positions is not None else None
        if positions == set():
            continue
        for group in range(reader.num_row_groups):
            count = reader.metadata.row_group(group).num_rows
            if positions is not None and not any(offset <= i < offset + count for i in positions):
                offset += count
                continue
            for batch in reader.iter_batches(columns=columns, row_groups=[group], batch_size=16):
                for i in range(batch.num_rows):
                    if positions is None or offset in positions:
                        yield (
                            path,
                            offset,
                            {k: v[i].as_py() for k, v in zip(batch.schema.names, batch.columns)},
                        )
                    offset += 1


def main():
    p = argparse.ArgumentParser()
    p.add_argument("dataset", choices=["zero", "futurecad"])
    p.add_argument("shards", type=Path)
    p.add_argument("output", type=Path)
    p.add_argument("--id-column")
    p.add_argument("--split", required=True)
    p.add_argument("--license", required=True)
    p.add_argument("--reference-root", type=Path)
    p.add_argument("--count", type=int, default=100)
    p.add_argument("--seed", default="cadfarm-v1")
    p.add_argument("--result-variable", default="result")
    p.add_argument("--image", default="cadfarm-cq:1")
    a = p.parse_args()
    require(
        a.count >= 0
        and not a.output.resolve().is_relative_to(a.shards.resolve())
        and (
            not a.reference_root
            or not a.output.resolve().is_relative_to(a.reference_root.resolve())
        ),
        "invalid_preparation_output",
    )
    key = a.id_column or ("uuid" if a.dataset == "zero" else "id")
    files = sorted(a.shards.rglob("*.parquet"))
    if not files:
        p.error("No parquet shards")
    import pyarrow.parquet as pq

    population = sum(pq.ParquetFile(path).metadata.num_rows for path in files)
    selected = None
    if a.count:
        candidates = (
            (digest(canonical([a.seed, a.dataset, str(r[key])])), path, offset)
            for path, offset, r in rows(files, [key])
        )
        selected = {}
        for _, path, offset in heapq.nsmallest(a.count, candidates):
            selected.setdefault(path, set()).add(offset)
    a.output.mkdir(parents=True, exist_ok=False)
    write_json(a.output / "population.json", {a.dataset: population})
    cols = ["cadquery_file", "step_file"] if a.dataset == "zero" else ["history"]
    with (a.output / "records.jsonl").open("x", encoding="utf8") as f:
        for path, offset, r in rows(files, [key, *cols], selected):
            item = identifier(str(r[key]))
            folder = a.output / item
            folder.mkdir()
            meta = dict(
                dataset=a.dataset,
                id=item,
                split=a.split,
                license=a.license,
                original_shard=str(path),
                original_row=offset,
            )
            if a.dataset == "zero":
                ref = folder / "author.step"
                ref.write_bytes(r["step_file"])
                src = folder / "program.py"
                src.write_bytes(
                    r["cadquery_file"]
                    if isinstance(r["cadquery_file"], bytes)
                    else r["cadquery_file"].encode()
                )
                out = folder / "trace.json"
                meta.update(
                    source=str(out.relative_to(a.output)),
                    reference=str(ref.relative_to(a.output)),
                    original_source=str(src.relative_to(a.output)),
                )
                try:
                    prepare(src, ref, out, a.result_variable, a.image)
                except Exception as exc:
                    meta.update(
                        source=str(src.relative_to(a.output)),
                        preprocess_error="cadquery_replay_failed",
                        preprocess_detail=str(exc)[:2000],
                    )
            else:
                src = folder / "history.json"
                write_json(src, json.loads(r["history"]))
                meta["source"] = str(src.relative_to(a.output))
                if a.reference_root:
                    import shutil

                    ref = a.reference_root / (item + ".step")
                    if ref.is_file():
                        target = folder / "author.step"
                        shutil.copyfile(ref, target)
                        meta["reference"] = str(target.relative_to(a.output))
            f.write(json.dumps(meta, ensure_ascii=False) + "\n")
            f.flush()


if __name__ == "__main__":
    main()
