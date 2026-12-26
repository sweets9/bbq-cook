"""Cook manager: owns the active cook, its adapter, persistence and the live stream.

Data flow:  adapter --readings--> ingest() --> engine --> events/alarms
                                                 |--> SQLite (readings, events, state)
                                                 |--> SSE subscribers, HA notify / webhook
Every owner action and every engine event is written to SQLite immediately and
the engine state is saved at least every couple of seconds, so a restart
resumes the cook where it was (see load()).
"""
from __future__ import annotations

import asyncio
import copy
import csv
import io
import json
import logging
import os
import random
import re
import secrets
import time
from pathlib import Path
from typing import Any, Optional

from . import addon, chef, fuel, safety
from .adapters.base import Adapter
from .adapters.local import ManualAdapter, ReplayAdapter, SimAdapter
from .coach import starting_vents
from .db import DB
from .engine import CookEngine, EngineSettings
from .models import ProbeConfig, Reading, ROLES, PROBE_IDS, default_probes
from .ha_link import NOTIFICATION_ACTION_EVENT, HALink
from .ha_mqtt import HAMqttBridge, discovery_payload, entity_state
from .notify import Notifier
from .planner import make_plan
from .sim import KamadoParams, KamadoSim

log = logging.getLogger("bbq")
PROFILE_DIR = Path(__file__).parent / "profiles"
# How long an unchanged sensor value is trusted. Home Assistant and Tuya only report changes, and
# meat in the stall can sit on one value for a long time. A device that drops off is reported
# "unavailable" at once, and the engine separately warns about a frozen pit probe.
MAX_AGE_S = {"grate": 900.0, "meat": 3600.0}
MAX_AGE_OTHER_S = 900.0
MAX_PIECES = 12
SEVERITY_ORDER = {"info": 0, "warn": 1, "urgent": 2}


def _pieces(v: Any) -> int:
    n = int(v or 1)
    if not 1 <= n <= MAX_PIECES:
        raise ValueError(f"pieces must be 1 to {MAX_PIECES}")
    return n


def _piece_name(i: int) -> str:
    return "Meat" if i == 0 else f"Meat {i + 1}"


def _probe_ages(probes: list[dict]) -> dict[str, float]:
    return {p["probe"]: MAX_AGE_S.get(p["role"], MAX_AGE_OTHER_S) for p in probes}


def _probe_roles(probes: list[dict]) -> dict[str, str]:
    return {p["probe"]: p["role"] for p in probes}


# shown first in their group; the rest follow by name
FIRST = ["pork_crackling_finish", "pork_crackling_start", "pork_belly", "pork_rack", "pork_shoulder", "pork_shoulder_sliced",
         "pork_loin", "pork_ribs", "pork_tenderloin", "brisket_low_slow", "brisket_hot_fast", "whole_chicken", "monitor"]
GROUPS = ["Pork", "Beef", "Lamb", "Poultry", "Fish", "High heat", "Your own"]


def builtin_profiles() -> dict[str, dict]:
    out = {}
    for f in sorted(PROFILE_DIR.glob("*.json")):
        p = json.loads(f.read_text())
        out[p["id"]] = p
    return out


def default_settings() -> dict:
    return {
        "units": "C",
        "kk_size": "23",
        "probes": [p.__dict__ for p in default_probes()],
        "engine": {k: v for k, v in EngineSettings().__dict__.items()},
        "manual": {"stale_after_s": 1200, "sensor_lost_min": 30},
        "ha": {"url": "", "token": "", "use_ws": True, "poll_s": 10,
               "mapping": [{"probe": p, "entity_id": "", "attribute": "", "kind": "celsius", "scale": 1.0,
                            "offset": 0.0, "index": i} for i, p in enumerate(PROBE_IDS)]},
        "mqtt": {"host": "", "port": 1883, "username": "", "password": "", "tls": False,
                 "mapping": [{"probe": p, "topic": "", "json_key": "", "kind": "celsius", "scale": 1.0,
                              "offset": 0.0, "index": i} for i, p in enumerate(PROBE_IDS)]},
        "notify": {"ha_service": "", "ha_services": [], "webhook_url": "", "min_severity": "warn",
                   "recoveries": True, "advice": True, "persistent": "fallback",
                   # Off by default: told once. When on, an unanswered alert comes back every N minutes.
                   "repeat_min": 0, "repeat_max": 4, "repeat_what": "urgent"},
        "fuel": {"kind": "beads", "bead_g": fuel.DEFAULT_BEAD_G, "bead_weighed": False},
        "sim": {"speed": 10, "seed": None},
        "discovery": {"enabled": True},          # HA entities over MQTT discovery
        "next_profile": "brisket_low_slow",      # what "Start cook" in HA starts
    }


def merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = merge(out[k], v)
        else:
            out[k] = v
    return out


