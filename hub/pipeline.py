"""Recorder watcher + transcription worker.

Thread 1 (intake): picks up finished clips from RTLSDR-Airband, drops key-ups,
files them by day, logs them, and fires instant alerts (e.g. any SAR call).
Thread 2 (worker): transcribes the queue, party traffic first, newest first,
then runs keyword alerts on the text.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from . import config, db
from .alerts import Notifier, Rules
from .gen_airband import in_hours, parse_hours
from .transcribe import Transcriber, extract_km

log = logging.getLogger("camphub.pipeline")

POWER_STALE_SECONDS = 120   # hub.power writes a reading every 10 s
AUDIO_EXT = {".mp3", ".wav", ".ogg", ".opus", ".flac"}
NAME_RE = re.compile(r"^(?P<label>[^_]+)_(?P<d>\d{8})_(?P<t>\d{6})")


def parse_name(path: Path) -> tuple[str, float | None]:
    """'RR-12_20261210_223015.mp3' -> ('RR-12', unix_ts). ts None if unparseable."""
    m = NAME_RE.match(path.name)
    if not m:
        return path.stem.split("_")[0], None
    dt = datetime.strptime(m["d"] + m["t"], "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
    return m["label"], dt.timestamp()


def probe_duration(path: Path) -> float | None:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", str(path)],
            capture_output=True, text=True, timeout=20, check=True,
        ).stdout.strip()
        return float(out)
    except (subprocess.SubprocessError, ValueError):
        return None


def read_status(status_dir: str, name: str) -> dict:
    try:
        with open(Path(status_dir) / f"{name}.json") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def write_status(status_dir: str, name: str, data: dict) -> None:
    d = Path(status_dir)
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / f".{name}.json.tmp"
    tmp.write_text(json.dumps(data))
    os.replace(tmp, d / f"{name}.json")


def unique_dest(dest: Path) -> Path:
    if not dest.exists():
        return dest
    for i in range(1, 1000):
        cand = dest.with_name(f"{dest.stem}-{i}{dest.suffix}")
        if not cand.exists():
            return cand
    raise RuntimeError(f"too many files named like {dest}")


class Intake:
    def __init__(self, cfg: dict, notifier: Notifier, rules: Rules):
        p = cfg["paths"]
        r = cfg.get("recorder", {})
        self.rec = Path(p["recordings"])
        self.archive = Path(p["archive"])
        self.db_path = p["db"]
        self.settle = float(r.get("settle_seconds", 2.0))
        self.min_dur = float(r.get("min_duration", 0.7))
        self.delete_short = bool(r.get("delete_short", True))
        self.keep_days = int(r.get("keep_days", 60))
        self.channels_path = p.get("channels")
        self._channels_mtime = None
        self.channels: dict[str, dict] = {}
        self.reload_channels()
        self.notifier = notifier
        self.rules = rules
        self._sizes: dict[Path, tuple[int, float]] = {}
        self._last_prune = 0.0

    def reload_channels(self) -> None:
        """Re-read channels.yaml when it changes, so a channel added in camp gets
        its group and priority straight away (the recorder picks it up too).
        A file that does not parse keeps the last good list."""
        try:
            m = os.stat(self.channels_path).st_mtime if self.channels_path else None
        except OSError:
            m = None
        if self.channels and m == self._channels_mtime:
            return
        self._channels_mtime = m
        try:
            self.channels = config.channel_index(config.load_channels(self.channels_path))
        except Exception as e:
            log.error("could not read the channel list, keeping the old one: %s", e)

    def ready_files(self, now: float | None = None) -> list[Path]:
        """Clips that have stopped growing for `settle` seconds."""
        now = now or time.time()
        ready, seen = [], {}
        try:
            entries = list(os.scandir(self.rec))
        except FileNotFoundError:
            return []
        for e in entries:
            p = Path(e.path)
            if not e.is_file() or p.suffix.lower() not in AUDIO_EXT or p.name.startswith("."):
                continue
            st = e.stat()
            sig = (st.st_size, st.st_mtime)
            seen[p] = sig
            if self._sizes.get(p) == sig and now - st.st_mtime >= self.settle and st.st_size > 0:
                ready.append(p)
        self._sizes = seen
        return sorted(ready, key=lambda q: seen[q][1])

    def handle(self, conn, src: Path) -> int | None:
        label, ts = parse_name(src)
        dur = probe_duration(src)
        if ts is None:
            ts = src.stat().st_mtime - (dur or 0)
        if dur is not None and dur < self.min_dur:
            if self.delete_short:
                src.unlink(missing_ok=True)
            else:
                shutil.move(str(src), str(unique_dest(self.archive / "short" / src.name)))
            return None
        self.reload_channels()
        ch = self.channels.get(label, {})
        day = datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")
        dest = unique_dest(self.archive / day / src.name)
        dest.parent.mkdir(parents=True, exist_ok=True)
        grp = ch.get("group", "other")
        call_id = db.add_call(
            conn, ts=ts, label=label, grp=grp, freq=ch.get("freq"),
            priority=int(ch.get("priority", 2)), path=dest, duration=dur,
        )
        # Logged first, moved second: after a power cut the clip is still in
        # the recordings folder, gets the same name, and the insert is a no-op.
        shutil.move(str(src), str(dest))
        if call_id is None:
            # Already logged before a power cut. The worker may have looked for
            # the audio before this move and given up: queue it again.
            call_id = db.requeue_missing(conn, dest)
        if call_id and grp in self.rules.always:
            secs = f"{dur:.0f} s" if dur else "?"
            self.notifier.send(f"{label}: radio traffic", f"{grp.upper()} call on {label}, {secs}",
                               priority="high", tags="rotating_light")
        return call_id

    def prune(self, now: float | None = None) -> int:
        """Delete day folders older than keep_days. The text log stays."""
        now = now or time.time()
        if self.keep_days <= 0 or now - self._last_prune < 3600:
            return 0
        self._last_prune = now
        cutoff = datetime.fromtimestamp(now - self.keep_days * 86400, timezone.utc).strftime("%Y-%m-%d")
        n = 0
        if self.archive.exists():
            for d in self.archive.iterdir():
                if d.is_dir() and re.fullmatch(r"\d{4}-\d{2}-\d{2}", d.name) and d.name < cutoff:
                    shutil.rmtree(d, ignore_errors=True)
                    n += 1
        return n

    def loop(self, stop: threading.Event):
        conn = db.connect(self.db_path)
        self.rec.mkdir(parents=True, exist_ok=True)
        while not stop.is_set():
            try:
                for f in self.ready_files():
                    self.handle(conn, f)
                self.prune()
            except Exception:
                log.exception("intake error")
            stop.wait(0.5)


class Worker:
    def __init__(self, cfg: dict, notifier: Notifier, rules: Rules, transcriber: Transcriber | None = None):
        self.cfg = cfg
        self.db_path = cfg["paths"]["db"]
        self.status_dir = cfg["paths"].get("status_dir", "/run/camphub")
        t = cfg.get("transcribe", {})
        self.enabled = bool(t.get("enabled", True))
        self.low_v = float(t.get("low_battery_volts", 0) or 0)
        try:
            self.defer_hours = parse_hours(t.get("defer_hours"))
        except ValueError as e:  # a typo must never stop intake or SAR alerts
            log.error("ignoring transcribe.defer_hours: %s", e)
            self.defer_hours = None
        self.clock = datetime.now
        self.tr = transcriber or Transcriber(t)
        self.notifier = notifier
        self.rules = rules

    def battery_low(self) -> bool:
        if not self.low_v:
            return False
        st = read_status(self.status_dir, "power")
        v, ts = st.get("volts"), st.get("ts")
        # A reading the battery monitor has not refreshed is not trusted: if the
        # monitor stopped after a low reading, road calls would wait forever.
        if v is None or ts is None or time.time() - ts > POWER_STALE_SECONDS:
            return False
        return v < self.low_v

    def night(self) -> bool:
        return self.defer_hours is not None and in_hours(self.defer_hours, self.clock().time())

    def deferring(self) -> bool:
        """True when only priority-1 (party/SAR) calls should be transcribed now:
        battery low, or inside the night window set by transcribe.defer_hours."""
        return self.night() or self.battery_low()

    def step(self, conn) -> bool:
        """Process one queued call. Returns False when there was nothing to do."""
        # While deferring, only party/SAR calls are picked, so a waiting road
        # call can never block them (big-model re-runs included).
        row = db.next_pending(conn, max_priority=1 if self.deferring() else None)
        if row is None:
            return False
        big = bool(row["want_big"])
        # A "Better" re-run of a call that already has text must never lose it:
        # if the re-run cannot happen or finds nothing, the old text stays.
        keep = big and bool(row["text"])
        if not self.enabled or not self.tr.available(big=big):
            db.keep_text(conn, row["id"]) if keep else db.set_result(conn, row["id"], status="skipped")
            return True
        path = Path(row["path"])
        if not path.exists():
            if keep:
                db.keep_text(conn, row["id"])
            else:
                db.set_result(conn, row["id"], status="error", text=db.MISSING_AUDIO)
            return True
        try:
            status, text, model = self.tr.run(path, big=big)
        except Exception as e:
            log.warning("transcription failed for %s: %s", path, e)
            db.keep_text(conn, row["id"]) if keep else db.set_result(conn, row["id"], status="error")
            return True
        if keep and status != "done":
            db.keep_text(conn, row["id"])
            return True
        km = extract_km(text) if text else None
        db.set_result(conn, row["id"], status=status, text=text, model=model, km=km)
        if status == "done" and not big:   # a re-run was already alerted on the first pass
            reasons = self.rules.reasons(label=row["label"], grp=row["grp"], text=text, km=km)
            if reasons:
                db.add_event(conn, "alert", f"{row['label']}: {text}", source=row["label"],
                             data={"call_id": row["id"], "reasons": reasons})
                self.notifier.send(f"{row['label']} ({'; '.join(reasons)})", text,
                                   priority="high" if row["grp"] in ("sar", "party") else "default",
                                   tags="radio")
        return True

    def loop(self, stop: threading.Event):
        conn = db.connect(self.db_path)
        while not stop.is_set():
            try:
                busy = self.step(conn)
                write_status(self.status_dir, "pipeline", {
                    "ts": time.time(), "queue": db.pending_count(conn),
                    "battery_low": self.battery_low(),
                    "night_defer": self.night(),
                })
            except Exception:
                log.exception("worker error")
                busy = False
            if not busy:
                stop.wait(1.0)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    cfg = config.load()
    a = cfg.get("alerts", {})
    notifier = Notifier(a.get("ntfy_url"), a.get("dedupe_seconds", 60))
    rules = Rules(a)
    db.connect(cfg["paths"]["db"]).close()  # create schema once before threads start
    stop = threading.Event()
    threads = [
        threading.Thread(target=Intake(cfg, notifier, rules).loop, args=(stop,), name="intake"),
        threading.Thread(target=Worker(cfg, notifier, rules).loop, args=(stop,), name="worker"),
    ]
    for t in threads:
        t.start()
    try:
        while all(t.is_alive() for t in threads):
            time.sleep(5)
    except KeyboardInterrupt:
        pass
    stop.set()
    for t in threads:
        t.join(timeout=10)
    return 1  # systemd restarts us if a thread died


if __name__ == "__main__":
    raise SystemExit(main())
