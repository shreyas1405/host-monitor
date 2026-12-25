"""SQLite history, incidents and alert state for monitor.py."""
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, List, Optional

DB_PATH = Path("data") / "monitor.db"

SCHEMA = """
PRAGMA journal_mode = WAL;
CREATE TABLE IF NOT EXISTS results (
    id INTEGER PRIMARY KEY,
    ts REAL NOT NULL,
    target TEXT NOT NULL,
    status TEXT NOT NULL,
    rtt_ms REAL,
    error TEXT
);
CREATE INDEX IF NOT EXISTS results_target_ts ON results (target, ts);
CREATE INDEX IF NOT EXISTS results_ts ON results (ts);
CREATE TABLE IF NOT EXISTS incidents (
    id INTEGER PRIMARY KEY,
    target TEXT NOT NULL,
    started REAL NOT NULL,
    ended REAL,
    alerted REAL,
    error TEXT
);
CREATE INDEX IF NOT EXISTS incidents_target ON incidents (target, alerted);
CREATE UNIQUE INDEX IF NOT EXISTS one_open_incident ON incidents (target) WHERE ended IS NULL;
"""


def iso(ts: Optional[float]) -> Optional[str]:
    return None if ts is None else datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


@contextmanager
def _database() -> Iterator[sqlite3.Connection]:
    """One connection per operation, so any thread may call in. Commits unless an error is raised."""
    connection = sqlite3.connect(DB_PATH)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def init() -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with _database() as db:
        db.executescript(SCHEMA)


def record(ts: float, target: str, status: str, rtt_ms: Optional[float], error: Optional[str],
           cooldown: float) -> Optional[str]:
    """Save one result and update its incident.

    Returns "ALERT" or "RECOVERY" when one should be sent, "SUPPRESSED" for a failed check
    that must not alert, and otherwise None.

    An outage alerts once. If the target already alerted within the cooldown, the alert
    waits, and is sent later only if the target is still down. Recovery is announced only
    for outages that were announced.
    """
    with _database() as db:
        db.execute("INSERT INTO results (ts, target, status, rtt_ms, error) VALUES (?, ?, ?, ?, ?)",
                   (ts, target, status, rtt_ms, error))
        incident = db.execute("SELECT id, alerted FROM incidents WHERE target = ? AND ended IS NULL",
                              (target,)).fetchone()
        if status == "UP":
            if incident is None:
                return None
            db.execute("UPDATE incidents SET ended = ? WHERE id = ?", (ts, incident["id"]))
            return "RECOVERY" if incident["alerted"] is not None else None

        last_alert = db.execute("SELECT max(alerted) FROM incidents WHERE target = ?", (target,)).fetchone()[0]
        if incident is None:
            incident_id = db.execute("INSERT INTO incidents (target, started, error) VALUES (?, ?, ?)",
                                     (target, ts, error)).lastrowid
        elif incident["alerted"] is not None:
            return "SUPPRESSED"
        else:
            incident_id = incident["id"]
        if last_alert is not None and ts - last_alert < cooldown:
            return "SUPPRESSED"
        db.execute("UPDATE incidents SET alerted = ? WHERE id = ?", (ts, incident_id))
        return "ALERT"


def uptime_percent(target: str, last: int = 100) -> float:
    with _database() as db:
        value = db.execute(
            "SELECT avg(status = 'UP') * 100 FROM"
            " (SELECT status FROM results WHERE target = ? ORDER BY ts DESC LIMIT ?)", (target, last)).fetchone()[0]
    return value or 0.0


def history(target: Optional[str], limit: int) -> List[dict]:
    with _database() as db:
        rows = db.execute("SELECT ts, target, status, rtt_ms, error FROM results"
                          " WHERE ? IS NULL OR target = ? ORDER BY ts DESC, id DESC LIMIT ?", (target, target, limit))
        return [{"time": iso(r["ts"]), "target": r["target"], "status": r["status"],
                 "rtt_ms": r["rtt_ms"], "error": r["error"]} for r in rows]


def incidents(limit: int) -> List[dict]:
    with _database() as db:
        rows = db.execute("SELECT * FROM incidents ORDER BY started DESC, id DESC LIMIT ?", (limit,))
        return [{"target": r["target"], "started": iso(r["started"]), "ended": iso(r["ended"]),
                 "alerted": iso(r["alerted"]), "error": r["error"]} for r in rows]


def prune(before: float) -> None:
    """Delete results and finished incidents older than the given time."""
    with _database() as db:
        db.execute("DELETE FROM results WHERE ts < ?", (before,))
        db.execute("DELETE FROM incidents WHERE ended < ?", (before,))