class CookManager:
    def __init__(self, db: DB, data_dir: Path, tick_s: float = 1.0) -> None:
        self.db = db
        self.data_dir = Path(data_dir)
        self.tick_s = tick_s
        self.cook: Optional[dict] = None
        self.engine: Optional[CookEngine] = None
        self.adapter: Optional[Adapter] = None
        self.subscribers: set[asyncio.Queue] = set()
        self.notifier = Notifier({})
        self._tick_task: Optional[asyncio.Task] = None
        self._last_save = 0.0
        self._cook_sig: Optional[str] = None
        self._last_broadcast = 0.0
        self._dirty = False
        self._lock = asyncio.Lock()
        self._bg: set[asyncio.Task] = set()
        self.started_at = time.time()
        self.notify_log: list[dict] = []
        # Home Assistant integration (add-on: through the Supervisor; standalone: URL + token)
        self.addon = addon.is_addon()
        self.addon_options: dict = addon.load_options() if self.addon else {}
        self.addon_info: dict = {}
        self.mqtt_service: Optional[dict] = None      # broker from the Supervisor services API
        self.ha_link: Optional[HALink] = None
        self.bridge: Optional[HAMqttBridge] = None
        self._links_sig: Optional[str] = None
        self._action_lock = asyncio.Lock()

    # ------------------------------------------------------------------ settings & profiles
    def settings(self) -> dict:
        base = default_settings()
        if self.addon:
            base = merge(base, addon.options_as_settings(self.addon_options))
        s = merge(base, self.db.get_setting("app", {}))
        if not s["ha"]["url"] and os.environ.get("HA_URL"):
            s["ha"]["url"] = os.environ["HA_URL"]
        if not s["ha"]["token"] and os.environ.get("HA_TOKEN"):
            s["ha"]["token"] = os.environ["HA_TOKEN"]
        # In the add-on, Home Assistant is reached through the Supervisor proxy with the
        # Supervisor token: no URL or long-lived token to type in (an explicit URL+token in
        # Settings still overrides it, e.g. to read sensors from another HA).
        s["ha"]["via_supervisor"] = False
        if self.addon and not (s["ha"]["url"] and s["ha"]["token"]):
            s["ha"]["url"], s["ha"]["token"] = addon.core_url(), addon.token()
            s["ha"]["via_supervisor"] = True
        return s

    def effective_mqtt(self) -> dict:
        """MQTT broker settings: the ones typed in Settings, else the Supervisor's Mosquitto."""
        m = dict(self.settings()["mqtt"])
        m["from_supervisor"] = False
        if not m.get("host") and self.mqtt_service:
            sv = self.mqtt_service
            m.update(host=sv["host"], port=sv["port"], username=sv["username"], password=sv["password"],
                     tls=sv.get("ssl", False), from_supervisor=True)
        return m

    def apply_addon_options(self) -> None:
        """Options from the add-on Configuration tab are defaults under the app's own settings.
        When the owner changes them in HA they win once over what was saved in the app."""
        if not self.addon:
            return
        seen = self.db.get_setting("addon_options_seen")
        if seen == self.addon_options:
            return
        if seen is not None:
            cur = self.db.get_setting("app", {})
            over = addon.options_as_settings(self.addon_options)
            if self.addon_options.get("notify_services") == (seen or {}).get("notify_services"):
                over.pop("notify", None)
            self.db.set_setting("app", merge(cur, over))
        self.db.set_setting("addon_options_seen", self.addon_options)

    def save_settings(self, new: dict) -> dict:
        cur = self.db.get_setting("app", {})
        # never overwrite stored secrets with the masked placeholder
        for sec, key in (("ha", "token"), ("mqtt", "password")):
            if isinstance(new.get(sec), dict) and new[sec].get(key) == "********":
                new[sec].pop(key)
        if isinstance(new.get("ha"), dict):
            new["ha"].pop("via_supervisor", None)
            if self.addon and new["ha"].get("url") == addon.core_url():
                new["ha"]["url"] = ""        # never persist the Supervisor proxy as an override
        if "probes" in new:
            new["probes"] = _clean_probes(new["probes"])
        merged = merge(cur, new)
        self.db.set_setting("app", merged)
        self._configure_notifier()
        if self.bridge is not None:
            self.bridge.set_discovery(self._discovery())     # probe names / profiles may have changed
        return self.settings()

    def public_settings(self) -> dict:
        s = self.settings()
        if s["ha"].get("via_supervisor"):
            s["ha"]["url"], s["ha"]["token"] = "", ""
        if s["ha"].get("token"):
            s["ha"]["token"] = "********"
        if s["mqtt"].get("password"):
            s["mqtt"]["password"] = "********"
        s["ha"]["token_from_env"] = bool(os.environ.get("HA_TOKEN"))
        return s

    def _configure_notifier(self) -> None:
        s = self.settings()
        n = s["notify"]
        slug = self.addon_info.get("slug")
        self.notifier.configure({"ha_url": s["ha"]["url"], "ha_token": s["ha"]["token"],
                                 "ha_service": n.get("ha_service", ""), "ha_services": n.get("ha_services") or [],
                                 "persistent": n.get("persistent", "fallback"),
                                 "webhook_url": n["webhook_url"],
                                 "click_url": f"/hassio/ingress/{slug}" if slug else None,
                                 "ha_data": {"priority": "high", "ttl": 0}})

    def profiles(self) -> dict[str, dict]:
        p = builtin_profiles()
        for k, v in self.db.custom_profiles().items():
            v = dict(v)
            v["customised"] = k in p
            v["custom"] = k not in p
            v.setdefault("group", (p.get(k) or {}).get("group", "Your own"))
            p[k] = v
        order = {g: i for i, g in enumerate(GROUPS)}
        return dict(sorted(p.items(), key=lambda kv: (order.get(kv[1].get("group"), 99), FIRST.index(kv[0]) if kv[0] in FIRST else 99,
                                                         kv[1]["name"])))

    def profile(self, pid: str) -> dict:
        p = self.profiles().get(pid)
        if p is None:
            raise KeyError(pid)
        return p

    # ------------------------------------------------------------------ lifecycle
    async def startup(self) -> None:
        if self.addon:
            self.apply_addon_options()
            self.addon_info = await addon.self_info() or {}
            self.mqtt_service = await addon.mqtt_service()
            log.info("running as a Home Assistant add-on (slug %s); MQTT broker from Supervisor: %s",
                     self.addon_info.get("slug", "?"),
                     f"{self.mqtt_service['host']}:{self.mqtt_service['port']}" if self.mqtt_service else "none")
        self._configure_notifier()
        await self.restart_links()
        row = self.db.active_cook()
        if row:
            try:
                await self.load(row)
            except Exception:
                log.exception("could not resume cook %s", row["id"])
        self._tick_task = asyncio.create_task(self._tick_loop(), name="manager-tick")

    async def shutdown(self) -> None:
        await self._stop_links()
        if self._tick_task:
            self._tick_task.cancel()
            try:
                await self._tick_task
            except (asyncio.CancelledError, Exception):
                pass
        if self.adapter is not None:
            try:
                await self.adapter.stop()          # stop producing, but keep it for the final save
            except Exception:
                log.exception("adapter stop failed")
        self.save(force=True)
        self.adapter = None
        for t in list(self._bg):
            t.cancel()

    async def _stop_adapter(self) -> None:
        if self.adapter is not None:
            try:
                await self.adapter.stop()
            except Exception:
                log.exception("adapter stop failed")
        self.adapter = None

    def now(self) -> float:
        return self.adapter.now() if self.adapter is not None else time.time()

    # ------------------------------------------------------------------ start / load
    async def start_cook(self, req: dict) -> dict:
        async with self._lock:
            if self.cook is not None:
                raise RuntimeError("A cook is already running. Finish or abort it first.")
            s = self.settings()
            profile = copy.deepcopy(self.profile(req["profile_id"]))
            if req.get("stages"):
                profile["stages"] = chef.clean_stages(req["stages"])
            if req.get("processed") and profile.get("milestones", {}).get("done"):
                # rolled, stuffed or moisture-infused meat: cooked right through
                profile["safety"] = "processed"
            if req.get("target_c"):
                profile["pit"]["target"] = float(req["target_c"])
            source = req.get("source", "sim")
            if source not in ("sim", "manual", "ha", "mqtt"):
                raise ValueError("source must be sim, manual, ha or mqtt")
            probes = _clean_probes(req.get("probes") or s["probes"])
            if sum(p["role"] == "grate" for p in probes) > 1:
                raise ValueError("Only one probe can be the grate (pit) probe.")
            if not profile.get("monitor") and not any(p["role"] == "grate" for p in probes):
                raise ValueError("One probe must be the grate (pit) probe.")
            esettings = dict(s["engine"])
            esettings["kk_size"] = s.get("kk_size", "23")
            esettings["pieces"] = _pieces(req.get("pieces"))
            esettings["bead_g"] = fuel.bead_g(s)
            if source == "manual":
                esettings["stale_after_s"] = s["manual"]["stale_after_s"]
                esettings["sensor_lost_min"] = s["manual"]["sensor_lost_min"]
            now = time.time()
            weight = float(req.get("weight_kg") or profile.get("default_weight_kg", 4))
            eat_by = float(req.get("eat_by") or now + 14 * 3600)
            name = req.get("name") or f"{profile['name']} {time.strftime('%d %b', time.localtime(now))}"
            cid = self.db.create_cook(name=name, profile=profile, weight_kg=weight, eat_by=eat_by, source=source,
                                      probes=probes, settings=esettings, created_at=now)
            row = self.db.cook_row(cid)
            learned = self.db.learned(exclude_cook=cid, include_sim=(source == "sim"))
            engine = CookEngine(row, learned=learned)
            engine.st["fuel_factor"] = fuel.factor(self.db.get_setting(fuel.HISTORY_KEY, []))[0] if source != "sim" else 1.0
            if req.get("fuel"):
                f = req["fuel"]
                engine.act("fuel_loaded", {"kind": f.get("kind", "lump"), "amount": fuel.parse(f, fuel.bead_g(s)), "sure": bool(f.get("sure")),
                                           "size": f.get("size")}, now)
            elif req.get("fuel_kg"):
                engine.act("fuel_loaded", {"kg": float(req["fuel_kg"])}, now)
            want = req.get("meat_c") or (safety.CLASSES["processed"]["min_c"] if profile.get("safety") == "processed"
                                         and profile["milestones"]["done"][0] < 75 else None)
            if want:
                engine.act("set_meat_target", {"temp": float(want)}, now)
            if req.get("alerts"):
                engine.act("set_alerts", {"alerts": req["alerts"]}, now)
            if req.get("coaching") is False:
                engine.st["coaching"] = False
            begin = engine.begin_at(req["start"], now) if req.get("start") else []
            self.cook, self.engine = row, engine
            sim_cfg = req.get("sim") or {}
            try:
                self.adapter = self._make_adapter(row, sim_cfg=sim_cfg)
            except Exception:
                # roll back: a cook whose source can't start must not linger as "active"
                self.cook, self.engine, self.adapter = None, None, None
                self.db.delete_cook(cid)
                raise
            self.db.add_events(cid, [{"ts": now, "kind": "cook_start",
                                      "data": {"profile": profile["id"], "weight_kg": weight, "source": source,
                                               "plan": engine.st["plan"]}}])
            if source != "sim":
                self.db.set_setting(fuel.STOCK_KEY, None)      # the leftovers are in this cook now
            await self._handle_events(begin)
            self.save(force=True)
            await self.adapter.start(self._on_readings)
            await self._evaluate()
            return {"id": cid}

    def _make_adapter(self, row: dict, sim_cfg: Optional[dict] = None, source_state: Optional[dict] = None) -> Adapter:
        s = self.settings()
        src = row["source"]
        if src == "sim":
            if source_state and source_state.get("sim"):
                sim = KamadoSim.from_dict(source_state["sim"])
                speed = source_state.get("speed", s["sim"]["speed"])
            else:
                seed = (sim_cfg or {}).get("seed") or s["sim"].get("seed") or random.randint(1, 10 ** 6)
                params = KamadoParams()
                f = (self.engine.st.get("fuel") or {}) if self.engine else {}
                params.for_fuel(f.get("kind", "lump"), self.engine.st.get("fuel_size") if self.engine else "mixed")
                params.ambient_c = float((sim_cfg or {}).get("ambient_c", s["engine"].get("ambient_c", 20.0)))
                pmap, offs = {}, {}
                n_meat = 0
                for p in row["probes"]:
                    if p["role"] == "grate":
                        pmap[p["probe"]] = "grate"
                    elif p["role"] == "exhaust":
                        pmap[p["probe"]] = "exhaust"
                    elif p["role"] == "ambient":
                        pmap[p["probe"]] = "ambient"
                    elif p["role"] == "meat":
                        pieces = _pieces((row.get("settings") or {}).get("pieces"))
                        pmap[p["probe"]] = f"meat:{_piece_name(min(n_meat, pieces - 1))}"
                        offs[p["probe"]] = 1.5 * max(0, n_meat - pieces + 1)
                        n_meat += 1
                    else:
                        pmap[p["probe"]] = "none"
                sim = KamadoSim(row["created_at"], seed=int(seed), params=params,
                                fuel_kg=self.engine.st["fuel_loaded_kg"] if self.engine else 4.0,
                                probe_map=pmap, probe_offsets=offs)
                speed = (sim_cfg or {}).get("speed", s["sim"]["speed"])
            return SimAdapter(sim, speed=speed)
        if src == "manual":
            return ManualAdapter()
        if src == "replay":
            return self._make_replay(row, source_state)
        if src == "ha":
            from .adapters.ha import HAAdapter
            ha = s["ha"]
            if not ha["url"] or not ha["token"]:
                raise ValueError("Home Assistant URL and token are not configured (Settings).")
            mapping = [m for m in ha["mapping"] if m.get("entity_id")]
            return HAAdapter(ha["url"], ha["token"], mapping, poll_s=ha.get("poll_s", 10),
                             use_ws=ha.get("use_ws", True), probe_max_age=_probe_ages(row["probes"]),
                             roles=_probe_roles(row["probes"]))
        if src == "mqtt":
            from .adapters.mqtt import MQTTAdapter
            m = self.effective_mqtt()
            if not m["host"]:
                raise ValueError("MQTT broker is not configured (Settings).")
            mapping = [x for x in m["mapping"] if x.get("topic")]
            return MQTTAdapter(m["host"], int(m.get("port", 1883)), m.get("username") or None,
                               m.get("password") or None, mapping=mapping,
                               probe_max_age=_probe_ages(row["probes"]), roles=_probe_roles(row["probes"]))
        raise ValueError(f"unknown source {src}")

    async def load(self, row: dict) -> None:
        """Resume a persisted active cook after a restart."""
        learned = self.db.learned(exclude_cook=row["id"], include_sim=(row["source"] == "sim"))
        engine = CookEngine(row, state=row["state"], learned=learned)
        # rebuild the rolling signal buffers from the stored readings (last 4 h)
        last = self.db.q("SELECT MAX(ts) m FROM readings WHERE cook_id=?", (row["id"],))[0]["m"]
        if last is not None:
            batch: list[Reading] = []
            for r in self.db.readings(row["id"], since=last - 4 * 3600):
                rd = Reading(r["probe"], r["temp_c"], r["ts"], r["quality"])
                if batch and batch[-1].ts != rd.ts:
                    engine.ingest(batch)
                    batch = []
                batch.append(rd)
            if batch:
                engine.ingest(batch)
        engine.finish_restore()
        self.cook, self.engine = row, engine
        self.adapter = self._make_adapter(row, source_state=row.get("source_state"))
        engine._last_eval = self.adapter.now()
        self.db.add_events(row["id"], [{"ts": self.adapter.now(), "kind": "resume",
                                        "data": {"readings": self.db.reading_count(row["id"])}}])
        await self.adapter.start(self._on_readings)
        log.info("resumed cook %s at step %s", row["id"], engine.st["step"])

    # ------------------------------------------------------------------ data path
    async def _on_readings(self, readings: list[Reading]) -> None:
        if self.engine is None or self.cook is None or not readings:
            return
        self.engine.ingest(readings)
        self.db.add_readings(self.cook["id"], [(r.ts, r.probe, r.temp_c, r.quality) for r in readings])
        await self._evaluate(max(r.ts for r in readings))

    async def _evaluate(self, now: Optional[float] = None) -> None:
        if self.engine is None or self.cook is None:
            return
        now = now if now is not None else self.now()
        events, notes = self.engine.evaluate(now)
        await self._handle_events(events)
        for n in notes:
            self._dispatch(n.to_dict())
        self._maybe_notify_advice(now)
        self._maybe_repeat_alarms(now)
        self._dirty = True
        self.save(force=bool(events))
        if self.engine.st["step"] == "done" and self.cook is not None:
            await self.finish("finished")

    async def _handle_events(self, events: list[dict]) -> None:
        if not events or self.cook is None:
            return
        cid = self.cook["id"]
        self.db.add_events(cid, events)
        sim = self.adapter.sim if isinstance(self.adapter, SimAdapter) else None
        for e in events:
            k, d = e["kind"], e.get("data", {})
            if k == "learned":
                self.db.add_learned(cid, d, e["ts"])
            if sim is None:
                continue
            async with self.adapter.lock:
                if k == "vent":
                    sim.set_vents(d.get("bottom_mm"), d.get("top_pct"))
                elif k == "lit":
                    sim.light()
                elif k == "meat_on":
                    for i in range(self.engine.pieces):
                        sim.add_meat(_piece_name(i), self.engine.profile.get("meat_kind", "brisket"),
                                     self.cook["weight_kg"] * (1 - 0.03 * i))     # no two pieces are equal
                elif k == "step":
                    sim.lift_meat(bool((chef.stage(self.engine.profile, d.get("to")) or {}).get("off")))
                elif k == "wrap":
                    sim.wrap()
                elif k == "fuel":
                    sim.add_fuel(float(d.get("kg", 1.5)))
                elif k == "relight":
                    sim.s.lit = max(sim.s.lit, 0.25)
                    sim.open_lid(120)
                elif k == "tender_check":
                    sim.open_lid(30)
                elif k == "rest":
                    sim.remove_meat()
                    sim.open_lid(60)

    def _dispatch(self, note: dict) -> None:
        self.broadcast({"type": "alarm", "alarm": note})
        s = self.settings()["notify"]
        if note["reason"] == "recovered" and not s.get("recoveries", True):
            return
        sev = "warn" if note["reason"] == "recovered" else note["severity"]
        if SEVERITY_ORDER.get(sev, 0) < SEVERITY_ORDER.get(s.get("min_severity", "warn"), 1):
            return
        if not self.notifier.channels:
            return
        recovered = note["reason"] == "recovered"
        actions = None if recovered else self._actions(
            [("ACK", "OK, got it"), ("SNOOZE", "Snooze 10 min")], note["key"])
        self._send(note["title"], note["message"], {"key": note["key"], "severity": note["severity"],
                                                    "reason": note["reason"]},
                   tag=f"alarm_{note['key']}", actions=actions, urgent=note["severity"] == "urgent")

    def _send(self, title: str, message: str, data: dict, *, tag: str, actions: Optional[list[dict]] = None,
              urgent: bool = False) -> None:
        sim = bool(self.cook and self.cook["source"] in ("sim", "replay"))
        prefix = "[SIM] " if sim else ""
        data = {**data, "cook_id": self.cook["id"] if self.cook else None, "simulated": sim}

        async def go():
            res = await self.notifier.send(prefix + title, message, data, tag=tag, actions=actions, urgent=urgent)
            self.notify_log.append({"ts": time.time(), "key": data.get("key"), "tag": tag, "results": res})
            del self.notify_log[:-50]
        self._spawn(go())

    def _spawn(self, coro: Any) -> None:
        t = asyncio.create_task(coro)
        self._bg.add(t)
        t.add_done_callback(self._bg.discard)

    # ------------------------------------------------------------------ advice notifications
    ADVICE_NOTIFY_ACTIONS = ("set_vent", "add_fuel", "shutdown", "check")

    def _maybe_notify_advice(self, now: float) -> None:
        """Push "do this now" advice to the phone once per distinct advice (with Done /
        Can't right now buttons); again only when a "Can't right now" snooze runs out."""
        e = self.engine
        if e is None or self.cook is None or not self.settings()["notify"].get("advice", True):
            return
        a = e.advice
        if a is None or a.action not in self.ADVICE_NOTIFY_ACTIONS or not self.notifier.channels:
            return
        st = e.st
        rec = st.get("advice_notified") or {}
        sn = st.get("advice_snooze") or {}
        rep = self._repeat_s(a.severity)
        if rec.get("key") == a.key and rep and not (sn.get("key") == a.key and now < (sn.get("until") or 0)) \
                and now - rec["ts"] >= rep and rec.get("n", 0) < self._repeat_max():
            rec = {**rec, "ts": now, "n": rec.get("n", 0) + 1}
        elif rec.get("key") == a.key:
            snoozed_until = sn.get("until") if sn.get("key") == a.key else None
            if not snoozed_until or now < snoozed_until or rec.get("after_snooze") == snoozed_until:
                return
            rec = {"key": a.key, "ts": now, "after_snooze": snoozed_until}
        else:
            # a new advice within 5 min of the last push only goes out if it is urgent
            if rec.get("ts") and now - rec["ts"] < 300 and a.severity != "urgent":
                return
            rec = {"key": a.key, "ts": now}
        st["advice_notified"] = rec
        self._dirty = True
        acts = [("DONE", "Done, I did it"), ("LATER", "Can't right now")] if a.action != "check" or \
            a.rule == "R7.ash" else [("LATER", "Remind me in 5 min")]
        self._send("Do this now" if a.action != "check" else "Check", a.message, {"key": a.key, "rule": a.rule},
                   tag="advice", actions=self._actions(acts, a.key), urgent=a.severity == "urgent")

    def _repeat_s(self, severity: str) -> float:
        n = self.settings()["notify"]
        m = float(n.get("repeat_min") or 0)
        return m * 60 if m > 0 and (severity == "urgent" or n.get("repeat_what") == "all") else 0.0

    def _repeat_max(self) -> int:
        return int(self.settings()["notify"].get("repeat_max") or 4)

    def _maybe_repeat_alarms(self, now: float) -> None:
        """Only if the owner asked for repeats: an alarm nobody has answered goes out again."""
        if self.engine is None or not float(self.settings()["notify"].get("repeat_min") or 0):
            return
        log_ = self.engine.st.setdefault("alarm_repeats", {})
        live = {r["key"]: r for r in self.engine.alarms.banner(now)}
        for k in [k for k in log_ if k not in live]:
            del log_[k]
        for k, r in live.items():
            rep = self._repeat_s(r["severity"])
            rec = log_.setdefault(k, {"ts": now, "n": 0})
            if rep and now - rec["ts"] >= rep and rec["n"] < self._repeat_max():
                rec.update(ts=now, n=rec["n"] + 1)
                self._dispatch({"key": k, "title": r["title"], "message": r["message"], "severity": r["severity"],
                                "ts": now, "reason": "repeat"})

    # ------------------------------------------------------------------ actionable notifications
    def _actions(self, verbs: list[tuple[str, str]], key: str) -> list[dict]:
        """Register one notification's buttons; the id is single-use (exactly-once)."""
        nid = secrets.token_hex(5)
        reg = self.db.get_setting("notify_actions", {})
        reg[nid] = {"cook": self.cook["id"] if self.cook else None, "key": key, "ts": time.time(), "used": None}
        if len(reg) > 200:
            for old in sorted(reg, key=lambda k: reg[k]["ts"])[:len(reg) - 200]:
                reg.pop(old)
        self.db.set_setting("notify_actions", reg)
        return [{"action": f"BBQCOOK_{v}_{nid}", "title": t} for v, t in verbs]

    async def handle_ha_event(self, event_type: str, data: dict) -> Optional[str]:
        """``mobile_app_notification_action`` from the companion app. Returns what was done."""
        if event_type != NOTIFICATION_ACTION_EVENT:
            return None
        m = re.fullmatch(r"BBQCOOK_(DONE|LATER|ACK|SNOOZE)_([0-9a-f]{10})", str(data.get("action", "")))
        if not m:
            return None                      # someone else's notification
        verb, nid = m.groups()
        async with self._action_lock:
            reg = self.db.get_setting("notify_actions", {})
            rec = reg.get(nid)
            if rec is None:
                log.info("notification action %s: unknown id (expired)", verb)
                return "unknown"
            if rec.get("used"):
                log.info("notification action %s ignored: that notification was already answered", verb)
                return "duplicate"
            rec["used"] = {"verb": verb, "ts": time.time()}
            self.db.set_setting("notify_actions", reg)
            if self.cook is None or rec.get("cook") != self.cook["id"]:
                return "stale"
            key = rec["key"]
            now = self.now()
            if verb == "DONE":
                ev = self.engine.act("advice_done", {"key": key}, now)
            elif verb == "LATER":
                ev = self.engine.act("advice_snooze", {"key": key, "minutes": 5}, now)
            elif verb == "ACK":
                ev = self.engine.act("ack", {"key": key}, now)
            else:
                ev = self.engine.act("snooze", {"key": key, "minutes": 10}, now)
            for e in ev:
                e.setdefault("data", {})["via"] = "notification"
            await self._handle_events(ev)
            await self._evaluate(now)
            self.save(force=True)
            self.broadcast_state(force=True)
            log.info("notification action %s for %s: %d event(s)", verb, key, len(ev))
            if verb in ("ACK", "DONE"):
                self._spawn(self.notifier.clear(f"alarm_{key}" if verb == "ACK" else "advice"))
            return verb.lower() if ev else "no-op"

    # ------------------------------------------------------------------ HA links (events, MQTT entities)
    def _links_signature(self) -> str:
        s = self.settings()
        m = self.effective_mqtt()
        return json.dumps([s["ha"]["url"], s["ha"]["token"], m.get("host"), m.get("port"), m.get("username"),
                           m.get("password"), m.get("tls"), s["discovery"]["enabled"],
                           self.addon_options.get("mqtt_discovery", True)])

    async def restart_links(self, force: bool = False) -> None:
        sig = self._links_signature()
        if not force and sig == self._links_sig:
            return
        await self._stop_links()
        self._links_sig = sig
        s = self.settings()
        if s["ha"]["url"] and s["ha"]["token"]:
            try:
                self.ha_link = HALink(s["ha"]["url"], s["ha"]["token"], on_event=self.handle_ha_event)
                self.ha_link.start()
            except ValueError as exc:
                log.warning("Home Assistant link not started: %s", exc)
                self.ha_link = None
        m = self.effective_mqtt()
        if m.get("host") and s["discovery"]["enabled"] and self.addon_options.get("mqtt_discovery", True):
            self.bridge = HAMqttBridge(m["host"], int(m.get("port") or 1883), m.get("username") or None,
                                       m.get("password") or None, on_command=self.handle_command,
                                       tls=bool(m.get("tls")))
            await self.bridge.start(self._discovery())
            self.publish_entities(force=True)

    async def _stop_links(self) -> None:
        if self.bridge is not None:
            await self.bridge.stop()
            self.bridge = None
        if self.ha_link is not None:
            await self.ha_link.stop()
            self.ha_link = None

    def _discovery(self) -> dict:
        s = self.settings()
        names = {}
        for p in s["probes"]:
            n = int(p["probe"][1:])
            label = {"grate": "pit", "meat": "meat", "exhaust": "exhaust", "ambient": "ambient"}.get(p["role"])
            names[p["probe"]] = f"Probe {n}" + (f" ({label}{': ' + p['name'] if p.get('name') else ''})" if label else "")
        return discovery_payload([p["name"] for p in self.profiles().values()], names, s["units"])

    def publish_entities(self, force: bool = False) -> None:
        if self.bridge is None:
            return
        try:
            self.bridge.set_discovery(self._discovery()) if force else None
            nxt = self.profiles().get(self.settings().get("next_profile") or "", {}).get("name")
            self.bridge.update(entity_state(self.state(), nxt), force=force)
        except Exception:  # noqa: BLE001 - never let HA publishing break the cook loop
            log.exception("publishing HA entities failed")

    async def handle_command(self, name: str, payload: str) -> None:
        """Commands from the HA entities (MQTT buttons / number / select)."""
        log.info("HA command %s %s", name, payload[:40])
        try:
            if name == "profile":
                pid = next((k for k, v in self.profiles().items() if v["name"] == payload), None)
                if pid and self.cook is None:
                    self.save_settings({"next_profile": pid})
            elif name == "start_cook":
                if self.cook is None:
                    s = self.settings()
                    await self.start_cook({"profile_id": s.get("next_profile") or "brisket_low_slow",
                                           "source": self.default_source()})
            elif self.cook is None:
                log.info("HA command %s ignored: no active cook", name)
            elif name == "advice_done":
                await self.act("advice_done", {})
            elif name == "advice_later":
                await self.act("advice_snooze", {"minutes": 5})
            elif name == "ack_alarms":
                await self.act("ack_all", {})
            elif name == "next_step":
                await self.act("next", {})
            elif name == "finish_cook":
                await self.finish("finished")
            elif name == "pit_target":
                await self.act("set_target", {"target": float(payload)})
        except (ValueError, RuntimeError, KeyError) as exc:
            log.warning("HA command %s failed: %s", name, exc)
        self.publish_entities(force=True)

    def default_source(self) -> str:
        """Probe source for a cook started from HA: mapped HA entities, else MQTT, else manual."""
        s = self.settings()
        if any(m.get("entity_id") for m in s["ha"]["mapping"]) and s["ha"]["url"]:
            return "ha"
        if any(m.get("topic") for m in s["mqtt"]["mapping"]) and self.effective_mqtt().get("host"):
            return "mqtt"
        return "manual"

    def integrations(self) -> dict:
        s = self.settings()
        return {
            "addon": self.addon,
            "addon_slug": self.addon_info.get("slug"),
            "addon_options": self.addon_options if self.addon else None,
            "ha": {"configured": bool(s["ha"]["url"] and s["ha"]["token"]), "via_supervisor": s["ha"]["via_supervisor"],
                   **(self.ha_link.status() if self.ha_link else {"state": "off", "message": "Not configured"})},
            "mqtt": {"broker_from_supervisor": bool(self.mqtt_service) and not s["mqtt"]["host"],
                     "discovery": self.bridge.status() if self.bridge else
                     {"state": "off", "message": "MQTT discovery is off: no MQTT broker configured"
                      if not self.effective_mqtt().get("host") else "MQTT discovery is turned off"}},
            "notify": {"channels": self.notifier.channels, "services": self.notifier.config.get("ha_services", []),
                       "persistent": self.notifier.config.get("persistent"), "last": self.notify_log[-5:]},
        }

    def save(self, force: bool = False) -> None:
        if self.engine is None or self.cook is None:
            return
        now = time.monotonic()
        if not force and (not self._dirty or now - self._last_save < 2.0):
            return
        src_state = None
        if isinstance(self.adapter, SimAdapter):
            src_state = {"sim": self.adapter.sim.to_dict(), "speed": self.adapter.speed}
        elif isinstance(self.adapter, ReplayAdapter):
            src_state = {"replay": self.adapter.state(), "from_cook": (self.cook.get("source_state") or {}).get("from_cook")}
        self.db.save_state(self.cook["id"], self.engine.to_state(), src_state)
        # what the owner changed about the cook itself (probes, stages, eat-by)
        sig = json.dumps([self.engine.profile, self.cook["probes"], self.cook["eat_by"]], sort_keys=True)
        if self._cook_sig is None or not self._cook_sig == f"{self.cook['id']}:{sig}":
            self._cook_sig = f"{self.cook['id']}:{sig}"
            self.db.save_cook(self.cook["id"], profile=self.engine.profile, probes=self.cook["probes"],
                              eat_by=self.cook["eat_by"])
        self._last_save = now
        self._dirty = False

    async def _tick_loop(self) -> None:
        while True:
            await asyncio.sleep(self.tick_s)
            try:
                if self.engine is not None:
                    await self._evaluate()
                self.broadcast_state()
                self.publish_entities()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("tick failed")

    # ------------------------------------------------------------------ owner actions
    async def act(self, kind: str, data: dict) -> dict:
        if self.engine is None or self.cook is None:
            raise RuntimeError("No active cook.")
        now = self.now()
        if kind == "finish":
            await self.finish("finished")
            return {"ok": True}
        if kind == "abort":
            await self.finish("aborted")
            return {"ok": True}
        if kind == "photo":
            raise ValueError("use the photo endpoint")
        data = dict(data or {})
        if kind == "probes":
            data["probes"] = _clean_probes(data.get("probes") or [])
        if kind in ("add_fuel", "advice_done", "fuel_left") and any(data.get(k) for k in ("lump_kg", "beads_kg", "beads")):
            data["amount"] = fuel.parse(data, fuel.bead_g(self.settings()))
        if kind == "edit_cook":
            events = self.engine.edit_profile(_clean_edit(data), now)
        else:
            events = self.engine.act(kind, data, now)
        if kind == "probes" and events:
            self._apply_probe_roles(remember=bool(data.get("remember", True)))
        await self._handle_events(events)
        await self._evaluate(now)
        self.save(force=True)
        self.broadcast_state(force=True)
        self.publish_entities()
        if kind == "ack" and self.notifier.ha_ready:
            self._spawn(self.notifier.clear(f"alarm_{data.get('key')}"))
        elif kind == "advice_done" and events and self.notifier.ha_ready:
            self._spawn(self.notifier.clear("advice"))
        return {"ok": True, "events": events}

    def _apply_probe_roles(self, remember: bool) -> None:
        """Sockets changed mid-cook: tell the adapter, and make it the default for the next cook."""
        probes = self.cook["probes"]
        cache = getattr(self.adapter, "_cache", None)
        if cache is not None:
            cache.set_roles(_probe_roles(probes), _probe_ages(probes))
        if isinstance(self.adapter, SimAdapter):
            pm, n = self.adapter.sim.probe_map, 0
            for p in probes:
                if p["role"] in ("grate", "exhaust", "ambient"):
                    pm[p["probe"]] = p["role"]
                elif p["role"] == "meat":
                    pm[p["probe"]] = f"meat:{_piece_name(min(n, self.engine.pieces - 1))}"
                    n += 1
                else:
                    pm[p["probe"]] = "none"
        if remember and self.cook["source"] not in ("sim", "replay"):
            self.save_settings({"probes": copy.deepcopy(probes)})

    # ------------------------------------------------------------------ charcoal
    def fuel_info(self) -> dict:
        s = self.settings()
        hist = self.db.get_setting(fuel.HISTORY_KEY, []) or []
        f, n = fuel.factor(hist)
        return {"kind": s["fuel"]["kind"], "bead_g": fuel.bead_g(s), "bead_weighed": s["fuel"].get("bead_weighed", False),
                "ratio": fuel.BEAD_KG_PER_LUMP_KG, "factor": f, "factor_cooks": n, "history": hist[::-1],
                "stock": self.db.get_setting(fuel.STOCK_KEY), "stock_text": fuel.describe(
                    self.db.get_setting(fuel.STOCK_KEY) or {}, fuel.bead_g(s))}

    def set_stock(self, d: dict) -> dict:
        a = fuel.parse(d, fuel.bead_g(self.settings()))
        self.db.set_setting(fuel.STOCK_KEY, {**a, "measured": True, "ts": time.time()})
        return self.fuel_info()

    def record_leftover(self, cid: int, d: dict) -> dict:
        """What was left when the fire was out. Teaches the burn rate and is reused next time."""
        row = self.db.cook_row(cid)
        if row is None:
            raise KeyError(cid)
        if self.cook is not None and self.cook["id"] == cid:
            raise RuntimeError("Finish the cook first: weigh what's left once it's cold.")
        st = row.get("state") or {}
        bead = fuel.bead_g(self.settings())
        loaded = float(st.get("fuel_loaded_kg") or 0) + float(st.get("fuel_added_kg") or 0)
        if d.get("fraction") not in (None, ""):
            fr = min(1.0, max(0.0, float(d["fraction"])))
            f = st.get("fuel") or {"lump_kg": loaded}
            a = {k: round(fr * ((f.get(k) or 0) + (f.get("added_" + k) or 0)), 3) for k in ("lump_kg", "beads_kg")}
            if not st.get("fuel"):
                a["lump_kg"] = round(fr * loaded, 3)
        else:
            a = fuel.parse(d, bead)
        left = fuel.lump_eq(a)
        if left > loaded + 0.05:
            raise ValueError(f"That's more than went in ({loaded:.1f} kg of lump, or the same heat in beads).")
        model = float(st.get("fuel_burned_kg") or 0) + (float(st.get("fuel_lighting_kg", 0.3)) if st.get("lit_at") else 0.0)
        real = row["source"] not in ("sim", "replay", "import")
        hist, rec = fuel.record(self.db.get_setting(fuel.HISTORY_KEY, []) if real else [], cid, time.time(), loaded, 0.0,
                                left, model, row["name"])
        rec = {**rec, "amount": a, "estimate": d.get("fraction") not in (None, "")}
        st["fuel_leftover"] = rec
        self.db.save_state(cid, st)
        if real:
            self.db.set_setting(fuel.HISTORY_KEY, hist)
            self.db.set_setting(fuel.STOCK_KEY, {**a, "measured": not rec["estimate"], "ts": time.time()})
        return rec

    async def manual_readings(self, temps: dict, unit: str = "C") -> int:
        if not isinstance(self.adapter, ManualAdapter):
            raise RuntimeError("The active cook is not using manual entry.")
        clean = {}
        for k, v in temps.items():
            if k not in PROBE_IDS or v in (None, ""):
                continue
            v = float(v)
            if unit.upper() == "F":
                v = (v - 32) * 5 / 9
            clean[k] = v
        rs = await self.adapter.submit(clean)
        self.broadcast_state(force=True)
        return len(rs)

    async def finish(self, status: str = "finished") -> None:
        if self.cook is None:
            return
        cid = self.cook["id"]
        now = self.now()
        self.db.add_events(cid, [{"ts": now, "kind": "cook_end", "data": {"status": status}}])
        self.save(force=True)
        self.db.end_cook(cid, status, now)
        if self.cook["source"] not in ("sim", "replay") and self.engine.st["lit_at"]:
            left = self.engine.snapshot(now)["fuel"]["left_amount"]
            self.db.set_setting(fuel.STOCK_KEY, {**left, "measured": False, "ts": time.time()})
        await self._stop_adapter()
        self.cook, self.engine = None, None
        self.broadcast_state(force=True)

    # ------------------------------------------------------------------ sim controls
    def sim(self) -> Optional[SimAdapter]:
        return self.adapter if isinstance(self.adapter, SimAdapter) else None

    async def sim_fault(self, fault: str, value: Optional[float] = None, probe: Optional[str] = None) -> dict:
        a = self.sim()
        if a is None:
            raise RuntimeError("The active cook is not simulated.")
        async with a.lock:
            a.sim.inject(fault, value, probe)
        self.db.add_events(self.cook["id"], [{"ts": self.now(), "kind": "sim_fault",
                                              "data": {"fault": fault, "value": value, "probe": probe}}])
        return a.sim.snapshot()

    def set_speed(self, speed: float) -> float:
        a = self.adapter
        if not isinstance(a, (SimAdapter, ReplayAdapter)):
            raise RuntimeError("Speed only applies to simulated or replayed cooks.")
        a.set_speed(speed)
        self.save(force=True)
        return a.speed

    # ------------------------------------------------------------------ replay / import / export
    def _make_replay(self, row: dict, source_state: Optional[dict]) -> ReplayAdapter:
        st = source_state or row.get("source_state") or {}
        src_id = st.get("from_cook")
        rows = self.db.readings(src_id) if src_id else []
        rs = [Reading(r["probe"], r["temp_c"], r["ts"], r["quality"]) for r in rows]
        rp = st.get("replay") or {}
        a = ReplayAdapter(rs, speed=rp.get("speed", st.get("speed", 60)), start_ts=rp.get("t"))
        return a

    async def start_replay(self, from_cook: int, speed: float = 60.0) -> dict:
        async with self._lock:
            if self.cook is not None:
                raise RuntimeError("A cook is already running. Finish or abort it first.")
            src = self.db.cook_row(from_cook)
            if src is None:
                raise KeyError(from_cook)
            rows = self.db.readings(from_cook)
            if not rows:
                raise ValueError("That cook has no readings to replay.")
            t0 = rows[0]["ts"]
            settings = dict(src["settings"])
            cid = self.db.create_cook(name=f"Replay of {src['name']}", profile=src["profile"],
                                      weight_kg=src["weight_kg"], eat_by=src["eat_by"], source="replay",
                                      probes=src["probes"], settings=settings, created_at=t0 - 1)
            self.db.save_state(cid, {}, {"from_cook": from_cook, "replay": {"t": t0 - 1, "speed": speed}})
            row = self.db.cook_row(cid)
            row["state"] = None
            engine = CookEngine(row, learned=[])
            self.cook, self.engine = row, engine
            self.adapter = self._make_replay(row, row["source_state"])
            # replay the owner's recorded actions at their original times
            acts = []
            for e in self.db.events(from_cook, kinds=["step", "vent", "wrap", "fuel", "relight", "fuel_left", "tender_check", "target", "probes", "meat_target"]):
                d = e["data"]
                if e["kind"] == "step" and not d.get("auto"):
                    acts.append((e["ts"], "goto", {"step": d["to"]}))
                elif e["kind"] == "vent":
                    acts.append((e["ts"], "vents", {"bottom_mm": d["bottom_mm"], "top_pct": d["top_pct"]}))
                elif e["kind"] == "wrap":
                    acts.append((e["ts"], "wrap", {}))
                elif e["kind"] == "fuel":
                    acts.append((e["ts"], "add_fuel", d))
                elif e["kind"] == "relight":
                    acts.append((e["ts"], "relight", {}))
                elif e["kind"] == "fuel_left":
                    acts.append((e["ts"], "fuel_left", {"amount": {"lump_kg": d["kg"], "beads_kg": 0}, "size": d.get("size")}))
                elif e["kind"] == "tender_check":
                    acts.append((e["ts"], "not_yet", {}))
                elif e["kind"] == "target":
                    acts.append((e["ts"], "set_target", d))
                elif e["kind"] == "meat_target":
                    acts.append((e["ts"], "set_meat_target", d))
            self._replay_actions = sorted(acts, key=lambda a: a[0])
            orig = self._on_readings

            async def on_readings(rs: list[Reading]) -> None:
                t = max(r.ts for r in rs)
                while self._replay_actions and self._replay_actions[0][0] <= t and self.engine is not None:
                    ts, kind, data = self._replay_actions.pop(0)
                    try:
                        evs = self.engine.act(kind, data, ts)
                        await self._handle_events(evs)
                    except Exception:
                        log.exception("replay action failed")
                await orig(rs)
                if isinstance(self.adapter, ReplayAdapter) and self.adapter.finished and self.cook is not None:
                    await self.finish("finished")
            self.save(force=True)
            await self.adapter.start(on_readings)
            return {"id": cid}

    def export_json(self, cid: int) -> dict:
        row = self.db.cook_row(cid)
        if row is None:
            raise KeyError(cid)
        row.pop("source_state", None)
        return {"format": "bbq-cook/1", "cook": row,
                "readings": [[r["ts"], r["probe"], r["temp_c"], r["quality"]] for r in self.db.readings(cid)],
                "events": self.db.events(cid)}

    def export_csv(self, cid: int) -> str:
        row = self.db.cook_row(cid)
        if row is None:
            raise KeyError(cid)
        roles = {p["probe"]: p for p in row["probes"]}
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(["type", "ts", "local_time", "probe", "role", "name", "temp_c", "quality", "event_kind", "event_data"])
        rows = [("reading", r["ts"], r["probe"], r["temp_c"], r["quality"], "", "") for r in self.db.readings(cid)]
        rows += [("event", e["ts"], "", None, "", e["kind"], json.dumps(e["data"])) for e in self.db.events(cid)]
        rows.sort(key=lambda r: r[1])
        for typ, ts, probe, temp, q, kind, data in rows:
            p = roles.get(probe, {})
            w.writerow([typ, f"{ts:.1f}", time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)), probe,
                        p.get("role", ""), p.get("name", ""), "" if temp is None else temp, q, kind, data])
        return out.getvalue()

    def import_cook(self, payload: Any, fmt: str = "json", meta: Optional[dict] = None) -> int:
        meta = meta or {}
        if fmt == "json":
            d = payload if isinstance(payload, dict) else json.loads(payload)
            c = d["cook"]
            readings = [tuple(r) for r in d["readings"]]
            events = d.get("events", [])
            profile, probes = c["profile"], c["probes"]
            name, weight, eat_by = c.get("name", "Imported cook"), c["weight_kg"], c["eat_by"]
            settings = c.get("settings", {})
        else:
            text = payload if isinstance(payload, str) else payload.decode()
            readings, events = [], []
            probes_seen: dict[str, dict] = {}
            for r in csv.DictReader(io.StringIO(text)):
                typ = r.get("type") or "reading"
                ts = float(r["ts"])
                if typ == "event":
                    events.append({"ts": ts, "kind": r.get("event_kind", "note"),
                                   "data": json.loads(r.get("event_data") or "{}")})
                    continue
                probe = r["probe"]
                temp = r.get("temp_c")
                q = r.get("quality") or ("ok" if temp not in (None, "") else "unavailable")
                readings.append((ts, probe, float(temp) if temp not in (None, "") else None, q))
                if probe not in probes_seen:
                    probes_seen[probe] = {"probe": probe, "role": r.get("role") or ("grate" if probe == "p1" else "meat"),
                                          "name": r.get("name") or ""}
            pid = meta.get("profile_id", "brisket_low_slow")
            profile = self.profile(pid)
            probes = _clean_probes(list(probes_seen.values()))
            name = meta.get("name", "Imported CSV cook")
            weight = float(meta.get("weight_kg", profile.get("default_weight_kg", 5)))
            eat_by = readings[-1][0] if readings else time.time()
            settings = {}
        if not readings:
            raise ValueError("No readings in the import.")
        t0 = min(r[0] for r in readings)
        cid = self.db.create_cook(name=name, profile=profile, weight_kg=weight, eat_by=eat_by, source="import",
                                  probes=probes, settings=settings, created_at=t0)
        self.db.add_readings(cid, [(r[0], r[1], r[2], r[3]) for r in readings])
        self.db.add_events(cid, [{"ts": e["ts"], "kind": e["kind"], "data": e.get("data", {})} for e in events])
        self.db.end_cook(cid, "finished", max(r[0] for r in readings))
        return cid

    # ------------------------------------------------------------------ views
    def state(self) -> dict:
        s = self.settings()
        base = {"server_time": time.time(), "units": s["units"], "active": self.cook is not None}
        if self.engine is None or self.cook is None:
            return base
        now = self.now()
        snap = self.engine.snapshot(now)
        a = self.adapter
        st = a.status() if a else None
        snap.update(base)
        snap["cook"] = {"id": self.cook["id"], "name": self.cook["name"], "source": self.cook["source"],
                        "profile": {k: self.engine.profile.get(k) for k in ("id", "name", "pit", "milestones",
                                                                            "rest_min", "notes", "fuel", "group",
                                                                            "summary", "monitor", "setup")},
                        "weight_kg": self.cook["weight_kg"], "pieces": self.engine.pieces,
                        "eat_by": self.cook["eat_by"],
                        "created_at": self.cook["created_at"]}
        snap["adapter"] = None if st is None else {"name": st.name, "state": st.state, "message": st.message,
                                                   "last_reading_ts": st.last_reading_ts}
        if isinstance(a, SimAdapter):
            snap["sim"] = {"speed": a.speed, **a.sim.snapshot()}
        elif isinstance(a, ReplayAdapter):
            snap["sim"] = {"speed": a.speed, "replay": True, "finished": a.finished, "t": a.t}
        return snap

    def broadcast(self, msg: dict) -> None:
        data = json.dumps(msg, default=_json_default)
        for q in list(self.subscribers):
            try:
                q.put_nowait(data)
            except asyncio.QueueFull:
                pass

    def broadcast_state(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last_broadcast < 0.9:
            return
        if not self.subscribers:
            return
        self._last_broadcast = now
        self.broadcast({"type": "state", "state": self.state()})

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=50)
        self.subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self.subscribers.discard(q)

    def plan_preview(self, req: dict) -> dict:
        profile = self.profile(req["profile_id"])
        s = self.settings()
        now = float(req.get("now") or time.time())
        weight = float(req.get("weight_kg") or profile.get("default_weight_kg", 4))
        eat_by = float(req.get("eat_by") or now + 14 * 3600)
        plan = make_plan(profile, weight, eat_by, now, lit_at=req.get("lit_at"),
                         meat_on_at=req.get("meat_on_at")).to_dict()
        learned = self.db.learned(include_sim=bool(req.get("include_sim")))
        first = chef.planned_pit(profile, "stabilise")[1]
        sb, stp, why = starting_vents(float(req.get("target_c") or first), learned)
        plan["start_vents"] = {"bottom_mm": sb, "top_pct": stp, "reason": why}
        factor, cooks = fuel.factor(self.db.get_setting(fuel.HISTORY_KEY, []))
        plan["fuel_kg"] = chef.fuel_kg(profile, s.get("kk_size", "23"), weight, _pieces(req.get("pieces")), factor)
        plan["briquettes"] = chef.briquettes(plan["fuel_kg"])
        plan["fuel"] = {**fuel.suggest(plan["fuel_kg"], req.get("fuel_kind") or s["fuel"]["kind"], fuel.bead_g(s),
                                       self.db.get_setting(fuel.STOCK_KEY)), "factor": factor, "factor_cooks": cooks,
                        "guidance": (profile.get("fuel") or {}).get("guidance", "")}
        p2 = {**profile, "safety": "processed"} if req.get("processed") else profile
        done = (profile.get("milestones") or {}).get("done")
        meat = float(req["meat_c"]) if req.get("meat_c") else (done[0] if done else None)
        plan["safety"] = safety.info(p2)
        plan["safety_warning"] = safety.warning(p2, meat, (profile.get("rest_min") or [None])[0])
        plan["stages"] = [{"name": g["name"], "pit": chef.planned_pit(profile, g["id"])[1], "type": g.get("type", "cook"),
                           "until": chef.until_text(g)} for g in chef.stages(profile)]
        plan["lessons"] = self.lessons(profile)
        return plan

    def lessons(self, profile: dict, limit: int = 2) -> list[dict]:
        """The owner's own "next time" notes from the latest cooks of this cook or the same kind of meat."""
        ps, kind = self.profiles(), profile.get("meat_kind")
        same = {k for k, v in ps.items() if kind and v.get("meat_kind") == kind} | {profile.get("id")}
        return [{"id": c["id"], "name": c["name"], "ts": c["created_at"], "text": c["next_time"].strip()}
                for c in self.db.list_cooks() if c["profile_id"] in same and c["status"] != "active"
                and (c["next_time"] or "").strip()][:limit]

    def review(self, cid: int) -> dict:
        row = self.db.cook_row(cid)
        if row is None:
            raise KeyError(cid)
        row.pop("source_state", None)
        state = row.pop("state", None) or {}
        ev = self.db.events(cid)
        vents = [e for e in ev if e["kind"] == "vent"]
        alarms = [e for e in ev if e["kind"] == "alarm"]
        learned = [dict(r) for r in self.db.q("SELECT * FROM learned WHERE cook_id=?", (cid,))]
        summary = {
            "vent_moves": len(vents), "advised_moves": sum(1 for v in vents if v["data"].get("advised")),
            "alarms": len([a for a in alarms if a["data"].get("reason") != "recovered"]),
            "steps": state.get("history", []), "learned": learned,
            "times": {k: state.get(k) for k in ("lit_at", "meat_on_at", "wrapped_at", "rest_at", "finished_at")},
            "fuel": {"loaded_kg": state.get("fuel_loaded_kg"), "added_kg": state.get("fuel_added_kg"),
                     "burned_kg_est": state.get("fuel_burned_kg"), "detail": state.get("fuel"),
                     "leftover": state.get("fuel_leftover")},
        }
        # time in band (pit probe) after the hold started
        grate = next((p["probe"] for p in row["probes"] if p["role"] == "grate"), None)
        hold_ts = next((h["ts"] for h in state.get("history", []) if h["step"] == "hold"), None)
        if grate and hold_ts:
            tgt = row["profile"]["pit"]["target"]
            tol = row["profile"]["pit"].get("tolerance", 8)
            vals = [r["temp_c"] for r in self.db.q(
                "SELECT temp_c FROM readings WHERE cook_id=? AND probe=? AND ts>=? AND temp_c IS NOT NULL",
                (cid, grate, hold_ts))]
            if vals:
                summary["pit_in_band_pct"] = round(100 * sum(1 for v in vals if abs(v - tgt) <= tol) / len(vals), 1)
                summary["pit_avg"] = round(sum(vals) / len(vals), 1)
        return {"cook": row, "events": ev, "summary": summary}


