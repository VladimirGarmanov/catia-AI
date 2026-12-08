"""Extract author FeatureScript messages from CADFS JSON arrays without loading the corpus."""

import argparse
import heapq
import json
from pathlib import Path
from .common import canonical, digest, identifier, require, write_json


def array_items(path):
    decoder = json.JSONDecoder()
    with path.open(encoding="utf-8-sig") as stream:
        buffer = ""
        eof = False

        def fill():
            nonlocal buffer, eof
            chunk = stream.read(65536)
            buffer += chunk
            eof = not chunk

        def token():
            nonlocal buffer
            while not buffer.strip() and not eof:
                fill()
            buffer = buffer.lstrip()
            return buffer[:1]

        require(token() == "[", "expected_cadfs_array")
        buffer = buffer[1:]
        if token() != "]":
            while True:
                while True:
                    try:
                        row, end = decoder.raw_decode(buffer)
                        break
                    except json.JSONDecodeError:
                        require(not eof and len(buffer) < 32 * 1024**2, "invalid_cadfs_record")
                        fill()
                yield row
                buffer = buffer[end:]
                if token() == "]":
                    break
                require(token() == ",", "invalid_cadfs_array")
                buffer = buffer[1:]
                token()
        buffer = buffer[1:]
        require(not token(), "trailing_cadfs_data")


def export(source, refs, out, license, split, count, seed):
    require(not out.exists() and not out.resolve().is_relative_to(refs.resolve()), "invalid_output")
    candidates = []
    total = 0
    if count:
        for index, row in enumerate(array_items(source)):
            total += 1
            rank = int(digest(canonical([seed, "cadfs", str(row["cad_file_id"])])), 16)
            candidate = (-rank, index)
            if len(candidates) < count:
                heapq.heappush(candidates, candidate)
            elif candidate > candidates[0]:
                heapq.heapreplace(candidates, candidate)
    indices = {i for _, i in candidates} if count else None
    reference_index = {}
    for path in refs.rglob("*"):
        if path.is_file() and path.suffix.lower() in (".stp", ".step"):
            reference_index.setdefault(path.stem, []).append(path.resolve())
    out.mkdir(parents=True)
    with (out / "records.jsonl").open("x", encoding="utf8") as manifest:
        for i, row in enumerate(array_items(source)):
            if indices is not None and i not in indices:
                continue
            if indices is None:
                total += 1
            key = identifier(str(row["cad_file_id"]))
            item = out / (key + ".fs")
            meta = dict(
                dataset="cadfs",
                id=key,
                source=item.name,
                license=license,
                split=split,
                original_shard=str(source.resolve()),
                original_row=i,
            )
            messages = [
                m["content"] for m in row.get("messages", []) if m.get("role") == "assistant"
            ]
            if len(messages) == 1 and isinstance(messages[0], str):
                with item.open("x", encoding="utf8") as f:
                    f.write(messages[0])
            else:
                meta["preprocess_error"] = "cadfs_history_missing"
            matches = reference_index.get(key, [])
            if len(matches) == 1:
                meta["reference"] = str(matches[0])
            elif matches:
                meta["reference_error"] = "reference_ambiguous"
            manifest.write(json.dumps(meta, ensure_ascii=False) + "\n")
    write_json(out / "population.json", {"cadfs": total})


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    for arg in ("source", "refs", "out"):
        cli.add_argument(arg, type=Path)
    cli.add_argument("--license", required=True)
    cli.add_argument("--split", required=True)
    cli.add_argument("--count", type=int, default=100)
    cli.add_argument("--seed", default="cadfarm-v1")
    args = cli.parse_args()
    require(args.count >= 0, "invalid_count")
    export(args.source, args.refs, args.out, args.license, args.split, args.count, args.seed)
