"""Battery monitor (INA219 on I2C) with clean low-battery shutdown.

Runs as the camphub user; a polkit rule from setup.sh lets it power off. Writes /run/camphub/power.json for the
web page and the transcriber's battery saver.
"""
from __future__ import annotations

import logging
import subprocess
import time

from . import config, db
from .alerts import Notifier
from .pipeline import write_status

log = logging.getLogger("camphub.power")


def bus_volts(raw: bytes) -> float:
    """INA219 bus-voltage register (0x02): bits 15..3, 4 mV per bit, big-endian."""
    value = (raw[0] << 8) | raw[1]
    return (value >> 3) * 0.004


def read_volts(bus, addr: int) -> float:
    return bus_volts(bytes(bus.read_i2c_block_data(addr, 0x02, 2)))


class Monitor:
    def __init__(self, cfg: dict, conn, notifier: Notifier, shutdown=None):
        p = cfg.get("power", {})
        self.warn = float(p.get("warn_volts", 12.2))
        self.cut = float(p.get("shutdown_volts", 12.0))
        self.hold = float(p.get("shutdown_after_seconds", 120))
        self.conn, self.notifier = conn, notifier
        self.shutdown = shutdown or (lambda: subprocess.run(["systemctl", "poweroff"], check=False))
        self.low_since: float | None = None
        self.warned = False

    def update(self, volts: float, now: float | None = None) -> str:
        """Feed one reading. Returns 'ok', 'warn', 'low' or 'shutdown'."""
        now = now or time.time()
        if volts >= self.warn + 0.2:      # hysteresis: re-arm the warning after recovery
            self.warned = False
        if volts < self.cut:
            self.low_since = self.low_since or now
            if now - self.low_since >= self.hold:
                db.add_event(self.conn, "power", f"Battery {volts:.2f} V: shutting down to protect the log")
                self.notifier.send("Hub shutting down", f"Battery at {volts:.2f} V", priority="high", tags="battery")
                time.sleep(3)  # let the push go out
                self.shutdown()
                return "shutdown"
            return "low"
        self.low_since = None
        if volts < self.warn and not self.warned:
            self.warned = True
            db.add_event(self.conn, "power", f"Battery low: {volts:.2f} V")
            self.notifier.send("Battery low", f"{volts:.2f} V. Transcription of road traffic is paused.",
                               priority="default", tags="battery")
            return "warn"
        return "ok"


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    cfg = config.load()
    p = cfg.get("power", {})
    if not p.get("enabled", True):
        return 0
    status_dir = cfg["paths"].get("status_dir", "/run/camphub")
    try:
        from smbus2 import SMBus
        bus = SMBus(int(p.get("i2c_bus", 1)))
        addr = int(p.get("ina219_address", 0x40))
        read_volts(bus, addr)
    except Exception as e:
        log.warning("no INA219 battery sensor found (%s); battery monitoring off", e)
        write_status(status_dir, "power", {"volts": None, "ts": time.time(), "sensor": False})
        return 0
    a = cfg.get("alerts", {})
    mon = Monitor(cfg, db.connect(cfg["paths"]["db"]), Notifier(a.get("ntfy_url"), 600))
    readings: list[float] = []
    while True:
        try:
            readings = (readings + [read_volts(bus, addr)])[-5:]  # 5-sample median smooths load spikes
            v = sorted(readings)[len(readings) // 2]
            state = mon.update(v)
            write_status(status_dir, "power", {"volts": round(v, 3), "state": state, "ts": time.time(), "sensor": True})
            if state == "shutdown":
                time.sleep(60)  # the Pi is going down; if it somehow is not, ask again in a minute
                continue
        except Exception:
            log.exception("battery read failed")
        time.sleep(10)


if __name__ == "__main__":
    raise SystemExit(main())