def _clean_edit(d: dict) -> dict:
    """The parts of a running cook's plan that can be edited, validated."""
    out: dict = {}
    if "stages" in d:
        out["stages"] = chef.clean_stages(d["stages"])
    if "rest_min" in d:
        r = [float(x) for x in d["rest_min"]]
        if len(r) != 2 or not 0 <= r[0] <= r[1] <= 1440:
            raise ValueError("Rest must be a range in minutes.")
        out["rest_min"] = [int(x) for x in r]
    if d.get("done"):
        lo, hi = float(d["done"][0]), float(d["done"][1])
        if not 20 <= lo <= hi <= 110:
            raise ValueError("The meat target must be 20 to 110 °C.")
        out["milestones"] = {"done": [lo, hi]}
    if not out:
        raise ValueError("Nothing to change.")
    return out


def _clean_probes(probes: list) -> list[dict]:
    out = []
    seen = set()
    for p in probes:
        d = p if isinstance(p, dict) else p.__dict__
        pid = d.get("probe")
        if pid not in PROBE_IDS or pid in seen:
            continue
        seen.add(pid)
        role = d.get("role", "unused")
        if role not in ROLES:
            role = "unused"
        out.append({"probe": pid, "role": role, "name": str(d.get("name", ""))[:30]})
    for pid in PROBE_IDS:
        if pid not in seen:
            out.append({"probe": pid, "role": "unused", "name": ""})
    out.sort(key=lambda p: p["probe"])
    return out


def _json_default(o: Any) -> Any:
    if hasattr(o, "to_dict"):
        return o.to_dict()
    if isinstance(o, (set, tuple)):
        return list(o)
    return str(o)
