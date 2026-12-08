"""Only the coordinator publishes directories. A committed intent survives process death."""

import os
import shutil
import tempfile
import zipfile
from pathlib import Path

from psycopg.types.json import Jsonb

from . import queue
from .common import FILES, canonical, digest, file_hash, identifier, load, require, sync_dir

ROOT = Path(os.getenv("FARM_DATA", "farm-data")).resolve()
LIMIT = int(os.getenv("MAX_BUNDLE_BYTES", str(1024**3)))


def blob_path(sha):
    import re

    require(re.fullmatch("[a-f0-9]{64}", sha), "invalid_hash")
    return ROOT / "blobs" / sha[:2] / sha


def step_identity(path):
    """Exact DATA section of a conventional single-section STEP exchange file.
    Ignore header timestamps only. Fall back to byte identity for other envelopes.
    """
    import hashlib

    h = hashlib.sha256()
    with open(path, "rb") as f:
        head = f.read(65536)
        import re

        match = re.search(rb"(?im)^ENDSEC;[ \t\r]*\nDATA;[ \t\r]*\n", head)
        if not match or not head.lstrip().startswith(b"ISO-10303-21;"):
            return file_hash(path)
        f.seek(match.end())
        while chunk := f.read(1024**2):
            h.update(chunk)
    return h.hexdigest()


def put_blob(path):
    sha = file_hash(path)
    target = blob_path(sha)
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists():
        with (
            tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as tmp,
            open(path, "rb") as src,
        ):
            shutil.copyfileobj(src, tmp)
            tmp.flush()
            os.fsync(tmp.fileno())
        try:
            require(file_hash(tmp.name) == sha, "source_changed")
            os.replace(tmp.name, target)
            sync_dir(target.parent)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
    return sha


def prepare(archive, row):
    stage = ROOT / "staging"
    stage.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(dir=stage))
    try:
        with zipfile.ZipFile(archive) as z:
            infos = z.infolist()
            require(sorted(i.filename for i in infos) == sorted(FILES), "incomplete_bundle")
            require(sum(i.file_size for i in infos) <= LIMIT, "oversize")
            for i in infos:
                require(i.file_size > 0, "empty_file", i.filename)
                with z.open(i) as src, (tmp / i.filename).open("xb") as dest:
                    shutil.copyfileobj(src, dest)
                    dest.flush()
                    os.fsync(dest.fileno())
        sums = {f: file_hash(tmp / f) for f in FILES}
        require(sums["plan.json"] == row["plan_hash"], "wrong_plan")
        check, meta = load(tmp / "check.json"), load(tmp / "meta.json")
        require(
            check["passed"] is True
            and check["reference_sha256"] == row["ref_hash"]
            and check["geometry"]["passed"] is True
            and check["drawing"]["passed"] is True
            and check["tree"]["passed"] is True,
            "check_failed",
        )
        require(
            meta["input_sha256"] == row["input_hash"]
            and meta["id"] == row["item"]
            and meta["dataset"] == row["dataset"]
            and meta["worker"] == row["worker"],
            "wrong_input",
        )
        if row.get("native_contract"):
            require(
                meta.get("build_contract") == row["native_contract"], "campaign_profile_mismatch"
            )
        sync_dir(tmp)
        sync_dir(stage)
        return {"stage": tmp.name, "hashes": sums}
    except BaseException:
        shutil.rmtree(tmp)
        raise


def publish(job):
    with queue.db() as c:
        r = c.execute("SELECT * FROM jobs WHERE id=%s FOR UPDATE", (job,)).fetchone()
        if not r or not r["publication"] or r["status"] == "done":
            return
        p = r["publication"]
        stage = ROOT / "staging" / p["stage"]
        dest = ROOT / "output" / identifier(r["dataset"]) / identifier(r["item"])
        dest.parent.mkdir(parents=True, exist_ok=True)
        location = dest if dest.exists() else stage
        require(
            all(file_hash(location / f) == h for f, h in p["hashes"].items()), "publication_corrupt"
        )
        if location == stage:
            stage.rename(dest)
        sync_dir(dest.parent)
        sync_dir(dest.parent.parent)
        c.execute(
            """UPDATE jobs SET status='done',finished=now(),seconds=extract(epoch FROM now()-started),
            reason=NULL,detail=NULL,deadline=NULL,result_hash=%s WHERE id=%s""",
            (digest(canonical(p["hashes"])), job),
        )
        queue.event(c, r, "done")


def commit(job, worker, token, epoch, archive, expected):
    require(file_hash(archive) == expected, "upload_hash_mismatch")
    with queue.db() as c:
        row = c.execute("SELECT * FROM jobs WHERE id=%s", (job,)).fetchone()
        require(
            row and str(row["slot"]) == token and row["worker"] == worker and row["epoch"] == epoch,
            "lease_lost",
        )
        if row["publication"]:
            require(row["publication"]["upload"] == expected, "conflicting_result")
            publish(job)
            return
        expected_contract = c.execute("SELECT native_contract FROM settings WHERE id=1").fetchone()[
            "native_contract"
        ]
        row["native_contract"] = expected_contract
        queue.fence(c, job, worker, token, epoch)
        require(row["started"] is not None, "not_started")
    p = prepare(archive, row)
    p["upload"] = expected
    # A concurrent request may win here. Only this attempt's unreferenced staging directory is disposable.
    duplicate = False
    try:
        with queue.db() as c:
            current = c.execute("SELECT * FROM jobs WHERE id=%s FOR UPDATE", (job,)).fetchone()
            require(
                current
                and current["epoch"] == epoch
                and str(current["slot"]) == token
                and current["worker"] == worker,
                "lease_lost",
            )
            if current["publication"]:
                require(current["publication"]["upload"] == expected, "conflicting_result")
                duplicate = True
            else:
                queue.fence(c, job, worker, token, epoch)
                c.execute("UPDATE jobs SET publication=%s WHERE id=%s", (Jsonb(p), job))
    except ValueError:
        shutil.rmtree(ROOT / "staging" / p["stage"])
        raise
    if duplicate:
        shutil.rmtree(ROOT / "staging" / p["stage"])
    publish(job)


def replay_oracle(source, source_sha, options):
    from . import VERSION
    from .reference import deepcad_reference

    key = digest(canonical(["deepcad", VERSION, source_sha, options]))
    target = ROOT / "oracles" / key[:2] / key
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists():
        with tempfile.TemporaryDirectory(dir=target.parent) as d:
            output = Path(d) / "oracle.step"
            deepcad_reference(load(source), output, options["mm_per_unit"])
            sha = put_blob(output)
            pointer = Path(d) / "pointer"
            with pointer.open("x") as f:
                f.write(sha)
                f.flush()
                os.fsync(f.fileno())
            try:
                os.link(pointer, target)
            except FileExistsError:
                pass
            sync_dir(target.parent)
    sha = target.read_text()
    require(blob_path(sha).is_file(), "oracle_blob_missing")
    return sha
