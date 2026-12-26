"""BBQ Cook 1.0: today's real cook as a replay, owner overrides, cooks, fuel, safety, upgrade."""
import copy
import csv
import json
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from bbq import chef, fuel, safety
from bbq.adapters.ha import LatestCache
from bbq.closedloop import load_profile, run
from bbq.coach import CoachInput, CoachState, decide
from bbq.engine import CookEngine
from bbq.manager import _probe_ages, _probe_roles, builtin_profiles
from bbq.models import Reading

ROOT = Path(__file__).resolve().parents[1]
TZ = timezone(timedelta(hours=10, minutes=30))            # Adelaide, 25 Dec 2026
NAMES = {"grate": "Pit", "meat": "Meat", "unused": ""}


def at(hms: str) -> float:
    h, m, s = map(int, hms.split(":"))
    return datetime(2026, 12, 25, h, m, s, tzinfo=TZ).timestamp()


def hms(t: float) -> str:
    return datetime.fromtimestamp(t, TZ).strftime("%H:%M:%S")


def probes(**roles):
    return [{"probe": p, "role": roles.get(p, "unused"), "name": NAMES[roles.get(p, "unused")]} for p in ("p1", "p2", "p3", "p4")]


def real_rows():
    out = []
    with open(ROOT / "realcook" / "probes-20261225.csv") as f:
        for r in csv.DictReader(f):
            v = None if r["state_c"] in ("unknown", "unavailable") else float(r["state_c"])
            out.append((datetime.fromisoformat(r["time_utc"]).timestamp(), "p" + r["entity_id"][-1], v))
    return out


class RealCook:
    """Feeds the recorded Home Assistant history through the same value cache the HA adapter uses
    (changes at once, unchanged values repeated every 10 s) into the engine, second by second."""

    def __init__(self, start, roles, target, profile="brisket_low_slow"):
        self.rows, self.i, self.t = real_rows(), 0, at(start)
        ps = probes(**roles)
        prof = load_profile(profile)
        prof["pit"]["target"] = target
        self.e = CookEngine({"profile": prof, "weight_kg": 3, "eat_by": self.t + 8 * 3600, "created_at": self.t,
                             "settings": {}, "probes": ps})
        self.c = LatestCache(300, 10, _probe_ages(ps), _probe_roles(ps))
        self.log, self.notes = [], []
        while self.rows[self.i][0] <= self.t:
            self._take()
        self.e.act("next", {}, self.t)                      # "light it", as he did
        self.e.ingest([r for r in (self.c.reading(p, self.t) for p in ("p1", "p2", "p3", "p4")) if r])

    def _take(self):
        ts, p, v = self.rows[self.i]
        self.i += 1
        r, _ = self.c.update(p, v, "ok" if v is not None else "unavailable", ts, ts)
        self.c.mark_published(p, ts)
        return r

    def to(self, end):
        end = at(end)
        while self.t < end:
            self.t += 1
            rs = []
            while self.i < len(self.rows) and self.rows[self.i][0] <= self.t:
                rs.append(self._take())
            for r in rs + self.c.due(self.t):
                self.e.ingest([r])
            ev, n = self.e.evaluate(self.t)
            self.notes += n
            a = self.e.advice
            if not self.log or self.log[-1][1].key != a.key:
                self.log.append((self.t, a))
        return self


# ------------------------------------------------------------------ today's runaway
@pytest.mark.parametrize("start,roles", [("09:12:30", {"p1": "grate", "p2": "meat"}), ("09:07:30", {"p1": "grate", "p2": "meat"}),
                                         ("09:07:30", {"p2": "grate", "p1": "meat"})])
def test_real_runaway_gets_earlier_and_stronger_advice(start, roles):
    """Live on 0.3.0: "top to 30%" at 09:15, urgent only at 09:17:40 and then just "bottom to 40 mm".
    Now: urgent, both vents, before 09:14:30, and harder again as it passes the target."""
    r = RealCook(start, roles, 135).to("09:21:00")
    urgent = [(t, a) for t, a in r.log if a.severity == "urgent" and t > at("09:13:00")]
    t0, first = urgent[0]
    assert t0 <= at("09:14:30"), hms(t0)
    assert first.vent == "both" and first.to_bottom <= 25 and first.to_top <= 30, first.to_dict()
    # firmer, never softer, while it keeps climbing with the vents still open
    b = [a.to_bottom for t, a in urgent if a.rule == "R4.surge"]
    assert b == sorted(b, reverse=True) and b[-1] <= 8, b
    assert not any(a.rule == "R3.lid_recover" and t > at("09:14:30") for t, a in r.log)
    alarm = next(n for n in r.notes if n.key == "runaway")
    assert alarm.ts <= at("09:17:15") and alarm.severity == "urgent"


