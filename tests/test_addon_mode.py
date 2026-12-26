"""The app in Home Assistant add-on mode, against a mock Supervisor (no real HA).

The app runs as a real subprocess with ``SUPERVISOR_TOKEN`` set and the Supervisor URL
pointed at :class:`tests.mock_ha.MockSupervisor`, which serves the HA Core proxy
(``/core/api``, ``/core/websocket``), ``/addons/self/info`` and ``/services/mqtt``.
"""
from __future__ import annotations

import base64
import re
import struct
import time

import httpx
import pytest

from tests.addon_harness import AppServer, wait
from tests.mock_ha import MockSupervisor

PHONE = "notify.mobile_app_my_phone"


@pytest.fixture
def sup():
    s = MockSupervisor()
    s.add_notify_service("mobile_app_my_phone")
    s.add_notify_service("telegram_me")
    s.start()
    yield s
    s.stop()


@pytest.fixture
def app(tmp_path, sup):
    a = AppServer(tmp_path / "data", supervisor=sup,
                  options={"log_level": "info", "units": "C", "notify_services": [PHONE], "smoothing": "normal",
                           "mqtt_discovery": True})
    a.start()
    yield a
    try:
        a.post("/api/action", {"kind": "abort"})
    except Exception:
        pass
    a.stop()


def dp107(*f100: int) -> str:
    return base64.b64encode(struct.pack(f"<{len(f100)}i", *f100)).decode()


def link_ok(app: AppServer) -> dict:
    return wait(lambda: (i := app.get("/api/integrations"))["ha"]["state"] == "ok" and i, timeout=15,
                msg="HA link connected through the Supervisor")


def test_supervisor_replaces_url_and_token(app, sup):
    s = app.get("/api/settings")
    assert s["ha"]["via_supervisor"] is True
    assert s["ha"]["url"] == "" and s["ha"]["token"] == ""          # nothing to type in, nothing leaked
    i = link_ok(app)
    assert i["addon"] is True and i["addon_slug"] == "local_bbq_cook"
    assert i["mqtt"]["discovery"]["state"] == "off" and "no MQTT broker" in i["mqtt"]["discovery"]["message"]
    r = app.post("/api/settings/test/ha", {})
    assert r["ok"] is True and "Supervisor" in r["message"]
    # it used the Supervisor proxy paths with the Supervisor token
    assert "/addons/self/info" in sup.supervisor_requests and "/services/mqtt" in sup.supervisor_requests
    assert "/core/api/" in sup.rest_requests
    assert sup.ws_connects >= 1 and sup.auth_attempts >= 1
    subs = [c for c in sup.ws_commands if c.get("type") == "subscribe_events"]
    assert any(c.get("event_type") == "mobile_app_notification_action" for c in subs)
    # saving the settings form must not persist the Supervisor proxy as an override
    app.put("/api/settings", {"ha": {"url": "", "token": ""}, "units": "C"})
    assert app.get("/api/settings")["ha"]["via_supervisor"] is True


def test_entity_picker_filters(app, sup):
    sup.set_state("sensor.inkbird_ibbq_4t_dp_107", dp107(25700, 3920, -10, -10), {"friendly_name": "iBBQ DP 107"})
    sup.set_state("sensor.kitchen_temperature", "21.5", {"friendly_name": "Kitchen", "unit_of_measurement": "°C",
                                                          "device_class": "temperature"})
    sup.set_state("sensor.food_probe_1", "25700", {"friendly_name": "Food probe 1", "unit_of_measurement": "°F"})
    sup.set_state("sensor.power", "12", {"friendly_name": "Power", "unit_of_measurement": "W"})
    sup.set_state("light.porch", "on", {"friendly_name": "Porch"})
    sup.registry = [{"entity_id": "sensor.inkbird_ibbq_4t_dp_107", "platform": "localtuya"},
                    {"entity_id": "sensor.food_probe_1", "platform": "tuya"},
                    {"entity_id": "sensor.kitchen_temperature", "platform": "met"}]
    link_ok(app)
    ids = lambda q="", f="all": [e["entity_id"] for e in app.get(f"/api/ha/entities?q={q}&filter={f}")]
    assert ids(f="localtuya") == ["sensor.inkbird_ibbq_4t_dp_107"]
    assert ids(f="tuya") == ["sensor.food_probe_1", "sensor.inkbird_ibbq_4t_dp_107"]   # localtuya matches tuya too
    assert ids(f="inkbird") == ["sensor.inkbird_ibbq_4t_dp_107"]
    assert ids(f="temperature") == ["sensor.food_probe_1", "sensor.kitchen_temperature"]
    assert ids(q="kitchen") == ["sensor.kitchen_temperature"]
    assert "light.porch" not in ids() and "sensor.power" in ids()
    e = app.get("/api/ha/entities?filter=localtuya")[0]
    assert e["platform"] == "localtuya" and e["state"].endswith("...") is False


