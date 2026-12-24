"""Off-Pi tests: everything except the radio, whisper.cpp and the I2C sensor."""
from __future__ import annotations

import os
import subprocess
import threading
import time
from pathlib import Path

import pytest
import yaml

from hub import alerts, config, db, gen_airband, pipeline, power, transcribe, weather

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture()
def cfg(tmp_path, monkeypatch):
    c = yaml.safe_load((REPO / "config" / "hub.yaml").read_text())
    c["paths"] = {
        "recordings": str(tmp_path / "rec"), "archive": str(tmp_path / "audio"),
        "db": str(tmp_path / "camphub.db"), "status_dir": str(tmp_path / "run"),
        "channels": str(REPO / "config" / "channels.yaml"),
    }
    c["alerts"]["ntfy_url"] = None
    p = tmp_path / "hub.yaml"
    p.write_text(yaml.safe_dump(c))
    monkeypatch.setenv("CAMPHUB_CONFIG", str(p))
    config.load.cache_clear()
    yield c
    config.load.cache_clear()


def make_clip(path: Path, seconds: float, freq: int = 800):
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi",
                    "-i", f"sine=frequency={freq}:duration={seconds}", "-ac", "1", str(path)], check=True)


class Recorder:
    """Captures notifications instead of posting them."""
    def __init__(self):
        self.sent = []
        self.rules = None

    def send(self, title, message, **kw):
        self.sent.append((title, message, kw))
        return True


# ---------------------------------------------------------------- channel plan
def test_default_plan_is_valid_and_fits():
    plan = config.load_channels(REPO / "config" / "channels.yaml")
    assert gen_airband.validate(plan) == []
    text = gen_airband.render(plan, "/x")
    assert text.count('modulation = "nfm"') == sum(len(d["channels"]) for d in plan["dongles"])


def test_center_clear_of_dc_and_within_window():
    freqs = [150.080, 150.965, 151.850]
    c = gen_airband.pick_center(freqs)
    assert all(abs(f - c) >= gen_airband.DC_GUARD_MHZ for f in freqs)
    assert max(freqs) - c <= 1.1 and c - min(freqs) <= 1.1


def test_plan_too_wide_is_reported():
    plan = {"dongles": [{"name": "party", "serial": "1", "channels": [
        {"label": "A", "freq": 146.52}, {"label": "B", "freq": 149.525}]}]}
    probs = gen_airband.validate(plan)
    assert probs and "another dongle" in probs[0]


def test_duplicate_labels_and_serials():
    plan = {"dongles": [
        {"name": "a", "serial": "1", "channels": [{"label": "X", "freq": 150.0}]},
        {"name": "b", "serial": "1", "channels": [{"label": "X", "freq": 151.0}]}]}
    probs = " ".join(gen_airband.validate(plan))
    assert "serial 1 used twice" in probs and "label X used twice" in probs


def test_label_with_underscore_rejected():
    plan = {"dongles": [{"name": "a", "serial": "1", "channels": [{"label": "RR_1", "freq": 150.0}]}]}
    assert any("underscore" in p for p in gen_airband.validate(plan))


# ---------------------------------------------------------------- text
@pytest.mark.parametrize("raw,clean", [
    ("[BLANK_AUDIO]", ""),
    (" Thank you. ", ""),
    ("Loaded at 23 k (static) coming down", "Loaded at 23 k coming down"),
    ("Copy. Copy. Copy. Copy.", "Copy. Copy."),
])
def test_clean_text(raw, clean):
    assert transcribe.clean_text(raw) == clean


@pytest.mark.parametrize("text,km", [
    ("loaded at 23 k on RR-12", 23), ("km 7 empty", 7), ("at kilometre 45 now", 45),
    ("ok 23 copy", None), ("12 kilometers up", 12), ("RR-12 clear", None),
    ("copy 10-4 k", None), ("10-4, loaded at 23 k", 23), ("k 10-4", None),
])
def test_extract_km(text, km):
    assert transcribe.extract_km(text) == km