def test_shutting_down_after_the_runaway_never_opens_one_vent_only():
    r = RealCook("09:12:30", {"p1": "grate", "p2": "meat"}, 135).to("09:22:00")
    r.e.act("vents", {"bottom_mm": 10, "top_pct": 0}, r.t)
    n = len(r.log)
    r.to("09:52:00")
    after = [(hms(t), a) for t, a in r.log[n:]]
    assert any(a.rule == "R8.shut_wait" for _, a in after)
    opens = [(t, a) for t, a in after if a.direction == "open"]
    assert opens, "said nothing while the pit fell through the target with a vent shut"
    assert all(a.vent == "both" and a.to_bottom >= 3 and a.to_top >= 10 for _, a in opens), [a.to_dict() for _, a in opens]
    # and in time: before it is far below the target (the pit passed 135 at about 09:42)
    assert opens[0][0] <= "09:43:00", opens[0][0]


def test_two_second_glitch_is_not_a_lid_opening():
    """09:21:30: one probe read 187 -> 165 -> 187 within two seconds."""
    r = RealCook("09:16:00", {"p1": "grate"}, 135).to("09:22:30")
    assert r.e.lid.state == "closed" and not any(a.rule.startswith("R3") for t, a in r.log if t > at("09:21:00"))


def test_unplugged_probe_is_not_shown_as_a_live_reading():
    """Probe 4 was pulled out at 09:04; Home Assistant kept showing 121.17."""
    r = RealCook("08:53:00", {"p1": "grate", "p2": "meat", "p4": "meat"}, 135).to("09:12:00")
    p4 = next(p for p in r.e.snapshot(r.t)["probes"] if p["probe"] == "p4")
    assert p4["temp"] is None and p4["quality"] == "frozen" and p4["stale"]


def test_meat_reads_what_the_probe_says():
    """Smoothing showed 20 when the raw reading was 12."""
    r = RealCook("09:50:00", {"p1": "grate", "p2": "meat"}, 135).to("09:56:15")
    p2 = next(p for p in r.e.snapshot(r.t)["probes"] if p["probe"] == "p2")
    assert p2["temp"] == p2["raw"] == pytest.approx(11.9, abs=0.2)
    r.to("09:59:00")
    p2 = next(p for p in r.e.snapshot(r.t)["probes"] if p["probe"] == "p2")
    assert p2["smooth"] == pytest.approx(12, abs=1) and abs(p2["rate_per_h"] or 0) < 60


