"""Local observations for the paper rehearsal. No producer can resume a mission."""

from __future__ import annotations

from datetime import datetime, timedelta
import re
import sqlite3

from forven.research_missions import shadow_schema
from forven.research_missions import events, policy
from forven.research_missions.models import MissionError

install_schema = shadow_schema.install_signals
MIN_GAP = timedelta(minutes=5)
MAX_GAP = timedelta(minutes=12)
# Fixed messages are shared by classification and restored receipt checks.
DECISIONS = {
    "signal_expired": ("hold", "This observation expired before delivery. Check the inputs again."),
    "data_missing": ("hold", "The blocked comparison still lacks complete local inputs."),
    "data_ready": ("observe", "Local input checks passed for this blocker. Recheck the mission before resuming."),
    "data_unverified": ("hold", "The blocked comparison's original inputs could not be verified."),
    "queue_unverified": ("hold", "Queue or capacity evidence is missing, stale or inconsistent."),
    "queue_paused": ("hold", "A pause or operating restriction affects the creation queue."),
    "queue_unavailable": ("hold", "Check service and worker availability before studying queue limits."),
    "queue_busy": ("hold", "The waiting work does not have verified spare capacity."),
    "queue_gap": ("hold", "Work is waiting despite observed capacity. No supported replay matches this situation."),
    "queue_prior": ("hold", "A comparable queue study already exists. Review its evidence before repeating it."),
    "queue_replay": ("hold", "Inspect the two-versus-four creation limit replay. It cannot establish the cause of this delay."),
    "queue_idle": ("observe", "No matching work was waiting at the latest queue check."),
}


def _emit(conn: sqlite3.Connection, item: dict, now: str) -> None:
    key, version = item["key"], item["version"]
    mission_id = None if key == "creation" else key
    inserted = conn.execute("""
        INSERT INTO research_shadow_signals(subject,version,mission_id,code,fingerprint,created_at)
        VALUES(?,?,?,?,?,?)
    """, (key, version, mission_id, item["code"], item["fingerprint"], now))
    events.enqueue(conn, source="signal", sequence=inserted.lastrowid, source_id=key, version=version,
                   mission_id=mission_id, created_at=now)


def _valid(item: dict, family: str) -> bool:
    return (item["code"] in DECISIONS and item["code"].startswith(family)
            and re.fullmatch(r"[a-f0-9]{64}", item["fingerprint"]) is not None)


def record_readiness(conn: sqlite3.Connection, samples: list[dict], now: str) -> None:
    from forven.research_missions import shadow_readiness

    for item in samples:
        key, version = item["key"], item["version"]
        if not _valid(item, "data_") or not shadow_readiness.current(conn, key, version):
            continue
        if not shadow_readiness.unchanged(conn, item):
            raise MissionError("Local inputs changed during the check. Refresh before retrying.", 409)
        last = conn.execute("""
            SELECT s.version,s.code,s.fingerprint,s.sequence,q.state,r.created_at AS delivered,
                   COALESCE(v.last_at,s.created_at) AS observed
            FROM research_shadow_signals s
            LEFT JOIN research_outbox q ON q.consumer=? AND q.source='signal' AND q.sequence=s.sequence
            LEFT JOIN research_delivery_receipts r ON r.outbox_id=q.id
            LEFT JOIN research_shadow_seen v ON v.subject=s.subject AND v.sequence=s.sequence
            WHERE s.subject=? ORDER BY s.sequence DESC LIMIT 1
        """, (events.CONSUMER, key)).fetchone()
        expired = (last and last["delivered"] and
                   datetime.fromisoformat(last["delivered"]) - datetime.fromisoformat(last["observed"]) > MAX_GAP)
        if last is None or last[:3] != (version, item["code"], item["fingerprint"]) or expired:
            _emit(conn, item, now)
        elif last["state"] in ("pending", "leased"):
            conn.execute("""
                INSERT INTO research_shadow_seen(subject,sequence,last_at) VALUES(?,?,?)
                ON CONFLICT(subject) DO UPDATE SET sequence=excluded.sequence,last_at=excluded.last_at
            """, (key, last["sequence"], now))


