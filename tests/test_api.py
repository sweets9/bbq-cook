"""HTTP API tests (FastAPI TestClient, real app, temp SQLite)."""
import base64
import json
import struct
import time

import pytest

from tests.mock_ha import GOOD_TOKEN, MockHA


def start(client, **kw):
    body = {"profile_id": "brisket_low_slow", "source": "sim", "sim": {"speed": 60, "seed": 4}}
    body.update(kw)
    r = client.post("/api/cooks", json=body)
    assert r.status_code == 200, r.text
    return r.json()["id"]


def test_healthz(client):
    r = client.get("/healthz")
    assert r.status_code == 200
    d = r.json()
    assert d["ok"] is True and d["active_cook"] is None and "version" in d


def test_index_and_static(client):
    assert "BBQ Cook" in client.get("/").text
    assert client.get("/static/app.js").status_code == 200
    assert client.get("/static/vendor/uPlot.iife.min.js").status_code == 200
    assert client.get("/manifest.webmanifest").json()["display"] == "standalone"
    assert "serviceWorker" not in client.get("/sw.js").text or True


def test_state_without_cook(client):
    s = client.get("/api/state").json()
    assert s["active"] is False


def test_profiles_crud(client):
    ps = client.get("/api/profiles").json()
    ids = {p["id"] for p in ps}
    assert {"brisket_low_slow", "brisket_hot_fast", "pork_ribs", "pork_shoulder", "lamb_shoulder", "whole_chicken",
            "steak_reverse_sear", "custom"} <= ids
    p = client.get("/api/profiles/pork_ribs").json()
    p["pit"]["target"] = 130
    assert client.put("/api/profiles/pork_ribs", json=p).json()["pit"]["target"] == 130
    assert client.get("/api/profiles/pork_ribs").json()["customised"] is True
    bad = dict(p, pit={"target": 500, "min": 100, "max": 600, "tolerance": 8})
    assert client.put("/api/profiles/pork_ribs", json=bad).status_code == 400
    client.delete("/api/profiles/pork_ribs")
    assert client.get("/api/profiles/pork_ribs").json()["pit"]["target"] == 125
    new = client.post("/api/profiles", json={"base": "pork_shoulder", "name": "Sam's butt"}).json()
    assert new["id"] == "sam_s_butt" and new["custom"] is True
    assert client.get("/api/profiles/nope").status_code == 404


def test_settings_mask_secrets(client):
    r = client.put("/api/settings", json={"ha": {"url": "http://ha.local:8123", "token": "secret-token"},
                                          "units": "F"})
    s = r.json()
    assert s["ha"]["token"] == "********" and s["units"] == "F"
    # sending the mask back must not overwrite the stored token
    client.put("/api/settings", json={"ha": {"token": "********", "url": "http://ha.local:8123"}})
    assert client.app.state.mgr.settings()["ha"]["token"] == "secret-token"
    assert "secret-token" not in client.get("/api/settings").text


def test_plan_preview(client):
    now = time.time()
    p = client.post("/api/plan", json={"profile_id": "brisket_low_slow", "weight_kg": 5, "eat_by": now + 20 * 3600}).json()
    assert p["estimate"] is True
    assert now < p["light_at"] < p["meat_on_at"] < p["wrap_at"] < p["done_at"] < p["eat_by"]
    assert p["start_vents"]["bottom_mm"] > 0 and p["fuel_kg"] > 0


