"""Closed-loop harness: thermal simulator + engine + a scripted owner.

Used by the simulation tests and by `scripts/closedloop.py` for tuning. The
owner obeys the advice after a short reaction delay (mode "obey"), ignores all
vent advice ("ignore"), or obeys at random ("random").
"""
from __future__ import annotations

import json
import random
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from . import chef
from .engine import CookEngine
from .models import ProbeConfig
from .sim import KamadoParams, KamadoSim

PROFILE_DIR = Path(__file__).parent / "profiles"


def load_profile(pid: str) -> dict:
    return json.loads((PROFILE_DIR / f"{pid}.json").read_text())


@dataclass
class Fault:
    at_h: float              # hours after lighting
    kind: str                # lid_open | fuel_low | wifi_drop | unplug_grate | unplug_meat | runaway | touching
    value: Optional[float] = None


@dataclass
class RunResult:
    seed: int
    pit_true: list = field(default_factory=list)       # (t, true pit, step)
    advised_moves: list = field(default_factory=list)  # vent change events applied from advice
    notifications: list = field(default_factory=list)
    events: list = field(default_factory=list)
    stabilised_at: Optional[float] = None
    meat_on_at: Optional[float] = None
    finished_at: Optional[float] = None
    disturbances: list = field(default_factory=list)   # (t_start, t_end) windows excluded from hold check
    final_step: str = ""
    max_overshoot_after_open: float = 0.0
    errors: list = field(default_factory=list)
    steps_seen: dict = field(default_factory=dict)     # step id -> first time
    hot_min: dict = field(default_factory=dict)        # hot stage -> minutes the true pit was at its heat
    done_core: Optional[float] = None                  # coolest true core when it came off


def make_world(seed: int, profile_id: str = "brisket_low_slow", weight: float = 5.0,
               exhaust: bool = False, two_meat: bool = False, vary: bool = True,
               fuel_kg: Optional[float] = None, start: float = 1_750_000_000.0, pieces: int = 1,
               fuel: Optional[tuple] = None):
    rng = random.Random(seed * 7919 + 13)
    profile = load_profile(profile_id)
    params = KamadoParams()
    if fuel:                                 # (kind, size, leftovers)
        params.for_fuel(*fuel)
    if chef.stages(profile) and chef.planned_pit(profile, "stabilise")[1] >= 250:
        params.for_target(chef.planned_pit(profile, "stabilise")[1])
    if vary:
        params.cal_c *= rng.uniform(0.85, 1.15)        # every egg/lump is a bit different
        params.leak = rng.uniform(0.0, 0.02)
        params.ambient_c = rng.uniform(8.0, 34.0)
        params.c_ceramic *= rng.uniform(0.8, 1.25)
        params.tau_fire_up *= rng.uniform(0.8, 1.3)
    probes = [ProbeConfig("p1", "grate", "Pit"), ProbeConfig("p2", "meat", "Flat" if two_meat else "Meat"),
              ProbeConfig("p3", "meat" if two_meat else "unused", "Point" if two_meat else ""),
              ProbeConfig("p4", "exhaust" if exhaust else "unused", "Exhaust" if exhaust else "")]
    pmap = {"p1": "grate", "p2": "meat:Meat", "p3": ("meat:Meat 2" if pieces > 1 else "meat:Meat") if two_meat else "none",
            "p4": "exhaust" if exhaust else "none"}
    sim = KamadoSim(start, seed=seed, params=params, fuel_kg=fuel_kg or profile["fuel"]["kg"],
                    probe_map=pmap, probe_offsets={"p3": 2.0})
    cook = {"profile": profile, "weight_kg": weight, "eat_by": start + 16 * 3600,
            "probes": [p.__dict__ for p in probes], "settings": {"ambient_c": params.ambient_c, "pieces": pieces},
            "created_at": start}
    eng = CookEngine(cook)
    if fuel:
        amt = {"lump_kg": sim.s.fuel_kg, "beads_kg": 0.0} if fuel[0] == "lump" else {"lump_kg": 0.0, "beads_kg": sim.s.fuel_kg * 1.3}
        eng.act("fuel_loaded", {"kind": fuel[0], "amount": amt, "size": fuel[1], "sure": True}, start)
        if fuel[2]:
            eng.st["fresh_kg"] = 0.0
    else:
        eng.act("fuel_loaded", {"kg": sim.s.fuel_kg}, start)
    return sim, eng, profile