# ---------------------------------------------------------------- alert rules
def test_rules():
    r = alerts.Rules({"always_alert_groups": ["sar"],
                      "keywords": {"any": ["mayday", "need help"], "party": ["down"]},
                      "road_km_watch": [{"label": "RR-12", "min": 18, "max": 30}]})
    assert r.reasons(label="SAR-RPT", grp="sar", text="", km=None) == ["SAR traffic"]
    assert r.reasons(label="P", grp="party", text="Elk down by the creek", km=None) == ["keyword: down"]
    assert r.reasons(label="RR-12", grp="road", text="we need  help here", km=None) == ["keyword: need help"]
    assert r.reasons(label="RR-12", grp="road", text="downhill loaded 22 k", km=22) == ["km 22 near camp"]
    assert r.reasons(label="RR-07", grp="road", text="loaded 22 k", km=22) == []
    assert r.reasons(label="X", grp="road", text="sundown", km=None) == []


def test_notifier_dedupes_and_never_blocks():
    n = alerts.Notifier("http://127.0.0.1:9/never", dedupe_seconds=60)
    t0 = time.time()
    assert n.send("a", "b") is True
    assert n.send("a", "b") is False
    assert time.time() - t0 < 0.5


# ---------------------------------------------------------------- database
def test_db_fts_and_edits(tmp_path):
    c = db.connect(tmp_path / "x.db")
    cid = db.add_call(c, ts=1, label="RR-12", grp="road", freq=150.5, priority=2, path="/a.mp3", duration=3)
    assert db.add_call(c, ts=1, label="RR-12", grp="road", freq=150.5, priority=2, path="/a.mp3", duration=3) is None
    db.set_result(c, cid, status="done", text="loaded logging truck at 23 k")
    q = db.fts_query('logg "truck')
    hits = c.execute("SELECT rowid FROM calls_fts WHERE calls_fts MATCH ?", (q,)).fetchall()
    assert [h[0] for h in hits] == [cid]
    c.execute("UPDATE calls SET text='empty' WHERE id=?", (cid,)); c.commit()
    assert not c.execute("SELECT rowid FROM calls_fts WHERE calls_fts MATCH 'truck'").fetchall()


def test_queue_order(tmp_path):
    c = db.connect(tmp_path / "x.db")
    old_road = db.add_call(c, ts=1, label="RR", grp="road", freq=1, priority=2, path="/1", duration=1)
    new_road = db.add_call(c, ts=5, label="RR", grp="road", freq=1, priority=2, path="/2", duration=1)
    party = db.add_call(c, ts=2, label="P", grp="party", freq=1, priority=1, path="/3", duration=1)
    order = []
    while (r := db.next_pending(c)) is not None:
        order.append(r["id"]); db.set_result(c, r["id"], status="done")
    assert order == [party, new_road, old_road]


# ---------------------------------------------------------------- pipeline
def test_parse_name():
    label, ts = pipeline.parse_name(Path("RR-12_20261210_223015.mp3"))
    assert label == "RR-12" and ts == 1796941815.0
    assert pipeline.parse_name(Path("weird.mp3"))[1] is None


def test_intake_files_waits_for_settle_and_skips_tmp(cfg, tmp_path):
    rec = Path(cfg["paths"]["recordings"])
    make_clip(rec / "RR-12_20261210_223015.mp3", 2)
    (rec / "RR-13_20261210_223016.mp3.tmp").write_bytes(b"x" * 10)
    it = pipeline.Intake(cfg, Recorder(), alerts.Rules(cfg["alerts"]))
    later = time.time() + 10
    assert it.ready_files(later) == []                 # first sighting: not stable yet
    got = it.ready_files(later)
    assert [p.name for p in got] == ["RR-12_20261210_223015.mp3"]


def test_intake_end_to_end(cfg):
    rec = Path(cfg["paths"]["recordings"])
    make_clip(rec / "SAR-RPT_20261210_223015.mp3", 3)
    make_clip(rec / "RR-12_20261210_223020.mp3", 0.3)   # key-up, dropped
    notes = Recorder()
    it = pipeline.Intake(cfg, notes, alerts.Rules(cfg["alerts"]))
    conn = db.connect(cfg["paths"]["db"])
    for f in sorted(rec.iterdir()):
        it.handle(conn, f)
    rows = conn.execute("SELECT * FROM calls").fetchall()
    assert len(rows) == 1 and rows[0]["grp"] == "sar" and rows[0]["priority"] == 1
    assert Path(rows[0]["path"]).exists() and "2026-12-10" in rows[0]["path"]
    assert not any(rec.iterdir())
    assert notes.sent and "SAR" in notes.sent[0][1]