def test_notify_services_listed_mobile_first(app, sup):
    link_ok(app)
    svcs = app.get("/api/ha/notify_services")
    names = [s["service"] for s in svcs]
    assert names[0] == PHONE and "notify.telegram_me" in names
    assert "notify.persistent_notification" not in names and "notify.send_message" not in names


def _actions_for(sup, verb_prefix: str, tag: str | None = None, since: int = 0) -> list[dict]:
    out = []
    for c in sup.notify_calls[since:]:
        d = c["body"].get("data") or {}
        if tag and d.get("tag") != tag:
            continue
        for a in d.get("actions") or []:
            if a["action"].startswith(f"BBQCOOK_{verb_prefix}_"):
                out.append({"call": c, "action": a["action"]})
    return out


def _events(app, cid, kind):
    return app.get(f"/api/cooks/{cid}/events?kinds={kind}")


def test_ha_cook_notification_actions_exactly_once(app, sup, tmp_path):
    sup.set_state("sensor.inkbird_dp107", dp107(25700, 3920, -10, -10))
    app.put("/api/settings", {
        "ha": {"mapping": [{"probe": "p1", "entity_id": "sensor.inkbird_dp107", "kind": "dp107", "index": 0},
                           {"probe": "p2", "entity_id": "sensor.inkbird_dp107", "kind": "dp107", "index": 1}]},
        "probes": [{"probe": "p1", "role": "grate", "name": "Pit"}, {"probe": "p2", "role": "meat", "name": "Point"},
                   {"probe": "p3", "role": "unused"}, {"probe": "p4", "role": "unused"}],
        "notify": {"ha_services": [PHONE], "min_severity": "warn"}})
    link_ok(app)
    # eat-by soon -> "time to light" alarm right away (a real alarm, not the simulator)
    cid = app.post("/api/cooks", {"profile_id": "brisket_low_slow", "source": "ha",
                                  "eat_by": time.time() + 3600})["id"]
    wait(lambda: app.get("/api/state")["probes"][0]["temp"] == pytest.approx(125.0, abs=0.1), msg="pit via proxy")

    # --- alarm notification: OK / Snooze buttons, tag, tap opens the add-on panel
    acks = wait(lambda: _actions_for(sup, "ACK"), msg="alarm notification with actions")
    call = acks[0]["call"]
    assert call["service"] == "mobile_app_my_phone"
    data = call["body"]["data"]
    assert data["tag"].startswith("alarm_") and data["clickAction"] == "/hassio/ingress/local_bbq_cook"
    assert {a["title"] for a in data["actions"]} == {"OK, got it", "Snooze 10 min"}
    assert not call["body"]["title"].startswith("[SIM]")
    key = data["tag"][len("alarm_"):]
    action = acks[0]["action"]
    assert sup.fire_event("mobile_app_notification_action", {"action": action, "tag": data["tag"]}) == 1
    assert sup.fire_event("mobile_app_notification_action", {"action": action, "tag": data["tag"]}) == 1  # duplicate
    wait(lambda: _events(app, cid, "ack"), msg="ack event")
    time.sleep(1.0)
    acks_ev = _events(app, cid, "ack")
    assert len(acks_ev) == 1 and acks_ev[0]["data"] == {"key": key, "via": "notification"}
    st = app.get("/api/state")
    assert all(a["key"] != key for a in st["alarms"])
    # the acked alarm notification is cleared from the phone
    wait(lambda: any(c["body"].get("message") == "clear_notification" and c["body"]["data"]["tag"] == data["tag"]
                     for c in sup.notify_calls), msg="clear_notification")

    # --- vent advice notification: Done / Can't right now
    app.post("/api/action", {"kind": "goto", "data": {"step": "light"}})
    done = wait(lambda: _actions_for(sup, "DONE", tag="advice"), msg="advice notification")
    adv_call = done[0]["call"]
    assert {a["title"] for a in adv_call["body"]["data"]["actions"]} == {"Done, I did it", "Can't right now"}
    assert adv_call["body"]["title"] == "Do this now"
    before = app.get("/api/state")
    assert before["advice"]["action"] == "set_vent"
    for _ in range(3):                                           # pressed / delivered three times
        sup.fire_event("mobile_app_notification_action", {"action": done[0]["action"]})
    wait(lambda: _events(app, cid, "vent"), msg="vent event from notification")
    time.sleep(1.0)
    vents = _events(app, cid, "vent")
    assert len(vents) == 1 and vents[0]["data"]["advised"] is True and vents[0]["data"]["via"] == "notification"
    after = app.get("/api/state")
    adv = before["advice"]
    want = ({"bottom_mm": adv["to_bottom"], "top_pct": adv["to_top"]} if adv["vent"] == "both" else
            {"bottom_mm": adv["to_value"]} if adv["vent"] == "bottom" else {"top_pct": adv["to_value"]})
    assert {k: after["vents"][k] for k in want} == want

    # --- exactly once survives a restart: the same action delivered again after a restart
    app.stop()
    app.start()
    link_ok(app)
    sup.fire_event("mobile_app_notification_action", {"action": done[0]["action"]})
    sup.fire_event("mobile_app_notification_action", {"action": acks[0]["action"]})
    time.sleep(1.5)
    assert len(_events(app, cid, "vent")) == 1 and len(_events(app, cid, "ack")) == 1
    assert "already answered" in app.log()
    # someone else's notification action is ignored silently
    sup.fire_event("mobile_app_notification_action", {"action": "LIGHTS_OFF"})


