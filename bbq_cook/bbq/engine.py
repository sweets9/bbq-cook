"""Cook engine: turns readings + owner actions into advice, steps and alarms.

The engine is deterministic and clock-agnostic: every call takes `now` (the
cook clock: wall time for real sensors, simulated time for sim/replay). Its
durable state is a plain dict (`to_state()`), persisted by the cook manager
after every change. The rolling signal buffers are rebuilt from the readings
stored in SQLite (see `CookManager.load`), so nothing lives only in memory.
"""
from __future__ import annotations

import copy
import math
from dataclasses import dataclass, asdict, field
from typing import Optional

from . import chef, fire, fuel, safety
from .alarms import AlarmManager, Cond, Notification
from .coach import (Advice, CoachConfig, CoachInput, CoachState, CONTROL_PHASES, approach_margins, decide, diagnose,
                    note_pit,
                    note_vent_change, opening, scaled_vents, starting_vents, surge)
from .models import ProbeConfig, Reading, Q_OK
from .planner import forecast, make_plan, running_late_advice, running_early_advice, CARVE_BUFFER_H
from .signals import LidDetector, Series, Smoother, StallDetector, fast_trend

FUEL_KG_PER_H_PER_C = 0.0022     # lump burn ~0.23 kg/h at 125 C (model assumption)
FUEL_LIGHTING_KG = 0.3
RAMP_C = 12.0                    # a target change bigger than this is a "ramp", not fine control
IN_AIR_C = 102.0                  # meat is wet: above this the probe is in the air, not in the meat
MEAT_JUMP_C = 6.0                # raw this far from the smoothed value for a while = the probe was moved


@dataclass
class EngineSettings:
    smoothing_tau_s: float = 45.0
    meat_smoothing_tau_s: float = 90.0
    stale_after_s: float = 90.0           # pit reading older than this = no reading
    sensor_lost_min: float = 3.0          # alarm after this long without a probe
    pit_high_margin_c: float = 15.0
    pit_high_min: float = 5.0
    pit_low_margin_c: float = 15.0
    pit_low_min: float = 10.0
    hold_min: float = 30.0
    stable_band_min: float = 10.0         # stabilise -> hold after this long in band
    ambient_c: float = 20.0               # used when there is no ambient probe
    kk_size: str = "23"
    learn_steady_min: float = 45.0
    bead_g: float = fuel.DEFAULT_BEAD_G
    tender_recheck_min: float = 20.0
    coach: dict = field(default_factory=lambda: CoachConfig().to_dict())

    @classmethod
    def from_dict(cls, d: Optional[dict]) -> "EngineSettings":
        d = dict(d or {})
        known = {k: d[k] for k in cls.__dataclass_fields__ if k in d}
        s = cls(**known)
        cc = CoachConfig().to_dict()
        cc.update({k: v for k, v in (d.get("coach") or {}).items() if k in cc})
        s.coach = cc
        return s

    def coach_cfg(self) -> CoachConfig:
        return CoachConfig(**self.coach)


class ProbeTrack:
    def __init__(self, cfg: ProbeConfig, tau: float) -> None:
        self.cfg = cfg
        self.smoother = Smoother(tau_s=tau)
        self.series = Series(keep_s=4 * 3600)
        self.raw = Series(keep_s=1800)
        self.last_ts: Optional[float] = None        # any reading
        self.last_quality: str = "none"
        self.last_ok_ts: Optional[float] = None
        self.last_raw: Optional[float] = None
        self.moved_ts: Optional[float] = None      # last time the probe was clearly moved
        self._jump_ts: Optional[float] = None

    def set_role(self, cfg: ProbeConfig, tau: float) -> None:
        self.cfg = cfg
        self.smoother.tau_s = tau

    def ingest(self, r: Reading) -> None:
        if self.last_ts is not None and r.ts < self.last_ts - 1e-6:
            return  # out of order: ignore
        self.last_ts = r.ts
        self.last_quality = r.quality
        if r.quality == Q_OK and r.temp_c is not None:
            self.last_ok_ts = r.ts
            self.last_raw = r.temp_c
            v = self.smoother.update(r.ts, r.temp_c)
            # A probe pushed into cold meat drops 100 C in seconds. Averaging that away showed the
            # meat at 20 C when it was 12: once the jump is confirmed, start again from the raw value.
            if self.cfg.role != "grate" and abs(r.temp_c - v) > MEAT_JUMP_C:
                self._jump_ts = self._jump_ts or r.ts
                if r.ts - self._jump_ts >= 20:
                    self.smoother.reset(r.ts, r.temp_c)
                    self.series.pts.clear()
                    self.moved_ts, self._jump_ts, v = r.ts, None, r.temp_c
            else:
                self._jump_ts = None
            self.series.add(r.ts, v)
            self.raw.add(r.ts, r.temp_c)

    def value(self, now: float, stale_s: float) -> Optional[float]:
        """Smoothed temp if the latest reading is valid and fresh, else None."""
        if self.last_quality != Q_OK or self.last_ok_ts is None or now - self.last_ok_ts > stale_s:
            return None
        return self.smoother.value

    def rate_h(self, now: float) -> tuple[Optional[float], Optional[int]]:
        """(deg C per hour, minutes it was measured over): the longest window there is data for."""
        for m in (30, 15, 6):
            r = self.series.rate_per_min(now, m * 60, since=self.moved_ts)
            if r is not None and (self.moved_ts is None or now - self.moved_ts >= m * 60 or m == 6):
                return r * 60.0, m
        return None, None

    def age(self, now: float) -> Optional[float]:
        return None if self.last_ok_ts is None else max(0.0, now - self.last_ok_ts)


