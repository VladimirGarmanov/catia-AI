"""One CATIA lane on a school computer: take a pack, build every part, upload once.

The pack journal (batch/state.json) is written before each part starts, so a crash,
reboot or lost boss never loses finished parts: they are uploaded on the next start.
"""

import argparse
import json
import logging
import logging.handlers
import multiprocessing as mp
import shutil
import socket
import threading
import time
import uuid
import zipfile
from pathlib import Path

import httpx
import psutil
from . import VERSION
from .common import FILES, Reject, file_hash, load, require, write_json
from .runner import runner
from .session import Session

DEFAULTS = {
    "sessions_per_host": 1,
    "batch": 20,
    "timeout_seconds": 180,
    "startup_seconds": 120,
    "recycle_after": 150,
    "heartbeat_seconds": 20,
    "poll_seconds": 15,
    "max_rss_mb": 8192,
    "upload_patience_seconds": 6 * 3600,
}


def boss_url(cfg):
    if cfg.get("boss"):
        return cfg["boss"].rstrip("/")
    path = Path(cfg["spool"]) / "boss.json"
    try:
        return load(path)["url"].rstrip("/")
    except (OSError, ValueError, KeyError):
        return None


class Remote:
    """HTTP client that follows the boss when its address changes."""

    def __init__(self, cfg):
        self.cfg, self.url, self.http = cfg, None, None

    def client(self):
        url = boss_url(self.cfg)
        require(url, "boss_not_found")
        if url != self.url:
            if self.http:
                self.http.close()
            self.http = httpx.Client(
                base_url=url,
                headers={"X-Worker": self.cfg["name"]},
                timeout=httpx.Timeout(60, connect=8),
            )
            self.url = url
        return self.http

    def post(self, path, body=None):
        r = self.client().post(path, json=body or {})
        r.raise_for_status()
        return r.json()

    def pack(self, slot, count, dest):
        r = self.client().post(f"/pack/{slot}", json={"count": count}, timeout=300)
        r.raise_for_status()
        if r.status_code == 204:
            return False
        dest.write_bytes(r.content)
        return True

    def upload(self, slot, path):
        with path.open("rb") as f:
            r = self.client().put(
                f"/results/{slot}", content=f, headers={"X-SHA256": file_hash(path)}, timeout=900
            )
        r.raise_for_status()
        return r.json()["results"]


class Status:
    """What this lane is doing, for the window on this computer and the boss panel."""

    def __init__(self, root, lane):
        self.path = root / "status.json"
        self.lock = threading.Lock()
        self.data = dict(
            lane=lane,
            state="starting",
            current=None,
            pack_size=0,
            pack_index=0,
            pack_done=0,
            pack_failed=0,
            done=0,
            failed=0,
            started=time.time(),
            last_error=None,
            log=[],
        )
        self.save()

    def set(self, **kw):
        with self.lock:
            self.data.update(kw)
        self.save()

    def bump(self, key, n=1):
        with self.lock:
            self.data[key] += n
        self.save()

    def note(self, text):
        logging.info(text)
        with self.lock:
            self.data["log"] = (self.data["log"] + [[time.time(), text]])[-40:]
        self.save()

    def snapshot(self):
        with self.lock:
            return json.loads(json.dumps(self.data))

    def save(self):
        with self.lock:
            text = json.dumps(self.data)
        tmp = self.path.with_suffix(".tmp")
        try:
            tmp.write_text(text, encoding="utf8")
            tmp.replace(self.path)
        except OSError:
            pass  # the window may be reading it; the next update replaces it


class Heart:
    """Renews the pack's leases and reports telemetry. Survives the boss being away."""

    def __init__(self, remote, slot, status, cfg):
        self.remote, self.slot, self.status, self.cfg = remote, slot, status, cfg
        self.jobs = {}
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.lost = set()
        self.thread = threading.Thread(target=self.loop, daemon=True)
        self.thread.start()

    def loop(self):
        while not self.stop.is_set():
            try:
                with self.lock:
                    jobs = list(self.jobs.items())
                data = telemetry(self.cfg) | self.status.snapshot()
                data.pop("log", None)
                ans = self.remote.post("/heartbeat/" + self.slot, dict(leases=jobs, telemetry=data))
                with self.lock:
                    self.lost.update(
                        j for j, e in jobs if j not in ans["renewed"] and self.jobs.get(j) == e
                    )
            except Exception as e:
                logging.warning("heartbeat: %s", e)
            self.stop.wait(self.cfg["heartbeat_seconds"])

    def lease_lost(self, job):
        with self.lock:
            return job in self.lost


def telemetry(cfg):
    return dict(
        host=socket.gethostname(),
        version=cfg.get("code_version", VERSION),
        cpu=psutil.cpu_percent(),
        memory_percent=psutil.virtual_memory().percent,
        free_disk=shutil.disk_usage(cfg["spool"]).free,
    )


