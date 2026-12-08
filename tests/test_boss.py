"""Packs, recovery scenarios, discovery and screens. Offline: no CATIA, no Windows."""

import hashlib
import io
import json
import threading
import time
import uuid
import zipfile
from datetime import datetime
from types import SimpleNamespace as NS

import pytest
from rich.console import Console

from farm import queue as q, storage as st
from farm.common import FILES, canonical, file_hash, write_json
from farm.plan import cube


@pytest.fixture
def db(tmp_path, monkeypatch):
    import pgserver

    server = pgserver.get_server(tmp_path / "pg")
    monkeypatch.setenv("DATABASE_URL", server.get_uri())
    monkeypatch.setenv("FARM_SETTINGS", str(tmp_path / "settings.json"))
    write_json(tmp_path / "settings.json", {"worker": {"batch": 7}, "min_free_gb": 0})
    monkeypatch.setattr(st, "ROOT", tmp_path / "data")
    q.init()
    yield
    server.cleanup()


def ingest_cubes(tmp_path, n):
    import cadquery as cq
    from farm.catalog import ingest

    for i in range(n):
        # Distinct heights: identical plans would be deduplicated at import.
        plan = cube().model_dump(mode="json")
        plan["steps"][1]["first"] = 10 + i
        source = tmp_path / f"cube{i}.json"
        write_json(source, plan)
        step = tmp_path / f"cube{i}.step"
        box = cq.Workplane("XY").box(10, 10, 10 + i, centered=(False, False, False))
        cq.exporters.export(box, str(step))
        ingest(dict(dataset="plan", id=f"cube{i}", source=str(source), reference=str(step),
                    license="fixture", split="test_only"), None)


def bundle(folder, job, plan_bytes):
    path = folder / f"{job['id']}.zip"
    with zipfile.ZipFile(path, "w") as z:
        for f in FILES:
            data = b"fixture"
            if f == "plan.json":
                data = plan_bytes
            if f == "check.json":
                data = canonical(dict(passed=True, reference_sha256=job["ref_hash"],
                                      tree={"passed": True}, drawing={"passed": True},
                                      geometry={"passed": True}))
            if f == "meta.json":
                data = canonical(dict(id=job["item"], dataset=job["dataset"],
                                      input_sha256=job["input_hash"], worker=job["worker"],
                                      build_contract={"native_version": "x"}))
            z.writestr(f, data)
    return path


def results_zip(path, entries, files):
    with zipfile.ZipFile(path, "w") as z:
        for f in files:
            z.write(f, f.name)
        z.writestr("results.json", json.dumps(entries))
    return path