def test_intake_crash_between_log_and_move_is_safe(cfg):
    rec = Path(cfg["paths"]["recordings"])
    src = rec / "RR-12_20261210_223015.mp3"
    make_clip(src, 2)
    it = pipeline.Intake(cfg, Recorder(), alerts.Rules(cfg["alerts"]))
    conn = db.connect(cfg["paths"]["db"])
    # Simulate: logged, then power cut before the move.
    label, ts = pipeline.parse_name(src)
    dest = Path(cfg["paths"]["archive"]) / "2026-12-10" / src.name
    db.add_call(conn, ts=ts, label=label, grp="road", freq=150.5, priority=2, path=dest, duration=2)
    it.handle(conn, src)                                   # after reboot
    assert conn.execute("SELECT COUNT(*) FROM calls").fetchone()[0] == 1
    assert dest.exists() and not src.exists()


class FakeTr:
    def __init__(self, text="Elk down at 23 k, need help", fail=False):
        self.text, self.fail, self.calls = text, fail, []

    def available(self, big=False):
        return True

    def run(self, path, big=False):
        self.calls.append((path, big))
        if self.fail:
            raise RuntimeError("boom")
        return "done", self.text, "ggml-small.en.bin" if big else "ggml-base.en.bin"


def _queued(cfg, label="PARTY", grp="party", prio=1, ts=10):
    conn = db.connect(cfg["paths"]["db"])
    p = Path(cfg["paths"]["archive"]) / f"{label}_{ts}.mp3"
    make_clip(p, 1)
    cid = db.add_call(conn, ts=ts, label=label, grp=grp, freq=1, priority=prio, path=p, duration=1)
    return conn, cid


def test_worker_transcribes_and_alerts(cfg):
    conn, cid = _queued(cfg)
    notes = Recorder()
    w = pipeline.Worker(cfg, notes, alerts.Rules(cfg["alerts"]), transcriber=FakeTr())
    assert w.step(conn) is True and w.step(conn) is False
    r = conn.execute("SELECT * FROM calls WHERE id=?", (cid,)).fetchone()
    assert r["status"] == "done" and r["km"] == 23
    assert notes.sent and "down" in notes.sent[0][0]
    assert conn.execute("SELECT COUNT(*) FROM events WHERE kind='alert'").fetchone()[0] == 1


def test_worker_battery_saver_only_does_priority_1(cfg):
    conn, road = _queued(cfg, "RR-12", "road", 2, ts=20)
    pipeline.write_status(cfg["paths"]["status_dir"], "power", {"volts": 11.9, "ts": time.time()})
    w = pipeline.Worker(cfg, Recorder(), alerts.Rules(cfg["alerts"]), transcriber=FakeTr())
    assert w.step(conn) is False
    _, party = _queued(cfg, "PARTY", "party", 1, ts=5)
    assert w.step(conn) is True
    st = {r["id"]: r["status"] for r in conn.execute("SELECT id,status FROM calls")}
    assert st == {road: "pending", party: "done"}


def test_worker_error_does_not_stall_queue(cfg):
    conn, a = _queued(cfg, ts=1)
    w = pipeline.Worker(cfg, Recorder(), alerts.Rules(cfg["alerts"]), transcriber=FakeTr(fail=True))
    assert w.step(conn) is True
    assert conn.execute("SELECT status FROM calls WHERE id=?", (a,)).fetchone()[0] == "error"


def test_prune_keeps_recent_days(cfg):
    it = pipeline.Intake(cfg, Recorder(), alerts.Rules(cfg["alerts"]))
    arch = Path(cfg["paths"]["archive"])
    for d in ("2020-01-01", "2099-01-01", "short"):
        (arch / d).mkdir(parents=True)
    assert it.prune() == 1
    assert sorted(p.name for p in arch.iterdir()) == ["2099-01-01", "short"]


# ---------------------------------------------------------------- web
def test_web_api(cfg):
    from fastapi.testclient import TestClient
    from hub import web
    web._local.__dict__.clear()
    conn, cid = _queued(cfg, "RR-12", "road", 2, ts=1796941815)
    db.set_result(conn, cid, status="done", text="loaded at 23 k")
    client = TestClient(web.app)
    assert client.get("/").status_code == 200
    assert [c["id"] for c in client.get("/api/calls", params={"q": "load"}).json()] == [cid]
    assert client.get("/api/calls", params={"q": 'AND OR "('}).status_code == 200   # hostile input
    assert client.get(f"/audio/{cid}").status_code == 200
    r = client.post(f"/api/calls/{cid}", json={"text": "loaded at 24 k", "starred": True}).json()
    assert r["text"] == "loaded at 24 k" and r["starred"] == 1 and r["text_orig"] == "loaded at 23 k"
    assert client.post(f"/api/calls/{cid}/retranscribe").json() == {"ok": True}
    s = client.get("/api/status").json()
    assert "RR-12" in s["channels"]
    z = client.get("/api/export/2026-12-10.zip")
    assert z.status_code == 200 and z.content[:2] == b"PK"
    assert client.get("/api/export/../../etc.zip").status_code in (400, 404)
    assert client.get("/api/updated", params={"since": 0}).json()["calls"]


