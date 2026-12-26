"""Replay tests with recorded CSV fixtures (incl. a synthetic stall)."""
import csv
import json
import time
from collections import Counter
from pathlib import Path

import pytest

from bbq.closedloop import load_profile
from bbq.engine import CookEngine
from bbq.models import Reading

FIX = Path(__file__).parent / "fixtures"


def load_csv(name):
    readings, events = [], []
    with open(FIX / name) as f:
        for r in csv.DictReader(f):
            ts = float(r["ts"])
            if r["type"] == "event":
                events.append({"ts": ts, "kind": r["event_kind"], "data": json.loads(r["event_data"] or "{}")})
            else:
                t = r["temp_c"]
                readings.append(Reading(r["probe"], float(t) if t else None, ts, r["quality"]))
    return readings, events


def replay_engine(name, profile_id="brisket_low_slow", weight=5.0, probes=None):
    readings, events = load_csv(name)
    t0 = readings[0].ts
    probes = probes or [{"probe": "p1", "role": "grate", "name": "Pit"}, {"probe": "p2", "role": "meat", "name": "Flat"},
                        {"probe": "p3", "role": "unused", "name": ""}, {"probe": "p4", "role": "unused", "name": ""}]
    eng = CookEngine({"profile": load_profile(profile_id), "weight_kg": weight, "eat_by": t0 + 16 * 3600,
                      "probes": probes, "settings": {}, "created_at": t0 - 1})
    acts = []
    for e in events:
        d = e["data"]
        if e["kind"] == "step" and not d.get("auto"):
            acts.append((e["ts"], "goto", {"step": d["to"]}))
        elif e["kind"] == "vent":
            acts.append((e["ts"], "vents", {"bottom_mm": d["bottom_mm"], "top_pct": d["top_pct"]}))
        elif e["kind"] == "wrap":
            acts.append((e["ts"], "wrap", {}))
    acts.sort(key=lambda a: a[0])
    out = {"events": [], "notes": [], "forecasts": [], "steps": []}
    batches = {}
    for r in readings:
        batches.setdefault(r.ts, []).append(r)
    for ts in sorted(batches):
        while acts and acts[0][0] <= ts:
            a = acts.pop(0)
            out["events"] += eng.act(a[1], a[2], a[0])
        eng.ingest(batches[ts])
        ev, notes = eng.evaluate(ts)
        out["events"] += ev
        out["notes"] += [n.to_dict() for n in notes]
        if int(ts - t0) % 1800 == 0:
            out["forecasts"].append((ts, eng.forecast(ts), eng.st["step"]))
    out["engine"] = eng
    out["t0"] = t0
    return out


@pytest.fixture(scope="module")
def stall_replay():
    return replay_engine("synthetic_stall.csv")


def test_synthetic_stall_detected_at_the_right_time(stall_replay):
    eng = stall_replay["engine"]
    meat_on = eng.st["meat_on_at"]
    assert meat_on == pytest.approx(stall_replay["t0"] + 1.5 * 3600, abs=60)
    sd = eng.stalls["p2"]
    start_h = (sd.started_ts - meat_on) / 3600
    end_h = (sd.ended_ts - meat_on) / 3600
    assert 4.5 <= start_h <= 6.0, start_h       # stall begins at 5 h in the fixture
    assert 8.3 <= end_h <= 9.3, end_h            # and breaks at 8.5 h


def test_synthetic_stall_alarms_once_each(stall_replay):
    keys = Counter(n["key"] for n in stall_replay["notes"] if n["reason"] in ("new", "event", "escalated"))
    assert keys["stall:p2"] == 1
    assert keys["wrap"] == 1
    assert keys["tender_check"] == 1
    assert keys["done:p2"] == 1
    # the 5 min meat-probe dropout is reported once and recovers once, nothing else spurious
    assert keys["lost:p2"] == 1
    assert sum(1 for n in stall_replay["notes"] if n["key"] == "lost:p2" and n["reason"] == "recovered") == 1
    assert keys["pit_high"] == 0 and keys["pit_low"] == 0 and keys["runaway"] == 0


def test_synthetic_stall_steps_and_forecast(stall_replay):
    eng = stall_replay["engine"]
    hist = [h["step"] for h in eng.st["history"]]
    for s in ("light", "stabilise", "hold", "meat_on", "cook", "probe_tender"):
        assert s in hist
    meat_on = eng.st["meat_on_at"]
    # mid-stall (6.5 h after meat on) the forecast must say we're stalled and give a range
    mid = [f for ts, f, st in stall_replay["forecasts"] if 6.3 <= (ts - meat_on) / 3600 <= 7.0]
    assert mid and "stall" in mid[0]["message"].lower() and mid[0]["lo_h"] < mid[0]["hi_h"]
    # truth: done (93 C) at 8.5 + 23/8 = 11.4 h after meat on -> ~4.6 h left at 6.75 h
    rem = mid[0]["remaining_h"]
    assert 2.0 <= rem <= 8.0, rem


def test_recorded_sim_replays_identically_through_engine():
    out = replay_engine("brisket_sim_seed3.csv")
    eng = out["engine"]
    hist = [h["step"] for h in eng.st["history"]]
    assert "cook" in hist and "probe_tender" in hist
    assert eng.stalls["p2"].started_ts is not None
    keys = Counter(n["key"] for n in out["notes"] if n["reason"] in ("new", "escalated"))
    assert keys["pit_high"] == 0 and keys["pit_low"] == 0
    # recorded vent changes were applied
    assert sum(1 for e in out["events"] if e["kind"] == "vent") >= 4


def test_api_import_and_replay(client, wait_for):
    raw = (FIX / "synthetic_stall.csv").read_bytes()
    r = client.post("/api/cooks/import?fmt=csv&profile_id=brisket_low_slow&name=fixture&weight_kg=5", content=raw)
    assert r.status_code == 200, r.text
    cid = r.json()["id"]
    detail = client.get(f"/api/cooks/{cid}").json()
    assert detail["cook"]["status"] == "finished" and detail["cook"]["source"] == "import"
    rd = client.get(f"/api/cooks/{cid}/readings?max_points=0").json()
    assert len(rd["ts"]) > 1000
    # replay it through the engine at high speed
    r = client.post(f"/api/cooks/{cid}/replay", json={"speed": 3600})
    assert r.status_code == 200, r.text
    rid = r.json()["id"]
    assert client.post(f"/api/cooks/{cid}/replay", json={"speed": 60}).status_code == 409  # one cook at a time
    wait_for(lambda: client.get("/api/state").json()["active"] is False, timeout=60)
    rv = client.get(f"/api/cooks/{rid}").json()
    kinds = Counter(e["kind"] for e in rv["events"])
    assert rv["cook"]["source"] == "replay" and rv["cook"]["status"] == "finished"
    alarms = Counter(e["data"]["key"] for e in rv["events"] if e["kind"] == "alarm")
    assert alarms["stall:p2"] == 1 and alarms["wrap"] == 1
    steps = [s["step"] for s in rv["summary"]["steps"]]
    assert "probe_tender" in steps
    assert kinds["step"] >= 5
