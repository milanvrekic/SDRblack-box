"""Environment Canada weather alerts for the camp area, when Starlink is up.

Weatheradio Canada (162.4-162.55 MHz) shut down in March 2026, so alerts
come from the MSC GeoMet API over the internet. With no internet this does
nothing; your inReach forecast is the backup.

Field names in the API response are read defensively: check the first real
alert on the Pi (`python -m hub.weather --once -v`) and adjust if needed.
"""
from __future__ import annotations

import argparse
import json
import logging
import time
import urllib.parse
import urllib.request

from . import config, db
from .alerts import Notifier
from .pipeline import write_status

log = logging.getLogger("camphub.weather")


def _first(props: dict, *keys, default=""):
    for k in keys:
        v = props.get(k)
        if v not in (None, ""):
            return v
    return default


def summarize(feature: dict) -> tuple[str, str, str, str]:
    """(key, title, area, text) from one GeoJSON feature. `key` identifies one
    issue of one alert for one area, so an update or a new alert next week
    alerts again but the same one never repeats."""
    p = feature.get("properties") or {}
    issued = _first(p, "publication_datetime", "sent", "issued", "effective_datetime")
    fid = str(feature.get("id") or _first(p, "id", "identifier", "alert_id"))
    title = _first(p, "alert_name_en", "alert_short_name_en", "headline_en", "headline", "event_en", "event",
                   default="Weather alert")
    area = _first(p, "feature_name_en", "area_desc_en", "area_en", "area")
    text = _first(p, "alert_text_en", "description_en", "description", "text_en")
    key = f"{title}|{area}|{issued}" if issued else fid
    return key, str(title), str(area), " ".join(str(text).split())[:600]


def fetch(url: str, bbox: list[float]) -> list[dict]:
    q = urllib.parse.urlencode({"f": "json", "lang": "en", "limit": 100,
                                "bbox": ",".join(str(x) for x in bbox)})
    with urllib.request.urlopen(f"{url}?{q}", timeout=20) as r:
        return json.load(r).get("features", [])


def check(conn, notifier: Notifier, w: dict) -> int:
    """Returns number of new alerts logged."""
    new = 0
    for f in fetch(w["url"], w["bbox"]):
        key, title, area, text = summarize(f)
        msg = f"{title}{' - ' + area if area else ''}"
        if db.add_event(conn, "weather", msg, source="ECCC", data={"text": text},
                        ext_id=f"eccc:{key}"):
            new += 1
            notifier.send(title, f"{area}\n{text}"[:900], priority="high", tags="cloud_with_lightning")
    return new


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("-v", action="store_true", help="print raw properties of the first alert")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    cfg = config.load()
    w = cfg.get("weather", {})
    if not w.get("enabled", True):
        return 0
    if args.v:
        feats = fetch(w["url"], w["bbox"])
        print(json.dumps(feats[0]["properties"] if feats else {}, indent=2))
        return 0
    conn = db.connect(cfg["paths"]["db"])
    a = cfg.get("alerts", {})
    notifier = Notifier(a.get("ntfy_url"), a.get("dedupe_seconds", 60))
    status_dir = cfg["paths"].get("status_dir", "/run/camphub")
    while True:
        try:
            n = check(conn, notifier, w)
            write_status(status_dir, "weather", {"online": True, "ts": time.time(), "new": n})
        except Exception as e:  # offline is normal in camp
            log.info("weather check skipped: %s", e)
            write_status(status_dir, "weather", {"online": False, "ts": time.time()})
        if args.once:
            return 0
        time.sleep(int(w.get("interval_minutes", 15)) * 60)


if __name__ == "__main__":
    raise SystemExit(main())