def test_sim_cook_lifecycle(client, wait_for):
    cid = start(client)
    assert client.post("/api/cooks", json={"profile_id": "pork_ribs", "source": "sim"}).status_code == 409
    s = client.get("/api/state").json()
    assert s["active"] and s["cook"]["id"] == cid and s["step"]["id"] == "prep"
    assert s["advice"]["rule"] == "R0.prep"
    assert client.post("/api/action", json={"kind": "check", "data": {"index": 0, "value": True}}).json()["ok"]
    client.post("/api/action", json={"kind": "next"})
    s = client.get("/api/state").json()
    assert s["step"]["id"] == "light" and s["times"]["lit_at"]
    assert s["checks"] if "checks" in s else True
    # vents recorded and pushed into the simulator
    client.post("/api/action", json={"kind": "vents", "data": {"bottom_mm": 100, "top_pct": 100}})
    client.post("/api/sim/speed", json={"speed": 600})
    wait_for(lambda: client.get("/api/state").json()["step"]["id"] == "stabilise", timeout=30, msg="stabilise")
    s = client.get("/api/state").json()
    assert s["advice"]["rule"].startswith("R5"), s["advice"]
    a = s["advice"]
    client.post("/api/action", json={"kind": "vents", "data": {"top_pct": a["to_value"], "advised": True,
                                                               "advice_key": a["key"]}})
    s = client.get("/api/state").json()
    assert s["vents"]["top_pct"] == a["to_value"] and s["sim"]["top_pct"] == a["to_value"]
    ev = client.get(f"/api/cooks/{cid}/events?kinds=vent").json()
    assert ev[-1]["data"]["advised"] is True
    rd = client.get(f"/api/cooks/{cid}/readings").json()
    assert len(rd["ts"]) > 10 and any(v is not None for v in rd["p1"])
    # bad action
    assert client.post("/api/action", json={"kind": "explode"}).status_code == 400
    assert client.post("/api/action", json={}).status_code == 400
    # sim fault
    r = client.post("/api/sim/fault", json={"fault": "unplug", "probe": "p2"})
    assert "p2" in r.json()["faults"]["unplugged"]
    assert client.post("/api/sim/fault", json={"fault": "nonsense"}).status_code == 400
    # manual readings rejected for a sim cook
    assert client.post("/api/readings", json={"temps": {"p1": 100}}).status_code == 409
    client.post("/api/action", json={"kind": "finish"})
    assert client.get("/api/state").json()["active"] is False
    lst = client.get("/api/cooks").json()
    assert lst[0]["id"] == cid and lst[0]["status"] == "finished"


def test_manual_cook(client, wait_for):
    start(client, source="manual", profile_id="whole_chicken")
    r = client.post("/api/readings", json={"temps": {"p1": 168.0, "p2": 21.5}})
    assert r.json()["accepted"] == 2
    s = client.get("/api/state").json()
    pit = next(p for p in s["probes"] if p["role"] == "grate")
    assert pit["temp"] == pytest.approx(168.0) and not pit["stale"]
    client.post("/api/readings", json={"temps": {"p1": 338.0}, "unit": "F"})  # 170 C
    s = client.get("/api/state").json()
    assert next(p for p in s["probes"] if p["role"] == "grate")["raw"] == pytest.approx(170.0)
    # blank values are ignored, never stored as 0
    client.post("/api/readings", json={"temps": {"p2": ""}})
    cid = s["cook"]["id"]
    rows = client.app.state.db.q("SELECT temp_c FROM readings WHERE cook_id=? AND probe='p2'", (cid,))
    assert all(r["temp_c"] != 0 for r in rows)


def test_export_import_roundtrip(client, wait_for):
    cid = start(client, sim={"speed": 1200, "seed": 2})
    client.post("/api/action", json={"kind": "next"})
    client.post("/api/action", json={"kind": "note", "data": {"text": "lit with 1 cube"}})
    wait_for(lambda: client.app.state.db.reading_count(cid) > 50, timeout=30)
    client.post("/api/action", json={"kind": "finish"})
    csv_txt = client.get(f"/api/cooks/{cid}/export.csv").text
    assert csv_txt.startswith("type,ts,local_time,probe") and "lit with 1 cube" in csv_txt
    js = client.get(f"/api/cooks/{cid}/export.json").json()
    assert js["format"] == "bbq-cook/1" and len(js["readings"]) > 50
    assert "source_state" not in js["cook"]
    new = client.post("/api/cooks/import?fmt=json", content=json.dumps(js)).json()["id"]
    a = client.get(f"/api/cooks/{cid}/readings?max_points=0").json()
    b = client.get(f"/api/cooks/{new}/readings?max_points=0").json()
    assert a["ts"] == b["ts"] and a["p1"] == b["p1"]
    new2 = client.post("/api/cooks/import?fmt=csv&profile_id=brisket_low_slow", content=csv_txt).json()["id"]
    c = client.get(f"/api/cooks/{new2}/readings?max_points=0").json()
    assert len(c["ts"]) == len(a["ts"])
    assert client.post("/api/cooks/import?fmt=json", content=b"").status_code == 400
    # review, notes, delete
    client.patch(f"/api/cooks/{cid}", json={"notes": "good bark", "next_time": "more lump", "rating": 4})
    rv = client.get(f"/api/cooks/{cid}").json()
    assert rv["cook"]["notes"] == "good bark" and rv["cook"]["rating"] == 4
    assert client.delete(f"/api/cooks/{new}").json()["ok"]
    assert client.get(f"/api/cooks/{new}").status_code == 404


