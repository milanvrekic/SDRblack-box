"""Log bear-alarm triggers from the Meshtastic base node (USB) and push them.

The base node keeps driving its own siren; this only records and forwards.
"""
from __future__ import annotations

import logging
import threading
import time

from . import config, db
from .alerts import Notifier
from .pipeline import write_status

log = logging.getLogger("camphub.mesh")


def node_name(iface, from_id) -> str:
    try:
        u = (iface.nodes or {}).get(from_id, {}).get("user", {})
        return u.get("longName") or u.get("shortName") or str(from_id)
    except Exception:
        return str(from_id)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    cfg = config.load()
    m = cfg.get("mesh", {})
    if not m.get("enabled", True):
        log.info("mesh bridge disabled in config")
        return 0
    import meshtastic.serial_interface  # imported late: optional dependency
    from pubsub import pub

    status_dir = cfg["paths"].get("status_dir", "/run/camphub")
    conn = db.connect(cfg["paths"]["db"])
    lock = threading.Lock()
    a = cfg.get("alerts", {})
    notifier = Notifier(a.get("ntfy_url"), a.get("dedupe_seconds", 60))
    channels = set(m.get("channels", [0]))
    lost = threading.Event()

    def on_text(packet, interface):
        if packet.get("channel", 0) not in channels:
            return
        text = (packet.get("decoded") or {}).get("text", "").strip()
        if not text:
            return
        who = node_name(interface, packet.get("fromId"))
        with lock:
            db.add_event(conn, "alarm", f"{who}: {text}", source=who,
                         data={"from": packet.get("fromId"), "rssi": packet.get("rxRssi"),
                               "snr": packet.get("rxSnr"), "channel": packet.get("channel", 0)})
        notifier.send(f"Alarm: {who}", text, priority="urgent", tags="warning")
        log.info("alarm from %s: %s", who, text)

    def on_lost(interface=None):
        lost.set()

    pub.subscribe(on_text, "meshtastic.receive.text")
    pub.subscribe(on_lost, "meshtastic.connection.lost")

    was_connected = None
    while True:
        lost.clear()
        try:
            iface = meshtastic.serial_interface.SerialInterface(devPath=m.get("device") or None)
        except Exception as e:
            log.warning("no Meshtastic node on USB (%s); retrying in 15 s", e)
            write_status(status_dir, "mesh", {"connected": False, "ts": time.time()})
            if was_connected:
                with lock:
                    db.add_event(conn, "system", "Bear alarm base node disconnected", source="mesh")
                notifier.send("Alarm link lost", "The bear alarm base node is not connected to the hub.",
                              priority="high", tags="warning")
            was_connected = False
            time.sleep(15)
            continue
        log.info("connected to Meshtastic node")
        if was_connected is False:
            with lock:
                db.add_event(conn, "system", "Bear alarm base node connected", source="mesh")
        was_connected = True
        write_status(status_dir, "mesh", {"connected": True, "ts": time.time()})
        while not lost.wait(30):
            write_status(status_dir, "mesh", {"connected": True, "ts": time.time()})
        try:
            iface.close()
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
