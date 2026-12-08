"""The boss on the MacBook: database, HTTP for the workers, discovery and the live panel.

    python -m farm.boss                     start the farm and open the panel
    python -m farm.boss <catalog command>   manifest / ingest / report / archive with the
                                            same database (see README)

Everything lives in ~/CATIA-Farm (override with FARM_HOME).
"""

import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

HOME = Path(os.getenv("FARM_HOME", Path.home() / "CATIA-Farm")).expanduser()
HTTP_PORT = int(os.getenv("FARM_PORT", "8765"))
REPO = "VladimirGarmanov/catia-AI"
CATALOG = {"manifest", "ingest", "report", "archive", "init"}
SETTINGS = """{
  "worker": {
    "batch": 20,
    "sessions_per_host": 1,
    "timeout_seconds": 180,
    "recycle_after": 150,
    "max_rss_mb": 8192,
    "standard": "iso",
    "dpi": 180
  },
  "min_free_gb": 20
}
"""


def code_version():
    """The farm-branch commit workers must run. 'dirty' blocks updates until committed."""
    root = Path(__file__).resolve().parent.parent
    try:
        sha = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True,
                             text=True, check=True).stdout.strip()
        dirty = subprocess.run(["git", "-C", str(root), "status", "--porcelain", "--", "farm",
                                "requirements-worker.txt"], capture_output=True, text=True).stdout
        return ("dirty" if dirty.strip() else sha), sha
    except (OSError, subprocess.CalledProcessError):
        return "unpinned", None


def environment():
    """Start the embedded PostgreSQL and point every module at ~/CATIA-Farm."""
    import pgserver

    HOME.mkdir(parents=True, exist_ok=True)
    settings = HOME / "farm-settings.json"
    if not settings.exists():
        settings.write_text(SETTINGS, encoding="utf8")
    server = pgserver.get_server(HOME / "db")
    version, _ = code_version()
    os.environ.update(
        DATABASE_URL=server.get_uri(),
        FARM_DATA=str(HOME / "data"),
        FARM_SETTINGS=str(settings),
        FARM_VERSION=version,
        FARM_REPO=os.getenv("FARM_REPO", REPO),
    )
    return server


def snapshot():
    from . import queue as q, storage
    from .api import settings

    with q.db() as c:
        counts = {r["status"]: r["n"] for r in c.execute(
            "SELECT status,count(*) n FROM jobs GROUP BY status")}
        workers = c.execute("""SELECT w.name,w.paused,w.telemetry,
            extract(epoch FROM now()-w.seen) AS age,
            (SELECT count(*) FROM jobs j WHERE j.worker=w.name AND status='done') AS done_total,
            (SELECT count(*) FROM jobs j WHERE j.worker=w.name AND status='failed') AS failed_total,
            (SELECT count(*) FROM jobs j WHERE j.worker=w.name AND status='done'
              AND finished>now()-interval '1 hour') AS rate
            FROM workers w ORDER BY w.name""").fetchall()
        reasons = c.execute("""SELECT reason,count(*) n FROM jobs WHERE status='failed'
            GROUP BY reason ORDER BY n DESC LIMIT 8""").fetchall()
        events = c.execute("""SELECT e.ts,e.worker,e.code,j.dataset||'/'||j.item AS item
            FROM events e LEFT JOIN jobs j ON j.id=e.job ORDER BY e.id DESC LIMIT 10""").fetchall()
        paused = c.execute("SELECT paused FROM settings").fetchone()["paused"]
    for w in workers:
        w["age"] = None if w["age"] is None else float(w["age"])
    cfg = settings()
    storage.ROOT.mkdir(parents=True, exist_ok=True)
    warning = None
    if cfg["version"] == "dirty":
        warning = "в ветке farm есть незакоммиченные изменения: машины не обновятся, пока их не закоммитить и запушить"
    elif cfg["version"] == "unpinned":
        warning = "начальник запущен не из git: машины не будут обновляться автоматически"
    from .discovery import local_ip

    return dict(
        counts=counts,
        workers=workers,
        reasons=reasons,
        events=events,
        paused=paused,
        rate_per_hour=float(sum(w["rate"] for w in workers)),
        free_gb=shutil.disk_usage(storage.ROOT).free / 1024**3,
        min_free_gb=cfg["min_free_gb"],
        version=cfg["version"],
        address=f"http://{local_ip()}:{HTTP_PORT}",
        warning=warning,
    )


def act(key):
    from . import queue as q

    with q.db() as c:
        if key == "p":
            c.execute("UPDATE settings SET paused=NOT paused")
        elif key == "r":
            c.execute("""UPDATE jobs SET status='pending',attempts=0,reason=NULL,detail=NULL
                WHERE status='failed' AND plan_hash IS NOT NULL AND ref_hash IS NOT NULL""")


def keys(stop, pressed):
    """Single-key commands without Enter (macOS/Linux terminal)."""
    import select
    import termios
    import tty

    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd)
        while not stop.is_set():
            if select.select([sys.stdin], [], [], 0.2)[0]:
                pressed.append(sys.stdin.read(1).lower())
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


def serve():
    import uvicorn
    from rich.console import Console
    from rich.live import Live

    from . import discovery
    from .api import app
    from .look import boss_screen

    server = uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=HTTP_PORT, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    stop = threading.Event()
    threading.Thread(target=discovery.serve, args=(HTTP_PORT, stop), daemon=True).start()
    awake = None
    if sys.platform == "darwin":  # keep the MacBook from sleeping while the farm runs
        awake = subprocess.Popen(["caffeinate", "-dimsu", "-w", str(os.getpid())])
    while not server.started:
        time.sleep(0.1)
    pressed = []
    if sys.stdin.isatty():
        threading.Thread(target=keys, args=(stop, pressed), daemon=True).start()
    console = Console()
    try:
        with Live(boss_screen(snapshot()), console=console, screen=True, refresh_per_second=2) as live:
            while True:
                while pressed:
                    key = pressed.pop(0)
                    if key == "q":
                        return
                    act(key)
                live.update(boss_screen(snapshot()))
                time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        server.should_exit = True
        if awake:
            awake.terminate()


def main():
    global HOME
    if len(sys.argv) > 1 and sys.argv[1] == "probe":
        HOME = HOME / "probe"  # the probe is its own campaign
    environment()
    if len(sys.argv) > 1 and sys.argv[1] in CATALOG:
        from . import catalog

        return catalog.main()
    if len(sys.argv) > 1 and sys.argv[1] == "probe":
        from . import probe

        return probe.boss_main(sys.argv[2:], HOME)
    serve()


if __name__ == "__main__":
    main()
