import os
import uuid
from contextlib import contextmanager
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .common import Reject, require

TTL = int(os.getenv("LEASE_SECONDS", "300"))
MAX = int(os.getenv("MAX_ATTEMPTS", "3"))
# Every school computer has its own CATIA licence, so the slot limit is only a safety cap.
SLOTS = int(os.getenv("SESSION_LIMIT", "1000"))
# A slot whose machine has not sent a heartbeat for this long is treated as gone.
SLOT_STALE = int(os.getenv("SLOT_STALE_SECONDS", str(3 * TTL)))


@contextmanager
def db():
    with psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row) as c:
        yield c


def init():
    require(min(TTL, MAX, SLOTS) > 0, "invalid_config")
    with db() as c:
        c.execute(Path(__file__).with_name("db.sql").read_text())


def reserve(c, worker, lane):
    c.execute("SELECT id FROM settings WHERE id=1 FOR UPDATE")
    c.execute("INSERT INTO workers(name) VALUES(%s) ON CONFLICT DO NOTHING", (worker,))
    if c.execute(
        "SELECT settings.paused OR workers.paused AS p FROM settings,workers WHERE name=%s",
        (worker,),
    ).fetchone()["p"]:
        return None
    # Reservations survive a network partition. A stale process may still hold a DSLS token.
    if c.execute("SELECT count(*) AS n FROM slots").fetchone()["n"] >= SLOTS:
        return None
    token = uuid.uuid4()
    row = c.execute(
        "INSERT INTO slots(token,worker,lane) VALUES(%s,%s,%s) ON CONFLICT DO NOTHING RETURNING token",
        (token, worker, lane),
    ).fetchone()
    return str(row["token"]) if row else None


def check_slot(c, worker, token):
    if not c.execute(
        "SELECT 1 FROM slots WHERE worker=%s AND token=%s FOR SHARE", (worker, token)
    ).fetchone():
        raise Reject("slot_lost")


def boot_grace(c):
    """The boss was asleep or restarting: give every live lease a fresh TTL.

    Workers keep building while the boss is away and upload when it returns;
    expiring their leases at boot would throw that finished work away.
    """
    c.execute(
        """UPDATE jobs SET deadline=clock_timestamp()+%s*interval '1 second'
        WHERE status='leased' AND publication IS NULL""",
        (TTL,),
    )
    c.execute("UPDATE slots SET last_seen=now()")


def reap_slots(c):
    """Forget slots of machines that went silent (switched off, unplugged, reimaged)."""
    gone = c.execute(
        "DELETE FROM slots WHERE last_seen < now() - %s*interval '1 second' RETURNING token,worker",
        (SLOT_STALE,),
    ).fetchall()
    for r in gone:
        c.execute(
            """UPDATE jobs SET deadline=clock_timestamp() WHERE slot=%s AND status='leased'
            AND publication IS NULL""",
            (r["token"],),
        )
    return gone


def release_unstarted(c, r):
    """Return a leased job the worker never attempted, without charging an attempt."""
    c.execute(
        """UPDATE jobs SET status='pending',deadline=NULL,slot=NULL,reason=NULL,detail=NULL
        WHERE id=%s""",
        (r["id"],),
    )
    event(c, r, "returned_unstarted")


def reap(c):
    reap_slots(c)
    rows = c.execute(
        """UPDATE jobs SET status=CASE WHEN started IS NOT NULL AND attempts >= %s THEN 'failed' ELSE 'pending' END,
        reason='lease_expired',deadline=NULL,slot=NULL WHERE status='leased' AND publication IS NULL
        AND deadline<=clock_timestamp() RETURNING id,epoch,worker""",
        (MAX,),
    )
    for r in rows.fetchall():
        event(c, r, "lease_expired")


def event(c, r, code, detail=""):
    c.execute(
        "INSERT INTO events(job,epoch,worker,code,detail) VALUES(%s,%s,%s,%s,%s)",
        (r["id"], r["epoch"], r["worker"], code, detail[:4000]),
    )


def lease(c, worker, token, count):
    # Take the exclusive slot lock directly to avoid concurrent lock upgrades.
    require(
        c.execute(
            "SELECT token FROM slots WHERE token=%s AND worker=%s FOR UPDATE", (token, worker)
        ).fetchone(),
        "slot_lost",
    )
    reap(c)
    existing = c.execute(
        "SELECT * FROM jobs WHERE slot=%s AND status='leased' ORDER BY id", (token,)
    ).fetchall()
    if existing:
        return [j for j in existing if not j["publication"]]
    if c.execute(
        "SELECT s.paused OR w.paused AS paused FROM settings s,workers w WHERE w.name=%s", (worker,)
    ).fetchone()["paused"]:
        return []
    return c.execute(
        """WITH pick AS (SELECT id FROM jobs WHERE status='pending'
        ORDER BY id LIMIT %s FOR UPDATE SKIP LOCKED)
        UPDATE jobs j SET status='leased',worker=%s,slot=%s,epoch=epoch+1,started=NULL,
        deadline=clock_timestamp()+%s*interval '1 second' FROM pick WHERE j.id=pick.id RETURNING j.*""",
        (count, worker, token, TTL),
    ).fetchall()


def fence(c, job, worker, token, epoch):
    r = c.execute(
        """SELECT * FROM jobs WHERE id=%s AND worker=%s AND slot=%s AND epoch=%s
        AND status='leased' AND publication IS NULL AND deadline>clock_timestamp() FOR UPDATE""",
        (job, worker, token, epoch),
    ).fetchone()
    require(r, "lease_lost")
    return r


def start(c, r):
    if r["started"] is None:
        c.execute(
            "UPDATE jobs SET started=clock_timestamp(),attempts=attempts+1 WHERE id=%s", (r["id"],)
        )
        event(c, r, "started")


def heartbeat(c, worker, token, telemetry, leases):
    check_slot(c, worker, token)
    c.execute("UPDATE slots SET last_seen=now() WHERE token=%s", (token,))
    c.execute(
        "UPDATE workers SET seen=now(),telemetry=%s WHERE name=%s", (Jsonb(telemetry), worker)
    )
    renewed = []
    for job, epoch in sorted(leases):
        row = c.execute(
            """UPDATE jobs SET deadline=clock_timestamp()+%s*interval '1 second'
            WHERE id=%s AND epoch=%s AND slot=%s AND status='leased' AND publication IS NULL
            AND deadline>clock_timestamp() RETURNING id""",
            (TTL, job, epoch, token),
        ).fetchone()
        if row:
            renewed.append(row["id"])
    return renewed


def fail(c, r, reason, detail, retry):
    event(c, r, reason, detail)
    require(r["started"] is not None, "not_started")
    if reason == "license_unavailable":
        c.execute(
            """UPDATE jobs SET status='pending',attempts=GREATEST(attempts-1,0),
               started=NULL,seconds=NULL,deadline=NULL,finished=NULL,reason=%s,detail=%s WHERE id=%s""",
            (reason, detail[:4000], r["id"]),
        )
        return
    status = "pending" if retry and r["attempts"] < MAX else "failed"
    c.execute(
        """UPDATE jobs SET status=%s,reason=%s,detail=%s,deadline=NULL,finished=now(),
        seconds=extract(epoch FROM now()-started) WHERE id=%s""",
        (status, reason, detail[:4000], r["id"]),
    )