# ---------------------------------------------------------------- power
def test_ina219_conversion():
    # 12.8 V -> 3200 counts of 4 mV -> register value 3200 << 3
    raw = (3200 << 3).to_bytes(2, "big")
    assert power.bus_volts(raw) == pytest.approx(12.8)


def test_power_monitor(tmp_path):
    conn = db.connect(tmp_path / "x.db")
    off = []
    m = power.Monitor({"power": {"warn_volts": 12.2, "shutdown_volts": 12.0, "shutdown_after_seconds": 60}},
                      conn, Recorder(), shutdown=lambda: off.append(1))
    m_sleep = power.time.sleep
    power.time.sleep = lambda s: None
    try:
        assert m.update(12.8, now=0) == "ok"
        assert m.update(12.1, now=1) == "warn"
        assert m.update(12.1, now=2) == "ok"            # warned once only
        assert m.update(11.9, now=10) == "low"
        assert m.update(12.05, now=20) == "ok"          # recovered: timer resets
        assert m.update(11.9, now=30) == "low"
        assert m.update(11.9, now=95) == "shutdown" and off == [1]
    finally:
        power.time.sleep = m_sleep


# ---------------------------------------------------------------- weather
def test_weather_dedupe(tmp_path, monkeypatch):
    conn = db.connect(tmp_path / "x.db")
    feats = [
        {"id": "a1", "properties": {"alert_name_en": "Snowfall warning", "feature_name_en": "Cariboo",
                                     "publication_datetime": "2026-12-10T10:00Z", "alert_text_en": "15 cm"}},
        {"id": "a2", "properties": {"alert_name_en": "Snowfall warning", "feature_name_en": "Chilcotin",
                                     "publication_datetime": "2026-12-10T10:00Z"}},
    ]
    monkeypatch.setattr(weather, "fetch", lambda url, bbox: feats)
    notes = Recorder()
    w = {"url": "x", "bbox": [0, 0, 1, 1]}
    assert weather.check(conn, notes, w) == 2
    assert weather.check(conn, notes, w) == 0
    feats[0]["properties"]["publication_datetime"] = "2026-12-11T10:00Z"   # re-issued
    assert weather.check(conn, notes, w) == 1


# ---------------------------------------------------------------- battery savings
from datetime import datetime as _dt, time as _t  # noqa: E402

from hub import recorder  # noqa: E402


def test_lowest_sample_rate_that_fits():
    plan = config.load_channels(REPO / "config" / "channels.yaml")
    rates = {d["name"]: gen_airband.plan_window([c["freq"] for c in d["channels"]])[0] for d in plan["dongles"]}
    assert rates == {"road": 2.048, "party": 1.024}
    assert gen_airband.plan_window([149.40, 149.52])[0] == 1.024
    assert gen_airband.plan_window([146.52, 148.2])[0] == 2.048
    assert gen_airband.plan_window([146.0, 148.1])[0] == 2.4


def test_hours():
    h = gen_airband.parse_hours("22:00-06:00")
    assert gen_airband.in_hours(h, _t(23, 0)) and gen_airband.in_hours(h, _t(5, 59))
    assert not gen_airband.in_hours(h, _t(6, 0)) and not gen_airband.in_hours(h, _t(12, 0))
    day = gen_airband.parse_hours("05:00-21:00")
    assert gen_airband.in_hours(day, _t(5, 0)) and not gen_airband.in_hours(day, _t(21, 0))
    assert gen_airband.parse_hours("") is None
    with pytest.raises(gen_airband.PlanError):
        gen_airband.parse_hours("25:00-06:00")


