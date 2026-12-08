from farm.common import write_json
import concurrent.futures
import zipfile
import pytest

from farm import queue as q, storage as st
from farm.common import FILES, Reject, canonical, digest, file_hash
from farm.plan import Plan, cube


@pytest.fixture
def db(tmp_path, monkeypatch):
    import pgserver

    server = pgserver.get_server(tmp_path / "pg")
    monkeypatch.setenv("DATABASE_URL", server.get_uri())
    monkeypatch.setattr(st, "ROOT", tmp_path / "data")
    q.init()
    yield


def add(c, key):
    return c.execute(
        """INSERT INTO jobs(dataset,item,source,license,split,input_hash,ref_hash,plan_hash,status)
        VALUES('plan',%s,'s','lic','train','input','ref',%s,'pending') RETURNING id""",
        (key, digest(canonical(cube().model_dump(mode="json")))),
    ).fetchone()["id"]


def test_concurrency_and_fencing(db):
    with q.db() as c:
        for i in range(12):
            add(c, str(i))
        slots = {k: q.reserve(c, k, 0) for k in ("a", "b")}

    def run(k):
        with q.db() as c:
            return q.lease(c, k, slots[k], 6)

    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        a, b = pool.map(run, slots)
    assert len(a) == len(b) == 6
    assert not {r["id"] for r in a} & {r["id"] for r in b}
    r = a[0]
    with q.db() as c:
        q.start(c, q.fence(c, r["id"], "a", slots["a"], r["epoch"]))
        c.execute("UPDATE jobs SET deadline=now()-interval '1 second' WHERE id=%s", (r["id"],))
        q.reap(c)
        assert not q.heartbeat(c, "a", slots["a"], {}, [(r["id"], r["epoch"])])
        with pytest.raises(Reject):
            q.fence(c, r["id"], "a", slots["a"], r["epoch"])
        token = q.reserve(c, "c", 0)
        new = q.lease(c, "c", token, 1)[0]
        assert new["id"] == r["id"] and new["epoch"] == r["epoch"] + 1 and new["attempts"] == 1


def test_recover_publication(db, tmp_path, monkeypatch):
    with q.db() as c:
        job = add(c, "one")
        token = q.reserve(c, "pc", 0)
        r = q.lease(c, "pc", token, 1)[0]
        q.start(c, r)
    bundle = tmp_path / "bundle.zip"
    with zipfile.ZipFile(bundle, "w") as z:
        for f in FILES:
            data = b"fixture"
            if f == "plan.json":
                data = canonical(cube().model_dump(mode="json"))
            if f == "check.json":
                data = canonical(
                    dict(
                        passed=True,
                        reference_sha256="ref",
                        tree={"passed": True},
                        drawing={"passed": True},
                        geometry={"passed": True},
                    )
                )
            if f == "meta.json":
                data = canonical(dict(id="one", dataset="plan", input_sha256="input", worker="pc"))
            z.writestr(f, data)
    publish = st.publish
    with monkeypatch.context() as patch:

        def crashed(job):
            raise OSError("coordinator power loss")

        patch.setattr(st, "publish", crashed)
        with pytest.raises(OSError):
            st.commit(job, "pc", token, r["epoch"], bundle, file_hash(bundle))
    publish(job)
    st.commit(job, "pc", token, r["epoch"], bundle, file_hash(bundle))
    with q.db() as c:
        assert c.execute("SELECT status FROM jobs").fetchone()["status"] == "done"
    assert set(p.name for p in (st.ROOT / "output/plan/one").iterdir()) == set(FILES)


def test_geometry(tmp_path):
    import cadquery as cq
    from farm.geometry import compare

    p = tmp_path / "a.step"
    b = tmp_path / "b.step"
    cq.exporters.export(cq.Workplane("XY").box(10, 10, 10), str(p))
    cq.exporters.export(cq.Workplane("XY").box(10, 10, 10).translate((1, 0, 0)), str(b))
    assert compare(p, p, {"samples": 12})["passed"]
    wrong = compare(p, b, {"samples": 12})
    assert not wrong["passed"] and wrong["bbox_error_mm"] == pytest.approx(1)
    assert max(wrong["directed_sampled_mm"]) == pytest.approx(1)


def test_plan():
    result = cube().model_dump(mode="json")
    assert Plan.model_validate(result) == cube()
    result["steps"][1]["sketch"] = "other"
    with pytest.raises(ValueError):
        Plan.model_validate(result)


