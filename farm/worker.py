import argparse
import logging
import logging.handlers
import multiprocessing as mp
import shutil
import socket
import tempfile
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


class Remote:
    def __init__(self, cfg):
        self.http = httpx.Client(
            base_url=cfg["coordinator"],
            headers={"X-Worker": cfg["name"], "Authorization": "Bearer " + cfg["key"]},
            verify=cfg.get("ca_file") or True,
            timeout=httpx.Timeout(40, connect=8),
        )

    def post(self, path, body=None):
        r = self.http.post(path, json=body or {})
        r.raise_for_status()
        return r.json()

    def fetch(self, sha, path):
        with self.http.stream("GET", "/blob/" + sha) as r, path.open("wb") as f:
            r.raise_for_status()
            for chunk in r.iter_bytes():
                f.write(chunk)
        require(file_hash(path) == sha, "download_hash_mismatch")

    def upload(self, route, path):
        with path.open("rb") as f:
            r = self.http.put(route, content=f, headers={"X-SHA256": file_hash(path)}, timeout=180)
            r.raise_for_status()


class Heart:
    def __init__(self, remote, slot, root, cfg):
        self.remote, self.slot, self.root, self.cfg = remote, slot, root, cfg
        self.jobs = {}
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.lost = set()
        self.last = time.monotonic()
        self.state = "starting"
        self.current = None
        self.thread = threading.Thread(target=self.loop, daemon=True)
        self.thread.start()

    def loop(self):
        while not self.stop.is_set():
            try:
                with self.lock:
                    jobs = list(self.jobs.items())
                data = dict(
                    host=socket.gethostname(),
                    version=VERSION,
                    catia=self.state,
                    current=self.current,
                    free_disk=shutil.disk_usage(self.root).free,
                    cpu=psutil.cpu_percent(),
                    memory_percent=psutil.virtual_memory().percent,
                )
                ans = self.remote.post("/heartbeat/" + self.slot, dict(leases=jobs, telemetry=data))
                with self.lock:
                    self.lost.update(
                        j for j, e in jobs if j not in ans["renewed"] and self.jobs.get(j) == e
                    )
                self.last = time.monotonic()
            except Exception:
                logging.exception("heartbeat")
            self.stop.wait(self.cfg.get("heartbeat_seconds", 30))

    def check(self, job=None):
        require(
            time.monotonic() - self.last < self.cfg.get("disconnect_seconds", 90),
            "coordinator_lost",
        )
        with self.lock:
            require(job not in self.lost, "lease_lost")