def test_render_respects_schedule():
    plan = config.load_channels(REPO / "config" / "channels.yaml")
    night = gen_airband.render(plan, "/x", _t(2, 0))
    day = gen_airband.render(plan, "/x", _t(12, 0))
    assert "RR-01" not in night and "SAR-RPT" in night
    assert "RR-01" in day and "SAR-RPT" in day


class FakeProc:
    def __init__(self, cmd):
        self.cmd, self.returncode, self.signals = cmd, None, []

    def poll(self):
        return self.returncode

    def send_signal(self, s):
        self.signals.append(s); self.returncode = 0

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        self.returncode = -9


def _recorder(cfg, clock=None, **kw):
    procs = []
    r = recorder.Recorder(cfg, popen=lambda cmd: procs.append(FakeProc(cmd)) or procs[-1],
                          clock=lambda: clock[0] if clock else _dt(2026, 12, 10, 12, 0), **kw)
    return r, procs


def _live(procs):
    """Config file names of the processes still running."""
    return sorted(Path(p.cmd[-1]).name for p in procs if p.returncode is None)


def test_recorder_switches_dongles_on_schedule(cfg):
    now = [_dt(2026, 12, 10, 12, 0)]
    r, procs = _recorder(cfg, now)
    conn = db.connect(cfg["paths"]["db"])
    assert r.tick(conn) == ("road", "party") and len(procs) == 2      # one process per dongle
    assert "RR-01" in r.conf_path("road").read_text() and "SAR-RPT" not in r.conf_path("road").read_text()
    assert "SAR-RPT" in r.conf_path("party").read_text()
    assert r.tick(conn) == ("road", "party") and len(procs) == 2      # no needless restart
    now[0] = _dt(2026, 12, 10, 23, 0)
    assert r.tick(conn) == ("party",) and len(procs) == 2
    road, party = procs
    assert road.signals and not party.signals                         # party never interrupted
    ev = conn.execute("SELECT message FROM events WHERE kind='system' ORDER BY id DESC").fetchone()[0]
    assert "off: road" in ev
    party.returncode = 1                                              # crash: restarted
    assert r.tick(conn) == ("party",) and len(procs) == 3
    now[0] = _dt(2026, 12, 11, 6, 0)
    assert r.tick(conn) == ("road", "party")
    assert _live(procs) == ["rtl_airband-party.conf", "rtl_airband-road.conf"]
    assert not procs[2].signals                                       # road coming back on leaves party alone


def test_unplugged_dongle_does_not_stop_the_other(cfg):
    clock = [1000.0]
    notes = Recorder()
    r, procs = _recorder(cfg, notifier=notes, now=lambda: clock[0])
    conn = db.connect(cfg["paths"]["db"])
    r.tick(conn)
    road, party = procs
    for _ in range(recorder.FAST_CRASH_LIMIT):                        # road dongle missing: exits at once
        [p for p in procs if "road" in p.cmd[-1]][-1].returncode = 1
        clock[0] += 20
        r.tick(conn)
    assert party.returncode is None and not party.signals             # party kept recording throughout
    assert _live(procs) == ["rtl_airband-party.conf"]
    assert len(notes.sent) == 1 and "road" in notes.sent[0][1]
    n = len(procs)
    clock[0] += 20
    r.tick(conn)
    assert len(procs) == n                                            # backing off, not spinning
    st = pipeline.read_status(cfg["paths"]["status_dir"], "recorder")
    assert st["dongles"] == ["party"] and st["down"] == ["road"]
    clock[0] += recorder.RETRY_SECONDS                                # plugged back in: retried and stays up
    r.tick(conn)
    assert len(procs) == n + 1
    clock[0] += recorder.FAST_CRASH_SECONDS + 1
    r.tick(conn)
    assert pipeline.read_status(cfg["paths"]["status_dir"], "recorder")["down"] == []
    msgs = [m[0] for m in conn.execute("SELECT message FROM events WHERE source='recorder'")]
    assert any("not recording" in m for m in msgs) and any("recording again" in m for m in msgs)
    assert len(notes.sent) == 1


def test_editing_one_dongle_restarts_only_that_one(cfg, tmp_path):
    chans = tmp_path / "channels.yaml"
    chans.write_text((REPO / "config" / "channels.yaml").read_text())
    cfg["paths"]["channels"] = str(chans)
    r, procs = _recorder(cfg)
    conn = db.connect(cfg["paths"]["db"])
    r.tick(conn)
    road, party = procs
    chans.write_text(chans.read_text().replace(
        "      - {label: SAR-PEPC1,", "      - {label: PARTY-SPX, freq: 148.300, group: party, priority: 1}\n      - {label: SAR-PEPC1,"))
    r.tick(conn)
    assert party.signals and not road.signals and len(procs) == 3
    assert "PARTY-SPX" in r.conf_path("party").read_text()