def record_pressure(conn: sqlite3.Connection, sample: dict | None, now: str) -> None:
    """Require two independent times with the same workload and effective settings."""
    row = conn.execute("SELECT * FROM research_shadow_pressure WHERE id=1").fetchone()
    at = datetime.fromisoformat(now)
    if row and at <= datetime.fromisoformat(row["last_at"]):
        return
    # Only a matching continuation or the clean drain of one original
    # slot can keep a confirmation usable. An outage breaks the interval.
    if not sample or sample["code"] not in ("queue_gap", "queue_replay"):
        conn.execute("DELETE FROM research_shadow_seen WHERE subject='creation'")
    if sample is None:
        if row:
            if row["confirmed"]:
                _emit(conn, {"key": "creation", "version": 1, "code": "queue_idle",
                             "fingerprint": row["fingerprint"]}, now)
            conn.execute("DELETE FROM research_shadow_pressure WHERE id=1")
        return
    if (sample["key"] != "creation" or sample["version"] != 1 or not _valid(sample, "queue_")
            or sample["code"] == "queue_idle"):
        raise ValueError("Unsupported creation queue observation")
    code, digest = sample["code"], sample["fingerprint"]
    if (not row or row["code"] != code or row["fingerprint"] != digest
            or at - datetime.fromisoformat(row["last_at"]) > MAX_GAP):
        if code != "queue_gap" or not row or row["code"] != "queue_replay" or not row["confirmed"]:
            conn.execute("DELETE FROM research_shadow_seen WHERE subject='creation'")
        conn.execute("""INSERT INTO research_shadow_pressure(id,code,fingerprint,first_at,last_at,confirmed)
                        VALUES(1,?,?,?,?,0) ON CONFLICT(id) DO UPDATE SET code=excluded.code,
                        fingerprint=excluded.fingerprint,first_at=excluded.first_at,last_at=excluded.last_at,confirmed=0""",
                     (code, digest, now, now))
        return
    confirmed = bool(row["confirmed"])
    if not confirmed and at - datetime.fromisoformat(row["first_at"]) >= MIN_GAP:
        _emit(conn, sample, now)
        confirmed = True
    if confirmed and code == "queue_replay":
        # The next sample may be the draining slot. Keep this timestamp
        # attached to the original signal even when pressure changes shape.
        conn.execute("""
            INSERT INTO research_shadow_seen(subject,sequence,last_at)
            SELECT subject,sequence,? FROM research_shadow_signals
            WHERE subject='creation' AND code=? AND fingerprint=? AND created_at>=?
            ORDER BY sequence DESC LIMIT 1
            ON CONFLICT(subject) DO UPDATE SET sequence=excluded.sequence,last_at=excluded.last_at
        """, (now, code, digest, row["first_at"]))
    conn.execute("UPDATE research_shadow_pressure SET last_at=?,confirmed=? WHERE id=1", (now, int(confirmed)))


def classify(conn: sqlite3.Connection, row: sqlite3.Row) -> str:
    """A delayed event is a historical observation, never a current permission."""
    item = conn.execute("""
        SELECT code,fingerprint,EXISTS(SELECT 1 FROM research_shadow_signals next
            WHERE next.subject=s.subject AND next.sequence>s.sequence) AS replaced
        FROM research_shadow_signals s WHERE sequence=? AND subject=? AND version=? AND mission_id IS ?
          AND created_at=?
    """, (row["sequence"], row["source_id"], row["version"], row["mission_id"], row["created_at"])).fetchone()
    if not item or item["code"] not in DECISIONS:
        return "unknown"
    if item["replaced"]:
        return "older"
    seen = row["created_at"]
    if row["mission_id"] is not None:
        from forven.research_missions import shadow_readiness

        if not item["code"].startswith("data_"):
            return "unknown"
        if not shadow_readiness.current(conn, row["mission_id"], row["version"]):
            return "older"
        recheck = conn.execute("SELECT last_at FROM research_shadow_seen WHERE subject=? AND sequence=?",
                               (row["source_id"], row["sequence"])).fetchone()
        if recheck:
            seen = recheck["last_at"]
    elif row["source_id"] != "creation" or not item["code"].startswith("queue_"):
        return "unknown"
    else:
        pressure = conn.execute("SELECT * FROM research_shadow_pressure WHERE id=1").fetchone()
        if item["code"] == "queue_idle":
            if pressure:
                return "older"
        elif (not pressure or not pressure["confirmed"] or pressure["code"] != item["code"]
              or pressure["fingerprint"] != item["fingerprint"] or pressure["first_at"] > seen):
            return "older"
        else:
            seen = pressure["last_at"]
    observed = datetime.fromisoformat(seen)
    age = datetime.fromisoformat(policy.now()) - observed
    if observed < datetime.fromisoformat(row["created_at"]) or age < timedelta(0):
        return "unknown"
    if age > MAX_GAP:
        return "signal_expired"
    return item["code"]


def pressure_status(conn: sqlite3.Connection) -> dict | None:
    """Show the sampling interval, never the queue contents or configuration."""
    row = conn.execute("SELECT first_at,last_at,confirmed,code FROM research_shadow_pressure WHERE id=1").fetchone()
    if not row:
        return None
    first, last = (datetime.fromisoformat(row[k]) for k in ("first_at", "last_at"))
    age = datetime.fromisoformat(policy.now()) - last
    state = "confirmed" if row["confirmed"] else "waiting"
    if first > last or not timedelta(0) <= age <= MAX_GAP:
        state = "stale"
    # The original receipt can have scrolled out of the delivery history.
    code = row["code"]
    if code not in DECISIONS or not code.startswith("queue_") or code == "queue_idle":
        raise ValueError("Unknown queue condition")
    return {"first_at": first.isoformat(), "last_at": last.isoformat(), "state": state,
            "reason": DECISIONS[code][1] if state == "confirmed" else None}