class CookEngine:
    def __init__(self, cook: dict, state: Optional[dict] = None, learned: Optional[list] = None) -> None:
        """cook: {profile: dict, weight_kg, eat_by, probes: [ProbeConfig dicts], settings: dict,
        created_at, source}"""
        self.cook = cook
        self.profile = cook["profile"]
        self.settings = EngineSettings.from_dict(cook.get("settings"))
        self.ccfg = self.settings.coach_cfg()
        self.pieces = max(1, int((cook.get("settings") or {}).get("pieces") or 1))   # weight_kg is per piece
        self._queued_notes: list[Notification] = []
        self.learned = learned or []
        self.probes = [ProbeConfig(**p) if isinstance(p, dict) else p for p in cook["probes"]]
        self.tracks: dict[str, ProbeTrack] = {}
        for p in self.probes:
            self.tracks[p.probe] = ProbeTrack(p, self._tau(p))
        self.delta = Series(keep_s=3 * 3600)     # exhaust - grate
        self.lid = LidDetector()
        self.stalls: dict[str, StallDetector] = {}
        self._make_stalls()
        self.alarms = AlarmManager()
        self.coach_state = CoachState()
        self.st: dict = self._initial_state()
        if state:
            self._restore(state)
        self.advice = None
        self._last_eval: Optional[float] = None

    # ------------------------------------------------------------------ helpers
    def _tau(self, p: ProbeConfig) -> float:
        return self.settings.meat_smoothing_tau_s if p.role == "meat" else self.settings.smoothing_tau_s

    def _make_stalls(self) -> None:
        z = (self.profile.get("milestones") or {}).get("stall")
        self.stalls = {p.probe: self.stalls.get(p.probe) or StallDetector(zone_lo=z[0] - 3, zone_hi=z[1] + 3)
                       for p in self.meat_probes()} if z else {}

    @property
    def monitor(self) -> bool:
        return bool(self.profile.get("monitor"))

    def phase(self) -> str:
        return chef.phase_of(self.profile, self.st["step"])

    def cooking(self) -> bool:
        """The food is on and being cooked (any of the cook's own stages)."""
        return chef.stage(self.profile, self.st["step"]) is not None

    def _initial_state(self) -> dict:
        first = chef.steps_for(self.profile)[0]
        sb, stp, why = starting_vents(chef.planned_pit(self.profile, first)[1], self.learned, self.settings.ambient_c)
        now = self.cook.get("created_at", 0.0)
        plan = make_plan(self.profile, self.cook["weight_kg"], self.cook["eat_by"], now).to_dict()
        return {
            "step": first, "step_since": now, "history": [{"step": first, "ts": now}],
            "checks": {}, "bottom_mm": 100.0, "top_pct": 100.0, "vents_known": False,
            "last_move_ts": None, "lit_at": None, "meat_on_at": None, "wrapped_at": None,
            "wrap_skipped": False, "rest_at": None, "finished_at": None, "sear_at": None,
            "tender_checks": [], "target_override": None,
            "fuel_loaded_kg": chef.fuel_kg(self.profile, self.settings.kk_size, self.cook["weight_kg"], self.pieces),
            "fuel_added_kg": 0.0, "fuel_burned_kg": 0.0, "fuel_ts": None,
            "start_bottom": sb, "start_top": stp, "start_reason": why,
            "cond_since": {}, "in_band_since": None, "hold_accum_s": 0.0, "hold_ts": None,
            "learned_keys": {}, "plan": plan, "advice_key": None, "advice_since": None,
            "lid_open_since": None, "grace_until": None,
            # 1.0
            "lid_logged": "closed", "band_logged": None,
            "targets": {},                       # zone -> pit target the owner chose
            "ramp": None, "ramp_since": None,    # "up" / "down" on the way to a new target
            "meat_targets": {},                  # probe (or "*") -> [lo, hi] the owner chose
            "alerts": [], "coaching": not self.monitor, "dismissed": None,
            "stage_hot_at": None, "stage_hot_s": 0.0, "stage_ready": False, "surge": None,
            "fuel": None, "fuel_lighting_kg": FUEL_LIGHTING_KG, "fuel_factor": 1.0,
            "fuel_offset_kg": 0.0, "fuel_sure": False, "fresh_kg": None, "fresh_at_kg": 0.0, "fuel_size": "mixed",
            "vigour": None, "vigour_best": None, "relit_at": None, "fire_scale": 1.0,
        }

    def _restore(self, s: dict) -> None:
        st = copy.deepcopy(s)
        self.alarms = AlarmManager.from_dict(st.pop("alarms", {}))
        self.coach_state = CoachState(**st.pop("coach", {}))
        lid = st.pop("lid", None)
        stalls = st.pop("stalls", {})
        if "targets" not in st and st.get("target_override") is not None:
            st["targets"] = {"main": st["target_override"]}      # a cook that was running on 0.3.0
        self.st.update(st)
        self._pending_lid = lid
        self._pending_stalls = stalls

    def finish_restore(self) -> None:
        """Call after replaying stored readings through ingest() on load: puts
        back the persisted detector states (they win over the replayed ones)."""
        lid = getattr(self, "_pending_lid", None)
        if lid:
            for k, v in lid.items():
                setattr(self.lid, k, v)
        for p, d in (getattr(self, "_pending_stalls", None) or {}).items():
            if p in self.stalls:
                for k, v in d.items():
                    setattr(self.stalls[p], k, v)
        self._pending_lid = None
        self._pending_stalls = None

    def to_state(self) -> dict:
        d = copy.deepcopy(self.st)
        d["alarms"] = self.alarms.to_dict()
        d["coach"] = self.coach_state.to_dict()
        d["lid"] = self.lid.to_dict()
        d["stalls"] = {p: s.to_dict() for p, s in self.stalls.items()}
        return d

    def probe_by_role(self, role: str) -> list[ProbeConfig]:
        return [p for p in self.probes if p.role == role]

    def meat_probes(self) -> list[ProbeConfig]:
        return self.probe_by_role("meat")

    def grate_track(self) -> Optional[ProbeTrack]:
        g = self.probe_by_role("grate")
        return self.tracks[g[0].probe] if g else None

    def target(self, step: Optional[str] = None) -> Optional[float]:
        zone, planned = chef.planned_pit(self.profile, step or self.st["step"])
        own = self.st["targets"].get(zone) if hasattr(self, "st") else None
        if own is not None:
            return float(own)
        return None if self.monitor else planned

    def tolerance(self) -> float:
        return chef.tolerance_of(self.profile, self.st["step"])

    def done_range(self, probe: Optional[str] = None) -> Optional[list]:
        """The meat temperature to aim for: the owner's for this probe, his for all, or the cook's."""
        mt = self.st["meat_targets"]
        own = mt.get(probe) or mt.get("*")
        if own:
            return [float(own[0]), float(own[1])]
        d = (self.profile.get("milestones") or {}).get("done")
        return [float(d[0]), float(d[1])] if d else None

    def meat_shift(self) -> float:
        """How far the owner moved the finish; the stage temperatures on the way move with it."""
        d = (self.profile.get("milestones") or {}).get("done")
        own = self.st["meat_targets"].get("*")
        return float(own[0]) - float(d[0]) if own and d else 0.0

    def ambient(self, now: float) -> float:
        a = self.probe_by_role("ambient")
        if a:
            v = self.tracks[a[0].probe].value(now, 600)
            if v is not None:
                return v
        return self.settings.ambient_c

    def pit(self, now: float) -> Optional[float]:
        g = self.grate_track()
        return None if g is None else g.value(now, self.settings.stale_after_s)

    def lead_meat(self, now: float) -> tuple[Optional[str], Optional[float]]:
        for p in self.meat_probes():
            v = self.tracks[p.probe].value(now, max(600.0, self.settings.stale_after_s))
            if v is not None and v <= IN_AIR_C:
                return p.probe, v
        return None, None

    def _live_meats(self, now: float) -> list[tuple[str, float]]:
        out = []
        for p in self.meat_probes():
            v = self.tracks[p.probe].value(now, max(600.0, self.settings.stale_after_s))
            if v is not None and v <= IN_AIR_C:
                out.append((p.probe, v))
        return out

    def slowest_meat(self, now: float) -> tuple[Optional[str], Optional[float]]:
        """The coolest meat probe: the cook is only done when the last piece is. A probe far
        behind the hottest one (over 40 C) is taken to be lying outside the meat."""
        live = self._live_meats(now)
        if not live:
            return None, None
        hottest = max(v for _, v in live)
        return min(((p, v) for p, v in live if hottest - v <= 40.0), key=lambda x: x[1])

    # ------------------------------------------------------------------ ingest
    def ingest(self, readings: list[Reading]) -> None:
        g = self.grate_track()
        ex = self.probe_by_role("exhaust")
        for r in readings:
            t = self.tracks.get(r.probe)
            if t is None:
                continue
            t.ingest(r)
            if g is not None and t is g and r.quality == Q_OK:
                self.lid.update(r.ts, r.temp_c)
            if t.cfg.role == "meat" and r.probe in self.stalls and r.quality == Q_OK:
                self.stalls[r.probe].update(r.ts, t.smoother.value, t.series)
        if ex and g is not None and readings:
            ts = max(r.ts for r in readings)
            e = self.tracks[ex[0].probe].value(ts, 120)
            p = g.value(ts, 120)
            if e is not None and p is not None:
                self.delta.add(ts, e - p)

    # ------------------------------------------------------------------ evaluate
    def evaluate(self, now: float) -> tuple[list[dict], list[Notification]]:
        """Run the rules. Returns (events to log, notifications to send)."""
        events: list[dict] = []
        notes: list[Notification] = []
        st = self.st
        pit = self.pit(now)
        tgt = self.target()
        tol = self.tolerance()
        dt = 0.0 if self._last_eval is None else max(0.0, min(300.0, now - self._last_eval))
        self._last_eval = now
        g = self.grate_track()
        self.pit_now, self.rate_fast = fast_trend(g.raw, now) if g is not None and pit is not None else (None, None)

        # fuel burn estimate (vents shut = the fire is starved, not burning at that rate)
        if st["lit_at"] is not None and pit is not None and st["step"] not in ("rest", "carve", "done"):
            amb = self.ambient(now)
            air = 0.15 if min(st["bottom_mm"], st["top_pct"]) <= 0 else 1.0
            st["fuel_burned_kg"] += FUEL_KG_PER_H_PER_C * air * max(0.0, pit - amb) * dt / 3600.0
        note_pit(self.coach_state, pit, tgt, self.ccfg)
        self._ramp(now, pit)
        self._observe_fire(now, pit, tgt)

        # lid-open bookkeeping (for "lid left open")
        if self.lid.state == "open":
            st["lid_open_since"] = st["lid_open_since"] or now
        else:
            st["lid_open_since"] = None

        # for the graph: when the lid was opened and closed, and every change of the pit target
        lid = self.lid.state
        if lid != st["lid_logged"]:
            if lid == "open":
                events.append({"ts": self.lid.opened_ts or now, "kind": "lid", "data": {"open": True}})
            elif lid == "recovering" and st["lid_logged"] == "open":
                events.append({"ts": self.lid.closed_ts or now, "kind": "lid", "data": {"open": False}})
            st["lid_logged"] = lid
        band = [tgt, tol] if tgt is not None else None
        if band != st["band_logged"]:
            st["band_logged"] = band
            events.append({"ts": now, "kind": "pit_target", "data": {"target": tgt, "tolerance": tol}})

        # chef auto transitions
        events += self._auto_steps(now, pit, tgt, tol)

        # coach
        adv = self._advice(now, pit)
        if adv.key != st["advice_key"]:
            st["advice_key"] = adv.key
            st["advice_since"] = now
            events.append({"ts": now, "kind": "advice", "data": adv.to_dict()})
        self.advice = adv

        # learning
        ev = self._learn(now, pit)
        if ev:
            events.append(ev)

        # alarms
        conds = self._conditions(now, pit, tgt, adv)
        notes += self.alarms.update(now, conds)
        notes += self._milestones(now, pit)
        notes += self._own_alerts(now)
        notes += self._queued_notes
        self._queued_notes = []
        for n in notes:
            events.append({"ts": n.ts, "kind": "alarm", "data": n.to_dict()})
        return events, notes

    def _auto_steps(self, now: float, pit: Optional[float], tgt: Optional[float], tol: float) -> list[dict]:
        st = self.st
        step = st["step"]
        ev: list[dict] = []
        if st["stage_ready"] == "waved":         # he came back to this step or said "not yet": his call when to go on
            return ev
        amb = self.ambient(now)
        if step == "light" and pit is not None:
            if pit >= max(amb + 35.0, 60.0) or (tgt is not None and pit >= tgt - approach_margins(tgt, self.ccfg)[0] - 10):
                ev += self.goto("stabilise", now, auto=True)
        elif step == "stabilise" and pit is not None and tgt is not None:
            if abs(pit - tgt) <= tol:
                st["in_band_since"] = st["in_band_since"] or now
                if now - st["in_band_since"] >= self.settings.stable_band_min * 60:
                    ev += self.goto("hold", now, auto=True)
            else:
                st["in_band_since"] = None
        elif step == "hold" and pit is not None and tgt is not None:
            last = st.get("hold_ts") or now
            if abs(pit - tgt) <= tol and self.lid.state == "closed":
                st["hold_accum_s"] += max(0.0, min(300.0, now - last))
            st["hold_ts"] = now
            if st["hold_accum_s"] >= self.hold_min() * 60:
                ev += self.goto("meat_on", now, auto=True)
                n = self.alarms.fire_event(now, "ready_for_meat", "Ready for the meat",
                                           f"Pit has held {tgt:.0f} °C for {self.hold_min():.0f} min. "
                                           f"Put the meat on.", "warn")
                if n:
                    self._queued_notes.append(n)      # evaluate() logs it and sends it to the phone
        elif self.cooking():
            ev += self._auto_stage(now, pit, tgt)
        return ev

    def _auto_stage(self, now: float, pit: Optional[float], tgt: Optional[float]) -> list[dict]:
        """Is this stage finished? Then move on, or ask if the owner wants to decide himself."""
        st = self.st
        step = st["step"]
        g = chef.stage(self.profile, step)
        ms = self.profile.get("milestones") or {}
        nxt = chef.next_step(self.profile, step)
        _, slowest = self.slowest_meat(now)
        shift = self.meat_shift()
        if g.get("legacy"):                      # classic cook [-> sear] -> done check
            _, meat = self.lead_meat(now)
            sear = self.profile.get("sear")
            done = (self.done_range() or [999])[0]
            if step == "cook" and meat is not None:
                if sear and meat >= sear["pull_for_sear"] + shift:
                    return self.goto("sear", now, auto=True)
                check_from = ms["probe_tender_from"] + min(0.0, shift) if ms.get("probe_tender_from") else done
                if slowest is not None and slowest >= check_from and not sear:
                    return self.goto("probe_tender", now, auto=True)
            # a sear is quick: if the owner forgot to press the button and the meat is done, move on
            elif step == "sear" and meat is not None and meat >= done and now - st["step_since"] > 600:
                return self.goto("probe_tender", now, auto=True)
            return []
        u = g.get("until") or {}
        if not u or nxt is None:
            return []
        hot = g.get("type") == "hot"
        # "15 minutes at that heat" counts only the time the pit really was that hot
        if hot and pit is not None and tgt is not None:
            if pit >= tgt - self.tolerance():
                st["stage_hot_s"] += max(0.0, min(120.0, now - (st["stage_hot_at"] or now)))
                st["stage_hot_at"] = now
            else:
                st["stage_hot_at"] = None
        spent = st["stage_hot_s"] if hot else now - st["step_since"]
        ready = None
        if u.get("meat") and slowest is not None and slowest >= u["meat"] + shift:
            ready = f"The meat is at {slowest:.0f} °C."
        elif u.get("minutes") and spent >= u["minutes"] * 60:
            ready = f"{u['minutes']:.0f} minutes are up."
        elif u.get("minutes") and hot and now - st["step_since"] >= u["minutes"] * 150:
            # never got properly hot: don't let the food sit there overcooking while it waits
            ready = f"It's had {(now - st['step_since']) / 60:.0f} minutes without reaching full heat."
        elif u.get("pit") and pit is not None and \
                (pit <= u["pit"] if u["pit"] < (self.target(chef.prev_step(self.profile, step)) or 0) else pit >= u["pit"]):
            ready = f"The pit is at {pit:.0f} °C."
        if ready is None:
            return []
        name = (chef.stage(self.profile, nxt) or {}).get("name") or chef.step_info(nxt, self.profile, {}).get("title")
        what = (chef.stage(self.profile, nxt) or {}).get("do", "")
        n = self.alarms.fire_event(now, f"stage:{nxt}", f"Next: {name}", f"{ready} {what}".strip()[:300], "warn")
        if n:
            self._queued_notes.append(n)
        if g.get("auto", True):
            return self.goto(nxt, now, auto=True)
        st["stage_ready"] = True
        return []

    def _ramp(self, now: float, pit: Optional[float]) -> None:
        st = self.st
        tgt = self.target()
        if st["ramp"] is None or pit is None or tgt is None:
            return
        done = pit >= tgt - 5 if st["ramp"] == "up" else pit <= tgt + 8
        if done or now - (st["ramp_since"] or now) > (60 if st["ramp"] == "up" else 120) * 60:
            st["ramp"] = st["ramp_since"] = None

    def _retarget(self, now: float) -> None:
        """The pit target changed (by the owner or by a new stage): new starting vents, and if it
        is a big change, a ramp, so the coach heats up or cools down instead of fine-tuning."""
        st = self.st
        tgt = self.target()
        if tgt is None:
            return
        st["start_bottom"], st["start_top"], st["start_reason"] = starting_vents(tgt, self.learned,
                                                                                 self.settings.ambient_c)
        st["dismissed"] = st["surge"] = None
        g = self.grate_track()
        pit = None if g is None else g.value(now, self.settings.stale_after_s)
        st["ramp"] = st["ramp_since"] = None
        if self.phase() in ("prep", "light", "stabilise") or (pit is not None and pit < tgt - RAMP_C):
            self.coach_state.approach_done = False
        else:
            self.coach_state.approach_done = True
        if pit is not None and abs(tgt - pit) > RAMP_C and self.phase() in CONTROL_PHASES + ("sear",):
            st["ramp"], st["ramp_since"] = ("up" if tgt > pit else "down"), now

    def _advice(self, now: float, pit: Optional[float]):
        """The coach's advice, unless the owner switched coaching off or dismissed this advice."""
        st = self.st
        a = self._steady(now, self._coach(now, pit))
        if not st["coaching"] and not self.monitor:
            return Advice("M.off", "none", "Vent advice is off. You're driving.",
                          "Alarms still work. Turn advice back on under Cook options.")
        d = st["dismissed"]
        if d and a.action != "none":
            worse = pit is not None and d.get("pit") is not None and self.target() is not None and \
                abs(pit - self.target()) > abs(d["pit"] - self.target()) + 10
            if a.rule == d["rule"] and a.direction == d.get("direction") and now < d["until"] and not worse and \
                    not (a.severity == "urgent" and not d.get("urgent")):
                return Advice("M.dismissed", "none", "OK, leaving it to you.",
                              f"You passed on: {a.message} I'll speak up again if things get clearly worse, or after "
                              f"{max(1, (d['until'] - now) / 60):.0f} min.", predicted=a.predicted)
        return a

    def _steady(self, now: float, a: Advice) -> Advice:
        """Don't swap one instruction for another of the same urgency until it has held for 30 s:
        he may be on his way to the vents. A better amount for the same instruction, anything more urgent, a lost probe, an open lid, a new
        step or a vent change goes through at once."""
        rank = {"info": 0, "warn": 1, "urgent": 2}
        ctx = (self.st["step"], self.st["bottom_mm"], self.st["top_pct"], self.target())
        cur, cur_ctx = getattr(self, "_shown", (None, None))
        acting = cur is not None and cur.action not in ("none", "wait")
        if not acting or cur_ctx != ctx or (a.rule, a.vent) == (cur.rule, cur.vent) or rank[a.severity] > rank[cur.severity] or \
                "R1.no_pit" in (a.rule, cur.rule) or (a.rule == "R3.lid_open" and cur.severity != "urgent"):
            self._shown, self._next_adv = (a, ctx), None
            return a
        if getattr(self, "_next_adv", None) is None or self._next_adv[0] != a.key:
            self._next_adv = (a.key, now)
        if now - self._next_adv[1] >= 30:
            self._shown, self._next_adv = (a, ctx), None
            return a
        return cur

    def _coach(self, now: float, pit: Optional[float]):
        st = self.st
        g = self.grate_track()
        ser = g.series if g else None
        since = self.lid.ended_ts
        rate = (lambda w: ser.rate_per_min(now, w * 60, since=since)) if ser else (lambda w: None)
        fuel_left = self.fuel_left()
        tgt = self.target()
        burn_h = FUEL_KG_PER_H_PER_C * st["fuel_factor"] * max(10.0, (tgt or 120) - self.ambient(now))
        fc = self.forecast(now)
        inp = CoachInput(
            now=now, phase=self.phase(), target=tgt, tolerance=self.tolerance(), pit=pit,
            pit_age_s=g.age(now) if g else None, rate5=rate(5), rate10=rate(10), rate15=rate(15),
            bottom_mm=st["bottom_mm"], top_pct=st["top_pct"], last_move_ts=st["last_move_ts"],
            lid_state=self.lid.state, start_bottom_mm=st["start_bottom"], start_top_pct=st["start_top"],
            start_reason=st["start_reason"], fuel_kg_left=fuel_left if st["lit_at"] else None,
            fuel_hours_left=(fuel_left / burn_h) if st["lit_at"] else None,
            hours_needed=fc.get("remaining_h") if fc else None,
            exhaust_fading=self.exhaust_fading(now), stale_after_s=self.settings.stale_after_s,
            struggle_min=(now - st["struggle_since"]) / 60.0 if st.get("struggle_since") else 0.0,
            ash_poked_ts=st.get("ash_poked_ts"), fuel_added_ts=st.get("fuel_added_ts"),
            pit_now=getattr(self, "pit_now", None), rate_fast=getattr(self, "rate_fast", None), ramp=st["ramp"],
            ramp_min=(now - st["ramp_since"]) / 60.0 if st["ramp_since"] else 0.0,
            ramp_why=f"for the {chef.stage(self.profile, st['step'])['name'].lower()}"
            if (chef.stage(self.profile, st["step"]) or {}).get("type") == "hot" else "",
            lid_closed_min=(now - self.lid.closed_ts) / 60.0 if self.lid.closed_ts else None)
        fr = self.fire(now)
        self.fire_now = fr
        # a stronger or weaker fire needs less or more air for the same heat (steps, so it doesn't jitter)
        want = fire.opening_scale(fr.vigour)
        if abs(want - st["fire_scale"]) >= 0.12 or want == 1.0:
            st["fire_scale"] = round(want, 2)
        b0, t0 = scaled_vents(st["start_bottom"], st["start_top"], st["fire_scale"])
        inp.start_bottom_mm, inp.start_top_pct = b0, t0
        inp.risk, inp.fire_low, inp.fire_fading, inp.fire_words = fr.risk, fr.low, fr.fading, fr.words()
        inp.fuel_sure = fr.sure
        inp.add_text = self._add_text(now, fc)
        lo = self.grate_track().raw.minmax(now, 360) if self.grate_track() else None
        inp.flash = bool(lo and lo[0] < 60 and self.phase() != "light" and st["meat_on_at"] is not None)
        inp.relit_min = (now - st["relit_at"]) / 60.0 if st["relit_at"] else None
        # A surge only gets firmer until it is over: moving "20%" back to "30%" mid-surge helps nobody.
        lvl = surge(inp, self.ccfg)
        sg = st["surge"]
        if lvl:
            st["surge"] = {"level": max(lvl, (sg or {}).get("level", 0)), "ts": now}
            inp.surge_level = st["surge"]["level"]
        elif sg and now - sg["ts"] > 600:
            st["surge"] = None
        self.diag = diagnose(inp, self.coach_state, self.ccfg)
        self.diag["surge"] = lvl
        if self.diag["struggling"]:
            st["struggle_since"] = st.get("struggle_since") or now
        elif pit is not None and tgt is not None and pit >= tgt - self.ccfg.deadband_c:
            st["struggle_since"] = None
            st["ash_poked_ts"] = None
        return decide(inp, self.coach_state, self.ccfg)

    def fuel_left(self) -> float:
        st = self.st
        return max(0.0, st["fuel_loaded_kg"] + st["fuel_added_kg"] - self.fuel_model() * st["fuel_factor"]
                   + st["fuel_offset_kg"])

    def fuel_model(self) -> float:
        """What the plain model (no learning) says was used so far, kg lump equivalent."""
        return self.st["fuel_burned_kg"] + (self.st["fuel_lighting_kg"] if self.st["lit_at"] else 0.0)

    def fresh_share(self) -> float:
        """How much of what is in there went in recently. The small pieces burn first."""
        st = self.st
        fresh = st["fuel_loaded_kg"] if st["fresh_kg"] is None else st["fresh_kg"]
        burnt = (self.fuel_model() - st["fresh_at_kg"]) * st["fuel_factor"]
        left = self.fuel_left()
        # the kindling-sized part is gone long before the load is: count it as burning twice as fast
        return 0.0 if left <= 0.05 else max(0.0, min(1.0, (fresh - 2.0 * max(0.0, burnt)) / left))

    def fire(self, now: float) -> fire.Fire:
        st = self.st
        f = st["fuel"] or {}
        return fire.assess(kind=f.get("kind", "lump"), size=st["fuel_size"], left_kg=self.fuel_left(),
                           fresh_share=self.fresh_share(), sure=st["fuel_sure"], target=self.target() or 125.0,
                           ambient=self.ambient(now), size_factor=chef.KK_SIZES.get(str(self.settings.kk_size), 1.0),
                           observed=st["vigour"], now=now, relit_at=st["relit_at"])

    def _new_fire(self) -> None:
        """Charcoal added or relit: what the old fire did says nothing about this one."""
        self.st["vigour"] = self.st["vigour_best"] = None
        self.st["struggle_since"] = None
        self.coach_state.open_moves_while_low = 0

    def _observe_fire(self, now: float, pit: Optional[float], tgt: Optional[float]) -> None:
        """Compare where the pit is heading with what this vent opening should give."""
        st, g = self.st, self.grate_track()
        if pit is None or tgt is None or g is None or st["ramp"] or st["lit_at"] is None or \
                self.phase() not in ("hold", "meat_on", "cook", "probe_tender"):
            return
        a, a0 = opening(st["bottom_mm"], st["top_pct"]), opening(st["start_bottom"], st["start_top"])
        quiet = max(st["last_move_ts"] or st["step_since"], (self.lid.ended_ts or 0) + 300, st.get("fuel_added_ts") or 0,
                    st["relit_at"] or 0, (st["meat_on_at"] or 0) + 1500)
        # needs 25 undisturbed minutes; not one vent shut, nor a lid open
        if a <= 0.004 or a0 <= 0.004 or self.lid.state != "closed" or now - quiet < 25 * 60:
            return
        r15, r30 = g.series.rate_per_min(now, 900, since=quiet), g.series.rate_per_min(now, 1500, since=quiet)
        if r15 is None or r30 is None:
            return
        amb = self.ambient(now)
        heading = pit + max(r15, r30) * 20.0 if r15 < 0 else pit + min(r15, r30) * 20.0      # the cautious one
        expect = max(20.0, (tgt - amb) * math.sqrt(a / a0))
        v = max(0.2, min(1.8, (heading - amb) / expect))
        old = st["vigour"]
        if old and now - old["ts"] < 900:
            v = old["v"] + 0.2 * (v - old["v"]) if now - old["ts"] >= 55 else old["v"]
            if now - old["ts"] < 55:
                return
        best = max(st["vigour_best"] or 0.0, v)
        st["vigour_best"] = best
        # Every Komodo differs from the vent model, so a low number alone proves little. A fire that is
        # merely set too low levels out within half an hour or so; one that keeps on dropping after that,
        # at a setting that isn't nearly shut, is running out.
        drop = max(r15, r30)
        long_drop = now - quiet >= 35 * 60 and drop <= -0.2
        fading = pit < tgt - 8 and drop <= -0.15 and (
            (a >= 0.6 * a0 and (long_drop or v <= 0.8 * best)) or (a >= 0.35 * a0 and v <= 0.72))
        st["vigour"] = {"v": round(v, 3), "ts": now, "fading": bool(fading)}

    def exhaust_fading(self, now: float) -> bool:
        """Lagging fire-health indicator: exhaust-minus-grate gap shrinking by
        40 %+ over 45 min with no vent change in that time."""
        if not self.probe_by_role("exhaust"):
            return False
        lm = self.st["last_move_ts"]
        if lm is not None and now - lm < 45 * 60:
            return False
        old = self.delta.window(now - 40 * 60, 10 * 60)
        new = self.delta.window(now, 10 * 60)
        if len(old) < 3 or len(new) < 3:
            return False
        o = sum(p[1] for p in old) / len(old)
        n = sum(p[1] for p in new) / len(new)
        return o >= 10.0 and n <= 0.6 * o

    def _learn(self, now: float, pit: Optional[float]) -> Optional[dict]:
        st = self.st
        g = self.grate_track()
        if pit is None or g is None or st["ramp"] or self.phase() not in ("hold", "meat_on", "cook", "probe_tender"):
            return None
        lm = st["last_move_ts"] or st["step_since"]
        if now - lm < self.settings.learn_steady_min * 60 or self.lid.state != "closed":
            return None
        if st["lid_open_since"] is not None:
            return None
        r15 = g.series.rate_per_min(now, 15 * 60)
        r30 = g.series.rate_per_min(now, 30 * 60)
        mm = g.series.minmax(now, 30 * 60)
        if r15 is None or r30 is None or mm is None:
            return None
        if abs(r15) > 0.06 or abs(r30) > 0.04 or mm[1] - mm[0] > 4.0:
            return None
        key = f"{st['bottom_mm']:g}:{st['top_pct']:g}"
        prev = st["learned_keys"].get(key)
        if prev is not None and abs(prev - pit) < 2.0:
            return None
        st["learned_keys"][key] = round(pit, 1)
        return {"ts": now, "kind": "learned",
                "data": {"bottom_mm": st["bottom_mm"], "top_pct": st["top_pct"], "steady_c": round(pit, 1),
                         "ambient_c": round(self.ambient(now), 1), "meat_on": st["meat_on_at"] is not None}}

    def _conditions(self, now: float, pit: Optional[float], tgt: Optional[float], adv) -> list[Cond]:
        st = self.st
        out: list[Cond] = []
        since = st["cond_since"]
        step = self.phase()
        active_steps = ("stabilise", "hold", "meat_on", "cook", "sear", "probe_tender")
        watched = {a["probe"] for a in st["alerts"] if a.get("probe") and a.get("on", True)}

        def held(key: str, cond: bool, minutes: float) -> bool:
            if cond:
                since.setdefault(key, now)
                return now - since[key] >= minutes * 60
            since.pop(key, None)
            return False

        # sensors lost / unplugged
        lost_s = self.settings.sensor_lost_min * 60
        for p in self.probes:
            if p.role in ("unused", "ambient"):
                continue
            needed = (p.role == "grate" and step in active_steps + ("light",)) or \
                     (p.role == "meat" and st["meat_on_at"] is not None and step in ("cook", "sear", "probe_tender")
                      and not (chef.stage(self.profile, st["step"]) or {}).get("off")) or \
                     (p.role == "exhaust" and step in active_steps) or \
                     (step == "monitor" and p.probe in watched)
            t = self.tracks[p.probe]
            age = t.age(now)
            if not needed:
                since.pop(f"lost:{p.probe}", None)
                continue
            missing = age is None or age > self.settings.stale_after_s or t.last_quality != Q_OK
            if held(f"lost:{p.probe}", missing, self.settings.sensor_lost_min):
                gone = (now - since[f"lost:{p.probe}"]) / 60.0 + self.settings.sensor_lost_min * 0
                why = "unplugged" if t.last_quality == "unplugged" else \
                    "it stopped updating (plug pulled out?)" if t.last_quality == "frozen" else \
                    "no data (Wi-Fi/sensor dropout?)"
                lvl = 2 if p.role == "grate" and gone >= 3 * self.settings.sensor_lost_min else 1
                out.append(Cond(f"lost:{p.probe}", lvl, f"{p.label()} probe lost",
                                f"No reading from the {p.label()} probe for {gone:.0f} min: {why}. "
                                + ("Vent advice is paused until it's back." if p.role == "grate" else ""),
                                "urgent" if lvl == 2 else "warn"))

        say = adv.message if adv.action != "none" or adv.rule.startswith("R") else ""
        relit = st["relit_at"] is not None and now - st["relit_at"] < fire.RELIGHT_BLIND_S
        lid_quiet = not relit and self.lid.state == "closed" and (st.get("grace_until") is None or now >= st["grace_until"])
        if pit is not None and tgt is not None and step in active_steps and step != "sear":
            reached = step != "stabilise" or st["in_band_since"] is not None
            hi = pit - tgt
            m_hi = max(self.settings.pit_high_margin_c, 0.13 * (tgt - 20) if tgt >= 200 else 0.0)
            m_lo = max(self.settings.pit_low_margin_c, 0.15 * (tgt - 20) if tgt >= 200 else 0.0)
            if held("pit_high", reached and lid_quiet and st["ramp"] != "down" and hi > m_hi,
                    self.settings.pit_high_min):
                lvl = 2 if hi > 2 * m_hi else 1
                out.append(Cond("pit_high", lvl, "Pit too hot",
                                f"Pit {pit:.0f} °C, target {tgt:.0f}. {say}",
                                "urgent" if lvl == 2 else "warn"))
            low_ok = st["ramp"] is None and step in ("hold", "meat_on", "cook", "probe_tender")
            if held("pit_low", low_ok and lid_quiet and -hi > m_lo,
                    self.settings.pit_low_min):
                lvl = 2 if -hi > 2 * m_lo else 1
                out.append(Cond("pit_low", lvl, "Pit too cool",
                                f"Pit {pit:.0f} °C, target {tgt:.0f}. {say}",
                                "urgent" if lvl == 2 else "warn"))
        else:
            since.pop("pit_high", None)
            since.pop("pit_low", None)

        dg = getattr(self, "diag", {}) or {}
        now_pit = getattr(self, "pit_now", None)
        far_surge = dg.get("surge", 0) >= 2 and now_pit is not None and now_pit > (tgt or 0) + 8
        if pit is not None and not relit and held("runaway", bool(dg.get("runaway")) or far_surge, 0.0 if far_surge else 1.0):
            out.append(Cond("runaway", 2, "Fire running away",
                            f"Pit {now_pit or pit:.0f} °C and climbing, target {tgt:.0f}. {say}", "urgent"))
        if held("fuel", bool(dg.get("struggling")) or adv.rule == "R7.fading" or (dg.get("fuel_low") and dg.get("fuel_short")), 2.0):
            out.append(Cond("fuel", 1, "Fire fading or low on charcoal", adv.message + " " + adv.reason, "warn"))
        if held("flameout", bool(dg.get("flameout")), 5.0):
            out.append(Cond("flameout", 1, "Fire may be going out", adv.message, "warn"))
        if held("lid_left_open", st["lid_open_since"] is not None and not self.monitor, 6.0):
            out.append(Cond("lid_left_open", 1, "Lid left open?",
                            "The pit has been low since a sudden drop 6+ minutes ago. Close the lid.", "warn"))

        # meat probe touching the grate / in the air / against bone
        if pit is not None and step in ("cook", "probe_tender") and lid_quiet:
            for p in self.meat_probes():
                v = self.tracks[p.probe].value(now, 600)
                touching = v is not None and v > 50 and v >= pit - 8 and not st["ramp"] and tgt is not None and pit >= tgt - 15
                if held(f"touching:{p.probe}", touching, 3.0):
                    out.append(Cond(f"touching:{p.probe}", 1, f"Check the {p.label()} probe",
                                    f"{p.label()} reads {v:.0f} °C, almost the pit temperature ({pit:.0f}). It may be "
                                    f"poking through the meat, touching the grate or bone. Re-seat it in the "
                                    f"thickest part.", "warn"))
        # grate vs exhaust sanity check (only use of exhaust besides the fuel trend)
        ex = self.probe_by_role("exhaust")
        if ex and pit is not None and step in ("hold", "meat_on", "cook", "probe_tender"):
            e = self.tracks[ex[0].probe].value(now, 300)
            bad = e is not None and (pit - e > 30 or e - pit > 120)
            if held("pit_mismatch", bad, 10.0):
                out.append(Cond("pit_mismatch", 1, "Pit probe disagrees with exhaust",
                                f"Grate {pit:.0f} °C vs exhaust {e:.0f} °C for 10 min. Check the grate probe is "
                                f"clipped at grate level, not touching metal or the meat.", "warn"))
        # frozen grate probe
        g = self.grate_track()
        if g is not None and step in active_steps and pit is not None:
            mm = g.raw.minmax(now, 20 * 60)
            pts = g.raw.window(now, 20 * 60)
            stuck = mm is not None and len(pts) >= 20 and (mm[1] - mm[0]) < 0.05 and \
                pts[-1][0] - pts[0][0] > 15 * 60
            if stuck:
                out.append(Cond("pit_stuck", 1, "Pit probe looks frozen",
                                "The pit reading hasn't changed at all for 15+ min. Check the probe and the bridge.",
                                "warn"))
        return out

    def _milestones(self, now: float, pit: Optional[float]) -> list[Notification]:
        st = self.st
        out: list[Notification] = []
        ms = self.profile.get("milestones", {})
        step = self.phase()

        def fire(key, title, msg, sev="info"):
            n = self.alarms.fire_event(now, key, title, msg, sev)
            if n:
                out.append(n)

        plan = st.get("plan") or {}
        if step == "prep" and plan.get("light_at") and now >= plan["light_at"]:
            fire("time_to_start", "Time to light the fire",
                 "According to the plan (estimate), light now to eat on time.", "warn")
        if st["meat_on_at"] is None:
            return out
        for p in self.meat_probes():
            v = self.tracks[p.probe].value(now, 600)
            if v is None or v > IN_AIR_C:
                continue
            if self.tracks[p.probe].moved_ts and now - self.tracks[p.probe].moved_ts < 120:
                continue                                    # just pushed in: the number is still falling
            sd = self.stalls.get(p.probe)
            if sd and sd.state == "stalled" and step not in ("rest", "carve", "done"):
                fire(f"stall:{p.probe}", f"Stall: {p.label()}",
                     f"{p.label()} has stalled at {v:.0f} °C. Completely normal (evaporation). Hold the pit, "
                     f"don't chase it." + (" Wrap once the bark is set to push through." if ms.get("wrap") else ""))
            w = ms.get("wrap")
            if w and v >= w["temp"][0] and st["wrapped_at"] is None and not st["wrap_skipped"] \
                    and step in ("cook",):
                fire("wrap", "Wrap now?",
                     f"{p.label()} at {v:.0f} °C. If the bark is set (dark, doesn't smear), wrap in "
                     f"{w.get('material', 'paper')}.", "warn")
            done = self.done_range(p.probe)
            if done and v >= done[0]:
                fire(f"done:{p.probe}", f"{p.label()} at done temperature",
                     f"{p.label()} reached {v:.0f} °C. " + ("Do the probe-tender check." if ms.get("probe_tender_from")
                                                             else "Check it and pull it."), "warn")
            pm = ms.get("pull_max")
            if pm:
                pm = max(pm, round(done[1])) if done else pm
            if pm and v >= pm and step not in ("rest", "carve", "done"):
                fire(f"overcook:{p.probe}", f"{p.label()} getting overdone",
                     f"{p.label()} at {v:.0f} °C, above {pm:g} °C. Pull it now.", "urgent")
        if step == "probe_tender":
            tender = bool(ms.get("probe_tender_from") or ms.get("tender"))
            fire("tender_check", "Probe-tender check" if tender else "Done check",
                 "Time to check for doneness by feel." if tender else "Check the temperature in the thickest part.", "warn")
            checks = st["tender_checks"]
            if checks:
                n = len(checks)
                if now - checks[-1] >= self.settings.tender_recheck_min * 60:
                    fire(f"tender_recheck:{n}", "Check tenderness again",
                         f"It's been {self.settings.tender_recheck_min:.0f} min since the last check.", "warn")
        if step == "rest" and st["rest_at"] is not None:
            lo = self.profile.get("rest_min", [30, 60])[0]
            if now - st["rest_at"] >= lo * 60:
                sl = ms.get("slice_at")
                hot = max((v for _, v in self._live_meats(now)), default=None) if sl else None
                if hot is not None and hot > sl[1]:
                    fire("rest_hot", "Still too hot to slice",
                         f"Rested {lo} min but the middle is {hot:.0f} °C. Let it cool to {sl[0]}-{sl[1]} °C before slicing, "
                         "so the juice stays in. If dinner is later, keep it wrapped and above 60 °C.", "warn")
                else:
                    self.alarms.ack("rest_hot")
                    fire("rest_done", "Rest done", f"Rested {lo} min" + (f" and down to {hot:.0f} °C" if hot is not None else "") +
                         ". Carve whenever you're ready.", "warn")
        return out

    def _own_alerts(self, now: float) -> list[Notification]:
        """The owner's own alerts: above / below a temperature on any probe, or at a time. Each
        fires once per crossing and re-arms when the probe has gone 3 C back the other way."""
        out = []
        for a in self.st["alerts"]:
            if not a.get("on", True):
                continue
            if a["kind"] == "time":
                hit, back = now >= a["at"], False
                title, msg = a.get("name") or "Timer", "Your timer is up."
            else:
                t = self.tracks.get(a["probe"])
                v = t.last_raw if t is not None and t.value(now, 600) is not None else None
                if v is None:
                    continue
                up = a["kind"] == "above"
                hit = v >= a["temp"] if up else v <= a["temp"]
                back = v < a["temp"] - 3 if up else v > a["temp"] + 3
                title = a.get("name") or f"{t.cfg.label()} {'above' if up else 'below'} {a['temp']:g} °C"
                msg = f"{t.cfg.label()} is at {v:.0f} °C (your alert: {'above' if up else 'below'} {a['temp']:g})."
            if hit and not a.get("fired"):
                a["fired"], a["n"] = now, a.get("n", 0) + 1
                n = self.alarms.fire_event(now, f"alert:{a['id']}:{a['n']}", title, msg, a.get("severity", "warn"))
                if n:
                    out.append(n)
            elif back and a.get("fired"):
                a["fired"] = None
        return out

    # ------------------------------------------------------------------ owner actions
    def goto(self, step: str, now: float, auto: bool = False) -> list[dict]:
        st = self.st
        if step not in chef.steps_for(self.profile) or step == st["step"]:
            return []
        prev = st["step"]
        old_target = self.target()
        order = chef.steps_for(self.profile)
        went_back = not auto and prev in order and order.index(step) < order.index(prev)
        st["step"] = step
        st["step_since"] = now
        st["stage_hot_at"], st["stage_hot_s"] = None, 0.0
        st["stage_ready"] = "waved" if went_back else False
        st["history"].append({"step": step, "ts": now, "auto": auto})
        ev = [{"ts": now, "kind": "step", "data": {"from": prev, "to": step, "auto": auto}}]
        steps = chef.steps_for(self.profile)
        lit_now = step in steps and "light" in steps and steps.index("light") <= steps.index(step) and \
            step not in chef.POST_STEPS
        if lit_now and st["lit_at"] is None:
            st["lit_at"] = now
            st["fuel_ts"] = now
            ev.append({"ts": now, "kind": "lit", "data": {}})
            self._plan(now)
        if step == "hold":
            st["hold_accum_s"] = 0.0
            st["hold_ts"] = now
        if self.cooking() and st["meat_on_at"] is None:
            st["meat_on_at"] = now
            st["grace_until"] = now + 20 * 60
            ev.append({"ts": now, "kind": "meat_on", "data": {}})
            self._plan(now)
        if step == "rest" and st["rest_at"] is None:
            st["rest_at"] = now
            ev.append({"ts": now, "kind": "rest", "data": {}})
        if self.phase() == "sear" and st["sear_at"] is None:
            st["sear_at"] = now
        if step == "done":
            st["finished_at"] = now
        if self.target() != old_target and self.phase() in CONTROL_PHASES + ("sear",):
            self._retarget(now)
        st["target_override"] = st["targets"].get(chef.planned_pit(self.profile, step)[0])
        return ev

    def _plan(self, now: float) -> None:
        st = self.st
        st["plan"] = make_plan(self.profile, self.cook["weight_kg"], self.cook["eat_by"], now, lit_at=st["lit_at"],
                               meat_on_at=st["meat_on_at"]).to_dict()

    def act(self, kind: str, data: dict, now: float) -> list[dict]:
        """Apply an owner action. Returns events to log."""
        st = self.st
        data = data or {}
        if kind == "next":
            nxt = chef.next_step(self.profile, st["step"])
            return self.goto(nxt, now) if nxt else []
        if kind == "back":
            prv = chef.prev_step(self.profile, st["step"])
            return self.goto(prv, now) if prv else []
        if kind == "goto":
            return self.goto(data["step"], now)
        if kind == "check":
            lst = st["checks"].setdefault(data.get("step", st["step"]), [])
            i = int(data["index"])
            while len(lst) <= i:
                lst.append(False)
            lst[i] = bool(data.get("value", True))
            return []
        if kind == "vents":
            return self._vents(now, data)
        if kind == "wrap":
            if st["wrapped_at"] is None:
                st["wrapped_at"] = now
                st["grace_until"] = now + 15 * 60
                return [{"ts": now, "kind": "wrap", "data": {}}]
            return []
        if kind == "skip_wrap":
            st["wrap_skipped"] = True
            self.alarms.ack("wrap")
            return [{"ts": now, "kind": "note", "data": {"text": "Decided not to wrap"}}]
        if kind == "not_yet":
            st["tender_checks"].append(now)
            st["grace_until"] = now + 5 * 60
            return [{"ts": now, "kind": "tender_check", "data": {"result": "not yet"}}]
        if kind == "add_fuel":
            am = data.get("amount")                       # {"lump_kg", "beads_kg"}, else plain kg of lump
            kg = fuel.lump_eq(am) if am else float(data.get("kg", 1.5))
            if not 0 < kg <= 50:
                raise ValueError("Enter how much charcoal you added.")
            st["fresh_kg"], st["fresh_at_kg"] = kg + self.fresh_share() * self.fuel_left(), self.fuel_model()
            st["fuel_added_kg"] += kg
            if data.get("size") in fire.SIZES:
                st["fuel_size"] = data["size"]
            self._new_fire()
            if st["fuel"]:
                for k in ("lump_kg", "beads_kg"):
                    st["fuel"]["added_" + k] = round(st["fuel"].get("added_" + k, 0.0) +
                                                     ((am or {"lump_kg": kg}).get(k) or 0.0), 3)
            st["fuel_added_ts"] = now
            st["grace_until"] = now + 15 * 60
            self.coach_state.open_moves_while_low = 0
            return [{"ts": now, "kind": "fuel", "data": {"kg": round(kg, 2), **({"amount": am} if am else {})}}]
        if kind == "ash_poked":
            st["ash_poked_ts"] = now
            st["grace_until"] = now + 10 * 60
            return [{"ts": now, "kind": "note", "data": {"text": "Poked the ash through the grate"}}]
        if kind == "fuel_loaded":
            st["fuel_loaded_kg"] = fuel.lump_eq(data["amount"]) if data.get("amount") else float(data["kg"])
            st["fuel_sure"] = bool(data.get("sure"))
            if data.get("size") in fire.SIZES:
                st["fuel_size"] = data["size"]
            if data.get("amount"):
                st["fuel"] = {"kind": data.get("kind", "lump"), **data["amount"]}
            return []
        if kind == "fuel_left":
            # "It looks about half": the owner's eyes beat my arithmetic
            if data.get("amount"):
                kg = fuel.lump_eq(data["amount"])
            elif data.get("fraction") not in (None, ""):
                kg = max(0.0, min(1.0, float(data["fraction"]))) * (st["fuel_loaded_kg"] + st["fuel_added_kg"])
            else:
                kg = self.fuel_left()
            if not 0 <= kg <= 50:
                raise ValueError("That charcoal amount doesn't look right.")
            st["fuel_offset_kg"] += kg - (st["fuel_loaded_kg"] + st["fuel_added_kg"] - self.fuel_model() * st["fuel_factor"]
                                          + st["fuel_offset_kg"])
            st["fuel_sure"] = True
            if data.get("size") in fire.SIZES:
                st["fuel_size"] = data["size"]
                if data["size"] == "chunky":
                    st["fresh_kg"], st["fresh_at_kg"] = 0.0, self.fuel_model()      # chunky leftovers aren't fresh
            return [{"ts": now, "kind": "fuel_left", "data": {"kg": round(kg, 2), "size": st["fuel_size"]}}]
        if kind == "relight":
            st["relit_at"] = now
            self._shown = (None, None)               # the old instruction is void straight away
            st["surge"] = st["dismissed"] = None
            st["grace_until"] = now + 20 * 60
            self._new_fire()
            return [{"ts": now, "kind": "relight", "data": {}}]
        if kind == "set_target":
            t = data.get("target")
            zone, planned = chef.planned_pit(self.profile, st["step"])
            if t is not None:
                t = float(t)
                if not 40 <= t <= 400:
                    raise ValueError("The pit target must be 40 to 400 °C.")
                st["targets"][zone] = t
            else:
                st["targets"].pop(zone, None)
            st["target_override"] = t
            self._retarget(now)
            return [{"ts": now, "kind": "target", "data": {"target": t}}]
        if kind == "set_meat_target":
            pr = data.get("probe") or "*"
            if pr != "*" and pr not in self.tracks:
                raise ValueError("No such probe.")
            lo = data.get("temp")
            if lo in (None, ""):
                st["meat_targets"].pop(pr, None)
            else:
                lo = float(lo)
                if not 20 <= lo <= 110:
                    raise ValueError("The meat target must be 20 to 110 °C.")
                d = (self.profile.get("milestones") or {}).get("done")
                st["meat_targets"][pr] = [lo, float(data.get("hi") or lo + (d[1] - d[0] if d else 2))]
            for p in self.meat_probes():         # not reached any more: it may fire again at the new number
                v = self.tracks[p.probe].last_raw
                r = self.done_range(p.probe)
                if r and v is not None and v < r[0]:
                    self.alarms.forget(f"done:{p.probe}")
            return [{"ts": now, "kind": "meat_target", "data": {"probe": pr, "temp": lo}}]
        if kind == "set_alerts":
            st["alerts"] = clean_alerts(data.get("alerts") or [], self.tracks, st["alerts"])
            return []
        if kind == "coaching":
            st["coaching"] = bool(data.get("on", True))
            return [{"ts": now, "kind": "note", "data": {"text": "Vent advice " + ("on" if st["coaching"] else "off")}}]
        if kind == "advice_dismiss":
            a = self.advice
            if a is None or a.action == "none" or (data.get("key") and data["key"] != a.key):
                return []
            st["dismissed"] = {"rule": a.rule, "direction": a.direction, "pit": self.pit(now), "urgent": a.severity == "urgent",
                               "until": now + max(5.0, min(720.0, float(data.get("minutes", 60)))) * 60}
            return [{"ts": now, "kind": "advice_dismiss", "data": {"key": a.key, "message": a.message}}]
        if kind == "stage_wait":
            st["stage_ready"] = "waved"
            return []
        if kind == "set_times":
            return self._set_times(now, data)
        if kind == "probes":
            return self.reassign(data["probes"], now)
        if kind == "advice_done":
            # "Done, I did it" for the advice on screen (app, phone notification or HA button).
            # A key that no longer matches the current advice is stale: ignored, so a double tap
            # or a late notification action can never apply a move twice.
            a = self.advice
            key = data.get("key")
            if a is None or (key and key != a.key):
                return []
            if a.action == "add_fuel":
                return self.act("add_fuel", {"kg": float(data.get("kg") or self._add_kg(now, self.forecast(now))),
                                              "amount": data.get("amount")}, now)
            if a.action == "check" and a.rule == "R7.ash":
                return self.act("ash_poked", {}, now)
            if a.action in ("set_vent", "shutdown"):
                d: dict = {"advised": True, "advice_key": a.key}
                if a.vent == "both":
                    d["bottom_mm"], d["top_pct"] = a.to_bottom, a.to_top
                elif a.vent == "bottom":
                    d["bottom_mm"] = a.to_value
                elif a.vent == "top":
                    d["top_pct"] = a.to_value
                return self._vents(now, d)
            return []
        if kind == "advice_snooze":
            # "Can't right now": keep showing the advice but don't nag about it for a while.
            a = self.advice
            key = data.get("key") or (a.key if a else None)
            if a is None or key != a.key:
                return []
            minutes = max(1.0, min(60.0, float(data.get("minutes", 5))))
            st["advice_snooze"] = {"key": key, "until": now + minutes * 60}
            return [{"ts": now, "kind": "advice_snooze", "data": {"key": key, "minutes": minutes}}]
        if kind == "note":
            return [{"ts": now, "kind": "note", "data": {"text": str(data.get("text", ""))[:2000]}}]
        if kind == "ack":
            self.alarms.ack(data["key"])
            return [{"ts": now, "kind": "ack", "data": {"key": data["key"]}}]
        if kind == "ack_all":
            self.alarms.ack_all()
            return []
        if kind == "snooze":
            self.alarms.snooze(data["key"], now, float(data.get("minutes", 10)))
            return [{"ts": now, "kind": "snooze", "data": {"key": data["key"], "minutes": data.get("minutes", 10)}}]
        raise ValueError(f"unknown action {kind}")

    def _vents(self, now: float, data: dict) -> list[dict]:
        st = self.st
        ob, ot = st["bottom_mm"], st["top_pct"]
        nb = ob if data.get("bottom_mm") is None else max(0.0, min(100.0, float(data["bottom_mm"])))
        nt = ot if data.get("top_pct") is None else max(0.0, min(100.0, float(data["top_pct"])))
        st["vents_known"] = True
        if nb == ob and nt == ot:
            return []
        now = min(now, max(float(data["ts"]), st["step_since"] - 6 * 3600)) if data.get("ts") else now
        pit = self.pit(now)
        # What he set himself becomes the setting to work from: closing down to 40% instead of the
        # suggested 30% is a choice, not something to keep correcting on the way up.
        if not data.get("advised") and (self.phase() == "stabilise" or st["ramp"] == "up"):
            own = False
            if nb < ob and 0 < nb < 90 and nb > st["start_bottom"]:
                st["start_bottom"], own = nb, True
            if nt < ot and 0 < nt < 90 and nt > st["start_top"]:
                st["start_top"], own = nt, True
            if own:
                st["start_reason"] = "That's the setting you chose."
        st["dismissed"] = None
        eb, et = scaled_vents(st["start_bottom"], st["start_top"], st["fire_scale"])
        note_vent_change(self.coach_state, pit, self.target(), ob, ot, nb, nt, eb, et, self.phase(), self.ccfg)
        st["bottom_mm"], st["top_pct"] = nb, nt
        # lighting/shut-down moves aren't fine-control moves: don't start the settle timer
        if self.phase() not in ("prep", "light", "rest", "carve", "done"):
            st["last_move_ts"] = now
        return [{"ts": now, "kind": "vent",
                 "data": {"bottom_mm": nb, "top_pct": nt, "from_bottom": ob, "from_top": ot,
                          "advised": bool(data.get("advised")), "advice_key": data.get("advice_key"),
                          "pit": None if pit is None else round(pit, 1)}}]

    def _set_times(self, now: float, data: dict) -> list[dict]:
        """Correct when something happened (lit, meat on, wrapped, rest), or when to eat."""
        st = self.st
        done = {}
        for k in ("lit_at", "meat_on_at", "wrapped_at", "rest_at"):
            if k in data:
                v = data[k]
                if v is not None:
                    v = float(v)
                    if not now - 48 * 3600 <= v <= now + 60:
                        raise ValueError("That time isn't in the last two days.")
                st[k] = v
                done[k] = v
        if data.get("eat_by"):
            self.cook["eat_by"] = done["eat_by"] = float(data["eat_by"])
        self._plan(now)
        return [{"ts": now, "kind": "times", "data": done}] if done else []

    def reassign(self, probes: list[dict], now: float) -> list[dict]:
        """Change what each socket is, mid-cook. Readings, times, vents and fuel all stay."""
        new = {p["probe"]: ProbeConfig(p["probe"], p["role"], p.get("name", "")) for p in probes}
        if sum(p.role == "grate" for p in new.values()) > 1:
            raise ValueError("Only one probe can be the pit probe.")
        if not self.monitor and not any(p.role == "grate" for p in new.values()):
            raise ValueError("One probe must be the pit probe.")
        old = {p.probe: p for p in self.probes}
        changed = [k for k, p in new.items() if k in old and (p.role, p.name) != (old[k].role, old[k].name)]
        if not changed:
            return []
        moved = [k for k in changed if new[k].role != old[k].role]
        self.probes = [new.get(p.probe, p) for p in self.probes]
        self.cook["probes"] = [dict(p.__dict__) for p in self.probes]
        for p in self.probes:
            self.tracks[p.probe].set_role(p, self._tau(p))
        for k in moved:
            self.stalls.pop(k, None)
            for key in (f"done:{k}", f"stall:{k}", f"overcook:{k}", f"touching:{k}", f"lost:{k}"):
                self.alarms.forget(key)
                self.st["cond_since"].pop(key, None)
            if "grate" in (new[k].role, old[k].role):
                self.lid = LidDetector()                 # a different probe: its history isn't a lid event
                self.lid.ended_ts = now
                self.delta = Series(keep_s=3 * 3600)
                for key in ("pit_high", "pit_low", "runaway", "pit_stuck", "pit_mismatch"):
                    self.st["cond_since"].pop(key, None)
        self._make_stalls()
        return [{"ts": now, "kind": "probes", "data": {"probes": self.cook["probes"], "changed": changed}}]

    def edit_profile(self, patch: dict, now: float) -> list[dict]:
        """Change this cook's own plan (stages, finish, rest) while it runs."""
        old = self.profile
        prof = {**copy.deepcopy(old), **{k: copy.deepcopy(v) for k, v in patch.items()
                                         if k in ("stages", "rest_min", "hold_min", "name")}}
        if "milestones" in patch:
            prof["milestones"] = {**(old.get("milestones") or {}), **patch["milestones"]}
        if self.st["step"] not in chef.steps_for(prof):
            raise ValueError("You can't remove the stage you're in. Move to another one first.")
        before = self.target()
        self.profile = self.cook["profile"] = prof
        self._make_stalls()
        if self.target() != before:
            self._retarget(now)
        self._plan(now)
        return [{"ts": now, "kind": "plan_edit", "data": {"changed": sorted(patch)}}]

    def begin_at(self, start: dict, now: float) -> list[dict]:
        """Join a cook that is already under way: fire lit, or meat already on."""
        st = self.st
        where = start.get("at", "prep")
        lit_ago = max(0.0, min(48.0, float(start.get("lit_ago_h") or 0)))
        meat_ago = max(0.0, min(48.0, float(start.get("meat_ago_h") or 0)))
        if start.get("bottom_mm") is not None or start.get("top_pct") is not None:
            self._vents(now, {"bottom_mm": start.get("bottom_mm"), "top_pct": start.get("top_pct")})
        if where not in ("lit", "meat"):
            return []
        st["lit_at"] = now - max(lit_ago, meat_ago) * 3600
        st["fuel_ts"] = now
        # the amount he gave is what is in there now, already burning: nothing more to take off
        st["fuel_burned_kg"], st["fuel_lighting_kg"] = 0.0, 0.0
        st["fresh_kg"] = 0.3 * st["fuel_loaded_kg"]          # it's been burning: mostly the bigger pieces left
        ev = [{"ts": now, "kind": "lit", "data": {"earlier_h": round(max(lit_ago, meat_ago), 2)}}]
        if where == "meat":
            st["meat_on_at"] = now - meat_ago * 3600
            ev.append({"ts": now, "kind": "meat_on", "data": {"earlier_h": round(meat_ago, 2)}})
            if start.get("wrapped"):
                st["wrapped_at"] = now
            stage = start.get("stage")
            ids = [g["id"] for g in chef.stages(self.profile)]
            ev += self.goto(stage if stage in ids else ids[0], now)
            self.coach_state.approach_done = True
        else:
            ev += self.goto("stabilise", now)
        self._plan(now)
        return ev

    # ------------------------------------------------------------------ views
    def forecast(self, now: float) -> dict:
        st = self.st
        if self.monitor or not (self.profile.get("milestones") or {}).get("done"):
            return {"remaining_h": None, "lo_h": None, "hi_h": None, "done_at": None, "method": "none", "message": "",
                    "estimate": True, "probe": None}
        probe, meat = self.slowest_meat(now)
        rate_h = None
        stall_state, stall_started = "none", None
        if probe:
            r = self.tracks[probe].series.rate_per_min(now, 45 * 60, since=self.tracks[probe].moved_ts)
            rate_h = None if r is None else r * 60.0
            sd = self.stalls.get(probe)
            if sd:
                stall_state, stall_started = sd.state, sd.started_ts
        if st["meat_on_at"] is None:
            meat = None
        fc = forecast(self.profile, self.cook["weight_kg"], now, st["meat_on_at"], meat, rate_h, self.pit(now),
                      stall_state, stall_started, st["wrapped_at"] is not None,
                      done_c=(self.done_range(probe) or [None])[0])
        return {**fc.to_dict(), "probe": probe}

    def hold_min(self) -> float:
        return float(self.profile.get("hold_min", self.settings.hold_min))

    def _heading(self, now: float, pit: Optional[float]) -> Optional[dict]:
        """Where the pit is going if nothing changes: a straight line, honest only for a little while."""
        g = self.grate_track()
        if g is None or pit is None:
            return None
        r = getattr(self, "rate_fast", None)
        slow = g.series.rate_per_min(now, 600, since=self.lid.ended_ts)
        if r is None or (slow is not None and abs(r) < 1.0):
            r = slow
        if r is None:
            return None
        lvl = getattr(self, "pit_now", None) or pit
        out = {"rate": round(r, 2), "in_min": 10, "temp": round(max(self.ambient(now), lvl + r * 10), 0)}
        tgt = self.target()
        if tgt is not None and abs(r) >= 0.1 and abs(tgt - lvl) > 3 and (tgt - lvl) / r > 0 and (tgt - lvl) / r < 180:
            out["to_target_min"] = round((tgt - lvl) / r)
        return out

    def _to_target(self, now: float, p: ProbeConfig, v: Optional[float], rate_h: Optional[float],
                   rng: list) -> Optional[dict]:
        """Minutes for this probe to reach its own target, from its own trend (slows down as the
        meat nears the pit temperature). A trend, not the plan: it can't see a stall coming."""
        if v is None or (self.st["meat_on_at"] is None and not self.monitor):
            return None
        if v >= rng[0]:
            return {"min": 0}
        pit = self.pit(now)
        if rate_h is None or rate_h < 0.5:
            return None
        if pit is not None and pit > rng[0] + 5:
            h = (pit - v) / rate_h * math.log((pit - v) / (pit - rng[0]))
        else:
            h = (rng[0] - v) / rate_h
        return {"min": round(h * 60)} if h < 48 else None

    def _stage_view(self) -> list[dict]:
        shift = self.meat_shift()
        out = []
        for g in chef.stages(self.profile):
            zone, _ = chef.planned_pit(self.profile, g["id"])
            out.append({"id": g["id"], "name": g["name"], "type": g.get("type", "cook"), "pit": self.target(g["id"]),
                        "until": g.get("until") or {}, "until_text": chef.until_text(g, shift), "auto": g.get("auto", True), "off": bool(g.get("off"))})
        return out

    def _safety(self) -> Optional[dict]:
        i = safety.info(self.profile)
        if i is None:
            return None
        d = self.done_range()
        i["warning"] = safety.warning(self.profile, d[0] if d else None, (self.profile.get("rest_min") or [None])[0])
        return i

    def _add_text(self, now: float, fc: Optional[dict]) -> str:
        return fuel.describe(fuel.split(self._add_kg(now, fc), (self.st["fuel"] or {}).get("kind", "lump")), self.settings.bead_g)

    def _add_kg(self, now: float, fc: Optional[dict]) -> float:
        """How much charcoal to add to finish this cook, kg lump equivalent (a rough estimate)."""
        st = self.st
        tgt = self.target() or 125.0
        per_h = FUEL_KG_PER_H_PER_C * st["fuel_factor"] * max(10.0, tgt - self.ambient(now))
        need = (((fc or {}).get("remaining_h") or 1.5) + 0.5) * per_h + 0.3
        return max(0.5, min(2.5, need - self.fuel_left() * (0.4 if self.fire(now).fading else 1.0)))

    def _fuel_view(self, now: float, tgt: Optional[float], fc: dict, bead: float) -> dict:
        st = self.st
        left = self.fuel_left()
        per_h = FUEL_KG_PER_H_PER_C * st["fuel_factor"] * max(10.0, (tgt or 120) - self.ambient(now))
        f = st["fuel"] or {}
        kind = f.get("kind", "lump")
        total = {k: (f.get(k) or 0.0) + (f.get("added_" + k) or 0.0) for k in ("lump_kg", "beads_kg")}
        share = left / max(0.01, st["fuel_loaded_kg"] + st["fuel_added_kg"])
        amount = {k: v * min(1.0, share) for k, v in total.items()} if st["fuel"] else {"lump_kg": left, "beads_kg": 0.0}
        fr = self.fire(now)
        hours = left / per_h * (0.4 if fr.fading else 1.0) if st["lit_at"] else None    # a fading fire won't use it all
        need = fc.get("remaining_h")
        return {"fire": {"stage": fr.stage, "words": fr.words(), "vigour": fr.vigour, "expected": fr.expected,
                         "observed": fr.observed, "fading": fr.fading, "low": fr.low}, "sure": st["fuel_sure"],
                "size": st["fuel_size"], "add_text": self._add_text(now, fc) if fr.low or (
                    hours is not None and need and hours < need) else None,
                "loaded_kg": round(st["fuel_loaded_kg"], 2), "added_kg": round(st["fuel_added_kg"], 2),
                "burned_kg": round(max(0.0, st["fuel_loaded_kg"] + st["fuel_added_kg"] - left), 2), "left_kg": round(left, 2), "kind": kind,
                "left_amount": {k: round(v, 2) for k, v in amount.items()}, "left_text": fuel.describe(amount, bead),
                "hours_left": None if hours is None else round(hours, 1), "hours_needed": fc.get("remaining_h"),
                "factor": st["fuel_factor"], "bead_g": bead, "estimate": True}

    def timing_advice(self, now: float, fc: dict) -> list[str]:
        st = self.st
        if st["meat_on_at"] is None or fc.get("remaining_h") is None or st["step"] in ("rest", "carve", "done"):
            plan = st.get("plan") or {}
            return plan.get("notes", []) if st["step"] in ("prep", "light", "stabilise", "hold") else []
        if self.monitor:
            return []
        lo_rest = self.profile.get("rest_min", [30, 60])[0] / 60.0
        needed_by = self.cook["eat_by"] - (CARVE_BUFFER_H + lo_rest) * 3600
        late_h = ((fc.get("done_at") or now) + (fc["hi_h"] - fc["remaining_h"]) * 3600 * 0.5 - needed_by) / 3600
        stalled = any(s.state == "stalled" for s in self.stalls.values())
        if late_h > 0.25:
            return running_late_advice(self.profile, late_h, st["wrapped_at"] is not None, stalled)
        early_h = (needed_by - (fc.get("done_at") or now)) / 3600
        if early_h > 1.5:
            return running_early_advice(self.profile, early_h)
        return []

    def snapshot(self, now: float) -> dict:
        st = self.st
        g = self.grate_track()
        pit = self.pit(now)
        tgt = self.target()
        probes = []
        for p in self.probes:
            t = self.tracks[p.probe]
            stale_s = self.settings.stale_after_s if p.role in ("grate", "exhaust") else max(
                600.0, self.settings.stale_after_s)
            v = t.value(now, stale_s)
            rh, rh_min = t.rate_h(now) if v is not None else (None, None)
            rng = self.done_range(p.probe) if p.role == "meat" else None
            eta = self._to_target(now, p, v, rh, rng) if rng else None
            probes.append({
                "probe": p.probe, "role": p.role, "name": p.label(),
                # what the probe says now. Smoothing is for the rules, not for the number he reads
                "temp": None if v is None else round(t.last_raw, 1),
                "smooth": None if v is None else round(v, 1),
                "raw": None if t.last_raw is None else round(t.last_raw, 1),
                "age_s": None if t.age(now) is None else round(t.age(now)),
                "quality": t.last_quality, "stale": v is None and p.role != "unused",
                "rate_per_h": None if rh is None else round(rh, 1), "rate_over_min": rh_min,
                "target": rng, "own_target": p.probe in st["meat_targets"] or "*" in st["meat_targets"], "eta": eta,
                "stall": self.stalls[p.probe].state if p.probe in self.stalls else None,
            })
        rate = lambda w: (None if g is None else g.series.rate_per_min(now, w * 60))
        fc = self.forecast(now)
        step = st["step"]
        ph = self.phase()
        g_stage = chef.stage(self.profile, step)
        hold_left = max(0.0, self.hold_min() - st["hold_accum_s"] / 60) if step == "hold" else None
        rest_left = None
        if step == "rest" and st["rest_at"]:
            rest_left = self.profile.get("rest_min", [30, 60])[0] - (now - st["rest_at"]) / 60
        stage_left = None
        if g_stage and (g_stage.get("until") or {}).get("minutes"):
            spent = st["stage_hot_s"] if g_stage.get("type") == "hot" else now - st["step_since"]
            stage_left = g_stage["until"]["minutes"] - spent / 60
        bead = fuel.bead_g({"fuel": {"bead_g": self.settings.bead_g}})
        ctx = {"stage_left_min": stage_left, "meat_shift": self.meat_shift(), "done": self.done_range(),
               "fuel_text": fuel.describe(st["fuel"], bead) if st["fuel"] else None,
               "target": tgt or self.profile["pit"]["target"], "start_bottom": st["start_bottom"],
               "start_top": st["start_top"], "fuel_kg": st["fuel_loaded_kg"],
               "meat_names": [p.label() for p in self.meat_probes()], "hold_min": self.hold_min(),
               "hold_left_min": hold_left, "rest_left_min": rest_left}
        info = chef.step_info(step, self.profile, ctx)
        info["checks"] = st["checks"].get(step, [])
        info["phase"] = ph
        if st["stage_ready"] == "waved":
            info["auto_hint"] = "Moves on when you say so."
        info["ready"] = st["stage_ready"] is True
        info["since"] = st["step_since"]
        adv = self.advice.to_dict() if self.advice else None
        if adv is not None:
            sn = st.get("advice_snooze") or {}
            adv["snoozed_until"] = sn["until"] if sn.get("key") == adv["key"] and sn.get("until", 0) > now else None
        ms = self.profile.get("milestones", {})
        meat = max((v for _, v in self._live_meats(now)), default=None)
        wrap_prompt = bool(ms.get("wrap") and st["wrapped_at"] is None and not st["wrap_skipped"]
                           and ph == "cook" and meat is not None and meat >= ms["wrap"]["temp"][0] - 2)
        return {
            "now": now, "step": info, "steps": chef.steps_for(self.profile),
            "step_names": {x: chef.step_info(x, self.profile, ctx)["title"] for x in chef.steps_for(self.profile)},
            "stages": self._stage_view(), "monitor": self.monitor, "coaching": st["coaching"],
            "alerts": st["alerts"], "meat_targets": st["meat_targets"], "done_range": self.done_range(),
            "safety": self._safety(), "ramp": st["ramp"],
            "history": st["history"],
            "pit": {"temp": None if pit is None else round(pit, 1), "target": tgt, "tolerance": self.tolerance(),
                    "rate5": _r(rate(5)), "rate10": _r(rate(10)), "rate15": _r(rate(15)),
                    "rate_now": _r(getattr(self, "rate_fast", None)),
                    "heading": self._heading(now, pit), "planned": None if self.monitor else
                    chef.planned_pit(self.profile, step)[1], "lid": self.lid.state},
            "probes": probes, "advice": adv,
            "vents": {"bottom_mm": st["bottom_mm"], "top_pct": st["top_pct"], "known": st["vents_known"],
                      "last_move_ts": st["last_move_ts"]},
            "start_vents": {"bottom_mm": st["start_bottom"], "top_pct": st["start_top"],
                            "reason": st["start_reason"]},
            "plan": st["plan"], "forecast": fc, "timing_advice": self.timing_advice(now, fc),
            "alarms": self.alarms.banner(now), "active_alarms": self.alarms.all_active(),
            "fuel": self._fuel_view(now, tgt, fc, bead),
            "times": {k: st[k] for k in ("lit_at", "meat_on_at", "wrapped_at", "rest_at", "finished_at")},
            "wrap_prompt": wrap_prompt, "wrap_skipped": st["wrap_skipped"],
            "target_override": st["target_override"],
            "exhaust_fading": self.exhaust_fading(now),
        }