def test_worker_defers_road_at_night(cfg):
    conn, road = _queued(cfg, "RR-12", "road", 2, ts=20)
    w = pipeline.Worker(cfg, Recorder(), alerts.Rules(cfg["alerts"]), transcriber=FakeTr())
    w.clock = lambda: _dt(2026, 12, 10, 23, 30)
    assert w.step(conn) is False
    _, party = _queued(cfg, "PARTY", "party", 1, ts=5)
    assert w.step(conn) is True
    w.clock = lambda: _dt(2026, 12, 11, 7, 0)
    assert w.step(conn) is True
    assert {r[0] for r in conn.execute("SELECT status FROM calls")} == {"done"}


def test_recorder_keeps_recording_when_plan_is_broken(cfg, tmp_path):
    chans = tmp_path / "channels.yaml"
    chans.write_text((REPO / "config" / "channels.yaml").read_text())
    cfg["paths"]["channels"] = str(chans)
    r, procs = _recorder(cfg)
    conn = db.connect(cfg["paths"]["db"])
    assert r.tick(conn) == ("road", "party")
    good = r.conf_path("road").read_text()
    chans.write_text(chans.read_text().replace("label: RR-02", "label: RR_02"))
    os.utime(chans, (time.time() + 5, time.time() + 5))
    assert r.tick(conn) == ("road", "party") and len(procs) == 2 and not any(p.signals for p in procs)
    assert r.tick(conn) == ("road", "party")
    probs = conn.execute("SELECT COUNT(*) FROM events WHERE message LIKE 'Channel plan problem%'").fetchone()[0]
    assert probs == 1                                   # logged once, not every tick
    procs[0].returncode = 1                             # crash while the file is broken
    assert r.tick(conn) == ("road", "party") and len(procs) == 3
    assert r.conf_path("road").read_text() == good


def test_night_rerun_of_party_call_not_blocked_by_road(cfg):
    conn, road = _queued(cfg, "RR-12", "road", 2, ts=20)
    _, sar = _queued(cfg, "SAR-RPT", "sar", 1, ts=5)
    conn.execute("UPDATE calls SET want_big=1 WHERE id=?", (sar,)); conn.commit()
    tr = FakeTr()
    w = pipeline.Worker(cfg, Recorder(), alerts.Rules(cfg["alerts"]), transcriber=tr)
    w.clock = lambda: _dt(2026, 12, 10, 23, 30)
    assert w.step(conn) is True and tr.calls[0][1] is True
    st = {r["id"]: r["status"] for r in conn.execute("SELECT id,status FROM calls")}
    assert st == {road: "pending", sar: "done"}


def test_bad_defer_hours_does_not_crash(cfg):
    cfg["transcribe"]["defer_hours"] = "10pm-6am"
    w = pipeline.Worker(cfg, Recorder(), alerts.Rules(cfg["alerts"]), transcriber=FakeTr())
    assert w.defer_hours is None and w.deferring() in (False, True)


# ---------------------------------------------------------------- review fixes
def test_new_channel_gets_its_group_without_a_restart(cfg, tmp_path):
    chans = tmp_path / "channels.yaml"
    chans.write_text((REPO / "config" / "channels.yaml").read_text())
    cfg["paths"]["channels"] = str(chans)
    it = pipeline.Intake(cfg, Recorder(), alerts.Rules(cfg["alerts"]))
    conn = db.connect(cfg["paths"]["db"])
    chans.write_text(chans.read_text().replace(
        "      - {label: SAR-PEPC1,", "      - {label: PARTY-SPX, freq: 148.300, group: party, priority: 1}\n      - {label: SAR-PEPC1,"))
    os.utime(chans, (time.time() + 5, time.time() + 5))
    src = Path(cfg["paths"]["recordings"]) / "PARTY-SPX_20261210_223015.mp3"
    make_clip(src, 2)
    cid = it.handle(conn, src)
    r = conn.execute("SELECT grp, priority FROM calls WHERE id=?", (cid,)).fetchone()
    assert (r["grp"], r["priority"]) == ("party", 1)
    chans.write_text("dongles: [oops")                    # a broken file keeps the last good list
    os.utime(chans, (time.time() + 9, time.time() + 9))
    it.reload_channels()
    assert "PARTY-SPX" in it.channels


