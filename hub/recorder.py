"""Run RTLSDR-Airband, one process per dongle, for the dongles scheduled on now.

A dongle with `hours: "05:00-21:00"` in channels.yaml is recorded only in
that window (Pi local time); outside it the dongle is not streaming, which
saves most of its power and the CPU that decodes it. Dongles without
`hours` are always on. Edits to channels.yaml are picked up within a minute.

Each dongle has its own rtl_airband process and config file. rtl_airband
exits when a dongle it was told about is missing, so with one shared process
a loose road dongle would also stop party and SAR recording. Separately, a
dongle that is unplugged, or switched by its schedule, never touches the
others.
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
from .alerts import Notifier
from .gen_airband import PlanError, render_each
from .pipeline import write_status

log = logging.getLogger("camphub.recorder")
CHECK_SECONDS = 20
FAST_CRASH_SECONDS = 60     # exiting sooner than this after a start counts as a failed start
FAST_CRASH_LIMIT = 3        # this many in a row: report the dongle as down
RETRY_SECONDS = 120         # and try it again this often


class Dongle:
    """One dongle's rtl_airband process and its start/crash bookkeeping."""

    def __init__(self, name: str):
        self.name = name
        self.text = ""              # the config it runs (or should run)
        self.proc = None
        self.started_at = 0.0
        self.fast_crashes = 0
        self.retry_at = 0.0
        self.down = False           # reported as not recording

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None


class Recorder:
    def __init__(self, cfg: dict, popen=subprocess.Popen, clock=datetime.now, notifier=None,
                 now=time.time):
        p = cfg["paths"]
        self.rec_dir = p["recordings"]
        self.channels_path = p.get("channels")
        self.status_dir = p.get("status_dir", "/run/camphub")
        self.bin = cfg.get("recorder", {}).get("airband_bin", "/usr/local/bin/rtl_airband")
        self.popen, self.clock, self.now = popen, clock, now
        self.notifier = notifier
        self.dongles: dict[str, Dongle] = {}    # scheduled on, in plan order
        self.plan_mtime = None

    @property
    def running(self) -> tuple[str, ...]:
        """Names of the dongles scheduled on (whether or not their process is up)."""
        return tuple(self.dongles)

    def conf_path(self, name: str) -> Path:
        return Path(self.status_dir) / f"rtl_airband-{name}.conf"

    def _plan_changed(self) -> bool:
        try:
            m = os.stat(self.channels_path).st_mtime if self.channels_path else None
        except OSError:
            m = None
        changed = m != self.plan_mtime
        self.plan_mtime = m
        return changed

    def _stop(self, d: Dongle) -> None:
        if d.alive():
            d.proc.send_signal(signal.SIGTERM)
            try:
                d.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                d.proc.kill()
        d.proc = None

    def stop(self) -> None:
        for d in self.dongles.values():
            self._stop(d)

    def _start(self, d: Dongle) -> None:
        Path(self.status_dir).mkdir(parents=True, exist_ok=True)
        conf = self.conf_path(d.name)
        tmp = conf.with_suffix(".tmp")
        tmp.write_text(d.text)
        os.replace(tmp, conf)
        d.proc = self.popen([self.bin, "-F", "-e", "-c", str(conf)])
        d.started_at = self.now()
        log.info("recording with: %s", d.name)

    def _reap(self, conn, d: Dongle) -> None:
        """Note a process that exited by itself, and report a dongle that keeps failing."""
        if d.proc is None or d.proc.poll() is None:
            return
        log.warning("rtl_airband for %s exited with %s", d.name, d.proc.returncode)
        fast = self.now() - d.started_at < FAST_CRASH_SECONDS
        d.fast_crashes = d.fast_crashes + 1 if fast else 0
        d.proc = None
        if d.fast_crashes >= FAST_CRASH_LIMIT:
            # Probably unplugged: back off instead of spinning, and say so once.
            d.retry_at = self.now() + RETRY_SECONDS
            d.fast_crashes = 0
            if not d.down:
                d.down = True
                msg = f"Dongle '{d.name}' is not recording: rtl_airband keeps exiting. Is it plugged in?"
                log.error(msg)
                db.add_event(conn, "system", msg, source="recorder")
                if self.notifier:
                    self.notifier.send("Dongle not recording", msg, priority="high", tags="warning")

    def _ensure(self, conn, d: Dongle) -> None:
        if d.alive():
            if d.down and self.now() - d.started_at >= FAST_CRASH_SECONDS:
                d.down = False
                db.add_event(conn, "system", f"Dongle '{d.name}' is recording again", source="recorder")
            return
        if self.now() >= d.retry_at:
            self._start(d)

    def _write_status(self) -> None:
        write_status(self.status_dir, "recorder", {
            "ts": time.time(),
            "dongles": [n for n, d in self.dongles.items() if not d.down],
            "down": [n for n, d in self.dongles.items() if d.down],
        })

    def tick(self, conn) -> tuple[str, ...]:
        """One scheduling pass. Returns the names of the dongles scheduled on.

        A broken channels.yaml never stops recording: the last good configs
        keep running (and are restarted if they crash) until the file is fixed."""
        plan_changed = self._plan_changed()
        for d in self.dongles.values():
            self._reap(conn, d)
        try:
            plan = config.load_channels(self.channels_path)
            want = render_each(plan, self.rec_dir, self.clock().time())
        except Exception as e:  # bad YAML, bad plan: keep the last good configs
            if plan_changed:
                log.error("channel plan problem: %s", e)
                db.add_event(conn, "system", f"Channel plan problem, still using the last good plan: {e}",
                             source="recorder")
            want = {n: d.text for n, d in self.dongles.items()}
        on = [n for n in want if n not in self.dongles]
        off = [n for n in self.dongles if n not in want]
        if on or off:
            msg = "; ".join(x for x in (f"on: {', '.join(sorted(on))}" if on else "",
                                        f"off: {', '.join(sorted(off))}" if off else "") if x)
            db.add_event(conn, "system", f"Recorder schedule ({msg})", source="recorder")
        for n in off:
            self._stop(self.dongles[n])
        dongles = {}
        for n, text in want.items():
            d = self.dongles.get(n) or Dongle(n)
            if d.text != text:          # new or edited: only this dongle restarts
                self._stop(d)
                d.text, d.retry_at = text, 0.0
            dongles[n] = d
        self.dongles = dongles
        for d in self.dongles.values():
            self._ensure(conn, d)
        self._write_status()
        return self.running


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    cfg = config.load()
    conn = db.connect(cfg["paths"]["db"])
    a = cfg.get("alerts", {})
    r = Recorder(cfg, notifier=Notifier(a.get("ntfy_url"), 600))
    signal.signal(signal.SIGTERM, lambda *a: (r.stop(), os._exit(0)))
    while True:
        try:
            r.tick(conn)
        except Exception:
            log.exception("scheduler error")
        time.sleep(CHECK_SECONDS)


if __name__ == "__main__":
    raise SystemExit(main())
