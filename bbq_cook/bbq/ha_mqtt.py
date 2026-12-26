"""Home Assistant entities over MQTT discovery (Mosquitto).

One retained *device discovery* message (``homeassistant/device/bbq_cook/config``) creates
the device "BBQ Cook" with all its entities in one go; every entity has a fixed
``unique_id`` and ``default_entity_id``, so restarts and re-publishes update the same
entities instead of creating duplicates.

Topics (``<base>`` = ``bbq_cook``)::

    <base>/availability   online / offline  (retained; "offline" is also the MQTT last will,
                                             so HA shows the entities unavailable if we die)
    <base>/state          one JSON document with every value (retained)
    <base>/cmd/<name>     commands from HA buttons / number / select

HA's birth message (``homeassistant/status`` = ``online``) triggers a re-publish, so the
entities come back after an HA restart even if the broker lost its retained messages.

paho runs its network loop in its own thread; commands are handed to the asyncio loop.
"""
from __future__ import annotations

import asyncio
import json
import logging
import ssl
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional

import paho.mqtt.client as paho
from paho.mqtt.enums import CallbackAPIVersion

from . import __version__

log = logging.getLogger(__name__)

BASE = "bbq_cook"
DEVICE_ID = "bbq_cook"
Command = Callable[[str, str], Awaitable[None]]

# discrete fields: a change publishes at once; temperatures alone are throttled
DISCRETE = ("active", "alarm", "step", "advice", "done_at", "bottom", "top", "pit_target", "profile", "sim",
            "alarm_text", "advice_key")


def _num(v: Any) -> Optional[float]:
    return None if v is None else round(float(v), 1)


def _iso(ts: Optional[float]) -> Optional[str]:
    return None if not ts else datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat(timespec="seconds")


def entity_state(st: dict, next_profile_name: Optional[str] = None) -> dict:
    """Map the app's /api/state snapshot onto the flat JSON the HA entities read."""
    active = bool(st.get("active"))
    out: dict[str, Any] = {"active": "ON" if active else "OFF", "alarm": "OFF", "pit": None, "pit_target": None,
                           "meat": None, "meat_target": None, "p1": None, "p2": None, "p3": None, "p4": None,
                           "step": "No cook" if not active else None, "advice": None, "advice_key": None,
                           "done_at": None, "bottom": None, "top": None, "profile": next_profile_name,
                           "sim": False, "alarm_text": None,
                           "attrs": {"advice": {}, "alarm": {"alarms": []}, "probes": {}}}
    if not active:
        return out
    cook = st.get("cook") or {}
    sim = cook.get("source") in ("sim", "replay")
    out["sim"] = sim
    prof = cook.get("profile") or {}
    out["profile"] = prof.get("name")
    pit = st.get("pit") or {}
    out["pit"] = _num(pit.get("temp"))
    out["pit_target"] = _num(pit.get("target"))
    probes = st.get("probes") or []
    meats = []
    for p in probes:
        out[p["probe"]] = _num(p.get("temp"))
        out["attrs"]["probes"][p["probe"]] = {"role": p.get("role"), "name": p.get("name"),
                                              "stale": p.get("stale"), "quality": p.get("quality")}
        if p.get("role") == "meat" and p.get("temp") is not None:
            meats.append(p["temp"])
    out["meat"] = _num(max(meats)) if meats else None
    done = st.get("done_range") or (prof.get("milestones") or {}).get("done")
    if isinstance(done, dict):
        done = done.get("temp")
    if isinstance(done, list) and done:
        out["meat_target"] = _num(done[0])
    elif isinstance(done, (int, float)):
        out["meat_target"] = _num(done)
    step = (st.get("step") or {}).get("title") or (st.get("step") or {}).get("id")
    out["step"] = f"[SIM] {step}" if sim and step else step
    a = st.get("advice") or {}
    if a:
        msg = a.get("message") or ""
        out["advice"] = (("[SIM] " if sim else "") + msg)[:250]
        out["advice_key"] = a.get("key")
        out["attrs"]["advice"] = {"reason": a.get("reason"), "rule": a.get("rule"), "action": a.get("action"),
                                  "severity": a.get("severity"), "snoozed_until": _iso(a.get("snoozed_until")),
                                  "simulated": sim}
    fc = st.get("forecast") or {}
    out["done_at"] = _iso(fc.get("done_at"))
    v = st.get("vents") or {}
    out["bottom"], out["top"] = _num(v.get("bottom_mm")), _num(v.get("top_pct"))
    alarms = [x for x in (st.get("active_alarms") or []) if isinstance(x, dict)]
    live = [x for x in (st.get("alarms") or []) if isinstance(x, dict)]     # unacked, not snoozed
    out["alarm"] = "ON" if live else "OFF"
    out["alarm_text"] = (live[0].get("title") or live[0].get("key")) if live else None
    out["attrs"]["alarm"] = {"alarms": [{"key": x.get("key"), "title": x.get("title"), "severity": x.get("severity")}
                                        for x in alarms][:10], "simulated": sim}
    return out


