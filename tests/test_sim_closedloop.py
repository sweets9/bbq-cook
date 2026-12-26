"""Closed-loop acceptance: engine vs thermal simulator with a scripted owner.

Acceptance criteria (brief, testing item 2), and how they're measured here:
* From light-up the pit reaches and holds target +-8 C for the rest of a
  12 h brisket cook. Measured on the simulator's TRUE pit temperature, after
  the chef reaches "hold", excluding disturbance windows the owner causes on
  purpose (lid opened for meat-on +45 min, wrap/spritz/tender checks +20-30
  min, fuel faults). Required: >= 97 % of samples in band in every seed,
  and never more than 12 C off target outside those windows.
* Fewer than N advised vent moves. N = 20 for a 12 h cook. Justification:
  the 12 min settle time would allow ~60; experienced kamado cooks report a
  handful of adjustments after the fire is stable; over 30 random eggs the
  coach used 4-10 (incl. the 2 approach moves), so 20 is ~2x the worst case
  while still catching a twitchy coach.
* Zero advice that overshoots: the pit never exceeds target + 10 C within
  60 min after any "open" advice.
* Recovers from lid-open, fuel-low and probe dropouts without false alarms,
  and an owner ignoring the advice causes no crash and no alert spam.
"""
from collections import Counter

import pytest

from bbq.closedloop import Fault, hold_stats, in_disturbance, load_profile, run

EVENT_KEYS = ("stall:", "wrap", "tender_check", "tender_recheck", "done:", "overcook:", "ready_for_meat", "rest_done",
              "time_to_start")
N_MAX_MOVES = 20
SEEDS = list(range(1, 31))


def condition_alarms(res):
    return [n for n in res.notifications if not n["key"].startswith(EVENT_KEYS)]


def max_dev_outside_disturbance(res, target):
    pts = [p for p in res.pit_true if res.stabilised_at and p[0] >= res.stabilised_at
           and not in_disturbance(res, p[0]) and p[2] not in ("rest", "carve", "done")]
    return max(abs(p[1] - target) for p in pts)


@pytest.fixture(scope="module")
def brisket_runs():
    return {s: run(seed=s, profile_id="brisket_low_slow", hours=12) for s in SEEDS}


@pytest.mark.parametrize("seed", SEEDS)
def test_brisket_12h_holds_target(brisket_runs, seed):
    r = brisket_runs[seed]
    tgt = load_profile("brisket_low_slow")["pit"]["target"]
    assert not r.errors
    hs = hold_stats(r, tgt, band=8.0)
    assert hs["stabilised"] and hs["stabilised_h"] < 2.0, hs
    assert hs["frac_in"] >= 0.97, hs
    assert max_dev_outside_disturbance(r, tgt) <= 12.0
    assert len(r.advised_moves) < N_MAX_MOVES, Counter(m["rule"] for m in r.advised_moves)
    assert r.max_overshoot_after_open <= 10.0
    # no false alarms on a clean cook: only milestone events
    assert condition_alarms(r) == [], condition_alarms(r)
    assert r.final_step in ("cook", "probe_tender")


def test_brisket_aggregate(brisket_runs):
    """Fleet view for the report: worst cases across all seeds."""
    tgt = 125
    moves = [len(r.advised_moves) for r in brisket_runs.values()]
    fr = [hold_stats(r, tgt)["frac_in"] for r in brisket_runs.values()]
    assert max(moves) < N_MAX_MOVES and min(fr) >= 0.97
    assert sum(fr) / len(fr) >= 0.99


@pytest.mark.parametrize("seed", [1, 2, 3, 4, 5, 6])
def test_lid_open_recovery_no_false_alarms(seed):
    r = run(seed=seed, hours=10, faults=[Fault(4, "lid_open", 300), Fault(6.5, "lid_open", 60), Fault(8, "lid_open", 240)])
    assert not r.errors
    hs = hold_stats(r, 125)
    assert hs["frac_in"] >= 0.97
    assert condition_alarms(r) == []
    # the coach must not have moved a vent because of the lid
    lid_moves = [m for m in r.advised_moves
                 if any(abs(m["t"] - (r.pit_true[0][0] + h * 3600)) < 8 * 60 for h in (4, 6.5, 8))]
    assert lid_moves == [], lid_moves


@pytest.mark.parametrize("seed", [1, 2, 3, 4, 5, 6])
def test_fuel_low_detected_and_recovered(seed):
    r = run(seed=seed, hours=12, faults=[Fault(5, "fuel_low", 0.3)])
    assert not r.errors
    keys = Counter(n["key"] for n in r.notifications if n["reason"] in ("new", "escalated"))
    # it is a real problem, so it must alert...
    assert keys["fuel"] >= 1 or keys["flameout"] >= 1 or keys["pit_low"] >= 1
    # ...but never spam, and never spuriously claim a probe fault or a runaway
    assert all(v <= 2 for v in keys.values()), keys
    assert not any(k.startswith(("touching", "pit_mismatch", "pit_stuck", "lost")) for k in keys)
    assert keys["runaway"] == 0 and keys["pit_high"] == 0
    # owner added lump when told to and the pit came back into band for the last hours
    assert any(e["kind"] == "fuel" for e in r.events)
    tail = [p for p in r.pit_true if p[0] > r.pit_true[-1][0] - 2.5 * 3600 and not in_disturbance(r, p[0])]
    assert sum(1 for p in tail if abs(p[1] - 125) <= 8) / len(tail) >= 0.9


