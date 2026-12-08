"""Operator CLI. Import records from read-only sources and export verified packages."""

import argparse
import heapq
import itertools
import json
import os
import tarfile
import tempfile
from collections import defaultdict
from pathlib import Path

from . import queue, storage
from .adapters import parse
from .common import (
    FILES,
    Reject,
    canonical,
    digest,
    file_hash,
    identifier,
    load,
    require,
    write_json,
)


def manifest(root, dataset, out, license, split, refs, suffix, options):
    root = root.resolve()
    require(
        not out.resolve().is_relative_to(root)
        and (not refs or not out.resolve().is_relative_to(refs.resolve())),
        "output_inside_source",
    )
    index = defaultdict(list)
    if refs:
        for p in refs.rglob("*"):
            if p.suffix.lower() in (".step", ".stp"):
                index[p.stem].append(p.resolve())
    with out.open("x", encoding="utf8") as f:
        for p in sorted(root.rglob("*")):
            if not p.is_file() or p.suffix.lower() not in suffix:
                continue
            match = index.get(p.stem, [])
            rel = p.relative_to(root).as_posix()
            key = p.stem
            try:
                identifier(key)
            except Reject:
                key = digest(rel.encode())
            record = dict(
                dataset=dataset,
                id=key,
                source=str(p.resolve()),
                license=license,
                split=split,
                options=options,
            )
            if dataset in ("abc", "nist"):
                record["reference"] = str(p.resolve())
            elif len(match) == 1:
                record["reference"] = str(match[0])
            elif len(match) > 1:
                record["reference_error"] = "reference_ambiguous"
            f.write(json.dumps(record, ensure_ascii=False) + "\n")


def records(path):
    with path.open(encoding="utf8") as f:
        for line in f:
            if not line.strip():
                continue
            row = json.loads(line)
            for field in ("source", "reference", "original_source"):
                if row.get(field):
                    row[field] = str((path.parent / row[field]).resolve())
            yield row


def sampled(rows, n, seed, totals=None):
    groups = defaultdict(list)
    for r in rows:
        key = (r["dataset"], r["id"])
        if totals is not None:
            totals[key[0]] += 1
        rank = int(digest(canonical([seed, *key])), 16)
        entry = (-rank, key[1], canonical(r))
        heap = groups[key[0]]
        if len(heap) < n:
            heapq.heappush(heap, entry)
        elif entry > heap[0]:
            heapq.heapreplace(heap, entry)
    return (
        json.loads(row) for k in sorted(groups) for _, _, row in sorted(groups[k], reverse=True)
    )


