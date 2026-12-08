"""Boss HTTP API. Plain HTTP on the private school network: machines identify by name only."""

import asyncio
import contextlib
import io
import json
import os
import shutil
import tempfile
import zipfile
from pathlib import Path
from uuid import UUID

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from starlette.concurrency import run_in_threadpool

from . import queue as q, storage
from .common import Reject, file_hash, identifier, require

# Fields a worker needs to build one part; everything else stays on the boss.
JOB_FIELDS = (
    "id",
    "epoch",
    "item",
    "dataset",
    "source",
    "license",
    "split",
    "input_hash",
    "plan_hash",
    "ref_hash",
    "worker",
    "reference_origin",
    "source_provenance",
)
MAX_PACK = 200


def worker(x_worker: str = Header()):
    return identifier(x_worker)


def settings():
    """Worker profile and campaign version, edited on the boss in farm-settings.json."""
    path = os.getenv("FARM_SETTINGS")
    data = json.loads(Path(path).read_text(encoding="utf8")) if path and Path(path).is_file() else {}
    return {
        "version": os.getenv("FARM_VERSION", "unpinned"),
        "repo": os.getenv("FARM_REPO", ""),
        "worker": data.get("worker", {}),
        "min_free_gb": data.get("min_free_gb", 20),
    }


def maintenance():
    with q.db() as c:
        q.reap(c)
        ids = c.execute(
            "SELECT id FROM jobs WHERE publication IS NOT NULL AND status='leased'"
        ).fetchall()
    for r in ids:
        try:
            storage.publish(r["id"])
        except Exception:
            import logging

            logging.exception("publication recovery for job %s", r["id"])


@contextlib.asynccontextmanager
async def lifespan(app):
    storage.ROOT.mkdir(parents=True, exist_ok=True)
    q.init()
    with q.db() as c:
        q.boot_grace(c)

    async def recover():
        import logging

        while True:
            try:
                await run_in_threadpool(maintenance)
            except Exception:
                logging.exception("publication recovery")
            await asyncio.sleep(15)

    task = asyncio.create_task(recover())
    yield
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None)


@app.exception_handler(Reject)
async def rejected(request, e):
    return JSONResponse({"reason": e.reason, "detail": e.detail}, status_code=409)


@app.get("/hello")
def hello():
    return {"farm": "catia"} | settings()


def disk_ok():
    free = shutil.disk_usage(storage.ROOT).free
    return free >= settings()["min_free_gb"] * 1024**3


@app.post("/available")
def available(body: dict, name=Depends(worker)):
    with q.db() as c:
        c.execute(
            """INSERT INTO workers(name,seen,telemetry) VALUES(%s,now(),%s) ON CONFLICT(name)
            DO UPDATE SET seen=now(),telemetry=excluded.telemetry""",
            (name, q.Jsonb(body)),
        )
        ready = c.execute(
            """SELECT NOT settings.paused AND NOT workers.paused AND
            EXISTS(SELECT 1 FROM jobs WHERE status='pending') AS ready
            FROM settings,workers WHERE name=%s""",
            (name,),
        ).fetchone()["ready"]
        return {"work": ready and disk_ok()}


@app.post("/slot/{lane}")
def reserve(lane: int, body: dict, name=Depends(worker)):
    # The client persists this nonce before sending so a lost response is recoverable.
    token = str(UUID(body["nonce"]))
    with q.db() as c:
        row = c.execute("SELECT worker,lane FROM slots WHERE token=%s", (token,)).fetchone()
        if row and row == {"worker": name, "lane": lane}:
            return {"slot": token}
        # A restarted machine replaces its own previous slot for the same lane.
        old = c.execute(
            "SELECT token FROM slots WHERE worker=%s AND lane=%s", (name, lane)
        ).fetchone()
        if old:
            c.execute(
                """UPDATE jobs SET deadline=clock_timestamp() WHERE slot=%s AND status='leased'
                AND publication IS NULL""",
                (old["token"],),
            )
            c.execute("DELETE FROM slots WHERE token=%s", (old["token"],))
            q.reap(c)
        value = q.reserve(c, name, lane)
        if value:
            c.execute("UPDATE slots SET token=%s WHERE token=%s", (token, value))
        return {"slot": token if value else None}


@app.post("/release/{slot}")
def release(slot: UUID, name=Depends(worker)):
    with q.db() as c:
        removed = c.execute(
            "DELETE FROM slots WHERE token=%s AND worker=%s RETURNING token", (slot, name)
        ).fetchone()
        if removed:
            c.execute(
                """UPDATE jobs SET deadline=clock_timestamp() WHERE slot=%s AND status='leased'
                AND publication IS NULL""",
                (slot,),
            )
            q.reap(c)
        return {"ok": True}


@app.post("/heartbeat/{slot}")
def beat(slot: UUID, body: dict, name=Depends(worker)):
    with q.db() as c:
        return {"renewed": q.heartbeat(c, name, slot, body["telemetry"], body["leases"])}


