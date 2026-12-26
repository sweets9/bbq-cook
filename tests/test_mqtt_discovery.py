"""HA entities over MQTT discovery, against a REAL Mosquitto broker (Docker).

The app runs in add-on mode; the broker credentials come from the mock Supervisor's
``/services/mqtt`` exactly like the Mosquitto app provides them. A paho "spy" client
plays Home Assistant: it reads the discovery/state/availability topics and publishes
button / number / select commands and the HA birth message.
"""
from __future__ import annotations

import json
import signal
import time

import pytest

from tests.addon_harness import AppServer, Mosquitto, MqttSpy, docker_ok, wait
from tests.mock_ha import MockSupervisor

pytestmark = pytest.mark.skipif(not docker_ok(), reason="needs Docker for a real Mosquitto broker")

CONFIG = "homeassistant/device/bbq_cook/config"
STATE = "bbq_cook/state"
AVAIL = "bbq_cook/availability"


@pytest.fixture(scope="module")
def broker():
    b = Mosquitto().start()
    yield b
    b.stop()


@pytest.fixture
def sup(broker):
    s = MockSupervisor(mqtt={"host": "127.0.0.1", "port": broker.port, "username": broker.username,
                             "password": broker.password})
    s.start()
    yield s
    s.stop()


@pytest.fixture
def spy(broker):
    sp = MqttSpy(broker)
    yield sp
    sp.close()


def start_app(tmp_path, sup, name="data"):
    return AppServer(tmp_path / name, supervisor=sup, options={"mqtt_discovery": True}).start()


def disc_ok(app):
    return wait(lambda: app.get("/api/integrations")["mqtt"]["discovery"]["state"] == "ok", timeout=20,
                msg="MQTT discovery connected")


def test_discovery_entities_states_availability_and_controls(tmp_path, sup, spy, broker):
    app = start_app(tmp_path, sup)
    try:
        disc_ok(app)
        i = app.get("/api/integrations")
        assert i["mqtt"]["broker_from_supervisor"] is True
        cfg = wait(lambda: spy.last_json(CONFIG), msg="device discovery config")
        assert cfg["dev"]["name"] == "BBQ Cook" and cfg["dev"]["ids"] == ["bbq_cook"]
        cmps = cfg["cmps"]
        want = {"pit_temperature": "sensor", "meat_temperature": "sensor", "pit_target_temperature": "sensor",
                "probe_1": "sensor", "probe_4": "sensor", "step": "sensor", "advice": "sensor",
                "done_eta": "sensor", "bottom_vent": "sensor", "top_vent": "sensor",
                "cook_active": "binary_sensor", "alarm_active": "binary_sensor", "simulation": "binary_sensor",
                "advice_done": "button", "advice_later": "button", "ack_alarms": "button", "next_step": "button",
                "start_cook": "button", "finish_cook": "button", "pit_target": "number", "profile": "select"}
        for k, platform in want.items():
            assert cmps[k]["p"] == platform, k
        uids = [c["unique_id"] for c in cmps.values()]
        assert len(uids) == len(set(uids))
        assert cmps["done_eta"]["device_class"] == "timestamp"
        assert cfg["availability_topic"] == AVAIL and cfg["state_topic"] == STATE
        assert "Whole chicken" in " ".join(cmps["profile"]["options"]) or len(cmps["profile"]["options"]) >= 7
        assert wait(lambda: spy.last(AVAIL) == "online", msg="online")
        st = wait(lambda: spy.last_json(STATE), msg="state")
        assert st["active"] == "OFF" and st["step"] == "No cook"

        # --- select profile, then start a cook from HA (button); manual source (nothing mapped)
        prof = next(o for o in cmps["profile"]["options"] if "chicken" in o.lower())
        spy.publish("bbq_cook/cmd/profile", prof)
        wait(lambda: spy.last_json(STATE)["profile"] == prof, msg="select round-trip")
        spy.publish("bbq_cook/cmd/start_cook", "PRESS")
        s = wait(lambda: (x := spy.last_json(STATE))["active"] == "ON" and x, msg="cook active ON")
        assert app.get("/api/state")["cook"]["source"] == "manual"
        assert s["profile"] == prof

        # --- temperatures flow to the entity state
        app.post("/api/readings", {"temps": {"p1": 121.4, "p2": 35.2}})
        s = wait(lambda: (x := spy.last_json(STATE))["pit"] == 121.4 and x, timeout=20, msg="pit temp state")
        assert s["p1"] == 121.4

        # --- number: pit target round-trip
        spy.publish("bbq_cook/cmd/pit_target", "175")
        wait(lambda: spy.last_json(STATE)["pit_target"] == 175.0, msg="number round-trip")
        assert app.get("/api/state")["pit"]["target"] == 175.0

        # --- next step button; Done button applies the current advice once
        step0 = app.get("/api/state")["step"]["id"]
        spy.publish("bbq_cook/cmd/next_step", "PRESS")
        wait(lambda: app.get("/api/state")["step"]["id"] != step0, msg="next step")
        st = wait(lambda: (x := app.get("/api/state"))["advice"]["action"] == "set_vent" and x, timeout=20,
                  msg="vent advice after lighting")
        cid = st["cook"]["id"]
        spy.publish("bbq_cook/cmd/advice_done", "PRESS")
        wait(lambda: app.get(f"/api/cooks/{cid}/events?kinds=vent"), msg="vent event via HA button")
        s = wait(lambda: (x := spy.last_json(STATE))["bottom"] is not None and x, msg="vents published")
        assert len(app.get(f"/api/cooks/{cid}/events?kinds=vent")) == 1

        # --- HA restart (birth message) -> discovery + state republished
        spy.clear()
        spy.publish("homeassistant/status", "online")
        wait(lambda: spy.on(CONFIG) and spy.on(AVAIL) and spy.on(STATE), msg="republish on HA birth")

        # --- graceful stop -> offline
        app.stop()
        wait(lambda: spy.last(AVAIL) == "offline", msg="offline on SIGTERM")
    finally:
        app.stop()