def run(seed: int = 1, profile_id: str = "brisket_low_slow", weight: float = 5.0, hours: float = 12.0,
        mode: str = "obey", faults: Optional[list[Fault]] = None, exhaust: bool = False,
        two_meat: bool = False, reading_s: float = 15.0, react_min: tuple = (0.5, 4.0),
        finish: bool = False, vary: bool = True, fuel_kg: Optional[float] = None,
        spritz: bool = True, record: Optional[list] = None, pieces: int = 1,
        fuel: Optional[tuple] = None) -> RunResult:
    sim, eng, profile = make_world(seed, profile_id, weight, exhaust, two_meat, vary, fuel_kg, pieces=pieces, fuel=fuel)
    rng = random.Random(seed)
    res = RunResult(seed)
    t0 = sim.s.t
    t = t0
    faults = sorted(faults or [], key=lambda f: f.at_h)
    pending_action: Optional[tuple] = None      # (due_ts, advice_key, advice)
    lit = False
    end = t0 + hours * 3600
    spritz_times = []
    if spritz:
        # owner opens the lid now and then (spritz / look) at random times
        n = rng.randint(1, 4)
        spritz_times = sorted(t0 + rng.uniform(2.5, hours - 0.5) * 3600 for _ in range(n))
    ms = profile.get("milestones", {})

    def apply(ev_list):
        for e in ev_list:
            res.events.append(e)

    # prep -> light
    apply(eng.act("next", {}, t))
    sim.light()
    lit_at = t
    res.disturbances.append((t, t + 1200))
    while t < end:
        t += reading_s
        try:
            sim.advance_to(t)
            rs = sim.readings()
            if record is not None:
                record.extend(rs)
            eng.ingest(rs)
            evs, notes = eng.evaluate(t)
        except Exception as e:  # pragma: no cover - reported by the tests
            res.errors.append(repr(e))
            break
        apply(evs)
        res.notifications += [n.to_dict() for n in notes]
        step = eng.st["step"]
        phase = eng.phase()
        res.steps_seen.setdefault(step, t)
        res.pit_true.append((t, sim.s.t_pit, step))
        if res.stabilised_at is None and (step in ("hold", "meat_on") or eng.cooking()):
            res.stabilised_at = t
        # scheduled faults
        while faults and t >= lit_at + faults[0].at_h * 3600:
            f = faults.pop(0)
            if f.kind == "lid_open":
                sim.inject("lid_open", f.value or 180)
                res.disturbances.append((t, t + (f.value or 180) + 25 * 60))
            elif f.kind == "fuel_low":
                sim.inject("fuel_low", f.value or 0.25)
                res.disturbances.append((t, t + 3 * 3600))
            elif f.kind == "wifi_drop":
                sim.inject("wifi_drop", f.value or 300)
            elif f.kind == "unplug_grate":
                sim.inject("unplug", probe="p1")
                sim_replug_at = t + (f.value or 120)
                faults.append(Fault((sim_replug_at - lit_at) / 3600, "replug_grate"))
                faults.sort(key=lambda x: x.at_h)
            elif f.kind == "replug_grate":
                sim.inject("replug", probe="p1")
            elif f.kind == "unplug_meat":
                sim.inject("unplug", probe="p2")
            elif f.kind == "runaway":
                sim.inject("runaway", f.value or 0.15)
                res.disturbances.append((t, t + 3 * 3600))
            elif f.kind == "fix_runaway":
                sim.inject("fix_runaway")
            elif f.kind == "touching":
                sim.inject("touching", probe="p2")
        if spritz_times and t >= spritz_times[0] and phase == "cook":
            spritz_times.pop(0)
            sim.open_lid(rng.uniform(30, 120))
            res.disturbances.append((t, t + 25 * 60))
        # owner follows the chef
        if step == "meat_on":
            for _ in range(1):
                apply(eng.act("next", {}, t))
            for i in range(pieces):
                sim.add_meat("Meat" if i == 0 else f"Meat {i + 1}", profile["meat_kind"], weight * (1 + 0.15 * i))
            res.meat_on_at = t
            res.disturbances.append((t, t + 45 * 60))
            continue
        g = chef.stage(profile, step)
        sim.lift_meat(bool(g and g.get("off")))
        if g and g.get("type") == "hot" and sim.s.t_pit >= eng.target() - eng.tolerance():
            res.hot_min[step] = res.hot_min.get(step, 0.0) + reading_s / 60
        if g and finish and not g.get("legacy"):
            core0 = min((m.t_core for m in sim.s.meats), default=None)
            goal = (ms.get("done") or [None])[0]
            timed_out = core0 is None and t - eng.st["step_since"] > 40 * 60
            if eng.st["stage_ready"] is True or (not g.get("until") and phase != "probe_tender" and
                                                 (timed_out or (core0 is not None and goal and core0 >= goal))):
                apply(eng.act("next", {}, t))
                if eng.phase() in ("rest", "carve"):
                    res.finished_at, res.done_core = t, core0
                    break
                continue
        if phase == "cook":
            snap_wrap = (ms.get("wrap") and eng.st["wrapped_at"] is None and not eng.st["wrap_skipped"])
            _, meat = eng.lead_meat(t)
            if snap_wrap and meat is not None and meat >= ms["wrap"]["temp"][0] + 1:
                sim.wrap()
                apply(eng.act("wrap", {}, t))
                res.disturbances.append((t, t + 30 * 60))
        if phase == "probe_tender":
            if not finish:
                # keep cooking until `hours` is up (acceptance runs a fixed duration)
                pass
            else:
                core = min((m.t_core for m in sim.s.meats), default=0)
                if core >= (ms.get("done") or [93])[0]:
                    res.done_core = core
                    sim.remove_meat()
                    apply(eng.act("next", {}, t))
                    res.finished_at = t
                elif not eng.st["tender_checks"] or t - eng.st["tender_checks"][-1] > 20 * 60:
                    sim.open_lid(30)
                    res.disturbances.append((t, t + 20 * 60))
                    apply(eng.act("not_yet", {}, t))
        if step in ("rest", "carve") and finish:
            break
        # vent advice
        adv = eng.advice
        if adv is None or mode == "ignore":
            continue
        if adv.action in ("set_vent", "add_fuel", "shutdown"):
            if pending_action is None or pending_action[1] != adv.key:
                delay = rng.uniform(*react_min) * 60
                pending_action = (t + delay, adv.key, adv)
            if t >= pending_action[0]:
                if mode == "random" and rng.random() < 0.5:
                    pending_action = (t + rng.uniform(5, 20) * 60, adv.key, adv)
                    continue
                a = pending_action[2]
                pending_action = None
                if a.action == "add_fuel":
                    sim.add_fuel(2.0)
                    apply(eng.act("add_fuel", {"kg": 2.0}, t))
                    res.disturbances.append((t, t + 30 * 60))
                    continue
                if a.vent == "both":
                    b, tp = a.to_bottom, a.to_top
                elif a.vent == "bottom":
                    b, tp = a.to_value, None
                else:
                    b, tp = None, a.to_value
                sim.set_vents(b, tp)
                evs = eng.act("vents", {"bottom_mm": b, "top_pct": tp, "advised": True, "advice_key": a.key}, t)
                apply(evs)
                if evs and eng.phase() in ("stabilise", "hold", "meat_on", "cook", "probe_tender"):
                    res.advised_moves.append({"t": t, "rule": a.rule, "pit": sim.s.t_pit,
                                              "direction": a.direction, "vent": a.vent, "to": a.to_value, "step": step})
        elif adv.action == "check" and adv.rule == "R7.ash" and mode != "ignore":
            if eng.st.get("ash_poked_ts") is None:
                apply(eng.act("ash_poked", {}, t))
        else:
            pending_action = None
    res.final_step = eng.st["step"]
    tgt = profile["pit"]["target"]
    # overshoot after any "open" advice: max pit in the following 60 min
    for m in res.advised_moves:
        if m["direction"] == "open" and not (chef.stage(profile, m["step"]) or {}).get("type") == "hot":
            mx = max((p[1] for p in res.pit_true if m["t"] <= p[0] <= m["t"] + 3600), default=0)
            res.max_overshoot_after_open = max(res.max_overshoot_after_open, mx - tgt)
    res.engine = eng
    res.sim = sim
    return res


def in_disturbance(res: RunResult, t: float) -> bool:
    return any(a <= t <= b for a, b in res.disturbances)


def hold_stats(res: RunResult, target: float, band: float = 8.0, settle_h: float = 0.0) -> dict:
    """Time-in-band after first stabilisation, ignoring disturbance windows."""
    if res.stabilised_at is None:
        return {"stabilised": False}
    pts = [p for p in res.pit_true if p[0] >= res.stabilised_at + settle_h * 3600 and not in_disturbance(res, p[0])
           and p[2] not in ("rest", "carve", "done", "sear")]
    if not pts:
        return {"stabilised": True, "n": 0}
    out = [p for p in pts if abs(p[1] - target) > band]
    return {"stabilised": True, "n": len(pts), "out": len(out), "frac_in": 1 - len(out) / len(pts),
            "max": max(p[1] for p in pts), "min": min(p[1] for p in pts),
            "stabilised_h": (res.stabilised_at - res.pit_true[0][0]) / 3600}