@app.post("/profile/{slot}")
def bind_profile(slot: UUID, body: dict, name=Depends(worker)):
    with q.db() as c:
        q.check_slot(c, name, slot)
        row = c.execute("SELECT native_contract FROM settings WHERE id=1 FOR UPDATE").fetchone()
        if row["native_contract"] is None:
            c.execute("UPDATE settings SET native_contract=%s WHERE id=1", (q.Jsonb(body),))
        else:
            require(body == row["native_contract"], "campaign_profile_mismatch", name)
        c.execute("UPDATE slots SET profile_ok=true WHERE token=%s AND worker=%s", (slot, name))
        return {"ok": True}


def take(slot, name, count):
    with q.db() as c:
        require(
            c.execute(
                "SELECT 1 FROM slots WHERE token=%s AND worker=%s AND profile_ok", (slot, name)
            ).fetchone(),
            "worker_profile_required",
        )
        if not disk_ok():
            return []
        return q.lease(c, name, slot, max(1, min(MAX_PACK, int(count))))


@app.post("/lease/{slot}")
def lease(slot: UUID, body: dict, name=Depends(worker)):
    return take(slot, name, body.get("count", 1))


@app.post("/pack/{slot}")
def pack(slot: UUID, body: dict, name=Depends(worker)):
    """Lease up to `count` jobs and send them as one ZIP: manifest, plans and references.

    A repeated call for the same slot returns the same still-open leases, so a worker
    that lost the response simply asks again.
    """
    jobs = take(slot, name, body.get("count", 1))
    if not jobs:
        return Response(status_code=204)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as z:
        manifest = [{k: j.get(k) for k in JOB_FIELDS} for j in jobs]
        z.writestr("manifest.json", json.dumps(manifest, default=str))
        for kind, key in (("plans", "plan_hash"), ("refs", "ref_hash")):
            for sha in sorted({j[key] for j in jobs}):
                z.write(storage.blob_path(sha), f"{kind}/{sha}")
    return Response(buffer.getvalue(), media_type="application/zip")


def settle(name, slot, entry, folder):
    """Apply one reported outcome. Returns "ok" or the reason the boss refused it."""
    job, epoch = int(entry["id"]), int(entry["epoch"])
    with q.db() as c:
        row = c.execute("SELECT * FROM jobs WHERE id=%s", (job,)).fetchone()
        if row and row["status"] == "done" and row["worker"] == name and row["epoch"] == epoch:
            return "ok"  # an upload repeated after a lost response
        try:
            r = q.fence(c, job, name, slot, epoch)
        except Reject as e:
            return e.reason
        if entry["status"] == "skipped":
            q.release_unstarted(c, r)
            return "ok"
        q.start(c, r)
        if entry["status"] == "failed":
            r = c.execute("SELECT * FROM jobs WHERE id=%s", (job,)).fetchone()
            q.fail(
                c,
                r,
                identifier(entry.get("reason") or "native_failure"),
                str(entry.get("detail", "")),
                entry.get("retry") is True,
            )
            return "ok"
    require(entry["status"] == "done", "invalid_result_status")
    try:
        storage.commit(job, name, slot, epoch, folder / f"{job}.zip", entry["sha256"])
    except Reject as e:
        return e.reason
    return "ok"


@app.put("/results/{slot}")
async def results(slot: UUID, request: Request, x_sha256: str = Header(), name=Depends(worker)):
    """One upload for a whole pack: results.json plus <job>.zip for every finished part."""
    with tempfile.TemporaryDirectory(dir=storage.ROOT) as d:
        folder = Path(d)
        upload = folder / "upload.zip"
        with upload.open("wb") as f:
            async for chunk in request.stream():
                f.write(chunk)
        require(file_hash(upload) == x_sha256, "upload_hash_mismatch")
        with zipfile.ZipFile(upload) as z:
            entries = json.loads(z.read("results.json"))
            for e in entries:
                if e["status"] == "done":
                    inner = f"{int(e['id'])}.zip"
                    with z.open(inner) as src, (folder / inner).open("wb") as dst:
                        shutil.copyfileobj(src, dst)
        outcome = {}
        for e in entries:
            outcome[str(e["id"])] = await run_in_threadpool(settle, name, str(slot), e, folder)
    return {"results": outcome}


@app.post("/job/{job}/{epoch}/{slot}/{action}")
def action(job: int, epoch: int, slot: UUID, action: str, body: dict, name=Depends(worker)):
    with q.db() as c:
        r = q.fence(c, job, name, slot, epoch)
        if action == "start":
            q.start(c, r)
        elif action == "fail":
            q.fail(c, r, identifier(body["reason"]), str(body["detail"]), body["retry"] is True)
        else:
            raise HTTPException(404)
        return {"ok": True}


@app.get("/blob/{sha}")
def blob(sha: str, name=Depends(worker)):
    path = storage.blob_path(sha)
    if not path.is_file():
        raise HTTPException(404)
    return FileResponse(path)


@app.put("/result/{job}/{epoch}/{slot}")
async def result(
    job: int,
    epoch: int,
    slot: UUID,
    request: Request,
    x_sha256: str = Header(),
    name=Depends(worker),
):
    with tempfile.TemporaryDirectory(dir=storage.ROOT) as d:
        dest = Path(d) / "upload"
        with dest.open("wb") as f:
            size = 0
            async for chunk in request.stream():
                size += len(chunk)
                require(size <= storage.LIMIT, "oversize")
                f.write(chunk)
        await run_in_threadpool(storage.commit, job, name, str(slot), epoch, dest, x_sha256)
    return {"accepted": True}
