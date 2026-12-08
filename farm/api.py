import asyncio
import contextlib
import hashlib
import hmac
import html
import json
import os
import tempfile
from pathlib import Path
from uuid import UUID

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from starlette.concurrency import run_in_threadpool

from . import queue as q, storage
from .common import Reject, identifier, require


def secret(key):
    return os.environ[key].encode()


def worker_key(name):
    return hmac.new(secret("WORKER_SECRET"), name.encode(), hashlib.sha256).hexdigest()


def worker(x_worker: str = Header(), authorization: str = Header()):
    name = identifier(x_worker)
    if not hmac.compare_digest(authorization.encode(), ("Bearer " + worker_key(name)).encode()):
        raise HTTPException(401)
    return name


def admin(creds: HTTPBasicCredentials = Depends(HTTPBasic())):
    if creds.username != "admin" or not hmac.compare_digest(
        creds.password.encode(), secret("ADMIN_SECRET")
    ):
        raise HTTPException(401, headers={"WWW-Authenticate": "Basic"})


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


@app.post("/enroll")
def enroll(body: dict, authorization: str = Header()):
    if not hmac.compare_digest(authorization.encode(), b"Bearer " + secret("ENROLL_SECRET")):
        raise HTTPException(401)
    return {"key": worker_key(identifier(body["name"]))}


@app.post("/available")
def available(body: dict, name=Depends(worker)):
    with q.db() as c:
        c.execute(
            """INSERT INTO workers(name,seen,telemetry) VALUES(%s,now(),%s) ON CONFLICT(name)
            DO UPDATE SET seen=now(),telemetry=excluded.telemetry""",
            (name, q.Jsonb(body)),
        )
        return {
            "work": c.execute(
                """SELECT NOT settings.paused AND NOT workers.paused AND
            EXISTS(SELECT 1 FROM jobs WHERE status='pending') AS ready
            FROM settings,workers WHERE name=%s""",
                (name,),
            ).fetchone()["ready"]
        }


@app.post("/slot/{lane}")
def reserve(lane: int, body: dict, name=Depends(worker)):
    # The client persists this nonce before sending so a lost response is recoverable.
    token = str(UUID(body["nonce"]))
    with q.db() as c:
        row = c.execute("SELECT worker,lane FROM slots WHERE token=%s", (token,)).fetchone()
        if row and row == {"worker": name, "lane": lane}:
            return {"slot": token}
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


@app.post("/lease/{slot}")
def lease(slot: UUID, body: dict, name=Depends(worker)):
    with q.db() as c:
        require(
            c.execute(
                "SELECT 1 FROM slots WHERE token=%s AND worker=%s AND profile_ok", (slot, name)
            ).fetchone(),
            "worker_profile_required",
        )
        return q.lease(c, name, slot, max(1, min(32, int(body.get("count", 1)))))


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


@app.post("/admin", dependencies=[Depends(admin)])
async def control(request: Request):
    form = await request.form()
    require(
        hmac.compare_digest(str(form.get("csrf", "")).encode(), csrf().encode()), "invalid_form"
    )
    op, key = form["op"], form.get("key", "")
    with q.db() as c:
        if op == "global":
            c.execute("UPDATE settings SET paused=NOT paused")
        elif op == "worker":
            c.execute("UPDATE workers SET paused=NOT paused WHERE name=%s", (key,))
        elif op == "retry":
            c.execute(
                """UPDATE jobs SET status='pending',attempts=0,reason=NULL,detail=NULL
                WHERE reason=%s AND status='failed' AND plan_hash IS NOT NULL AND ref_hash IS NOT NULL""",
                (key,),
            )
        else:
            raise HTTPException(400)
    return RedirectResponse("/", 303)


def csrf():
    return hmac.new(secret("ADMIN_SECRET"), b"panel-actions-v1", hashlib.sha256).hexdigest()


@app.get("/", response_class=HTMLResponse, dependencies=[Depends(admin)])
def panel():
    def esc(x):
        return html.escape(str(x), quote=True)

    def button(op, key, label):
        return (
            f'<form method="post" action="/admin"><input type="hidden" name="csrf" value="{csrf()}">'
            f'<input type="hidden" name="op" value="{op}"><input type="hidden" name="key" value="{esc(key)}">'
            f"<button>{esc(label)}</button></form>"
        )

    with q.db() as c:
        counts = {
            r["status"]: r["n"]
            for r in c.execute("SELECT status,count(*) n FROM jobs GROUP BY status")
        }
        workers = c.execute("""SELECT w.*,seen>now()-interval '95 seconds' AS live,
            (SELECT count(*) FROM jobs j WHERE j.worker=w.name AND status='done'
            AND finished>now()-interval '1 hour') AS rate FROM workers w ORDER BY name""").fetchall()
        reasons = c.execute(
            "SELECT reason,count(*) n FROM jobs WHERE status='failed' GROUP BY reason ORDER BY n DESC LIMIT 20"
        ).fetchall()
        paused = c.execute("SELECT paused FROM settings").fetchone()["paused"]
    rate = sum(w["rate"] for w in workers)
    left = counts.get("pending", 0) + counts.get("leased", 0)
    eta = f"{left / rate:.1f} h" if rate else "—"
    body = f"<h1>CATIA farm</h1><p>{esc(json.dumps(counts))} · ETA {eta}</p>" + button(
        "global", "", "Resume" if paused else "Pause"
    )
    for w in workers:
        body += (
            f"<h3>{esc(w['name'])} · {'online' if w['live'] else 'offline'} · {w['rate']}/h</h3>"
            f"<pre>{esc(json.dumps(w['telemetry'], ensure_ascii=False))}</pre>"
            + button("worker", w["name"], "Resume" if w["paused"] else "Pause")
        )
    for r in reasons:
        body += button("retry", r["reason"], f"Retry {r['n']} × {r['reason']}")
    return (
        '<html><meta charset="utf-8"><meta http-equiv="refresh" content="30"><title>CATIA farm</title>'
        + body
        + "</html>"
    )


@app.get("/release-files/{filename}")
def release_file(filename: str, name=Depends(worker)):
    require(filename in {"manifest.json", "manifest.sig", "worker.zip"}, "invalid_release")
    path = storage.ROOT / "release" / filename
    if not path.is_file():
        raise HTTPException(404)
    return FileResponse(path)