def test_lwt_offline_on_kill_and_no_duplicates_after_restart(tmp_path, sup, broker):
    app = start_app(tmp_path, sup)
    disc_ok(app)
    spy = MqttSpy(broker)
    try:
        wait(lambda: spy.last(AVAIL) == "online", msg="online")
        cfg1 = wait(lambda: spy.last_json(CONFIG), msg="config")
        cid = app.post("/api/cooks", {"profile_id": "whole_chicken", "source": "sim",
                                      "sim": {"speed": 10, "seed": 2}})["id"]
        # SIGKILL: no goodbye; the broker publishes the last will after the keepalive (30 s x 1.5)
        app.stop(sig=signal.SIGKILL)
        wait(lambda: spy.last(AVAIL) == "offline", timeout=60, msg="LWT offline after kill -9")
        # a command left retained on the broker while we were down must not fire on reconnect
        spy.publish("bbq_cook/cmd/finish_cook", "PRESS", retain=True)
        app.start()
        disc_ok(app)
        wait(lambda: spy.last(AVAIL) == "online", msg="online again")
        time.sleep(1.5)
        st = app.get("/api/state")
        assert st["active"] is True and st["cook"]["id"] == cid          # resumed, not finished
        assert wait(lambda: spy.last_json(STATE)["active"] == "ON", msg="entity shows the resumed cook")
        spy.publish("bbq_cook/cmd/finish_cook", "", retain=True)          # clean up the broker
        # a fresh subscriber sees exactly ONE retained device config, identical ids
        late = MqttSpy(broker)
        try:
            cfgs = [p for p in late.on(CONFIG) if p]
            assert len(cfgs) == 1
            cfg2 = json.loads(cfgs[0])
            assert {k: v["unique_id"] for k, v in cfg2["cmps"].items()} == \
                   {k: v["unique_id"] for k, v in cfg1["cmps"].items()}
            assert late.last(AVAIL) == "online"
        finally:
            late.close()
    finally:
        spy.close()
        app.stop()


def test_no_broker_still_works_and_says_so(tmp_path):
    s = MockSupervisor(mqtt=None)
    s.start()
    try:
        app = AppServer(tmp_path / "data", supervisor=s).start()
        try:
            d = app.get("/api/integrations")["mqtt"]["discovery"]
            assert d["state"] == "off" and "no MQTT broker" in d["message"]
            cid = app.post("/api/cooks", {"profile_id": "whole_chicken", "source": "sim",
                                          "sim": {"speed": 60, "seed": 1}})["id"]
            assert app.get("/api/state")["cook"]["id"] == cid
            app.post("/api/action", {"kind": "abort"})
        finally:
            app.stop()
    finally:
        s.stop()