def test_pilot_ingest_http_and_nist_group(db, tmp_path, monkeypatch):
    import cadquery as cq
    from fastapi.testclient import TestClient
    from farm.api import app
    from farm.catalog import ingest, report

    for k in ("ADMIN_SECRET", "ENROLL_SECRET", "WORKER_SECRET"):
        monkeypatch.setenv(k, k)
    source = tmp_path / "cube.json"
    write_json(source, cube().model_dump(mode="json"))
    step = tmp_path / "cube.step"
    cq.exporters.export(cq.Workplane("XY").box(10, 10, 10), str(step))
    r = dict(
        dataset="plan",
        id="cube",
        source=str(source),
        reference=str(step),
        license="fixture",
        split="train",
    )
    ingest(r, "p")
    ingest(dict(r, id="cube-duplicate"), "p")
    ingest(dict(r, dataset="nist", source=str(step)), "p")
    result = report("p", 15)
    assert result["datasets"]["plan"]["total"] == 2
    with q.db() as c:
        assert (
            c.execute("SELECT split FROM jobs WHERE dataset='nist'").fetchone()["split"]
            == "test_only"
        )
    with TestClient(app) as client:
        import uuid

        enrolled = client.post(
            "/enroll", json={"name": "lab-01"}, headers={"Authorization": "Bearer ENROLL_SECRET"}
        )
        assert enrolled.status_code == 200
        headers = {"x-worker": "lab-01", "authorization": "Bearer " + enrolled.json()["key"]}
        assert client.get("/").status_code == 401
        assert client.get("/", auth=("admin", "ADMIN_SECRET")).status_code == 200
        assert client.post("/available", json={"version": "test"}, headers=headers).json()["work"]
        nonce = str(uuid.uuid4())
        assert (
            client.post("/slot/0", json={"nonce": nonce}, headers=headers).json()["slot"] == nonce
        )
        assert client.post("/lease/" + nonce, json={"count": 1}, headers=headers).status_code == 409
        assert (
            client.post(
                "/profile/" + nonce, json={"native_version": "test-version"}, headers=headers
            ).status_code
            == 200
        )
        jobs = client.post("/lease/" + nonce, json={"count": 1}, headers=headers).json()
        assert len(jobs) == 1
        j = jobs[0]
        route = f"/job/{j['id']}/{j['epoch']}/{nonce}/"
        assert client.post(route + "start", json={}, headers=headers).status_code == 200
        assert client.get("/blob/" + j["plan_hash"], headers=headers).content == source.read_bytes()
        assert (
            client.post(
                route + "fail",
                json={"reason": "geometry_mismatch", "detail": "1 mm", "retry": False},
                headers=headers,
            ).status_code
            == 200
        )
        assert client.post(route + "start", json={}, headers=headers).status_code == 409


def test_sample_selects_before_any_filter():
    from farm.catalog import sampled

    r = [dict(dataset="a", id=str(i), split="train") for i in range(300)]
    assert list(sampled(r, 100, 12)) == list(sampled(reversed(r), 100, 12))


def test_rank_for_rectangle():
    from farm.sketch_rank import verify

    s = cube().steps[0]
    verify(s)
    assert len(s.constraints) == 8
    assert {c.kind for c in s.constraints} == {"horizontal", "vertical", "x", "y"}
    s.constraints.pop()
    with pytest.raises(Reject):
        verify(s)


def test_budget_license_and_slot(db, monkeypatch):
    monkeypatch.setattr(q, "SLOTS", 1)
    monkeypatch.setattr(q, "MAX", 2)
    with q.db() as c:
        job = add(c, "budget")
        token = q.reserve(c, "lab1", 0)
        assert token and q.reserve(c, "lab2", 0) is None
        for reason in ["license_unavailable", "catia_timeout", "catia_timeout"]:
            r = q.lease(c, "lab1", token, 1)[0]
            q.start(c, r)
            r = q.fence(c, job, "lab1", token, r["epoch"])
            q.fail(c, r, reason, "text", True)
        result = c.execute("SELECT attempts,status,reason FROM jobs WHERE id=%s", (job,)).fetchone()
        assert result == dict(attempts=2, status="failed", reason="catia_timeout")


def test_snapshot_splits_transitive_and_portable_manifest(db, tmp_path):
    from farm.catalog import archive, records
    from farm.demo import prepare
    import tarfile, json

    demo = tmp_path / "demo"
    prepare(demo)
    row = next(records(demo / "records.jsonl"))
    assert row["source"] == str(demo / "cube.json") and file_hash(row["reference"])
    with q.db() as c:
        for item, plan, geom, split, status in [
            ("root", "A", "u", "train", "done"),
            ("bridge", "A", "v", "train", "skipped"),
            ("nist", "C", "v", "test_only", "done"),
            ("safe", "B", "w", "train", "done"),
        ]:
            job = add(c, item)
            folder = st.ROOT / "output" / "plan" / item
            folder.mkdir(parents=True)
            for name in FILES:
                (folder / name).write_bytes(b"test")
            pub = {"hashes": {name: file_hash(folder / name) for name in FILES}}
            c.execute(
                """UPDATE jobs SET plan_hash=%s,ref_hash=%s,geometry_hash=%s,
              part_kind='parametric_part',split=%s,status=%s,publication=%s WHERE id=%s""",
                (plan, "step-" + item, geom, split, status, q.Jsonb(pub), job),
            )
    dest = tmp_path / "snapshot"
    archive(dest, 2)
    assert {p.name for p in dest.iterdir() if p.is_dir()} == {
        "train",
        "test_only",
        "holdout_matches",
    }
    for partition, model in [("train", "safe"), ("test_only", "nist"), ("holdout_matches", "root")]:
        (package,) = (dest / partition).glob("*.tar")
        assert package.stem == file_hash(package)
        with tarfile.open(package) as tar:
            (record,) = json.load(tar.extractfile("index.json"))
            assert record["item"] == model and record["train_eligible"] == (partition == "train")
    with pytest.raises(Reject):
        archive(dest, 2)