class Lane:
    def __init__(self, cfg, lane):
        self.cfg, self.lane = cfg, lane
        self.root = Path(cfg["spool"]) / str(lane)
        self.root.mkdir(parents=True, exist_ok=True)
        self.remote = Remote(cfg)
        self.slotfile = self.root / "slot.json"
        self.cad = self.process = self.h = None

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

    def wait(self, seconds, job=None):
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            if self.pipe.poll(0.35):
                return self.pipe.recv()
            self.h.check(job)
            require(self.process.is_alive(), "runner_exited")
            proc = psutil.Process(self.cad.pid)
            require(
                proc.memory_info().rss < self.cfg.get("max_rss_mb", 8192) * 1024**2,
                "catia_memory_limit",
            )
            dialogs = self.cad.dialogs()
            if dialogs:
                self.h.state = "modal: " + str(dialogs)[:180]
        raise Reject("catia_timeout", self.h.state)

    def process_job(self, j):
        job = j["id"]
        epoch = j["epoch"]
        slot = self.h.slot
        route = f"/job/{job}/{epoch}/{slot}"
        self.h.current = j["item"]
        with tempfile.TemporaryDirectory(dir=self.root, prefix=f"job-{job}-") as tmp:
            folder = Path(tmp)
            self.remote.fetch(j["plan_hash"], folder / "plan.json")
            self.remote.fetch(j["ref_hash"], folder / "reference.step")
            self.h.check(job)
            self.remote.post(route + "/start")
            self.h.state = "building"
            try:
                self.pipe.send((j, str(folder)))
                ans = self.wait(self.cfg.get("timeout_seconds", 120), job)
            except (Reject, EOFError, psutil.Error) as e:
                self.stop_cad()
                self.remote.post(
                    route + "/fail",
                    dict(reason=getattr(e, "reason", "runner_exited"), detail=str(e), retry=True),
                )
                return False
            if not ans.get("ok"):
                self.stop_cad()
                logging.error("job %s %s", job, ans)
                self.remote.post(route + "/fail", ans)
                return False
            self.h.state = "uploading"
            package = folder / "bundle.zip"
            with zipfile.ZipFile(package, "w", zipfile.ZIP_STORED) as z:
                for f in FILES:
                    z.write(folder / f, f)
            for attempt in range(3):
                try:
                    self.remote.upload(f"/result/{job}/{epoch}/{slot}", package)
                    break
                except httpx.TransportError:
                    if attempt == 2:
                        raise
            return True

    def cycle(self):
        if self.slotfile.exists():
            # No previous supervisor is alive (named mutex below). Its Job Object
            # killed CNEXT. If a recorded pid is still the same process, retain the slot.
            prev = load(self.slotfile)
            if "pid" in prev:
                try:
                    if psutil.Process(prev["pid"]).create_time() == prev["born"]:
                        raise Reject("previous_session_still_alive")
                except psutil.NoSuchProcess:
                    pass
            self.remote.post("/release/" + prev["nonce"])
            self.slotfile.unlink()
        telemetry = dict(
            host=socket.gethostname(),
            version=VERSION,
            catia="idle",
            current=None,
            cpu=psutil.cpu_percent(),
            memory_percent=psutil.virtual_memory().percent,
            free_disk=shutil.disk_usage(self.root).free,
        )
        if not self.remote.post("/available", telemetry)["work"]:
            return
        nonce = str(uuid.uuid4())
        write_json(self.slotfile, {"nonce": nonce})
        resp = self.remote.post(f"/slot/{self.lane}", {"nonce": nonce})
        if not resp["slot"]:
            self.remote.post("/available", telemetry | {"catia": "waiting_for_session_slot"})
            self.slotfile.unlink()
            return
        self.h = Heart(self.remote, nonce, self.root, self.cfg)
        try:
            self.cad = Session(self.cfg)
            write_json(
                self.slotfile,
                dict(
                    nonce=nonce, pid=self.cad.pid, born=psutil.Process(self.cad.pid).create_time()
                ),
            )
            self.pipe, child = mp.Pipe()
            self.process = mp.Process(
                target=runner, args=(child, self.cad.nonce, self.cfg), daemon=True
            )
            self.process.start()
            child.close()
            ready = self.wait(self.cfg.get("startup_seconds", 100) + 5)
            if not ready.get("ready"):
                self.remote.post(
                    "/available",
                    telemetry
                    | {
                        "catia": "startup_or_license_unavailable",
                        "detail": ready.get("detail", ""),
                    },
                )
                raise Reject("catia_start_unavailable", ready)
            self.remote.post("/profile/" + nonce, ready["build_contract"])
            count = 0
            while count < self.cfg.get("recycle_after", 300):
                self.h.check()
                self.h.state = "ready"
                self.h.current = None
                jobs = self.remote.post(
                    "/lease/" + nonce,
                    {
                        "count": min(
                            self.cfg.get("batch", 1), self.cfg.get("recycle_after", 300) - count
                        )
                    },
                )
                if not jobs:
                    # Release idle license so paused or empty hosts do not occupy all slots.
                    break
                with self.h.lock:
                    self.h.jobs = {j["id"]: j["epoch"] for j in jobs}
                for j in jobs:
                    if not self.process_job(j):
                        return
                    with self.h.lock:
                        self.h.jobs.pop(j["id"], None)
                    count += 1
        finally:
            self.h.stop.set()
            self.stop_cad()
            self.remote.post("/release/" + nonce)
            self.slotfile.unlink(missing_ok=True)

    def serve(self):
        import win32event, win32api

        self.mutex = win32event.CreateMutex(None, True, f"Local\\CATIA-Dataset-Farm-{self.lane}")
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
            except Exception:
                logging.exception("lane %s", self.lane)
            time.sleep(self.cfg.get("poll_seconds", 15))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("config", type=Path)
    parser.add_argument("--lane", type=int)
    args = parser.parse_args()
    cfg = load(args.config)
    if args.lane is not None:
        return Lane(cfg, args.lane).serve()
    import subprocess, sys

    children = {}
    try:
        while True:
            for lane in range(cfg.get("sessions_per_host", 1)):
                if lane not in children or children[lane].poll() is not None:
                    children[lane] = subprocess.Popen(
                        [sys.executable, "-m", "farm.worker", str(args.config), "--lane", str(lane)]
                    )
            time.sleep(5)
    finally:
        for p in children.values():
            p.terminate()


if __name__ == "__main__":
    main()
