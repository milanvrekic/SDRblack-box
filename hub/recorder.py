"""Run RTLSDR-Airband with only the dongles scheduled on right now.

A dongle with `hours: "05:00-21:00"` in channels.yaml is recorded only in
that window (Pi local time); outside it the dongle is not streaming, which
saves most of its power and the CPU that decodes it. Dongles without
`hours` are always on. Edits to channels.yaml are picked up within a minute.
"""
from __future__ import annotations

import logging
import os
import signal
import subprocess
import time
from datetime import datetime
from pathlib import Path

from . import config, db
from .gen_airband import PlanError, active_dongles, render, validate
from .pipeline import write_status

log = logging.getLogger("camphub.recorder")
CHECK_SECONDS = 20


class Recorder:
    def __init__(self, cfg: dict, popen=subprocess.Popen, clock=datetime.now):
        p = cfg["paths"]
        self.rec_dir = p["recordings"]
        self.channels_path = p.get("channels")
        self.status_dir = p.get("status_dir", "/run/camphub")
        self.conf_path = Path(self.status_dir) / "rtl_airband.conf"
        self.bin = cfg.get("recorder", {}).get("airband_bin", "/usr/local/bin/rtl_airband")
        self.db_path = p["db"]
        self.popen, self.clock = popen, clock
        self.proc = None
        self.running: tuple[str, ...] = ()
        self.plan_mtime = None
        self.started_at = 0.0
        self.fast_crashes = 0

    def _plan_changed(self) -> bool:
        try:
            m = os.stat(self.channels_path).st_mtime if self.channels_path else None
        except OSError:
            m = None
        changed = m != self.plan_mtime
        self.plan_mtime = m
        return changed

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None

    def _start(self, want: tuple[str, ...]) -> None:
        if self.fast_crashes >= 3:
            # Probably a missing or unplugged dongle: back off instead of spinning.
            log.error("rtl_airband keeps exiting; is every dongle plugged in? waiting 2 min")
            time.sleep(120)
            self.fast_crashes = 0
        self.proc = self.popen([self.bin, "-F", "-e", "-c", str(self.conf_path)])
        self.started_at = time.time()
        self.running = want
        write_status(self.status_dir, "recorder", {"ts": time.time(), "dongles": list(want)})
        log.info("recording with: %s", ", ".join(want))

    def tick(self, conn) -> tuple[str, ...]:
        """One scheduling pass. Returns the names of dongles now recording.

        A broken channels.yaml never stops recording: the last good config
        keeps running (and is restarted if it crashes) until the file is fixed."""
        plan_changed = self._plan_changed()
        died = self.proc is not None and self.proc.poll() is not None
        if died:
            self.fast_crashes = self.fast_crashes + 1 if time.time() - self.started_at < 60 else 0
            log.warning("rtl_airband exited with %s", self.proc.returncode)
            self.proc = None
        try:
            plan = config.load_channels(self.channels_path)
            problems = validate(plan)
            if problems:
                raise PlanError("; ".join(problems))
            now = self.clock().time()
            want = tuple(d["name"] for d in active_dongles(plan, now))
        except Exception as e:  # bad YAML, bad plan: keep the last good config
            if plan_changed:
                log.error("channel plan problem: %s", e)
                db.add_event(conn, "system", f"Channel plan problem, still using the last good plan: {e}",
                             source="recorder")
            if died and self.running and self.conf_path.exists():
                self._start(self.running)
            return self.running
        if want == self.running and not plan_changed and not died:
            return self.running
        if want != self.running:
            on = sorted(set(want) - set(self.running))
            off = sorted(set(self.running) - set(want))
            msg = "; ".join(x for x in (f"on: {', '.join(on)}" if on else "",
                                        f"off: {', '.join(off)}" if off else "") if x)
            db.add_event(conn, "system", f"Recorder schedule ({msg})", source="recorder")
        text = render(plan, self.rec_dir, now) if want else None  # validated above: cannot fail
        self.stop()
        self.running = ()
        if not want:
            write_status(self.status_dir, "recorder", {"ts": time.time(), "dongles": []})
            return ()
        Path(self.status_dir).mkdir(parents=True, exist_ok=True)
        tmp = self.conf_path.with_suffix(".tmp")
        tmp.write_text(text)
        os.replace(tmp, self.conf_path)
        self._start(want)
        return want


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    cfg = config.load()
    conn = db.connect(cfg["paths"]["db"])
    r = Recorder(cfg)
    signal.signal(signal.SIGTERM, lambda *a: (r.stop(), os._exit(0)))
    while True:
        try:
            r.tick(conn)
        except Exception:
            log.exception("scheduler error")
        time.sleep(CHECK_SECONDS)


if __name__ == "__main__":
    raise SystemExit(main())