def test_pack_and_results_roundtrip(db, tmp_path):
    from fastapi.testclient import TestClient
    from farm.api import app

    ingest_cubes(tmp_path, 3)
    h = {"x-worker": "pc-01"}
    with TestClient(app) as client:
        assert client.get("/hello").json()["worker"] == {"batch": 7}
        assert client.post("/available", json={}, headers=h).json()["work"]
        slot = str(uuid.uuid4())
        assert client.post("/slot/0", json={"nonce": slot}, headers=h).json()["slot"] == slot
        client.post("/profile/" + slot, json={"native_version": "x"}, headers=h)
        r = client.post("/pack/" + slot, json={"count": 3}, headers=h)
        z = zipfile.ZipFile(io.BytesIO(r.content))
        jobs = json.loads(z.read("manifest.json"))
        assert len(jobs) == 3 and {j["worker"] for j in jobs} == {"pc-01"}
        # Asking again (lost response) returns the same open leases.
        again = zipfile.ZipFile(io.BytesIO(client.post("/pack/" + slot, json={"count": 3}, headers=h).content))
        assert json.loads(again.read("manifest.json")) == jobs
        for j in jobs:
            assert hashlib.sha256(z.read("plans/" + j["plan_hash"])).hexdigest() == j["plan_hash"]
        done, failed, skipped = jobs
        b = bundle(tmp_path, done, z.read("plans/" + done["plan_hash"]))
        entries = [
            dict(id=done["id"], epoch=done["epoch"], status="done", sha256=file_hash(b)),
            dict(id=failed["id"], epoch=failed["epoch"], status="failed",
                 reason="geometry_mismatch", detail="1 mm", retry=False),
            dict(id=skipped["id"], epoch=skipped["epoch"], status="skipped"),
        ]
        up = results_zip(tmp_path / "up.zip", entries, [b])
        answer = client.put("/results/" + slot, content=up.read_bytes(),
                            headers=h | {"x-sha256": file_hash(up)}).json()["results"]
        assert set(answer.values()) == {"ok"}
        # A repeated upload after a lost response does not duplicate or fail the done part.
        answer = client.put("/results/" + slot, content=up.read_bytes(),
                            headers=h | {"x-sha256": file_hash(up)}).json()["results"]
        assert answer[str(done["id"])] == "ok"
    with q.db() as c:
        rows = {r["id"]: r for r in c.execute("SELECT id,status,attempts FROM jobs")}
    assert rows[done["id"]]["status"] == "done"
    assert rows[failed["id"]]["status"] == "failed" and rows[failed["id"]]["attempts"] == 1
    assert rows[skipped["id"]]["status"] == "pending" and rows[skipped["id"]]["attempts"] == 0
    assert set(p.name for p in (st.ROOT / "output/plan" / done["item"]).iterdir()) == set(FILES)


def add(c, key):
    return c.execute(
        """INSERT INTO jobs(dataset,item,source,license,split,input_hash,ref_hash,plan_hash,status)
        VALUES('plan',%s,'s','lic','train','input','ref','plan','pending') RETURNING id""",
        (key,),
    ).fetchone()["id"]


def test_machine_switched_off_frees_its_slot_and_parts(db):
    with q.db() as c:
        for i in range(4):
            add(c, str(i))
        token = q.reserve(c, "pc-gone", 0)
        leased = q.lease(c, "pc-gone", token, 4)
        assert len(leased) == 4
        # The machine vanished: no heartbeat for longer than the stale limit.
        c.execute("UPDATE slots SET last_seen=now()-interval '1 day'")
        q.reap(c)
        assert c.execute("SELECT count(*) n FROM slots").fetchone()["n"] == 0
        rows = c.execute("SELECT status,attempts FROM jobs").fetchall()
    # Unstarted parts return without using up their attempt budget.
    assert all(r == {"status": "pending", "attempts": 0} for r in rows)


def test_boss_restart_keeps_leases_alive(db):
    with q.db() as c:
        add(c, "x")
        token = q.reserve(c, "pc", 0)
        r = q.lease(c, "pc", token, 1)[0]
        # The MacBook slept far past the lease deadline.
        c.execute("UPDATE jobs SET deadline=now()-interval '1 hour'")
        c.execute("UPDATE slots SET last_seen=now()-interval '1 day'")
        q.boot_grace(c)
        q.reap(c)
        assert q.fence(c, r["id"], "pc", token, r["epoch"])


def test_restarted_machine_replaces_its_old_slot(db):
    from fastapi.testclient import TestClient
    from farm.api import app

    h = {"x-worker": "pc-02"}
    with TestClient(app) as client:
        first, second = str(uuid.uuid4()), str(uuid.uuid4())
        assert client.post("/slot/0", json={"nonce": first}, headers=h).json()["slot"] == first
        assert client.post("/slot/0", json={"nonce": second}, headers=h).json()["slot"] == second
    with q.db() as c:
        assert [str(r["token"]) for r in c.execute("SELECT token FROM slots")] == [second]


