"""Turn one radio clip into text with whisper.cpp."""
from __future__ import annotations

import logging
import os
import re
import subprocess
import tempfile
import urllib.request
import uuid
from pathlib import Path

log = logging.getLogger("camphub.transcribe")

# Whisper's usual inventions on static or silence.
HALLUCINATIONS = {
    "you", "thank you", "thanks for watching", "thank you for watching",
    "bye", "so", "okay", "the end", "subtitles by the amara.org community",
}
TAG_RE = re.compile(r"\[[^\]]*\]|\([^)]*\)|\*[^*]*\*")  # [BLANK_AUDIO], (static), *beep*
SPACE_RE = re.compile(r"\s+")

# "k 23", "km 23", "kilometre 23", "23 k", "23 km", "23 kilometres"; not the 4 in "10-4 k"
_KM_WORDS = r"(?:k|km|kms|klick|klicks|kilomet(?:er|re)s?)"
KM_RE = re.compile(
    rf"\b{_KM_WORDS}\s*(\d{{1,3}})\b(?!-\d)|(?<![\d-])(\d{{1,3}})\s*{_KM_WORDS}\b", re.IGNORECASE
)

TMP_DIR = "/dev/shm" if os.path.isdir("/dev/shm") else None  # keep scratch off the SD card


def clean_text(raw: str) -> str:
    text = TAG_RE.sub(" ", raw)
    text = SPACE_RE.sub(" ", text).strip()
    if text.lower().strip(" .!?,") in HALLUCINATIONS:
        return ""
    # Whisper sometimes loops a phrase; collapse 3+ repeats of the same sentence.
    parts = [p.strip() for p in re.split(r"(?<=[.!?])\s+", text) if p.strip()]
    out: list[str] = []
    for p in parts:
        if len(out) >= 2 and out[-1].lower() == p.lower() and out[-2].lower() == p.lower():
            continue
        out.append(p)
    return " ".join(out)


def extract_km(text: str) -> int | None:
    m = KM_RE.search(text)
    if not m:
        return None
    return int(m.group(1) or m.group(2))


def word_count(text: str) -> int:
    return len(re.findall(r"[A-Za-z0-9']+", text))


class Transcriber:
    def __init__(self, cfg: dict):
        self.cli = cfg.get("whisper_cli", "whisper-cli")
        self.model = cfg.get("model")
        self.big_model = cfg.get("big_model") or self.model
        self.threads = int(cfg.get("threads", 4))
        self.prompt = " ".join(str(cfg.get("prompt", "")).split())
        self.min_words = int(cfg.get("min_words", 2))
        # whisper-server keeps the model loaded: no 0.5-1 s reload per clip.
        self.server_url = cfg.get("server_url") or None
        self.vad_model = cfg.get("vad_model") or None

    def available(self, big: bool = False) -> bool:
        if self.server_url and not big:
            return True  # the server holds its own model; run() falls back to the CLI if it is down
        model = self.big_model if big else self.model
        return Path(self.cli).exists() and model is not None and Path(model).exists()

    def _via_server(self, wav: str) -> str:
        boundary = uuid.uuid4().hex
        fields = {"response_format": "text", "temperature": "0"}
        if self.prompt:
            fields["prompt"] = self.prompt
        body = b""
        for k, v in fields.items():
            body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n").encode()
        body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"a.wav\"\r\n"
                 "Content-Type: audio/wav\r\n\r\n").encode()
        body += Path(wav).read_bytes() + f"\r\n--{boundary}--\r\n".encode()
        req = urllib.request.Request(self.server_url, data=body, method="POST",
                                     headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        with urllib.request.urlopen(req, timeout=300) as r:
            return r.read().decode("utf-8", "replace")

    def _via_cli(self, wav: str, model: str) -> str:
        cmd = [self.cli, "-m", model, "-f", wav, "-l", "en", "-t", str(self.threads), "-nt", "-np"]
        if self.prompt:
            cmd += ["--prompt", self.prompt]
        if self.vad_model and Path(self.vad_model).exists():
            cmd += ["--vad", "-vm", self.vad_model]
        return subprocess.run(cmd, capture_output=True, text=True, timeout=600, check=True).stdout

    def _to_wav(self, src: Path, dst: str) -> None:
        # Radio voice sits in 300-3000 Hz; cutting the rest removes most NFM hiss.
        subprocess.run(
            ["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", str(src),
             "-af", "highpass=f=300,lowpass=f=3000,dynaudnorm=f=150:g=15",
             "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", dst],
            check=True, timeout=60,
        )

    def run(self, src: Path, big: bool = False) -> tuple[str, str, str]:
        """Returns (status, text, model_name). status: done | no_speech."""
        model = self.big_model if big else self.model
        with tempfile.NamedTemporaryFile(suffix=".wav", dir=TMP_DIR) as tmp:
            self._to_wav(src, tmp.name)
            raw = None
            if self.server_url and not big:
                try:
                    raw = self._via_server(tmp.name)
                except OSError as e:  # server restarting: fall back, slower but works
                    log.warning("whisper-server unavailable (%s); using whisper-cli", e)
            if raw is None:
                raw = self._via_cli(tmp.name, model)
        text = clean_text(raw)
        name = Path(model).name
        if word_count(text) < self.min_words:
            return "no_speech", text, name
        return "done", text, name
