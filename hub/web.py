"""Phone-friendly log over the camp Wi-Fi.

    uvicorn hub.web:app --host 0.0.0.0 --port 80
"""
from __future__ import annotations

import csv
import io
import re
import shutil
import tempfile
import threading
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from pydantic import BaseModel

from . import config, db
from .pipeline import read_status

STATIC = Path(__file__).parent / "static"

app = FastAPI(title="Camp radio hub", docs_url=None, redoc_url=None)
_local = threading.local()


def conn():
    """One connection per worker thread: sqlite3 connections must not be shared."""
    c = getattr(_local, "conn", None)
    if c is None:
        c = _local.conn = db.connect(config.load()["paths"]["db"])
    return c


def _row(r) -> dict:
    d = dict(r)
    d.pop("path", None)
    d["has_audio"] = Path(r["path"]).exists()
    return d


@app.get("/", response_class=HTMLResponse)
def index():
    return (STATIC / "index.html").read_text()


@app.get("/api/calls")
def calls(q: str = "", label: str = "", grp: str = "", starred: bool = False,
          after_id: int = 0, before_ts: float = 0, limit: int = Query(100, le=500)):
    where, args = [], []
    if q.strip():
        fq = db.fts_query(q)
        if fq:
            where.append("c.id IN (SELECT rowid FROM calls_fts WHERE calls_fts MATCH ?)")
            args.append(fq)
    if label:
        where.append("c.label = ?"); args.append(label)
    if grp:
        where.append("c.grp = ?"); args.append(grp)
    if starred:
        where.append("c.starred = 1")
    if after_id:
        where.append("c.id > ?"); args.append(after_id)
    if before_ts:
        where.append("c.ts < ?"); args.append(before_ts)
    sql = "SELECT * FROM calls c"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY c.ts DESC LIMIT ?"
    args.append(limit)
    return [_row(r) for r in conn().execute(sql, args)]


@app.get("/api/updated")
def updated(since: float):
    """Calls whose text or status changed since `since` (for live refresh)."""
    rows = conn().execute("SELECT * FROM calls WHERE updated > ? ORDER BY ts DESC LIMIT 200", (since,))
    return {"now": time.time(), "calls": [_row(r) for r in rows]}


@app.get("/api/events")
def events(kind: str = "", after_id: int = 0, limit: int = Query(100, le=500)):
    sql, args = "SELECT * FROM events WHERE id > ?", [after_id]
    if kind:
        sql += " AND kind = ?"; args.append(kind)
    sql += " ORDER BY ts DESC LIMIT ?"; args.append(limit)
    return [dict(r) for r in conn().execute(sql, args)]


@app.get("/audio/{call_id}")
def audio(call_id: int):
    r = conn().execute("SELECT path FROM calls WHERE id=?", (call_id,)).fetchone()
    if not r or not Path(r["path"]).exists():
        raise HTTPException(404, "audio not found (it may have been pruned)")
    return FileResponse(r["path"])


class CallEdit(BaseModel):
    text: str | None = None
    starred: bool | None = None


@app.post("/api/calls/{call_id}")
def edit_call(call_id: int, body: CallEdit):
    c = conn()
    r = c.execute("SELECT text, text_orig FROM calls WHERE id=?", (call_id,)).fetchone()
    if not r:
        raise HTTPException(404)
    if body.text is not None:
        orig = r["text_orig"] if r["text_orig"] is not None else r["text"]
        c.execute("UPDATE calls SET text=?, text_orig=?, updated=? WHERE id=?",
                  (body.text.strip(), orig, time.time(), call_id))
    if body.starred is not None:
        c.execute("UPDATE calls SET starred=?, updated=? WHERE id=?", (int(body.starred), time.time(), call_id))
    c.commit()
    return _row(c.execute("SELECT * FROM calls WHERE id=?", (call_id,)).fetchone())


@app.post("/api/calls/{call_id}/retranscribe")
def retranscribe(call_id: int):
    c = conn()
    cur = c.execute("UPDATE calls SET status='pending', want_big=1, updated=? WHERE id=?", (time.time(), call_id))
    c.commit()
    if not cur.rowcount:
        raise HTTPException(404)
    return {"ok": True}


def _cpu_temp() -> float | None:
    try:
        return int(Path("/sys/class/thermal/thermal_zone0/temp").read_text()) / 1000
    except (OSError, ValueError):
        return None


@app.get("/api/status")
def status():
    cfg = config.load()
    sd = cfg["paths"].get("status_dir", "/run/camphub")
    du = shutil.disk_usage(Path(cfg["paths"]["db"]).parent if Path(cfg["paths"]["db"]).parent.exists() else "/")
    last = conn().execute("SELECT ts, label FROM calls ORDER BY ts DESC LIMIT 1").fetchone()
    counts = conn().execute(
        "SELECT grp, COUNT(*) n FROM calls WHERE ts > ? GROUP BY grp", (time.time() - 86400,)
    ).fetchall()
    return {
        "now": time.time(),
        "power": read_status(sd, "power"),
        "pipeline": read_status(sd, "pipeline"),
        "recorder": read_status(sd, "recorder"),
        "mesh": read_status(sd, "mesh"),
        "weather": read_status(sd, "weather"),
        "disk_free_gb": round(du.free / 1e9, 1),
        "cpu_temp_c": _cpu_temp(),
        "last_call": dict(last) if last else None,
        "calls_24h": {r["grp"]: r["n"] for r in counts},
        "channels": sorted(config.channel_index().keys()),
    }


@app.get("/api/export/{day}.zip")
def export(day: str):
    """One day (UTC) of audio + a CSV of calls and events, for your own records."""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        raise HTTPException(400, "day must be YYYY-MM-DD")
    start = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()
    end = start + 86400
    c = conn()
    rows = c.execute("SELECT * FROM calls WHERE ts >= ? AND ts < ? ORDER BY ts", (start, end)).fetchall()
    evs = c.execute("SELECT * FROM events WHERE ts >= ? AND ts < ? ORDER BY ts", (start, end)).fetchall()
    tmp = tempfile.SpooledTemporaryFile(max_size=50 * 1024 * 1024)
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_STORED) as z:  # audio is already compressed
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["utc", "label", "group", "freq", "duration_s", "km", "status", "text", "file"])
        for r in rows:
            p = Path(r["path"])
            w.writerow([datetime.fromtimestamp(r["ts"], timezone.utc).isoformat(), r["label"], r["grp"],
                        r["freq"], r["duration"], r["km"], r["status"], r["text"], p.name])
            if p.exists():
                z.write(p, f"audio/{p.name}")
        z.writestr("calls.csv", buf.getvalue())
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["utc", "kind", "source", "message"])
        for e in evs:
            w.writerow([datetime.fromtimestamp(e["ts"], timezone.utc).isoformat(), e["kind"], e["source"], e["message"]])
        z.writestr("events.csv", buf.getvalue())
    tmp.seek(0)
    return StreamingResponse(tmp, media_type="application/zip",
                             headers={"Content-Disposition": f'attachment; filename="camphub-{day}.zip"'})