def test_discovery_on_localhost():
    from farm import discovery

    stop = threading.Event()
    port = 47999
    t = threading.Thread(target=discovery.serve, args=(8765, stop, port), daemon=True)
    t.start()
    time.sleep(0.2)
    try:
        url = discovery.find(timeout=3, port=port, targets=("127.0.0.1",))
    finally:
        stop.set()
    assert url and url.startswith("http://") and url.endswith(":8765")


def test_worker_journal_recovery_and_single_upload(tmp_path, monkeypatch):
    from farm.worker import Lane

    lane = Lane({"name": "pc", "spool": str(tmp_path)}, 0)
    lane.batch.mkdir(parents=True)
    (lane.batch / "11.zip").write_bytes(b"bundle")
    state = dict(slot="s", jobs=[
        dict(job=dict(id=11, epoch=1), status="done", sha256="abc"),
        dict(job=dict(id=12, epoch=1), status="running"),
        dict(job=dict(id=13, epoch=1), status="pending"),
    ])
    lane.save_journal(state)
    recovered = lane.recover_journal()
    assert recovered["jobs"][1]["reason"] == "worker_crashed"
    sent = {}

    def fake_upload(slot, path):
        with zipfile.ZipFile(path) as z:
            sent["entries"] = json.loads(z.read("results.json"))
            sent["files"] = sorted(z.namelist())
        return {"11": "ok", "12": "ok", "13": "ok"}

    monkeypatch.setattr(lane.remote, "upload", fake_upload)
    lane.upload(recovered)
    assert [e["status"] for e in sent["entries"]] == ["done", "failed", "skipped"]
    assert sent["files"] == ["11.zip", "results.json"]
    assert not lane.batch.exists()


def test_agent_follows_boss_version(tmp_path):
    from farm.agent import Agent

    agent = Agent(tmp_path)
    agent.version = "initial"
    agent.hello = {"version": "a" * 40}
    assert agent.update_needed()
    agent.hello = {"version": "dirty"}
    assert not agent.update_needed()
    agent.version = "dev"
    agent.hello = {"version": "a" * 40}
    assert not agent.update_needed()


def test_screens_render(tmp_path):
    from farm.look import boss_screen, worker_screen

    snapshot = dict(
        counts={"done": 1200, "pending": 3000, "leased": 40, "failed": 12},
        workers=[
            dict(name="PC-01", paused=False, age=3.0, done_total=600, failed_total=5, rate=41,
                 telemetry=dict(state="building", current="deepcad/0001", pack_size=20,
                                pack_index=8, cpu=35, memory_percent=61, version="abc")),
            dict(name="PC-14", paused=False, age=400.0, done_total=0, failed_total=0, rate=0,
                 telemetry={}),
        ],
        reasons=[{"reason": "geometry_mismatch", "n": 10}],
        events=[dict(ts=datetime.now(), worker="PC-01", code="done", item="deepcad/0001")],
        paused=False, rate_per_hour=41.0, free_gb=300.0, min_free_gb=20, version="abc",
        address="http://10.0.0.2:8765", warning=None,
    )
    console = Console(record=True, width=140)
    console.print(boss_screen(snapshot))
    text = console.export_text()
    assert "PC-01" in text and "нет связи" in text and "1 200" in text
    spool = tmp_path / "spool" / "0"
    spool.mkdir(parents=True)
    write_json(spool / "status.json", dict(lane=0, state="building", current="fusion/1",
                                           pack_size=20, pack_index=3, pack_done=2, pack_failed=0,
                                           done=10, failed=1, started=time.time() - 60,
                                           last_error=None, log=[[time.time(), "✓ fusion/0"]]))
    agent = NS(name="PC-07", boss="http://10.0.0.2:8765", hello={}, version="abcdef12",
               problem=None, lane_states=lambda: [json.loads((spool / "status.json").read_text())])
    console = Console(record=True, width=100)
    console.print(worker_screen(agent))
    text = console.export_text()
    assert "PC-07" in text and "строит" in text and "3/20" in text