def test_cant_right_now_snoozes_then_reminds(tmp_path, sup):
    a = AppServer(tmp_path / "data", supervisor=sup, options={"notify_services": [PHONE]}).start()
    try:
        link_ok(a)
        cid = a.post("/api/cooks", {"profile_id": "whole_chicken", "source": "sim",
                                    "sim": {"speed": 60, "seed": 3}})["id"]
        a.post("/api/action", {"kind": "goto", "data": {"step": "light"}})
        later = wait(lambda: _actions_for(sup, "LATER", tag="advice"), msg="advice notification")
        call = later[0]["call"]
        assert call["body"]["title"].startswith("[SIM] ")               # a simulation is always labelled
        n_before = len(sup.notify_calls)
        sup.fire_event("mobile_app_notification_action", {"action": later[0]["action"]})
        sup.fire_event("mobile_app_notification_action", {"action": later[0]["action"]})
        wait(lambda: _events(a, cid, "advice_snooze"), msg="snooze event")
        time.sleep(0.5)
        assert len(_events(a, cid, "advice_snooze")) == 1
        ev = _events(a, cid, "advice_snooze")[0]
        assert ev["data"]["minutes"] == 5 and ev["data"]["via"] == "notification"
        # 5 cook-minutes later (5 s at x60) the same advice is pushed again, with new buttons
        again = wait(lambda: _actions_for(sup, "DONE", tag="advice", since=n_before), timeout=30,
                     msg="reminder after the snooze")
        assert again[0]["action"] != later[0]["action"].replace("LATER", "DONE")
    finally:
        a.post("/api/action", {"kind": "abort"})
        a.stop()


def test_persistent_notification_fallback(tmp_path, sup):
    sup.fail_services = {"notify.mobile_app_my_phone"}
    a = AppServer(tmp_path / "data", supervisor=sup, options={"notify_services": [PHONE]}).start()
    try:
        r = a.post("/api/settings/test/notify", {"actions": True})
        assert r["ok"] is False
        assert any(x.startswith("ha: failed") for x in r["results"])
        assert any(x.startswith("persistent: ok (fallback") for x in r["results"])
        pn = [c for c in sup.service_calls if c["domain"] == "persistent_notification"]
        assert pn and pn[-1]["service"] == "create" and pn[-1]["body"]["notification_id"] == "bbq_cook_test"
        # no notify service at all -> persistent notification is the channel
        a.put("/api/settings", {"notify": {"ha_services": [], "ha_service": ""}})
        assert a.get("/api/integrations")["notify"]["channels"] == ["persistent"]
    finally:
        a.stop()


