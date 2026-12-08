"""The window on every school computer: finds the boss, keeps the code in step, runs lanes.

    python -m farm.agent <install-root>

Exit code 3 means "new code installed, start me again" (bootstrap.py does that).
"""

import io
import json
import os
import socket
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

import httpx

from . import discovery
from .common import load, write_json
from .look import worker_screen
from .worker import DEFAULTS

UPDATED = 3


class Agent:
    def __init__(self, root):
        self.root = Path(root)
        self.spool = self.root / "spool"
        self.spool.mkdir(parents=True, exist_ok=True)
        local = self.root / "worker.json"
        self.local = load(local) if local.is_file() else {}
        self.name = self.local.get("name") or os.environ.get("COMPUTERNAME") or socket.gethostname()
        self.code = Path(__file__).resolve().parent.parent
        self.version = self.code.name if (self.root / "app") in self.code.parents else "dev"
        self.boss = self.local.get("boss")
        self.hello = None
        self.problem = "looking for the boss on the network"
        self.lanes = {}
        self.stop = threading.Event()

    # --- boss and code version ----------------------------------------------------------

    def contact(self):
        """Reach the boss (rediscovering it if its address changed) and read its settings."""
        candidates = [self.boss] if self.boss else []
        if not self.local.get("boss"):
            found = discovery.find(timeout=3)
            if found and found not in candidates:
                candidates.insert(0, found)
        for url in candidates:
            try:
                r = httpx.get(url + "/hello", timeout=5)
                r.raise_for_status()
                hello = r.json()
                if hello.get("farm") == "catia":
                    self.boss, self.hello = url, hello
                    write_json(self.spool / "boss.json", {"url": url})
                    return True
            except (httpx.HTTPError, ValueError):
                continue
        self.hello = None
        return False

    def update_needed(self):
        wanted = (self.hello or {}).get("version", "unpinned")
        return wanted not in ("unpinned", "dirty") and self.version != "dev" and wanted != self.version

    def update(self):
        """Download exactly the boss's commit from GitHub and switch to it."""
        sha, repo = self.hello["version"], self.hello.get("repo")
        if not repo:
            raise RuntimeError("the boss did not say which GitHub repository to use")
        self.problem = f"downloading version {sha[:8]} from GitHub"
        r = httpx.get(f"https://codeload.github.com/{repo}/zip/{sha}", timeout=300,
                      follow_redirects=True)
        if r.status_code == 404:
            raise RuntimeError(f"version {sha[:8]} is not on GitHub yet: push the farm branch on the boss")
        r.raise_for_status()
        target = self.root / "app" / sha
        staging = self.root / "app" / (sha + ".partial")
        if staging.exists():
            import shutil

            shutil.rmtree(staging)
        with zipfile.ZipFile(io.BytesIO(r.content)) as z:
            top = z.namelist()[0].split("/")[0]
            for member in z.infolist():
                if not member.filename.startswith(top + "/") or member.is_dir():
                    continue
                dest = staging / member.filename[len(top) + 1 :]
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(z.read(member))
        if not target.exists():
            staging.rename(target)
        (self.root / "current.tmp").write_text(sha, encoding="utf8")
        (self.root / "current.tmp").replace(self.root / "current")

    # --- lanes ------------------------------------------------------------------------

    def config(self):
        cfg = DEFAULTS | (self.hello or {}).get("worker", {}) | self.local
        cfg |= dict(name=self.name, spool=str(self.spool), code_version=self.version)
        write_json(self.spool / "config.json", cfg)
        return cfg

    def supervise(self, cfg):
        for lane in range(int(cfg.get("sessions_per_host", 1))):
            p = self.lanes.get(lane)
            if p is None or p.poll() is not None:
                self.lanes[lane] = subprocess.Popen(
                    [sys.executable, "-m", "farm.worker", str(self.spool / "config.json"),
                     "--lane", str(lane)],
                    cwd=self.code,
                    stdout=subprocess.DEVNULL,
                    stderr=open(self.spool / f"lane-{lane}.err", "ab"),
                )

    def stop_lanes(self):
        for p in self.lanes.values():
            p.terminate()
        for p in self.lanes.values():
            try:
                p.wait(15)
            except subprocess.TimeoutExpired:
                p.kill()
        self.lanes.clear()

    def tell_boss(self, text):
        """Before any lane runs, the boss panel still learns why this computer waits."""
        if not self.boss:
            return
        try:
            httpx.post(self.boss + "/available", json={"state": text, "version": self.version},
                       headers={"X-Worker": self.name}, timeout=5)
        except httpx.HTTPError:
            pass

    def loop(self):
        last_contact = 0
        while not self.stop.is_set():
            if time.monotonic() - last_contact > 15 or not self.hello:
                if self.contact():
                    self.problem = None
                else:
                    self.problem = "boss not found: is the MacBook awake and on this network?"
                last_contact = time.monotonic()
            if self.hello and self.update_needed():
                self.stop_lanes()
                try:
                    self.update()
                    self.stop.set()
                    return UPDATED
                except Exception as e:
                    self.problem = f"update failed: {e}"
                    self.tell_boss(self.problem)
                    self.stop.wait(60)
                    continue
            if self.hello:
                self.supervise(self.config())
            self.stop.wait(2)
        return 0

    def lane_states(self):
        out = []
        for status in sorted(self.spool.glob("*/status.json")):
            try:
                out.append(json.loads(status.read_text(encoding="utf8")))
            except (OSError, ValueError):
                continue
        return out


def main():
    root = Path(sys.argv[1]) if len(sys.argv) > 1 else Path.cwd()
    agent = Agent(root)
    if os.name == "nt":
        import ctypes

        ctypes.windll.kernel32.SetConsoleTitleW(f"CATIA Farm · {agent.name}")
    result = {}
    runner = threading.Thread(target=lambda: result.update(code=agent.loop()), daemon=True)
    runner.start()
    from rich.console import Console
    from rich.live import Live

    console = Console()
    try:
        with Live(worker_screen(agent), console=console, refresh_per_second=4, screen=True) as live:
            while runner.is_alive():
                live.update(worker_screen(agent))
                time.sleep(0.25)
    except KeyboardInterrupt:
        agent.stop.set()
    finally:
        agent.stop_lanes()
    sys.exit(result.get("code", 0))


if __name__ == "__main__":
    main()