def _r(v: Optional[float]) -> Optional[float]:
    return None if v is None else round(v, 2)


def clean_alerts(raw: list, tracks: dict, old: list[dict]) -> list[dict]:
    """Validate the owner's alerts; one that didn't change keeps its fired/armed state."""
    prev = {a["id"]: a for a in old}
    out = []
    for i, a in enumerate(raw[:20]):
        kind = a.get("kind")
        if kind not in ("above", "below", "time"):
            raise ValueError("An alert is 'above', 'below' or 'time'.")
        d: dict = {"id": str(a.get("id") or f"a{i}_{len(old)}")[:20], "kind": kind, "name": str(a.get("name") or "")[:40],
                   "on": bool(a.get("on", True)), "severity": "urgent" if a.get("severity") == "urgent" else "warn"}
        while any(x["id"] == d["id"] for x in out):
            d["id"] += "x"
        if kind == "time":
            d["at"] = float(a["at"])
        else:
            if a.get("probe") not in tracks:
                raise ValueError("Pick a probe for the alert.")
            d["probe"], d["temp"] = a["probe"], float(a["temp"])
            if not -30 <= d["temp"] <= 450:
                raise ValueError("That alert temperature is out of range.")
        p = prev.get(d["id"])
        if p:
            d["n"] = p.get("n", 0)
            if all(p.get(k) == d.get(k) for k in ("kind", "probe", "temp", "at")):
                d["fired"] = p.get("fired")
        out.append(d)
    return out