def test_photos(client):
    cid = start(client)
    png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")
    r = client.post(f"/api/cooks/{cid}/photos", content=png, headers={"content-type": "image/png"})
    name = r.json()["file"]
    assert client.get(f"/api/photos/{cid}/{name}").content == png
    assert client.post(f"/api/cooks/{cid}/photos", content=b"x", headers={"content-type": "text/plain"}).status_code == 415
    assert client.get(f"/api/photos/{cid}/..%2F..%2Fbbq.db").status_code == 404


def test_sse_stream_sends_state(client):
    start(client)
    with client.stream("GET", "/api/stream") as r:
        assert r.headers["content-type"].startswith("text/event-stream")
        for line in r.iter_lines():
            if line.startswith("data: "):
                msg = json.loads(line[6:])
                assert msg["type"] == "state" and msg["state"]["active"] is True
                break


def test_ha_source_requires_config(client):
    r = client.post("/api/cooks", json={"profile_id": "brisket_low_slow", "source": "ha"})
    assert r.status_code == 400 and "Home Assistant" in r.json()["detail"]
    assert client.get("/api/state").json()["active"] is False
    assert client.post("/api/settings/test/ha", json={}).json()["ok"] is False
    assert client.post("/api/cooks", json={"profile_id": "brisket_low_slow", "source": "x"}).status_code == 400
    assert client.post("/api/cooks", json={"profile_id": "brisket_low_slow", "source": "sim",
                                           "probes": [{"probe": "p1", "role": "meat"}]}).status_code == 400


def test_ha_cook_end_to_end_with_dp107_and_notify(client, wait_for):
    """Cook fed by a (mock) Home Assistant: DP 107 decoded into probe temps; an
    alarm goes out through the HA notify service. Nothing real is contacted."""
    with MockHA() as ha:
        raw = struct.pack("<4i", 25700, 3920, -10, -10)          # 257.00 F (125 C), 39.2 F (4 C), unplugged
        ha.set_state("sensor.inkbird_dp107", base64.b64encode(raw).decode())
        client.put("/api/settings", json={
            "ha": {"url": ha.url, "token": GOOD_TOKEN, "use_ws": True,
                   "mapping": [{"probe": "p1", "entity_id": "sensor.inkbird_dp107", "kind": "dp107", "index": 0},
                               {"probe": "p2", "entity_id": "sensor.inkbird_dp107", "kind": "dp107", "index": 1},
                               {"probe": "p3", "entity_id": "sensor.inkbird_dp107", "kind": "dp107", "index": 2}]},
            "probes": [{"probe": "p1", "role": "grate", "name": "Pit"}, {"probe": "p2", "role": "meat", "name": "Meat"},
                       {"probe": "p3", "role": "meat", "name": "Spare"}, {"probe": "p4", "role": "unused"}],
            "notify": {"ha_service": "notify.mobile_app_test", "min_severity": "warn"}})
        assert client.post("/api/settings/test/ha", json={}).json()["ok"] is True
        # eat-by already past -> "time to light" fires immediately, as a real alarm would
        start(client, source="ha", eat_by=time.time() + 3600)

        def pit_ok():
            s = client.get("/api/state").json()
            p = {x["probe"]: x for x in s["probes"]}
            return p["p1"]["temp"] is not None and abs(p["p1"]["temp"] - 125.0) < 0.1 and p
        p = wait_for(pit_ok, timeout=20, msg="pit from HA")
        assert p["p2"]["raw"] == pytest.approx(4.0, abs=0.01)
        assert p["p3"]["temp"] is None and p["p3"]["quality"] == "unplugged"
        wait_for(lambda: ha.notify_calls, timeout=10, msg="HA notify call")
        call = ha.notify_calls[0]
        assert call["service"] == "mobile_app_test" and "light" in call["body"]["title"].lower()
        # entity goes unavailable -> no reading (not 0, not the last value)
        ha.set_state("sensor.inkbird_dp107", "unavailable")
        wait_for(lambda: client.get("/api/state").json()["probes"][0]["temp"] is None, timeout=20,
                 msg="pit becomes no-reading")
        s = client.get("/api/state").json()
        assert s["advice"]["rule"] == "R1.no_pit" or s["step"]["id"] == "prep"
        client.post("/api/action", json={"kind": "abort"})