def test_power_cut_between_log_and_move_still_gets_transcribed(cfg):
    rec = Path(cfg["paths"]["recordings"])
    src = rec / "SAR-RPT_20261210_223015.mp3"
    make_clip(src, 2)
    notes = Recorder()
    rules = alerts.Rules(cfg["alerts"])
    it = pipeline.Intake(cfg, notes, rules)
    conn = db.connect(cfg["paths"]["db"])
    label, ts = pipeline.parse_name(src)
    dest = Path(cfg["paths"]["archive"]) / "2026-12-10" / src.name
    cid = db.add_call(conn, ts=ts, label=label, grp="sar", freq=148.75, priority=1, path=dest, duration=2)
    w = pipeline.Worker(cfg, notes, rules, transcriber=FakeTr("Team two at the LZ"))
    w.step(conn)                                           # after reboot the worker runs first
    assert conn.execute("SELECT status FROM calls WHERE id=?", (cid,)).fetchone()[0] == "error"
    assert it.handle(conn, src) == cid                     # then intake files the clip
    assert any("radio traffic" in n[0] for n in notes.sent)   # the SAR alert is not lost
    assert w.step(conn) is True
    r = conn.execute("SELECT status, text FROM calls WHERE id=?", (cid,)).fetchone()
    assert (r["status"], r["text"]) == ("done", "Team two at the LZ")


class NoBigTr(FakeTr):
    def available(self, big=False):
        return not big


@pytest.mark.parametrize("why", ["no_big_model", "audio_pruned", "run_fails", "no_speech"])
def test_better_never_loses_the_transcript(cfg, why):
    conn, cid = _queued(cfg)
    notes = Recorder()
    w = pipeline.Worker(cfg, notes, alerts.Rules(cfg["alerts"]), transcriber=FakeTr())
    w.step(conn)
    conn.execute("UPDATE calls SET status='pending', want_big=1 WHERE id=?", (cid,)); conn.commit()
    if why == "no_big_model":
        w.tr = NoBigTr()
    elif why == "audio_pruned":
        Path(conn.execute("SELECT path FROM calls WHERE id=?", (cid,)).fetchone()[0]).unlink()
    elif why == "run_fails":
        w.tr = FakeTr(fail=True)
    else:
        w.tr.run = lambda path, big=False: ("no_speech", "", "ggml-small.en.bin")
    assert w.step(conn) is True and w.step(conn) is False
    r = conn.execute("SELECT * FROM calls WHERE id=?", (cid,)).fetchone()
    assert (r["status"], r["text"], r["km"], r["want_big"]) == ("done", "Elk down at 23 k, need help", 23, 0)


def test_better_does_not_alert_twice(cfg):
    conn, cid = _queued(cfg)
    notes = Recorder()
    w = pipeline.Worker(cfg, notes, alerts.Rules(cfg["alerts"]), transcriber=FakeTr())
    w.step(conn)
    conn.execute("UPDATE calls SET status='pending', want_big=1 WHERE id=?", (cid,)); conn.commit()
    w.tr = FakeTr("Elk down at 23 k, we need help")
    w.step(conn)
    r = conn.execute("SELECT text, model FROM calls WHERE id=?", (cid,)).fetchone()
    assert r["text"] == "Elk down at 23 k, we need help" and r["model"] == "ggml-small.en.bin"
    assert len(notes.sent) == 1
    assert conn.execute("SELECT COUNT(*) FROM events WHERE kind='alert'").fetchone()[0] == 1


def test_stale_battery_reading_does_not_hold_road_calls(cfg):
    conn, road = _queued(cfg, "RR-12", "road", 2, ts=20)
    w = pipeline.Worker(cfg, Recorder(), alerts.Rules(cfg["alerts"]), transcriber=FakeTr())
    w.clock = lambda: _dt(2026, 12, 10, 12, 0)
    pipeline.write_status(cfg["paths"]["status_dir"], "power", {"volts": 11.9, "ts": time.time()})
    assert w.battery_low() and w.step(conn) is False
    pipeline.write_status(cfg["paths"]["status_dir"], "power",
                          {"volts": 11.9, "ts": time.time() - pipeline.POWER_STALE_SECONDS - 1})
    assert not w.battery_low() and w.step(conn) is True
