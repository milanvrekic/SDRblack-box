"""Decide which calls and events alert, and push them to ntfy."""
from __future__ import annotations

import logging
import re
import threading
import time
import urllib.request

log = logging.getLogger("camphub.alerts")


def _word_re(words: list[str]) -> re.Pattern | None:
    words = [w.strip() for w in words if w and w.strip()]
    if not words:
        return None
    alt = "|".join(re.escape(w).replace(r"\ ", r"\s+") for w in sorted(words, key=len, reverse=True))
    return re.compile(rf"\b(?:{alt})\b", re.IGNORECASE)


class Rules:
    def __init__(self, cfg: dict):
        self.always = set(cfg.get("always_alert_groups") or [])
        kw = cfg.get("keywords") or {}
        self.any_re = _word_re(kw.get("any") or [])
        self.group_re = {g: _word_re(w or []) for g, w in kw.items() if g != "any"}
        self.km_watch = cfg.get("road_km_watch") or []

    def reasons(self, *, label: str, grp: str, text: str, km: int | None) -> list[str]:
        out = []
        if grp in self.always:
            out.append(f"{grp.upper()} traffic")
        for rx in (self.any_re, self.group_re.get(grp)):
            if rx and text:
                hits = sorted({" ".join(m.group(0).lower().split()) for m in rx.finditer(text)})
                if hits:
                    out.append("keyword: " + ", ".join(hits))
        if km is not None:
            for w in self.km_watch:
                if w.get("label") in (None, label) and w.get("min", -1) <= km <= w.get("max", 10**6):
                    out.append(f"km {km} near camp")
        return out


class Notifier:
    """Fire-and-forget ntfy push with de-duplication. Never blocks the caller."""

    def __init__(self, url: str | None, dedupe_seconds: float = 60):
        self.url = url
        self.dedupe = dedupe_seconds
        self._recent: dict[str, float] = {}
        self._lock = threading.Lock()

    def send(self, title: str, message: str, *, priority: str = "default", tags: str = "") -> bool:
        if not self.url:
            return False
        key = f"{title}|{message}"
        now = time.time()
        with self._lock:
            self._recent = {k: t for k, t in self._recent.items() if now - t < self.dedupe}
            if key in self._recent:
                return False
            self._recent[key] = now
        threading.Thread(target=self._post, args=(title, message, priority, tags), daemon=True).start()
        return True

    def _post(self, title, message, priority, tags):
        # HTTP headers must be latin-1; keep titles plain.
        safe_title = title.encode("latin-1", "replace").decode("latin-1")
        req = urllib.request.Request(
            self.url, data=message.encode("utf-8"), method="POST",
            headers={"Title": safe_title, "Priority": priority, "Tags": tags},
        )
        for attempt in range(3):
            try:
                urllib.request.urlopen(req, timeout=5).read()
                return
            except Exception as e:  # ntfy down or still starting
                log.warning("ntfy push failed (%s), attempt %d", e, attempt + 1)
                time.sleep(2 * (attempt + 1))