def discovery_payload(profile_names: list[str], probe_names: dict[str, str], units: str = "C",
                      prefix: str = "homeassistant") -> dict:
    st, av = f"{BASE}/state", f"{BASE}/availability"
    unit = "°C"

    def temp(key: str, name: str, icon: Optional[str] = None) -> dict:
        d = {"p": "sensor", "name": name, "unique_id": f"bbq_cook_{key}",
             "default_entity_id": f"sensor.bbq_cook_{key}", "device_class": "temperature",
             "state_class": "measurement", "unit_of_measurement": unit, "suggested_display_precision": 0}
        if icon:
            d["icon"] = icon
        return d

    cmps: dict[str, dict] = {
        "pit_temperature": {**temp("pit_temperature", "Pit temperature", "mdi:grill"),
                            "value_template": "{{ value_json.pit }}"},
        "meat_temperature": {**temp("meat_temperature", "Meat temperature", "mdi:food-steak"),
                             "value_template": "{{ value_json.meat }}"},
        "pit_target_temperature": {**temp("pit_target_temperature", "Pit target", "mdi:target"),
                                   "value_template": "{{ value_json.pit_target }}", "state_class": None},
        "meat_target_temperature": {**temp("meat_target_temperature", "Meat target", "mdi:flag-checkered"),
                                    "value_template": "{{ value_json.meat_target }}", "state_class": None},
    }
    for i, pid in enumerate(("p1", "p2", "p3", "p4"), start=1):
        cmps[f"probe_{i}"] = {**temp(f"probe_{i}", probe_names.get(pid) or f"Probe {i}", "mdi:thermometer-probe"),
                              "value_template": f"{{{{ value_json.{pid} }}}}",
                              "json_attributes_template": f"{{{{ value_json.attrs.probes.{pid} | default({{}}) | tojson }}}}",
                              "json_attributes_topic": st}
    for c in cmps.values():
        if c.get("state_class") is None:
            c.pop("state_class", None)
    cmps.update({
        "step": {"p": "sensor", "name": "Current step", "unique_id": "bbq_cook_step",
                 "default_entity_id": "sensor.bbq_cook_step", "icon": "mdi:format-list-checks",
                 "value_template": "{{ value_json.step }}"},
        "advice": {"p": "sensor", "name": "Advice", "unique_id": "bbq_cook_advice",
                   "default_entity_id": "sensor.bbq_cook_advice", "icon": "mdi:account-tie-hat",
                   "value_template": "{{ value_json.advice }}", "json_attributes_topic": st,
                   "json_attributes_template": "{{ value_json.attrs.advice | tojson }}"},
        "done_eta": {"p": "sensor", "name": "Estimated done time", "unique_id": "bbq_cook_done_eta",
                     "default_entity_id": "sensor.bbq_cook_estimated_done", "device_class": "timestamp",
                     "value_template": "{{ value_json.done_at }}"},
        "bottom_vent": {"p": "sensor", "name": "Bottom vent (last told)", "unique_id": "bbq_cook_bottom_vent",
                        "default_entity_id": "sensor.bbq_cook_bottom_vent", "unit_of_measurement": "mm",
                        "icon": "mdi:arrow-collapse-up", "value_template": "{{ value_json.bottom }}"},
        "top_vent": {"p": "sensor", "name": "Top vent (last told)", "unique_id": "bbq_cook_top_vent",
                     "default_entity_id": "sensor.bbq_cook_top_vent", "unit_of_measurement": "%",
                     "icon": "mdi:arrow-collapse-down", "value_template": "{{ value_json.top }}"},
        "cook_active": {"p": "binary_sensor", "name": "Cook active", "unique_id": "bbq_cook_active",
                        "default_entity_id": "binary_sensor.bbq_cook_active", "device_class": "running",
                        "value_template": "{{ value_json.active }}"},
        "alarm_active": {"p": "binary_sensor", "name": "Alarm", "unique_id": "bbq_cook_alarm",
                         "default_entity_id": "binary_sensor.bbq_cook_alarm", "device_class": "problem",
                         "value_template": "{{ value_json.alarm }}", "json_attributes_topic": st,
                         "json_attributes_template": "{{ value_json.attrs.alarm | tojson }}"},
        "simulation": {"p": "binary_sensor", "name": "Simulation running", "unique_id": "bbq_cook_simulation",
                       "default_entity_id": "binary_sensor.bbq_cook_simulation", "icon": "mdi:test-tube",
                       "value_template": "{{ 'ON' if value_json.sim else 'OFF' }}"},
        "advice_done": {"p": "button", "name": "Done, I did it", "unique_id": "bbq_cook_advice_done",
                        "default_entity_id": "button.bbq_cook_done", "icon": "mdi:check-bold",
                        "command_topic": f"{BASE}/cmd/advice_done"},
        "advice_later": {"p": "button", "name": "Can't right now", "unique_id": "bbq_cook_advice_later",
                         "default_entity_id": "button.bbq_cook_later", "icon": "mdi:timer-sand",
                         "command_topic": f"{BASE}/cmd/advice_later"},
        "ack_alarms": {"p": "button", "name": "Acknowledge alarms", "unique_id": "bbq_cook_ack_alarms",
                       "default_entity_id": "button.bbq_cook_ack_alarms", "icon": "mdi:bell-check",
                       "command_topic": f"{BASE}/cmd/ack_alarms"},
        "next_step": {"p": "button", "name": "Next step", "unique_id": "bbq_cook_next_step",
                      "default_entity_id": "button.bbq_cook_next_step", "icon": "mdi:skip-next",
                      "command_topic": f"{BASE}/cmd/next_step"},
        "start_cook": {"p": "button", "name": "Start cook", "unique_id": "bbq_cook_start",
                       "default_entity_id": "button.bbq_cook_start", "icon": "mdi:play",
                       "command_topic": f"{BASE}/cmd/start_cook"},
        "finish_cook": {"p": "button", "name": "Finish cook", "unique_id": "bbq_cook_finish",
                        "default_entity_id": "button.bbq_cook_finish", "icon": "mdi:stop",
                        "command_topic": f"{BASE}/cmd/finish_cook"},
        "pit_target": {"p": "number", "name": "Pit target temperature", "unique_id": "bbq_cook_pit_target",
                       "default_entity_id": "number.bbq_cook_pit_target", "device_class": "temperature",
                       "unit_of_measurement": unit, "min": 40, "max": 400, "step": 1, "mode": "box",
                       "icon": "mdi:thermometer-lines", "value_template": "{{ value_json.pit_target }}",
                       "command_topic": f"{BASE}/cmd/pit_target"},
        "profile": {"p": "select", "name": "Profile", "unique_id": "bbq_cook_profile",
                    "default_entity_id": "select.bbq_cook_profile", "icon": "mdi:food-drumstick",
                    "options": profile_names or ["Custom"], "value_template": "{{ value_json.profile }}",
                    "command_topic": f"{BASE}/cmd/profile"},
    })
    return {
        "dev": {"ids": [DEVICE_ID], "name": "BBQ Cook", "mf": "BBQ Cook", "mdl": "Kamado sidekick chef",
                "sw": __version__},
        "o": {"name": "BBQ Cook add-on", "sw": __version__},
        "cmps": cmps,
        "state_topic": st,
        "availability_topic": av, "payload_available": "online", "payload_not_available": "offline",
        "qos": 1,
    }