def test_addon_options_are_defaults_and_latest_change_wins(tmp_path, sup):
    data = tmp_path / "data"
    a = AppServer(data, supervisor=sup, options={"units": "F", "smoothing": "high"}).start()
    s = a.get("/api/settings")
    assert s["units"] == "F" and s["engine"]["smoothing_tau_s"] == 90.0
    a.put("/api/settings", {"units": "C"})                      # changed in the app
    a.stop()
    a = AppServer(data, supervisor=sup, options={"units": "F", "smoothing": "high"}).start()
    assert a.get("/api/settings")["units"] == "C"               # same options: the app's choice stays
    a.stop()
    a = AppServer(data, supervisor=sup, options={"units": "F", "smoothing": "low"}).start()
    s = a.get("/api/settings")
    assert s["units"] == "F" and s["engine"]["smoothing_tau_s"] == 20.0   # options changed in HA: they win
    a.stop()


def test_ingress_port_only_answers_the_supervisor(tmp_path, sup):
    a = AppServer(tmp_path / "d1", supervisor=sup, allowed_ips="172.30.32.2").start(expect_status=403)
    try:
        r = httpx.get(a.url + "/")
        assert r.status_code == 403 and "Home Assistant sidebar" in r.text
    finally:
        a.stop()
    # default in the add-on: the Supervisor (172.30.32.2) + the container itself (HEALTHCHECK)
    b = AppServer(tmp_path / "d2", supervisor=sup, allowed_ips=None).start()
    try:
        assert httpx.get(b.url + "/api/state").status_code == 200
    finally:
        b.stop()


def test_migration_from_standalone_db(tmp_path, sup):
    # a standalone install with one finished cook and one left active, plus learned vents
    old = AppServer(tmp_path / "old", allowed_ips=None).start()
    old.put("/api/settings", {"probes": [{"probe": "p1", "role": "grate", "name": "Grate"},
                                         {"probe": "p2", "role": "meat", "name": "Flat"}],
                              "ha": {"url": "http://10.0.0.9:8123", "token": "old-long-lived"}})
    c1 = old.post("/api/cooks", {"profile_id": "whole_chicken", "source": "manual"})["id"]
    old.post("/api/readings", {"temps": {"p1": 120, "p2": 40}})
    old.post("/api/action", {"kind": "finish"})
    old.post("/api/cooks", {"profile_id": "pork_ribs", "source": "manual"})
    old.post("/api/readings", {"temps": {"p1": 110}})
    old.stop()
    src = tmp_path / "old" / "bbq.db"

    a = AppServer(tmp_path / "data", supervisor=sup).start()
    try:
        r = httpx.post(a.url + "/api/migrate", content=src.read_bytes(), timeout=30)
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["cooks"] == 2 and d["readings"] >= 3 and d["settings"] is True
        cooks = a.get("/api/cooks")
        assert {c["status"] for c in cooks} == {"finished"}            # the active one can't take over
        assert a.get("/api/state")["active"] is False
        s = a.get("/api/settings")
        assert s["probes"][1]["name"] == "Flat"
        assert s["ha"]["via_supervisor"] is True                        # old URL/token dropped in the add-on
        again = httpx.post(a.url + "/api/migrate", content=src.read_bytes(), timeout=30).json()
        assert again["skipped"] is True and len(a.get("/api/cooks")) == 2
        bad = httpx.post(a.url + "/api/migrate", content=b"not a database", timeout=30)
        assert bad.status_code == 400
        assert len(list((tmp_path / "data").glob("import-*"))) == 0      # upload cleaned up
        rv = a.get(f"/api/cooks/{cooks[-1]['id']}")
        assert rv["cook"]["name"] and c1
    finally:
        a.stop()