@pytest.mark.parametrize("seed", [1, 2, 3, 4])
def test_probe_dropout_and_wifi_loss(seed):
    r = run(seed=seed, hours=10, faults=[Fault(3, "wifi_drop", 120), Fault(5, "wifi_drop", 900),
                                         Fault(8, "unplug_grate", 90)])
    assert not r.errors
    notes = [(n["key"], n["reason"]) for n in r.notifications]
    keys = Counter(k for k, why in notes if why in ("new", "escalated"))
    # the 15 min Wi-Fi loss is reported (lost probe), once per probe, and recovers
    assert keys["lost:p1"] >= 1 and ("lost:p1", "recovered") in notes
    assert keys["lost:p1"] <= 2 and keys["lost:p2"] <= 1
    # 2 min Wi-Fi blip and 90 s unplug are below the 3 min threshold: no extra alarms
    assert sum(1 for k, why in notes if k == "lost:p1" and why == "new") == 1
    # no pit high/low false alarms from missing data, pit still held
    assert keys["pit_low"] == 0 and keys["pit_high"] == 0
    assert hold_stats(r, 125)["frac_in"] >= 0.97
    # while the pit was missing the coach said "check the probe" instead of advising vents
    assert any(e["kind"] == "advice" and e["data"]["rule"] == "R1.no_pit" for e in r.events)


@pytest.mark.parametrize("seed", [1, 2, 3, 4, 5])
@pytest.mark.parametrize("mode", ["ignore", "random"])
def test_owner_ignoring_advice_no_crash_no_spam(seed, mode):
    r = run(seed=seed, hours=12, mode=mode)
    assert not r.errors
    news = Counter(n["key"] for n in r.notifications if n["reason"] in ("new", "escalated", "snooze_expired"))
    assert all(v <= 3 for v in news.values()), news
    assert len(r.notifications) <= 30, len(r.notifications)


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_runaway_fault_detected(seed):
    r = run(seed=seed, hours=8, faults=[Fault(4, "runaway", 0.2)])
    assert not r.errors
    keys = Counter(n["key"] for n in r.notifications if n["reason"] in ("new", "escalated"))
    assert keys["runaway"] >= 1 or keys["pit_high"] >= 1
    assert any(m["rule"].startswith("R4") or m["direction"] == "close" for m in r.advised_moves
               if m["t"] > r.pit_true[0][0] + 4 * 3600)


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_exhaust_and_two_meat_probes_no_false_alarms(seed):
    r = run(seed=seed, hours=12, exhaust=True, two_meat=True)
    assert not r.errors
    assert condition_alarms(r) == []
    assert hold_stats(r, 125)["frac_in"] >= 0.97
    assert {"stall:p2", "stall:p3"} <= {n["key"] for n in r.notifications}


def test_touching_probe_detected():
    r = run(seed=2, hours=6, faults=[Fault(4, "touching")])
    keys = {n["key"] for n in r.notifications}
    assert "touching:p2" in keys


@pytest.mark.parametrize("pid", ["brisket_hot_fast", "pork_shoulder", "pork_ribs", "whole_chicken",
                                 "lamb_shoulder"])
@pytest.mark.parametrize("seed", [1, 2, 3])
def test_other_profiles_finish(pid, seed):
    p = load_profile(pid)
    r = run(seed=seed, profile_id=pid, weight=p["default_weight_kg"], hours=12, finish=True)
    assert not r.errors
    assert r.finished_at is not None, r.final_step
    hs = hold_stats(r, p["pit"]["target"], band=p["pit"]["tolerance"])
    assert hs["frac_in"] >= 0.95, hs
    assert len(r.advised_moves) < N_MAX_MOVES
    lo, typ, hi_ = (p["hours_per_kg"][i] * p["default_weight_kg"] + p.get("base_hours", 0) for i in range(3))
    cook_h = (r.finished_at - r.meat_on_at) / 3600
    assert 0.6 * lo <= cook_h <= 1.4 * hi_, (cook_h, lo, hi_)


def test_simulated_brisket_timing_is_plausible():
    """The thermal model should give a 5 kg brisket a 10-14 h cook with a multi-hour stall."""
    r = run(seed=7, hours=16, finish=True)
    assert r.finished_at is not None
    cook_h = (r.finished_at - r.meat_on_at) / 3600
    assert 9.0 <= cook_h <= 14.5, cook_h
    sd = r.engine.stalls["p2"]
    assert sd.started_ts is not None and sd.ended_ts is not None
    assert (sd.ended_ts - sd.started_ts) / 3600 >= 1.0