class Lane:
    def __init__(self, cfg, lane):
        self.cfg, self.lane = DEFAULTS | cfg, lane
        self.root = Path(self.cfg["spool"]) / str(lane)
        self.root.mkdir(parents=True, exist_ok=True)
        self.batch = self.root / "batch"
        self.remote = Remote(self.cfg)
        self.slotfile = self.root / "slot.json"
        self.status = Status(self.root, lane)
        self.cad = self.process = self.pipe = self.h = None
        self.built = 0

    # --- CATIA session -------------------------------------------------------------

    def stop_cad(self):
        if self.cad:
            self.cad.close()
            self.cad = None
        if self.process:
            self.process.terminate()
            self.process.join(8)
            require(not self.process.is_alive(), "runner_exit_unknown")
            self.process.close()
            self.pipe.close()
            self.process = None

    def start_cad(self):
        self.status.set(state="starting CATIA")
        self.cad = Session(self.cfg)
        self.pipe, child = mp.Pipe()
        self.process = mp.Process(target=runner, args=(child, self.cad.nonce, self.cfg), daemon=True)
        self.process.start()
        child.close()
        ready = self.wait(self.cfg["startup_seconds"] + 5)
        if not ready.get("ready"):
            raise Reject("catia_start_unavailable", ready.get("detail", ""))
        self.built = 0
        return ready

    def wait(self, seconds):
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            if self.pipe.poll(0.35):
                return self.pipe.recv()
            require(self.process.is_alive(), "runner_exited")
            proc = psutil.Process(self.cad.pid)
            require(
                proc.memory_info().rss < self.cfg["max_rss_mb"] * 1024**2, "catia_memory_limit"
            )
            dialogs = self.cad.dialogs()
            if dialogs:
                self.status.set(state="CATIA dialog: " + str(dialogs)[:120])
        raise Reject("catia_timeout", self.status.data["state"])

    # --- pack journal ----------------------------------------------------------------

    def journal(self):
        path = self.batch / "state.json"
        return load(path) if path.is_file() else None

    def save_journal(self, state):
        write_json(self.batch / "state.json", state)

    def open_pack(self, slot):
        if self.batch.exists():
            shutil.rmtree(self.batch)
        self.batch.mkdir(parents=True)
        archive = self.batch / "pack.zip"
        self.status.set(state="downloading pack")
        if not self.remote.pack(slot, self.cfg["batch"], archive):
            shutil.rmtree(self.batch)
            return None
        with zipfile.ZipFile(archive) as z:
            z.extractall(self.batch / "in")
        jobs = load(self.batch / "in" / "manifest.json")
        for j in jobs:
            for kind, key in (("plans", "plan_hash"), ("refs", "ref_hash")):
                require(
                    file_hash(self.batch / "in" / kind / j[key]) == j[key], "download_hash_mismatch"
                )
        state = dict(slot=slot, jobs=[dict(job=j, status="pending") for j in jobs])
        self.save_journal(state)
        self.status.note(f"pack of {len(jobs)} parts received")
        return state

    def recover_journal(self):
        """After a crash: the part that was running failed; unstarted ones go back."""
        state = self.journal()
        if not state:
            return None
        for e in state["jobs"]:
            if e["status"] == "running":
                e.update(status="failed", reason="worker_crashed", retry=True,
                         detail="the computer or the farm process stopped during this part")
        self.save_journal(state)
        return state

    def build_one(self, entry):
        j = entry["job"]
        folder = self.batch / "work" / str(j["id"])
        if folder.exists():
            shutil.rmtree(folder)
        folder.mkdir(parents=True)
        shutil.copyfile(self.batch / "in" / "plans" / j["plan_hash"], folder / "plan.json")
        shutil.copyfile(self.batch / "in" / "refs" / j["ref_hash"], folder / "reference.step")
        try:
            if not self.process:
                self.start_cad()
            self.status.set(state="building", current=j["item"])
            self.pipe.send((j, str(folder)))
            ans = self.wait(self.cfg["timeout_seconds"])
        except (Reject, EOFError, OSError, psutil.Error) as e:
            self.stop_cad()
            entry.update(status="failed", reason=getattr(e, "reason", "runner_exited"),
                         detail=str(e)[:3500], retry=True)
            return
        if not ans.get("ok"):
            # The runner leaves after a failure: CATIA state is unknown, start it fresh.
            self.stop_cad()
            entry.update(status="failed", reason=ans.get("reason", "native_failure"),
                         detail=ans.get("detail", ""), retry=ans.get("retry", False))
            return
        bundle = self.batch / f"{j['id']}.zip"
        with zipfile.ZipFile(bundle, "w", zipfile.ZIP_STORED) as z:
            for f in FILES:
                z.write(folder / f, f)
        shutil.rmtree(folder)
        entry.update(status="done", sha256=file_hash(bundle))
        self.built += 1
        if self.built >= self.cfg["recycle_after"]:
            self.stop_cad()  # fresh CATIA keeps memory bounded

    def run_pack(self, state):
        jobs = state["jobs"]
        self.status.set(pack_size=len(jobs), pack_index=0, pack_done=0, pack_failed=0)
        with self.h.lock:
            self.h.jobs = {e["job"]["id"]: e["job"]["epoch"] for e in jobs}
        for i, entry in enumerate(jobs, 1):
            if entry["status"] != "pending":
                continue
            if self.h.lease_lost(entry["job"]["id"]):
                self.status.note("the boss took this pack back; stopping it")
                break
            self.status.set(pack_index=i)
            entry["status"] = "running"
            self.save_journal(state)
            self.build_one(entry)
            self.save_journal(state)
            if entry["status"] == "done":
                self.status.bump("pack_done")
                self.status.bump("done")
                self.status.note(f"✓ {entry['job']['item']}")
            else:
                self.status.bump("pack_failed")
                self.status.bump("failed")
                self.status.set(last_error=f"{entry['job']['item']}: {entry.get('reason')}")
                self.status.note(f"✗ {entry['job']['item']}: {entry.get('reason')}")

    def upload(self, state):
        """Send every outcome in one ZIP; keep retrying while the boss is away."""
        archive = self.batch / "results.zip"
        entries = []
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_STORED) as z:
            for e in state["jobs"]:
                j = e["job"]
                status = e["status"] if e["status"] in ("done", "failed") else "skipped"
                row = dict(id=j["id"], epoch=j["epoch"], status=status)
                if status == "done":
                    row["sha256"] = e["sha256"]
                    z.write(self.batch / f"{j['id']}.zip", f"{j['id']}.zip")
                if status == "failed":
                    row |= {k: e.get(k) for k in ("reason", "detail", "retry")}
                entries.append(row)
            z.writestr("results.json", json.dumps(entries))
        self.status.set(state="uploading results", current=None)
        until = time.monotonic() + self.cfg["upload_patience_seconds"]
        delay = 5
        while True:
            try:
                answer = self.remote.upload(state["slot"], archive)
                break
            except (httpx.TransportError, httpx.HTTPStatusError, Reject) as e:
                if time.monotonic() > until:
                    raise Reject("upload_gave_up", str(e)) from e
                self.status.set(state=f"boss unreachable, retry in {delay}s")
                time.sleep(delay)
                delay = min(delay * 2, 120)
        refused = {k: v for k, v in answer.items() if v != "ok"}
        if refused:
            self.status.note(f"boss refused {len(refused)} result(s): {sorted(set(refused.values()))}")
        shutil.rmtree(self.batch)

    # --- lane loop -------------------------------------------------------------------

    def release_previous(self):
        if not self.slotfile.exists():
            return
        prev = load(self.slotfile)
        if "pid" in prev:
            try:
                if psutil.Process(prev["pid"]).create_time() == prev["born"]:
                    raise Reject("previous_session_still_alive")
            except psutil.NoSuchProcess:
                pass
        self.remote.post("/release/" + prev["nonce"])
        self.slotfile.unlink()

    def cycle(self):
        # Finished work from a previous run goes out before anything else.
        state = self.recover_journal()
        if state:
            self.status.note("sending results left from the previous run")
            self.upload(state)
        self.release_previous()
        self.status.set(state="idle", current=None)
        if not self.remote.post("/available", telemetry(self.cfg) | {"state": "idle"})["work"]:
            self.status.set(state="no work right now")
            return
        nonce = str(uuid.uuid4())
        write_json(self.slotfile, {"nonce": nonce})
        if not self.remote.post(f"/slot/{self.lane}", {"nonce": nonce})["slot"]:
            self.status.set(state="waiting for a free slot")
            self.slotfile.unlink()
            return
        self.h = Heart(self.remote, nonce, self.status, self.cfg)
        try:
            ready = self.start_cad()
            write_json(
                self.slotfile,
                dict(nonce=nonce, pid=self.cad.pid, born=psutil.Process(self.cad.pid).create_time()),
            )
            self.remote.post("/profile/" + nonce, ready["build_contract"])
            while True:
                self.status.set(state="asking for a pack", current=None)
                state = self.open_pack(nonce)
                if not state:
                    break
                self.run_pack(state)
                self.upload(state)
        finally:
            self.h.stop.set()
            self.stop_cad()
            if not self.journal():  # unsent results still need this slot's leases
                try:
                    self.remote.post("/release/" + nonce)
                except Exception as e:
                    logging.warning("release: %s", e)
                self.slotfile.unlink(missing_ok=True)

    def serve(self):
        import win32event, win32api

        self.mutex = win32event.CreateMutex(None, True, f"Local\\CATIA-Farm-Lane-{self.lane}")
        require(win32api.GetLastError() != 183, "duplicate_lane")
        logger = logging.getLogger()
        logger.setLevel(logging.INFO)
        logger.addHandler(
            logging.handlers.RotatingFileHandler(
                self.root / "worker.log", maxBytes=2**20, backupCount=5
            )
        )
        while True:
            try:
                self.cycle()
            except Exception as e:
                logging.exception("lane %s", self.lane)
                reason = getattr(e, "reason", type(e).__name__)
                self.status.set(state="error, retrying", last_error=f"{reason}: {e}"[:300])
            time.sleep(self.cfg["poll_seconds"])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("config", type=Path)
    parser.add_argument("--lane", type=int, required=True)
    args = parser.parse_args()
    Lane(load(args.config), args.lane).serve()


if __name__ == "__main__":
    main()
