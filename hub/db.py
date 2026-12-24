"""SQLite log: calls (radio transmissions) and events (alarms, weather, system).

WAL mode + synchronous=FULL: each commit is on disk before we move on, so a
power cut loses at most the call being processed.
"""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS calls (
    id        INTEGER PRIMARY KEY,
    ts        REAL NOT NULL,            -- start time, unix seconds UTC
    label     TEXT NOT NULL,
    grp       TEXT NOT NULL DEFAULT 'other',
    freq      REAL,
    priority  INTEGER NOT NULL DEFAULT 2,
    path      TEXT NOT NULL UNIQUE,     -- archived audio file
    duration  REAL,
    status    TEXT NOT NULL DEFAULT 'pending',  -- pending|done|no_speech|error|skipped
    text      TEXT NOT NULL DEFAULT '',
    text_orig TEXT,                      -- machine text before a manual edit
    model     TEXT,
    km        INTEGER,
    starred   INTEGER NOT NULL DEFAULT 0,
    want_big  INTEGER NOT NULL DEFAULT 0,  -- re-transcribe with the big model
    updated   REAL
);
CREATE INDEX IF NOT EXISTS calls_ts ON calls(ts DESC);
CREATE INDEX IF NOT EXISTS calls_queue ON calls(status, priority, ts);
CREATE INDEX IF NOT EXISTS calls_label ON calls(label, ts DESC);

CREATE VIRTUAL TABLE IF NOT EXISTS calls_fts USING fts5(
    text, label, content='calls', content_rowid='id'
);
CREATE TRIGGER IF NOT EXISTS calls_ai AFTER INSERT ON calls BEGIN
    INSERT INTO calls_fts(rowid, text, label) VALUES (new.id, new.text, new.label);
END;
CREATE TRIGGER IF NOT EXISTS calls_ad AFTER DELETE ON calls BEGIN
    INSERT INTO calls_fts(calls_fts, rowid, text, label) VALUES ('delete', old.id, old.text, old.label);
END;
CREATE TRIGGER IF NOT EXISTS calls_au AFTER UPDATE OF text, label ON calls BEGIN
    INSERT INTO calls_fts(calls_fts, rowid, text, label) VALUES ('delete', old.id, old.text, old.label);
    INSERT INTO calls_fts(rowid, text, label) VALUES (new.id, new.text, new.label);
END;

CREATE TABLE IF NOT EXISTS events (
    id      INTEGER PRIMARY KEY,
    ts      REAL NOT NULL,
    kind    TEXT NOT NULL,     -- alarm | weather | alert | power | system
    source  TEXT,
    message TEXT NOT NULL,
    data    TEXT,              -- JSON
    ext_id  TEXT UNIQUE        -- for de-duplicating external items (weather ids)
);
CREATE INDEX IF NOT EXISTS events_ts ON events(ts DESC);
"""


def connect(path: str | Path, readonly: bool = False) -> sqlite3.Connection:
    path = str(path)
    if readonly:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10, check_same_thread=False)
    else:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path, timeout=10, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.executescript(SCHEMA)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


def add_call(conn, *, ts, label, grp, freq, priority, path, duration, status="pending") -> int | None:
    cur = conn.execute(
        "INSERT OR IGNORE INTO calls(ts,label,grp,freq,priority,path,duration,status,updated)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (ts, label, grp, freq, priority, str(path), duration, status, time.time()),
    )
    conn.commit()
    return cur.lastrowid if cur.rowcount else None


MISSING_AUDIO = "audio file missing"


def requeue_missing(conn, path) -> int | None:
    """A call logged before a power cut whose clip has only now been filed:
    put it back in the queue if the worker already gave up on it.
    Returns the call id, or None if no such call is logged."""
    row = conn.execute("SELECT id FROM calls WHERE path=?", (str(path),)).fetchone()
    if row is None:
        return None
    conn.execute("UPDATE calls SET status='pending', text='', updated=? WHERE id=? AND status='error' AND text=?",
                 (time.time(), row["id"], MISSING_AUDIO))
    conn.commit()
    return row["id"]


def keep_text(conn, call_id) -> None:
    """A "Better" re-run that produced nothing: drop the request and keep the
    transcript the call already had."""
    conn.execute("UPDATE calls SET status='done', want_big=0, updated=? WHERE id=?", (time.time(), call_id))
    conn.commit()


def next_pending(conn, max_priority: int | None = None):
    """Highest priority first (1 before 2), then newest first so live traffic
    is never stuck behind a backlog. Big-model re-runs go last.
    max_priority=1 picks only party/SAR calls (used while deferring)."""
    sql, args = "SELECT * FROM calls WHERE status='pending'", []
    if max_priority is not None:
        sql += " AND priority <= ?"
        args.append(max_priority)
    sql += " ORDER BY want_big ASC, priority ASC, ts DESC LIMIT 1"
    return conn.execute(sql, args).fetchone()


def pending_count(conn) -> int:
    return conn.execute("SELECT COUNT(*) FROM calls WHERE status='pending'").fetchone()[0]


def set_result(conn, call_id, *, status, text="", model=None, km=None):
    conn.execute(
        "UPDATE calls SET status=?, text=?, model=?, km=?, want_big=0, updated=? WHERE id=?",
        (status, text, model, km, time.time(), call_id),
    )
    conn.commit()


def add_event(conn, kind, message, *, source=None, data=None, ext_id=None, ts=None) -> int | None:
    cur = conn.execute(
        "INSERT OR IGNORE INTO events(ts,kind,source,message,data,ext_id) VALUES (?,?,?,?,?,?)",
        (ts or time.time(), kind, source, message, json.dumps(data) if data is not None else None, ext_id),
    )
    conn.commit()
    return cur.lastrowid if cur.rowcount else None


def fts_query(q: str) -> str:
    """Turn free text into a safe FTS5 query: each word becomes a quoted prefix term."""
    words = [w.replace('"', "") for w in q.split() if w.strip('"')]
    return " ".join(f'"{w}"*' for w in words)