def ingest(r, pilot=None):
    dataset = identifier(r["dataset"])
    item = identifier(r["id"])
    src = Path(r["source"])
    ref = Path(r["reference"]) if r.get("reference") else None
    status, reason, detail = "pending", None, None
    plan_sha = ref_sha = geom = kind = None
    reference_origin = "supplied_step"
    source_sha = ""
    original = Path(r["original_source"]) if r.get("original_source") else src
    split = "test_only" if dataset == "nist" else r["split"]
    require(split in ("train", "validation", "test", "test_only"), "unknown_split")
    try:
        source_sha = file_hash(original) if original.is_file() else ""
        if r.get("preprocess_error"):
            raise Reject(r["preprocess_error"], r.get("preprocess_detail", ""))
        if dataset == "sldprtnet" and src.suffix.lower() != ".json":
            raise Reject("no_json_history")
        require(source_sha, "source_missing", src)
        if ref and ref.is_file():
            ref_sha = storage.put_blob(ref)
        elif (
            dataset == "deepcad"
            and r.get("options", {}).get("reference_mode") == "independent_replay"
        ):
            require(r["options"].get("mm_per_unit", 0) > 0, "source_unit_missing")
            reference_origin = "independent_deepcad_replay"
            ref_sha = storage.replay_oracle(src, source_sha, r["options"])
        else:
            raise Reject(r.get("reference_error", "reference_missing"))
        geom = storage.step_identity(storage.blob_path(ref_sha))
        initial = file_hash(src)
        if dataset == "zero" and original != src:
            require(load(src).get("source_sha256") == source_sha, "trace_source_mismatch")
        plan = parse(dataset, src, ref_sha, r.get("options", {}))
        kind = plan.kind
        with tempfile.TemporaryDirectory() as temp:
            p = Path(temp) / "plan.json"
            write_json(p, plan.model_dump(mode="json"))
            plan_sha = storage.put_blob(p)
        require(file_hash(src) == initial and file_hash(original) == source_sha, "source_changed")
    except (Reject, KeyError, IndexError, TypeError, ValueError, OSError) as exc:
        status = (
            "skipped" if isinstance(exc, Reject) and exc.reason == "no_json_history" else "failed"
        )
        reason = exc.reason if isinstance(exc, Reject) else "source_decode_error"
        detail = str(exc)[:4000]
    with queue.db() as c:
        # Dataset indexing may be concurrent. Serialise the short dedup/insert decision.
        c.execute("SELECT pg_advisory_xact_lock(768495310)")
        exists = c.execute(
            "SELECT * FROM jobs WHERE dataset=%s AND item=%s", (dataset, item)
        ).fetchone()
        if exists:
            require(
                (
                    exists["input_hash"],
                    exists["ref_hash"],
                    exists["plan_hash"],
                    exists["split"],
                    exists["license"],
                )
                == (source_sha, ref_sha, plan_sha, split, r["license"]),
                "input_revision_conflict",
                f"{dataset}/{item}",
            )
            if pilot:
                c.execute(
                    "INSERT INTO pilot_members VALUES(%s,%s) ON CONFLICT DO NOTHING",
                    (pilot, exists["id"]),
                )
            return
        parent = None
        if plan_sha:
            duplicate = c.execute(
                """SELECT id FROM jobs WHERE canonical_id IS NULL
                AND part_kind=%s AND (plan_hash=%s OR geometry_hash=%s) AND status IN ('pending','leased','done','failed') ORDER BY id LIMIT 1""",
                (kind, plan_sha, geom),
            ).fetchone()
            if duplicate:
                parent, status, reason = duplicate["id"], "skipped", "exact_duplicate"
        row = c.execute(
            """INSERT INTO jobs(dataset,item,source,license,split,input_hash,ref_hash,plan_hash,status,
                  reason,detail,canonical_id,pilot,geometry_hash,part_kind,reference_origin,source_provenance) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
            (
                dataset,
                item,
                str(src),
                r["license"],
                split,
                source_sha,
                ref_sha,
                plan_sha,
                status,
                reason,
                detail,
                parent,
                pilot,
                geom,
                kind,
                reference_origin,
                queue.Jsonb(
                    {
                        k: r[k]
                        for k in (
                            "original_source",
                            "original_shard",
                            "original_row",
                            "source_release",
                            "options",
                        )
                        if k in r
                    }
                ),
            ),
        ).fetchone()
        if pilot:
            c.execute(
                "INSERT INTO pilot_members VALUES(%s,%s) ON CONFLICT DO NOTHING", (pilot, row["id"])
            )


def report(pilot, hosts):
    with queue.db() as c:
        rows = c.execute(
            """SELECT dataset,status,reason,count(*) n,avg(seconds) mean_seconds,
                percentile_cont(.5) WITHIN GROUP (ORDER BY seconds) p50,
                percentile_cont(.95) WITHIN GROUP (ORDER BY seconds) p95
                FROM jobs WHERE id IN (SELECT job FROM pilot_members WHERE pilot=%s) GROUP BY dataset,status,reason ORDER BY dataset,n DESC""",
            (pilot,),
        ).fetchall()
        pops = {
            r["dataset"]: r["total"]
            for r in c.execute("SELECT * FROM pilot_population WHERE pilot=%s", (pilot,))
        }
        attempt_times = {
            r["dataset"]: float(r["elapsed"])
            for r in c.execute(
                """
            WITH spans AS (SELECT j.dataset,e.job,e.epoch, min(e.ts) FILTER(WHERE e.code='started') t0,
                max(e.ts) FILTER (WHERE e.code<>'started') t1 FROM events e JOIN jobs j ON e.job=j.id
                JOIN pilot_members p ON p.job=e.job AND p.pilot=%s GROUP BY j.dataset,e.job,e.epoch)
            SELECT dataset,sum(extract(epoch FROM t1-t0)) AS elapsed FROM spans WHERE t1>=t0 GROUP BY dataset
            """,
                (pilot,),
            )
        }
        timings = c.execute(
            """SELECT worker,count(*) FILTER(WHERE status='done') completed,
             extract(epoch FROM max(finished)-min(started)) span_seconds
             FROM jobs WHERE id IN (SELECT job FROM pilot_members WHERE pilot=%s) AND started IS NOT NULL
             GROUP BY worker""",
            (pilot,),
        ).fetchall()
    datasets = {}
    for r in rows:
        d = datasets.setdefault(r["dataset"], {"total": 0, "failed": 0, "done": 0, "rows": []})
        d["total"] += r["n"]
        if r["status"] in ("failed", "done"):
            d[r["status"]] += r["n"]
        d["rows"].append(r)
    for name, d in datasets.items():
        d["failed_percent"] = 100 * d["failed"] / d["total"]
        elapsed = attempt_times.get(name, 0)
        d["measured_slot_seconds"] = elapsed
        d["parts_per_active_slot_hour"] = 3600 * d["done"] / elapsed if elapsed else None
        d["estimated_hours_per_100k_inputs"] = (
            100000 * elapsed / d["total"] / hosts / 3600 if elapsed else None
        )
        d["population"] = pops.get(name)
        d["estimated_full_hours"] = None
        if (
            elapsed
            and pops.get(name)
            and all(r["status"] not in ("leased", "pending") for r in d["rows"])
        ):
            d["estimated_full_hours"] = elapsed / d["total"] * pops[name] / hosts / 3600
    for worker in timings:
        t = worker["span_seconds"]
        worker["accepted_per_wall_hour"] = (
            float(3600 * worker["completed"] / t) if t and t > 0 else None
        )
    return {
        "worker_wall_rates": timings,
        "pilot": pilot,
        "hosts": hosts,
        "datasets": datasets,
        "basis": "sum of observed attempt spans, including retries; assumes equal independent slots",
    }


def write_shard(batch, folder):
    from io import BytesIO

    folder.mkdir(parents=True, exist_ok=True)
    entries = []
    with tempfile.NamedTemporaryFile(dir=folder, suffix=".partial", delete=False) as tmp:
        path = Path(tmp.name)
    try:
        with tarfile.open(path, "w", format=tarfile.PAX_FORMAT) as tar:
            for r in batch:
                base = storage.ROOT / "output" / r["dataset"] / r["item"]
                entry = {
                    k: r[k]
                    for k in (
                        "dataset",
                        "item",
                        "input_hash",
                        "plan_hash",
                        "ref_hash",
                        "license",
                        "result_hash",
                        "split",
                    )
                }
                entry["train_eligible"] = r["partition"] == "train"
                entry["partition"] = r["partition"]
                entry["files"] = r["publication"]["hashes"]
                entries.append(entry)
                for name in FILES:
                    file = base / name
                    require(file_hash(file) == entry["files"][name], "corrupt_export", file)
                    info = tarfile.TarInfo(f"{r['dataset']}/{r['item']}/{name}")
                    info.size = file.stat().st_size
                    with file.open("rb") as f:
                        tar.addfile(info, f)
            data = canonical(entries)
            info = tarfile.TarInfo("index.json")
            info.size = len(data)
            tar.addfile(info, BytesIO(data))
        sha = file_hash(path)
        os.replace(path, folder / (sha + ".tar"))
    finally:
        path.unlink(missing_ok=True)


def archive(dest, limit):
    """Publish immutable, physically separate splits from one database snapshot."""
    import shutil

    require(limit > 0, "invalid_shard_size")
    dest = dest.resolve()
    require(not dest.exists(), "snapshot_exists", dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(dir=dest.parent))
    try:
        with queue.db() as c:
            c.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            # Propagate holdout across transitive exact-plan/STEP duplicates of any kind.
            c.execute("""CREATE TEMP TABLE fingerprints ON COMMIT DROP AS
                SELECT j.id,k FROM jobs j CROSS JOIN LATERAL unnest(ARRAY[
                    'p'||plan_hash,'g'||geometry_hash,'r'||ref_hash]) k WHERE k IS NOT NULL""")
            c.execute("CREATE INDEX ON fingerprints(k)")
            c.execute("CREATE INDEX ON fingerprints(id)")
            c.execute("ANALYZE fingerprints")
            c.execute("""CREATE TEMP TABLE protected ON COMMIT DROP AS WITH RECURSIVE held(k) AS (
                SELECT k FROM fingerprints f JOIN jobs j USING(id) WHERE j.split IN ('test_only','test','validation')
                UNION SELECT b.k FROM held h JOIN fingerprints a ON a.k=h.k JOIN fingerprints b ON b.id=a.id
                ) SELECT DISTINCT id FROM fingerprints JOIN held USING(k)""")
            c.execute("CREATE INDEX ON protected(id)")
            with c.cursor(name="completed_export") as cur:
                cur.execute("""SELECT j.*, CASE WHEN j.split<>'train' THEN j.split
                    WHEN p.id IS NOT NULL THEN 'holdout_matches'
                    WHEN j.part_kind='reference_solid' THEN 'reference' ELSE 'train' END AS partition
                    FROM jobs j LEFT JOIN protected p ON j.id=p.id WHERE status='done' ORDER BY partition,j.id""")
                for partition, records_in_partition in itertools.groupby(
                    cur, key=lambda row: row["partition"]
                ):
                    while batch := list(itertools.islice(records_in_partition, limit)):
                        write_shard(batch, stage / partition)
        shards = {}
        for partition_dir in sorted(stage.iterdir()):
            shards[partition_dir.name] = [
                {"sha256": p.stem, "bytes": p.stat().st_size}
                for p in sorted(partition_dir.glob("*.tar"))
            ]
        write_json(stage / "snapshot.json", {"format": 1, "partitions": shards})
        stage.rename(dest)
    finally:
        if stage.exists():
            shutil.rmtree(stage)


def main():
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("manifest")
    for name in ("root", "dataset", "out", "license", "split"):
        m.add_argument(name)
    m.add_argument("--refs", type=Path)
    m.add_argument("--suffix", nargs="+", required=True)
    m.add_argument("--options", type=json.loads, default={})
    i = sub.add_parser("ingest")
    i.add_argument("manifest", type=Path)
    i.add_argument("--pilot")
    i.add_argument("--count", type=int, default=100)
    i.add_argument("--seed", default="cadfarm-v1")
    i.add_argument(
        "--population",
        type=Path,
        help="JSON mapping of dataset to full row count for preselected inputs",
    )
    r = sub.add_parser("report")
    r.add_argument("pilot")
    r.add_argument("--hosts", type=int, default=20)
    a = sub.add_parser("archive")
    a.add_argument("dest", type=Path)
    a.add_argument("--per-shard", type=int, default=200)
    sub.add_parser("init")
    args = p.parse_args()
    if args.cmd == "manifest":
        return manifest(
            Path(args.root),
            args.dataset,
            Path(args.out),
            args.license,
            args.split,
            args.refs,
            args.suffix,
            args.options,
        )
    queue.init()
    if args.cmd == "ingest":
        require(not args.pilot or args.count > 0, "invalid_pilot_count")
        rows = records(args.manifest)
        if args.pilot:
            counts = defaultdict(int)
            rows = sampled(rows, args.count, args.seed, counts)
            if args.population:
                known = load(args.population)
                require(
                    set(known) == set(counts)
                    and all(isinstance(known[k], int) and known[k] >= counts[k] for k in counts),
                    "invalid_population",
                )
                counts = known
            with queue.db() as c:
                for k, n in counts.items():
                    c.execute(
                        "INSERT INTO pilot_population VALUES(%s,%s,%s) ON CONFLICT(pilot,dataset) DO UPDATE SET total=excluded.total",
                        (args.pilot, k, n),
                    )
        for row in rows:
            ingest(row, args.pilot)
    if args.cmd == "report":
        require(args.hosts > 0, "invalid_host_count")
        print(json.dumps(report(args.pilot, args.hosts), indent=2, default=str))
    if args.cmd == "archive":
        archive(args.dest, args.per_shard)


if __name__ == "__main__":
    main()