class HAMqttBridge:
    """Publishes the BBQ Cook device to HA over MQTT and receives its commands."""

    def __init__(self, host: str, port: int = 1883, username: Optional[str] = None, password: Optional[str] = None,
                 on_command: Optional[Command] = None, prefix: str = "homeassistant", tls: bool = False,
                 temp_interval_s: float = 10.0) -> None:
        self.host, self.port = host, int(port)
        self.username, self.password = username or None, password or None
        self.on_command = on_command
        self.prefix = prefix
        self.tls = tls
        self.temp_interval_s = temp_interval_s
        self.state = "idle"
        self.message = "Not started"
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._client: Optional[paho.Client] = None
        self._discovery: Optional[dict] = None
        self._last_state: Optional[dict] = None
        self._last_pub = 0.0
        self.published = 0
        self.commands: list[tuple[float, str, str]] = []

    @property
    def config_topic(self) -> str:
        return f"{self.prefix}/device/{DEVICE_ID}/config"

    def status(self) -> dict:
        return {"state": self.state, "message": self.message, "broker": f"{self.host}:{self.port}",
                "published": self.published}

    async def start(self, discovery: dict) -> None:
        self._loop = asyncio.get_running_loop()
        self._discovery = discovery
        c = paho.Client(CallbackAPIVersion.VERSION2, client_id=f"bbq-cook-{uuid.uuid4().hex[:8]}",
                        protocol=paho.MQTTv311)
        if self.username:
            c.username_pw_set(self.username, self.password)
        if self.tls:
            c.tls_set_context(ssl.create_default_context())
        c.will_set(f"{BASE}/availability", "offline", qos=1, retain=True)
        c.reconnect_delay_set(1, 30)
        c.on_connect = self._cb_connect
        c.on_disconnect = self._cb_disconnect
        c.on_message = self._cb_message
        self._client = c
        self.state, self.message = "connecting", f"Connecting to {self.host}:{self.port}"
        try:
            c.connect_async(self.host, self.port, keepalive=30)
            c.loop_start()
        except Exception as exc:  # noqa: BLE001
            self.state, self.message = "error", f"MQTT: {exc}"
            log.warning("MQTT discovery: %s", self.message)

    async def stop(self) -> None:
        c = self._client
        if c is None:
            return
        self._client = None

        def shutdown() -> None:
            try:
                if c.is_connected():
                    c.publish(f"{BASE}/availability", "offline", qos=1, retain=True).wait_for_publish(2)
                c.disconnect()
            except Exception:  # noqa: BLE001
                pass
            c.loop_stop()
        await asyncio.get_running_loop().run_in_executor(None, shutdown)
        self.state, self.message = "idle", "Stopped"

    # ------------------------------------------------------------------ publishing
    def set_discovery(self, discovery: dict) -> None:
        if discovery != self._discovery:
            self._discovery = discovery
            self._publish_discovery()

    def _publish_discovery(self) -> None:
        c = self._client
        if c is None or not c.is_connected() or self._discovery is None:
            return
        c.publish(self.config_topic, json.dumps(self._discovery), qos=1, retain=True)

    def update(self, state: dict, force: bool = False) -> bool:
        """Publish the entity state if something discrete changed or temps are due."""
        now = time.monotonic()
        last = self._last_state
        changed = last is None or any(state.get(k) != last.get(k) for k in DISCRETE)
        temps_due = last is not None and state != last and now - self._last_pub >= self.temp_interval_s
        if not (force or changed or temps_due):
            return False
        self._last_state = state
        c = self._client
        if c is None or not c.is_connected():
            return False
        c.publish(f"{BASE}/state", json.dumps(state), qos=1, retain=True)
        self._last_pub = now
        self.published += 1
        return True

    def _publish_all(self) -> None:
        c = self._client
        if c is None:
            return
        self._publish_discovery()
        c.publish(f"{BASE}/availability", "online", qos=1, retain=True)
        if self._last_state is not None:
            c.publish(f"{BASE}/state", json.dumps(self._last_state), qos=1, retain=True)

    # ------------------------------------------------------------------ paho callbacks (paho thread)
    def _post(self, fn: Callable[..., None], *args: Any) -> None:
        if self._loop is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(fn, *args)

    def _cb_connect(self, client: paho.Client, userdata: Any, flags: Any, reason_code: Any, props: Any = None) -> None:
        if getattr(reason_code, "is_failure", False):
            self._post(self._set, "error", f"MQTT broker refused the connection: {reason_code}")
            return
        client.subscribe([(f"{BASE}/cmd/+", 1), (f"{self.prefix}/status", 1)])
        self._post(self._on_connected)

    def _cb_disconnect(self, client: paho.Client, userdata: Any, flags: Any, reason_code: Any, props: Any = None) -> None:
        self._post(self._set, "error", f"MQTT disconnected ({reason_code}); reconnecting")

    def _cb_message(self, client: paho.Client, userdata: Any, msg: paho.MQTTMessage) -> None:
        payload = msg.payload.decode("utf-8", "replace").strip()
        self._post(self._on_message, msg.topic, payload, bool(msg.retain))

    # ------------------------------------------------------------------ on the asyncio loop
    def _set(self, state: str, message: str) -> None:
        if (state, message) != (self.state, self.message):
            log.info("MQTT discovery: %s", message)
        self.state, self.message = state, message

    def _on_connected(self) -> None:
        self._set("ok", f"Connected to {self.host}:{self.port}; BBQ Cook device published")
        self._publish_all()

    def _on_message(self, topic: str, payload: str, retained: bool) -> None:
        if topic == f"{self.prefix}/status":
            if payload == "online":
                self._publish_all()          # HA restarted: make sure it sees us
            return
        if retained:
            return                           # a stale retained command must never fire
        name = topic.rsplit("/", 1)[-1]
        self.commands.append((time.time(), name, payload))
        del self.commands[:-50]
        if self.on_command is not None:
            t = asyncio.ensure_future(self.on_command(name, payload))
            t.add_done_callback(lambda f: f.exception() and log.warning("MQTT command %s failed: %s", name,
                                                                         f.exception()))