def test_unplugged_probe_is_recognised_after_a_restart_and_stays_so():
    """Found on the test VM: the app starts with no memory of how the probe behaved before."""
    ps = probes(p1="grate", p4="meat")
    c = LatestCache(300, 10, _probe_ages(ps), _probe_roles(ps))
    c.update("p4", 121.2, "ok", 900, 1000, stamp=900.0)                       # last updated before the restart
    seen = []
    for t in range(1000, 1800, 5):
        c.update("p1", 128.0 if t < 1060 else 145.0, "ok", t, t)
        # the minute-by-minute refresh repeats it, and the clock correction wobbles by up to a second
        c.update("p4", 121.2, "ok", 900 + (t // 5 % 7) / 7, t, stamp=900.0)
        seen.append((t, c.reading("p4", t).quality))
    first = next(t for t, q in seen if q == "frozen")
    assert first <= 1205 and all(q == "frozen" for t, q in seen if t >= first)
    c.update("p4", 60.0, "ok", 1800, 1800)                       # plugged back in
    assert c.reading("p4", 1801).temp_c == 60.0


def test_quiet_probes_that_must_stay_alive():
    """Stalled meat, cold meat right after insertion, and a steady pit are all legitimately silent."""
    ps = probes(p1="grate", p2="meat", p3="meat")
    c = LatestCache(300, 10, _probe_ages(ps), _probe_roles(ps))
    for k, v in enumerate((130, 60, 20, 12.2, 12.0)):
        c.update("p3", v, "ok", 1000 + k * 4, 1000 + k * 4)
    for k in range(20):
        c.update("p2", 68.0 + k * 0.01, "ok", 940 + k * 4, 940 + k * 4)
    for t in range(1020, 1020 + 3000, 20):
        c.update("p1", 125 + (t // 20) % 3 * 0.3, "ok", t, t)                # the pit keeps reporting
    assert c.reading("p2", 1016 + 2900).temp_c is not None and c.reading("p3", 1016 + 2900).temp_c == 12.0
    # everything silent = the device or the link, not one plug: the plain age limits decide
    c2 = LatestCache(300, 10, _probe_ages(ps), _probe_roles(ps))
    c2.update("p1", 125.0, "ok", 1000, 1000)
    c2.update("p2", 68.0, "ok", 1000, 1000)
    assert c2.reading("p1", 1000 + 600).temp_c == 125.0


def test_hot_pit_still_on_the_prep_step_is_noticed():
    a = decide(inp(phase="prep", pit=118, rate_fast=5.0), CoachState())
    assert a.rule == "R0.already_lit" and a.action == "check" and a.severity == "warn"      # reaches the phone
    assert decide(inp(phase="prep", pit=80, rate_fast=-0.5), CoachState()).action == "none"


# ------------------------------------------------------------------ coach: both vents, real state over the lid rule
def inp(**kw):
    d = dict(now=1e5, phase="cook", target=125.0, pit=125.0, pit_age_s=5.0, rate5=0.0, rate10=0.0, rate15=0.0, bottom_mm=15.0,
             top_pct=30.0, last_move_ts=1e5 - 3600, start_bottom_mm=15.0, start_top_pct=30.0)
    return CoachInput(**{**d, **kw})


@pytest.mark.parametrize("b,t", [(0, 30), (3, 0), (0, 0), (40, 0)])
@pytest.mark.parametrize("pit,rate", [(118, -1.0), (100, -0.8), (90, 0.0), (128, -1.5)])
@pytest.mark.parametrize("lid", ["closed", "recovering"])
def test_no_airflow_is_always_answered_with_both_vents(b, t, pit, rate, lid):
    a = decide(inp(bottom_mm=b, top_pct=t, pit=pit, rate5=rate, rate10=rate, rate15=rate, rate_fast=rate, lid_state=lid), CoachState())
    assert a.vent == "both" and a.to_bottom >= 3 and a.to_top >= 10 and a.direction == "open", a.to_dict()


def test_any_single_vent_open_advice_leaves_a_path_for_air():
    for pit in range(80, 126, 3):
        for r in (-1.0, -0.4, 0.0, 0.2):
            for b, t in ((3, 0), (0, 10), (2, 5), (15, 2), (1, 30), (10, 25)):
                for rule_state in (CoachState(), CoachState(open_moves_while_low=4)):
                    a = decide(inp(pit=pit, rate5=r, rate10=r, rate15=r, bottom_mm=b, top_pct=t), rule_state)
                    if a.action == "set_vent" and a.direction == "open":
                        nb = a.to_bottom if a.vent == "both" else a.to_value if a.vent == "bottom" else b
                        nt = a.to_top if a.vent == "both" else a.to_value if a.vent == "top" else t
                        assert nb >= 1 and nt >= 5, a.to_dict()


def test_lid_rule_yields_to_reality():
    climbing = decide(inp(lid_state="recovering", pit=145, pit_now=148, rate_fast=3.0, rate10=2.5, bottom_mm=100, top_pct=100), CoachState())
    assert climbing.severity == "urgent" and climbing.vent == "both"
    dying = decide(inp(lid_state="recovering", pit=112, pit_now=110, rate_fast=-0.6, lid_closed_min=6, bottom_mm=5, top_pct=15,
                       last_move_ts=None), CoachState())
    assert dying.direction == "open"
    normal = decide(inp(lid_state="recovering", pit=112, pit_now=112, rate_fast=2.0, lid_closed_min=2), CoachState())
    assert normal.rule == "R3.lid_recover"


# ------------------------------------------------------------------ the owner is in control
def engine(pid="pork_crackling_finish", **kw):
    prof = load_profile(pid)
    d = {"profile": prof, "weight_kg": 2.5, "eat_by": 60000, "created_at": 0, "settings": {}, "probes": probes(p1="grate", p2="meat", p3="unused")}
    return CookEngine({**d, **kw})


def feed(e, start, stop, pit, meat=20.0, step=10):
    notes, ev = [], []
    f = pit if callable(pit) else (lambda t: pit + (t // step % 3) * 0.2)
    for t in range(int(start), int(stop), step):
        e.ingest([Reading("p1", f(t), t), Reading("p2", meat, t)])
        a, n = e.evaluate(t)
        ev += a
        notes += n
    return ev, notes


def test_every_step_target_and_time_can_be_set_at_any_point():
    e = engine()
    for s in chef.steps_for(e.profile)[1:-1] + ["light", "crackle"]:
        e.goto(s, 100)
        assert e.st["step"] == s
        e.evaluate(100)
        e.snapshot(100)
    for t in (40, 95, 233, 400):
        e.act("set_target", {"target": t}, 200)
        assert e.target() == t                                   # exactly what he said, no clamping
    with pytest.raises(ValueError):
        e.act("set_target", {"target": 900}, 200)
    e.act("set_target", {"target": None}, 210)
    assert e.target() == 240
    e.act("set_times", {"lit_at": -7200, "meat_on_at": -3600, "eat_by": 90000}, 300)
    assert e.st["lit_at"] == -7200 and e.st["meat_on_at"] == -3600 and e.cook["eat_by"] == 90000


def test_his_vents_are_the_new_starting_point_not_something_to_correct():
    e = engine("brisket_low_slow")
    e.goto("light", 0)
    e.goto("stabilise", 5)
    feed(e, 10, 700, lambda t: 70 + t / 60 * 2)
    assert e.advice.rule == "R5.approach_top"
    e.act("vents", {"top_pct": 40, "bottom_mm": 20}, 700)        # his choice, not the suggested 30 / 15
    ev, _ = feed(e, 700, 1400, lambda t: 93 + (t - 700) / 60 * 2)
    seen = {x["data"]["rule"] for x in ev if x["kind"] == "advice"}
    assert not any(r.startswith("R5.approach_") and r != "R5.approach_wait" for r in seen), seen
    assert (e.st["bottom_mm"], e.st["top_pct"]) == (20, 40)


def test_dismissed_advice_stays_quiet_until_things_get_worse():
    e = engine("brisket_low_slow")
    e.goto("light", 0)
    e.goto("cook", 5)
    e.act("vents", {"bottom_mm": 15, "top_pct": 30}, 6)
    feed(e, 10, 4000, 114)
    assert e.advice.direction == "open"
    key = e.advice.key
    assert e.act("advice_dismiss", {"key": key}, 4000)
    feed(e, 4000, 6500, 114)
    assert e.advice.rule == "M.dismissed" and e.advice.action == "none"
    feed(e, 6500, 8200, 101)                                     # 13 C worse: speak up again
    assert e.advice.action == "set_vent"


def test_coaching_off_means_no_vent_advice_but_alarms_still_work():
    e = engine("brisket_low_slow")
    e.goto("cook", 5)
    e.act("coaching", {"on": False}, 6)
    ev, notes = feed(e, 10, 3000, 170)
    assert all(x["data"]["action"] == "none" for x in ev if x["kind"] == "advice")
    assert any(n.key in ("pit_high", "runaway") for n in notes)


def test_monitor_cook_only_his_alerts():
    e = engine("monitor")
    assert chef.steps_for(e.profile) == ["monitor", "done"] and e.target() is None
    e.act("set_alerts", {"alerts": [{"kind": "above", "probe": "p2", "temp": 63, "name": "Lamb ready"},
                                    {"kind": "below", "probe": "p1", "temp": 100}, {"kind": "time", "at": 900}]}, 0)
    ev, notes = feed(e, 10, 600, 180, 40)
    assert notes == [] and {x["kind"] for x in ev} <= {"advice"}
    _, notes = feed(e, 600, 1200, 180, 64)
    assert [n.title for n in notes] == ["Lamb ready", "Timer"]
    _, notes = feed(e, 1200, 1800, 95, 64)                       # once per crossing, no pit alarms, no advice
    assert [n.title for n in notes] == ["Pit below 100 °C"]
    _, notes = feed(e, 1800, 2400, 120, 50)
    _, notes = feed(e, 2400, 3000, 120, 64)
    assert [n.title for n in notes] == ["Lamb ready"]            # it cooled down and came back: tell him again
    assert e.advice.rule == "M.watch" and e.snapshot(3000)["forecast"]["done_at"] is None


def test_probes_can_be_swapped_mid_cook_without_losing_anything():
    e = engine("brisket_low_slow")
    e.goto("light", 0)
    e.goto("cook", 5)
    feed(e, 10, 3600, 125, 40)
    before = {k: copy.deepcopy(e.st[k]) for k in ("lit_at", "meat_on_at", "fuel_burned_kg", "bottom_mm", "history", "plan")}
    ev = e.act("probes", {"probes": probes(p1="meat", p2="grate")}, 3600)
    assert ev and ev[0]["kind"] == "probes"
    assert {k: e.st[k] for k in before} == before
    ev, notes = [], []
    for t in range(3610, 4300, 10):
        e.ingest([Reading("p1", 41.0, t), Reading("p2", 124.0 + (t // 10 % 3) * .2, t)])
        a, n = e.evaluate(t)
        notes += n
    s = e.snapshot(4300)
    assert s["pit"]["temp"] == pytest.approx(124, abs=1) and [p["role"] for p in s["probes"][:2]] == ["meat", "grate"]
    assert not [n for n in notes if n.key in ("pit_low", "runaway", "flameout", "lid_left_open")]
    assert e.tracks["p1"].raw.pts[0][0] < 3600                   # the history is still there
    with pytest.raises(ValueError):
        e.act("probes", {"probes": probes(p1="grate", p2="grate")}, 4300)
    with pytest.raises(ValueError):
        e.act("probes", {"probes": probes(p1="meat", p2="meat")}, 4300)


def test_joining_part_way():
    e = engine("brisket_low_slow")
    e.act("fuel_loaded", {"kind": "beads", "amount": {"beads_kg": 2.6, "lump_kg": 0}}, 0)
    e.begin_at({"at": "meat", "lit_ago_h": 3, "meat_ago_h": 2, "bottom_mm": 12, "top_pct": 25}, 0)
    assert e.st["step"] == "cook" and e.st["meat_on_at"] == -7200 and e.st["lit_at"] == -10800
    assert (e.st["bottom_mm"], e.st["top_pct"]) == (12, 25)
    assert e.fuel_left() == pytest.approx(2.0)                   # what's in there now, nothing deducted again
    feed(e, 10, 900, 125, 50)
    assert e.st["step"] == "cook" and e.snapshot(900)["forecast"]["remaining_h"] > 0
    lit = engine("brisket_low_slow")
    lit.begin_at({"at": "lit", "lit_ago_h": 0.5, "bottom_mm": 100, "top_pct": 100}, 0)
    assert lit.st["step"] == "stabilise"


def test_going_back_a_step_is_not_undone():
    e = engine("brisket_low_slow")
    e.goto("cook", 5)
    feed(e, 10, 600, 125, 92)
    assert e.st["step"] == "probe_tender"
    e.act("back", {}, 600)
    feed(e, 600, 2400, 125, 93)
    assert e.st["step"] == "cook" and "when you say" in e.snapshot(2400)["step"]["auto_hint"]
    e.act("goto", {"step": "light"}, 2400)
    feed(e, 2400, 2600, 125, 93)
    assert e.st["step"] == "light"
    e.act("next", {}, 2600)
    assert e.st["step"] == "stabilise" and e.st["stage_ready"] is False       # onwards works as before


def test_meat_probe_still_in_the_air_is_not_done_meat():
    e = engine("pork_loin")
    e.goto("cook", 5)
    _, notes = feed(e, 10, 900, 155, 150)                          # "meat is on", probe not pushed in yet
    assert e.st["step"] == "cook" and not [n for n in notes if n.key.startswith(("done", "overcook", "stage"))]
    _, notes = feed(e, 900, 1500, 155, 12)
    assert e.st["step"] == "cook" and e.snapshot(1500)["probes"][1]["temp"] == 12


def test_editing_the_running_cook():
    e = engine()
    e.goto("roast", 10)
    st = [dict(g) for g in chef.stages(e.profile)]
    st[0]["pit"] = 150
    e.edit_profile({"stages": chef.clean_stages(st)}, 20)
    assert e.target() == 150 and e.st["step"] == "roast"
    with pytest.raises(ValueError):
        e.edit_profile({"stages": chef.clean_stages([{"name": "Other", "type": "cook"}])}, 30)
    e.act("set_meat_target", {"temp": 75}, 40)                    # +10: the stage before it moves too
    assert e.meat_shift() == 10
    feed(e, 50, 400, 150, 60)
    assert e.st["step"] == "roast"
    feed(e, 400, 800, 150, 68)
    assert e.st["step"] == "heat"


# ------------------------------------------------------------------ cooks
LIB = [p for p in builtin_profiles() if p != "monitor"]
CRACKLING = ["pork_crackling_finish", "pork_crackling_start", "pork_belly", "pork_rack"]


def test_library_covers_the_brief():
    ids = set(builtin_profiles())
    assert {"brisket_low_slow", "brisket_hot_fast", "custom", "lamb_shoulder", "pork_ribs", "pork_shoulder", "steak_reverse_sear",
            "whole_chicken"} <= ids                              # the 0.3.0 ids are all still there
    assert {"pork_crackling_finish", "pork_crackling_start", "pork_shoulder_sliced", "pork_belly", "pork_loin", "pork_rack",
            "pork_tenderloin", "ham_glazed", "ham_fresh", "beef_roast", "steak_hot", "lamb_leg", "turkey", "salmon", "pizza", "high_heat", "monitor"} <= ids


@pytest.mark.parametrize("pid", LIB)
def test_every_cook_has_its_own_valid_steps(pid):
    p = load_profile(pid)
    if p.get("stages"):
        clean = chef.clean_stages(p["stages"])
        assert [g["id"] for g in clean] == [g["id"] for g in p["stages"]]
    for s in chef.steps_for(p):
        d = chef.step_info(s, p, {"target": p["pit"]["target"], "rest_left_min": 5})
        assert d["title"] and "{" not in d["instruction"], (s, d)
    if pid.startswith("brisket") or pid == "custom":
        return
    assert "brisket" not in json.dumps([chef.step_info(s, p, {}) for s in chef.steps_for(p) if s not in ("rest", "carve")]).lower()


@pytest.mark.parametrize("pid", LIB)
@pytest.mark.parametrize("seed", [1, 2, 3])
def test_every_cook_type_simulated_to_the_end(pid, seed):
    p = load_profile(pid)
    r = run(seed=seed, profile_id=pid, weight=p["default_weight_kg"], hours=20, finish=True, spritz=False, fuel_kg=chef.fuel_kg(p))
    assert not r.errors and r.finished_at, (r.final_step, r.steps_seen)
    assert r.sim.s.fuel_kg > 0.1, "ran out of charcoal"
    for g in chef.stages(p):
        assert g["id"] in r.steps_seen, (g["id"], list(r.steps_seen))
    if p["milestones"]["done"]:
        assert r.done_core >= p["milestones"]["done"][0] - 1
        lo = p["base_hours"] + p["hours_per_kg"][0] * p["default_weight_kg"]
        hi = p["base_hours"] + p["hours_per_kg"][2] * p["default_weight_kg"]
        h = (r.finished_at - r.meat_on_at) / 3600
        if pid != "steak_reverse_sear":
            assert 0.55 * lo <= h <= 1.5 * hi, (h, lo, hi)
    keys = [n["key"] for n in r.notifications if n["reason"] == "new"]
    assert not {"fuel", "flameout", "lid_left_open"} & set(keys), keys


@pytest.mark.parametrize("pid", CRACKLING)
@pytest.mark.parametrize("seed", [1, 2, 3, 4, 5])
def test_crackling_gets_real_heat_without_ruining_the_meat(pid, seed):
    p = load_profile(pid)
    r = run(seed=seed, profile_id=pid, weight=p["default_weight_kg"], hours=20, finish=True, spritz=False, fuel_kg=chef.fuel_kg(p))
    assert not r.errors and r.finished_at
    hot = sum(15 / 60 for t, pit, step in r.pit_true if step == "crackle" and pit >= 200)
    assert hot >= 12, f"only {hot:.0f} min over 200 C"
    assert r.done_core >= 63, r.done_core                        # safe
    if pid != "pork_belly":
        assert r.done_core <= 78, r.done_core                    # and not wrecked


def test_owner_made_cook_from_scratch(client):
    p = {"base": "custom", "name": "Sam's pork neck", "meat_kind": "pork", "pit": {"target": 140, "min": 120, "max": 160, "tolerance": 8},
         "milestones": {"done": [82, 86]}, "stages": [{"name": "Smoke", "until": {"meat": 60}}, {"name": "Glaze & go", "type": "hot", "pit": 190, "until": {"minutes": 20}},
                                                     {"name": "Check", "type": "check"}]}
    r = client.post("/api/profiles", json=p)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["group"] == "Your own" and [g["id"] for g in d["stages"]] == ["smoke", "glaze_go", "check"]
    d["stages"].append({"name": "Second check", "type": "check"})
    assert len(client.put(f"/api/profiles/{d['id']}", json=d).json()["stages"]) == 4
    for bad in ([], [{"name": "x", "type": "nope"}], [{"name": "x", "pit": 900}], [{"name": "x", "until": {"meat": 300}}]):
        assert client.put(f"/api/profiles/{d['id']}", json={**d, "stages": bad or [1]}).status_code == 400
    assert client.post("/api/cooks", json={"profile_id": d["id"], "source": "sim", "sim": {"speed": 1}}).status_code == 200
    s = client.get("/api/state").json()
    assert s["steps"][5:9] == ["smoke", "glaze_go", "check", "second_check"]


# ------------------------------------------------------------------ food safety
def test_safety_numbers_and_sources():
    c = safety.CLASSES
    assert (c["whole_cut"]["min_c"], c["whole_cut"]["rest_min"]) == (63, 3)
    assert c["poultry"]["min_c"] == c["processed"]["min_c"] == 75 and c["fish"]["min_c"] == 63
    assert c["ham_raw"]["min_c"] == 71 and c["ham_cooked"]["min_c"] == 60
    for v in c.values():
        assert v["sources"] and all(".au/" in safety.SOURCES[s]["url"] for s in v["sources"])
    for pid in LIB:                                              # only beef and lamb to preference may start below it
        p = load_profile(pid)
        d = p["milestones"]["done"]
        if d and safety.class_for(p) not in (None, "steak"):
            assert safety.warning(p, d[0], p["rest_min"][0]) is None, pid
        if p["group"] in ("Pork", "Poultry", "Fish"):
            assert safety.class_for(p) not in (None, "steak"), pid
    assert "Your call" in safety.warning(load_profile("whole_chicken"), 70)


# ------------------------------------------------------------------ charcoal
def test_fuel_units_suggestion_and_learning():
    a = fuel.parse({"beads": 100}, 26)
    assert a["beads_kg"] == 2.6 and fuel.lump_eq(a) == pytest.approx(2.0)
    s = fuel.suggest(4.0, "beads", 26, {"lump_kg": 1.0, "beads_kg": 0})
    assert s["total_beads"] == 200 and s["new_beads"] == 150 and s["estimate"]
    mix = fuel.suggest(4.0, "mix", 25, None)["total"]
    assert mix["lump_kg"] == 2 and mix["beads_kg"] == pytest.approx(2.6)
    h = []
    for i in range(3):
        h, rec = fuel.record(h, i, i, 5.0, 0.5, 2.5, 2.0)         # used 3.0, expected 2.0
    assert rec["factor"] == 1.5 and fuel.factor(h) == (1.5, 3) and fuel.factor(h[:1])[0] == 1.25
    assert fuel.factor([]) == (1.0, 0) and fuel.record([], 1, 1, 5, 0, 4.9, 0.1)[1]["factor"] is None
    with pytest.raises(ValueError):
        fuel.parse({"beads": -4}, 25)


def test_fuel_through_the_api(client):
    client.put("/api/settings", json={"fuel": {"bead_g": 26, "kind": "beads", "bead_weighed": True}})
    first = client.post("/api/plan", json={"profile_id": "pork_crackling_finish"}).json()["fuel"]
    assert first["kind"] == "beads" and first["total_beads"] > 100 and first["leftover_text"] == ""
    r = client.post("/api/cooks", json={"profile_id": "pork_crackling_finish", "source": "manual", "fuel": {"kind": "beads", "beads": 200}})
    assert r.status_code == 200, r.text
    cid = r.json()["id"]
    s = client.get("/api/state").json()
    assert s["fuel"]["loaded_kg"] == pytest.approx(4.0) and "200 heat beads" in s["fuel"]["left_text"] and s["fuel"]["estimate"]
    client.post("/api/action", json={"kind": "next"})
    client.post("/api/action", json={"kind": "add_fuel", "data": {"beads": 50}})
    s = client.get("/api/state").json()
    assert s["fuel"]["added_kg"] == pytest.approx(1.0)
    assert client.post(f"/api/cooks/{cid}/leftover", json={"beads": 50}).status_code == 409       # still cooking
    client.app.state.mgr.engine.st["fuel_burned_kg"] = 1.7
    client.post("/api/action", json={"kind": "finish"})
    assert client.get("/api/fuel").json()["stock"]["measured"] is False      # my estimate until he weighs it
    assert client.post(f"/api/cooks/{cid}/leftover", json={"beads": 900}).status_code == 400
    rec = client.post(f"/api/cooks/{cid}/leftover", json={"beads": 100}).json()
    assert rec["used_kg"] == pytest.approx(3.0) and rec["model_kg"] == pytest.approx(2.0) and rec["factor"] == 1.5
    info = client.get("/api/fuel").json()
    assert info["stock"]["measured"] and info["factor"] == 1.25 and "100 heat beads" in info["stock_text"]
    nxt = client.post("/api/plan", json={"profile_id": "pork_crackling_finish"}).json()["fuel"]
    assert nxt["total_beads"] > first["total_beads"] and nxt["new_beads"] == pytest.approx(nxt["total_beads"] - 100, abs=2)
    assert client.get(f"/api/cooks/{cid}").json()["summary"]["fuel"]["leftover"]["used_kg"] == pytest.approx(3.0)


# ------------------------------------------------------------------ API: graph series, mid-cook edits survive a restart, repeats
def test_series_keeps_spikes_and_gaps():
    from bbq.app import thin_series
    rows = [{"ts": float(t), "probe": "p1", "temp_c": 125.0} for t in range(0, 6000, 10)]
    rows[300]["temp_c"] = 187.0
    rows += [{"ts": 7000.0 + t, "probe": "p1", "temp_c": 120.0} for t in range(0, 600, 10)] + [{"ts": 5.0 + t, "probe": "p2", "temp_c": 4.0} for t in range(0, 60, 7)]
    s = thin_series(rows, 100)
    assert len(s["p1"]["t"]) < 130 and max(v for v in s["p1"]["v"] if v) == 187.0 and None in s["p1"]["v"]
    assert s["p2"]["v"][0] == 4.0 and s["p1"]["t"] == sorted(s["p1"]["t"])


def test_changes_survive_a_restart(app_factory):
    from fastapi.testclient import TestClient
    act = lambda c, k, d=None: c.post("/api/action", json={"kind": k, "data": d or {}})
    with TestClient(app_factory()) as c:
        r = c.post("/api/cooks", json={"profile_id": "pork_belly", "source": "manual", "start": {"at": "meat", "meat_ago_h": 1, "bottom_mm": 10, "top_pct": 20}})
        assert r.status_code == 200, r.text
        assert act(c, "probes", {"probes": probes(p1="meat", p2="grate")}).status_code == 200
        assert act(c, "edit_cook", {"stages": [{"id": "roast", "name": "Slow roast", "pit": 135, "until": {"meat": 70}}, {"id": "check", "name": "Done?", "type": "check"}]}).status_code == 200
        assert act(c, "set_times", {"eat_by": 2_000_000_000}).status_code == 200
        act(c, "set_meat_target", {"temp": 85})
        act(c, "set_alerts", {"alerts": [{"kind": "above", "probe": "p1", "temp": 60}]})
        a = c.get("/api/state").json()
    with TestClient(app_factory()) as c:
        b = c.get("/api/state").json()
        for k in ("steps", "vents", "alerts", "meat_targets", "stages"):
            assert a[k] == b[k], k
        assert [p["role"] for p in b["probes"]] == ["meat", "grate", "unused", "unused"] and b["pit"]["target"] == 135
        assert b["cook"]["eat_by"] == 2_000_000_000 and b["step"]["id"] == "roast" and b["vents"]["top_pct"] == 20
        assert [p["role"] for p in c.get("/api/settings").json()["probes"]][:2] == ["meat", "grate"]      # remembered for next time
        c.post("/api/action", json={"kind": "abort"})


@pytest.mark.parametrize("minutes,expected", [(0, 1), (3, 4)])
def test_vent_alert_repeats_only_when_asked(client, minutes, expected):
    m = client.app.state.mgr
    client.put("/api/settings", json={"notify": {"webhook_url": "http://127.0.0.1:9/x", "repeat_min": minutes, "repeat_max": 3}})
    client.post("/api/cooks", json={"profile_id": "brisket_low_slow", "source": "manual"})
    sent = []
    m._send = lambda title, msg, data, **kw: sent.append(kw["tag"])
    e = m.engine
    t0 = time.time()
    e.goto("cook", t0)
    from bbq.coach import Advice
    e.advice = Advice("R4.surge", "set_vent", "Close both vents now", "", "urgent", "both", to_bottom=5, to_top=10, direction="close")
    for k in range(0, 3600, 30):
        m._maybe_notify_advice(t0 + k)
    assert sent.count("advice") == expected


# ------------------------------------------------------------------ upgrade from 0.3.0
def test_active_0_3_0_cook_and_settings_survive_the_upgrade(app_factory, tmp_path):
    """A database written by the real 0.3.0 code (fixture), with a cook in progress."""
    from fastapi.testclient import TestClient
    data = tmp_path / "data"
    data.mkdir()
    con = sqlite3.connect(data / "bbq.db")
    con.executescript((Path(__file__).parent / "fixtures" / "v030_active.sql").read_text())
    con.close()
    old = json.loads((Path(__file__).parent / "fixtures" / "v030_state.json").read_text())
    with TestClient(app_factory()) as c:
        s = c.get("/api/state").json()
        assert s["active"] and s["cook"]["id"] == old["cook"]["id"] and s["step"]["id"] == old["step"]["id"] == "cook"
        assert s["steps"] == old["steps"] and s["vents"]["bottom_mm"] == old["vents"]["bottom_mm"]
        assert s["times"] == old["times"] and s["pit"]["target"] == old["pit"]["target"] == 131.0
        assert s["fuel"]["loaded_kg"] == old["fuel"]["loaded_kg"] and s["fuel"]["left_kg"] == pytest.approx(old["fuel"]["left_kg"], abs=0.15)
        assert [(p["probe"], p["role"], p["name"]) for p in s["probes"]] == [(p["probe"], p["role"], p["name"]) for p in old["probes"]]
        st = c.get("/api/settings").json()
        assert st["kk_size"] == "21" and st["probes"][1]["name"] == "Flat" and st["ha"]["mapping"][0]["entity_id"] == "sensor.inkbird_bbq_temperature_probe_1"
        assert st["notify"]["repeat_min"] == 0 and st["fuel"]["bead_g"] == 25
        assert c.get("/api/profiles/pork_ribs").json()["pit"]["target"] == 130       # his edited profile
        n = len(c.get("/api/cooks").json())
        assert n == 2
        assert c.post("/api/action", json={"kind": "vents", "data": {"top_pct": 35}}).status_code == 200
        c.post("/api/action", json={"kind": "goto", "data": {"step": "probe_tender"}})
        assert c.get("/api/state").json()["step"]["id"] == "probe_tender"
        c.post("/api/action", json={"kind": "finish"})
