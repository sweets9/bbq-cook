"""Advice adapts to the kind of charcoal, the size of the pieces, how much is left and how far through the
burn it is; and what the pit does outranks the estimate. Numbers marked "today" are from the 25 Dec 2026 cook."""
import pytest

from bbq import fire
from bbq.closedloop import hold_stats, load_profile, run
from bbq.coach import CoachInput, CoachState, decide, opening
from bbq.engine import CookEngine
from bbq.models import Reading

PROBES = [{"probe": "p1", "role": "grate", "name": "Pit"}, {"probe": "p2", "role": "meat", "name": "Meat"},
          {"probe": "p3", "role": "unused", "name": ""}, {"probe": "p4", "role": "unused", "name": ""}]


def clock(hm):
    h, m = map(int, hm.split(":"))
    return h * 3600 + m * 60


def cook(target=135, kg=2.7, sure=False, size=None, kind="lump", start="09:50", vents=(100, 100)):
    prof = load_profile("custom")
    prof["pit"]["target"] = target
    t = clock(start)
    e = CookEngine({"profile": prof, "weight_kg": 2.5, "eat_by": t + 9 * 3600, "created_at": t, "settings": {}, "probes": PROBES})
    e.act("fuel_loaded", {"kind": kind, "amount": {"lump_kg": kg, "beads_kg": 0}, "sure": sure, "size": size}, t)
    e.begin_at({"at": "meat", "lit_ago_h": 1, "bottom_mm": vents[0], "top_pct": vents[1]}, t)
    return e


def trace(e, points, meat=60.0, step=10):
    """Feed the pit along (time, temp) points; returns [(clock time, advice)] changes and alarm keys."""
    pts = [(clock(a), v) for a, v in points]
    out, keys, t = [], [], pts[0][0]
    while t <= pts[-1][0]:
        i = max(k for k, p in enumerate(pts) if p[0] <= t)
        a, b = pts[i], pts[min(i + 1, len(pts) - 1)]
        v = a[1] if a[0] == b[0] else a[1] + (b[1] - a[1]) * (t - a[0]) / (b[0] - a[0])
        e.ingest([Reading("p1", v + (t // step % 3) * 0.1, t), Reading("p2", meat, t)])
        _, notes = e.evaluate(t)
        keys += [n.key for n in notes]
        if not out or out[-1][1].key != e.advice.key:
            out.append((t, e.advice))
        t += step
    return out, keys


# ------------------------------------------------------------------ today
def test_today_no_runaway_warning_while_the_pit_is_falling():
    """10:36: falling 5 °C per 5 min at 4 mm / 5 %, and 0.3.0 still said "Pit running away, bottom to 2 mm"."""
    e = cook(target=120, vents=(4, 5), start="10:24")
    log, keys = trace(e, [("10:24", 155), ("10:27", 156), ("10:31", 150), ("10:44", 134)])
    late = [a for t, a in log if t >= clock("10:31")]
    assert not any(a.rule.startswith("R4") or a.direction == "close" for a in late), [a.to_dict() for a in late]


@pytest.mark.parametrize("target", [125, 135, 150])
@pytest.mark.parametrize("kg", [2.7, 1.0])
def test_today_slow_fade_leads_to_add_fuel_not_ever_wider_vents(target, kg):
    """20 mm / 20 %: 134 °C at 10:44, 127 at 10:52, 112 at 11:36, 95 at 12:01. The app thought 2.7 kg were left."""
    e = cook(target=target, kg=kg, start="10:00", vents=(20, 20))
    log, keys = trace(e, [("10:00", 140), ("10:44", 134), ("10:52", 127), ("11:36", 112), ("12:01", 95)])
    fuel = [(t, a) for t, a in log if a.action == "add_fuel"]
    # for 150 °C, 20 mm / 20 % really was too little air, so opening up comes first
    assert fuel and fuel[0][0] <= clock("12:00" if target == 150 else "11:36"), [(t / 3600, a.message) for t, a in log]
    a = fuel[0][1]
    assert "Add about" in a.message and ("go by what you see" in a.reason) == (kg == 2.7)
    assert "fuel" in keys
    # it may suggest one or two sensible steps up first, but never wide open on a dying fire
    for _, x in log:
        if x.direction == "open":
            b = x.to_bottom if x.vent == "both" else x.to_value if x.vent == "bottom" else 20
            t = x.to_top if x.vent == "both" else x.to_value if x.vent == "top" else 20
            assert opening(b, t) <= 2.6 * opening(20, 20), x.to_dict()
    f = e.snapshot(clock("12:01"))["fuel"]
    assert f["fire"]["stage"] == "fading" and f["fire"]["observed"] < 0.9 and f["add_text"] and f["estimate"]


def test_today_relight_with_firelighters():
    """12:24-12:27: the probe went 29 -> 112 °C on open flame, then 93."""
    pts = [("12:20", 40), ("12:24", 29), ("12:27", 118), ("12:28", 93), ("12:31", 95), ("12:45", 100)]
    e = cook(start="12:20", target=125, vents=(50, 60))
    trace(e, pts[:2])
    e.act("relight", {}, clock("12:24"))
    log, keys = trace(e, pts[1:])
    during = [a for t, a in log if t < clock("12:31")]
    assert {a.rule for a in during} == {"R2.relight"} and "Ignore the pit number" in during[0].message
    assert not {"runaway", "pit_high", "pit_low", "lid_left_open", "flameout"} & set(keys)
    assert log[-1][1].rule != "R2.relight"                               # back to the real temperature after that
    # and if he doesn't tell the app, flame on a cold probe is still not a runaway
    e = cook(start="12:20", target=125, vents=(50, 60))
    log, keys = trace(e, pts)
    assert "runaway" not in keys and not any(a.rule == "R4.surge" for _, a in log)


def test_today_hot_leftovers_with_open_vents_are_still_caught():
    """09:58-10:18: 55 to 139 °C on leftovers, still speeding up. Little fuel by the estimate, but it is climbing."""
    e = cook(kg=0.6, sure=True, size="chunky", start="09:58", target=125)
    log, keys = trace(e, [("09:58", 55), ("10:05", 72), ("10:12", 100), ("10:18", 139), ("10:20", 150)])
    closing = [(t, a) for t, a in log if a.direction == "close"]
    assert closing and closing[0][0] <= clock("10:16"), [(t / 3600, a.message) for t, a in log]


# ------------------------------------------------------------------ the scale itself
def inp(**kw):
    d = dict(now=1e5, phase="cook", target=125.0, pit=116.0, pit_now=116.0, pit_age_s=5.0, rate5=1.2, rate10=1.2, rate15=1.0,
             rate_fast=1.4, bottom_mm=40.0, top_pct=60.0, last_move_ts=1e5 - 3600, start_bottom_mm=15.0, start_top_pct=30.0)
    return CoachInput(**{**d, **kw})


def test_same_opening_is_riskier_on_fresh_small_lump_than_on_chunky_leftovers():
    fresh, old = fire.lively("lump", "small", 1.0), fire.lively("lump", "chunky", 0.0)
    assert fresh > fire.lively("lump", "mixed", 1.0) > fire.lively("beads", None, 1.0) > old
    assert fire.lively("lump", "small", 0.0) < 1.0 < fresh                # small pieces burn off first
    a, b = decide(inp(risk=fresh), CoachState()), decide(inp(risk=old), CoachState())
    assert a.rule == "R4.surge" and a.direction == "close"
    assert b.rule != "R4.surge"
    # but once it is climbing hard past the target, no estimate talks it out of that
    c = decide(inp(pit=135, pit_now=138, rate_fast=2.0, rate5=2, rate10=2, rate15=2, risk=old, fire_low=True), CoachState())
    assert c.severity == "urgent" and c.vent == "both"


def test_low_fuel_says_add_fuel_instead_of_wider_vents():
    k = dict(pit=112, pit_now=112, rate5=-0.02, rate10=0.0, rate15=0.0, rate_fast=0.0, bottom_mm=20, top_pct=40)
    assert decide(inp(**k), CoachState()).direction == "open"
    low = decide(inp(**k, fire_low=True, add_text="about 40 heat beads (1.0 kg)"), CoachState())
    assert low.action == "add_fuel" and "40 heat beads" in low.message


def test_observed_beats_estimate_and_a_guess_counts_less():
    kw = dict(kind="lump", size="mixed", fresh_share=0.0, target=125, ambient=20, size_factor=1, now=5000, relit_at=None)
    strong = fire.assess(**kw, left_kg=0.1, sure=True, observed={"v": 1.05, "ts": 4000, "fading": False})
    assert strong.vigour == 1.05 and not strong.low                       # "nearly out", yet it holds: believe the pit
    weak = fire.assess(**kw, left_kg=4.0, sure=True, observed={"v": 0.6, "ts": 4900, "fading": True})
    assert weak.vigour == 0.6 and weak.low and weak.stage == "fading"
    guess, told = (fire.assess(**kw, left_kg=0.2, sure=s, observed=None) for s in (False, True))
    assert guess.vigour > told.vigour and not guess.low and told.low
    old = fire.assess(**kw, left_kg=4.0, sure=True, observed={"v": 0.6, "ts": 4900 - 6000, "fading": True})
    assert old.observed is None                                           # an old observation expires


def test_top_up_relight_and_his_correction_change_the_state():
    e = cook(kg=2.0, start="10:00", vents=(20, 20))
    trace(e, [("10:00", 140), ("10:44", 134), ("10:52", 127), ("11:36", 112)])
    assert e.fire(clock("11:36")).fading
    t = clock("11:37")
    e.act("add_fuel", {"amount": {"lump_kg": 1.0, "beads_kg": 0}, "size": "small"}, t)
    f = e.fire(t)
    assert not f.fading and f.observed is None and e.fresh_share() > 0.2
    ev = e.act("fuel_left", {"fraction": 0.25, "size": "chunky"}, t)       # "looks like a quarter, big bits"
    assert ev[0]["kind"] == "fuel_left" and e.fuel_left() == pytest.approx(0.75, abs=0.02)
    assert e.st["fuel_sure"] and e.fresh_share() == 0 and e.st["fuel_loaded_kg"] == 2.0      # what he loaded isn't rewritten
    e.act("fuel_left", {"amount": {"lump_kg": 1.5, "beads_kg": 0}}, t)
    assert e.fuel_left() == pytest.approx(1.5, abs=0.02)
    e.act("relight", {}, t)
    assert e.fire(t).stage == "relit" and e.fire(t + 600).stage != "relit"
    with pytest.raises(ValueError):
        e.act("fuel_left", {"amount": {"lump_kg": 80, "beads_kg": 0}}, t)


def test_state_survives_a_restart():
    e = cook(start="10:00", vents=(20, 20))
    trace(e, [("10:00", 140), ("10:44", 134), ("10:52", 127), ("11:36", 112)])
    e2 = CookEngine(e.cook, state=e.to_state())
    assert e2.fire(clock("11:36")) == e.fire(clock("11:36"))


# ------------------------------------------------------------------ simulated burns of each kind
KINDS = {"fresh small lump": ("lump", "small", False, 5.0), "mixed lump": ("lump", "mixed", False, 5.0),
         "chunky lump": ("lump", "chunky", False, 5.0), "heat beads": ("beads", None, False, 5.0),
         "chunky leftovers": ("lump", "chunky", True, 2.0)}


@pytest.mark.parametrize("name", list(KINDS))
@pytest.mark.parametrize("seed", [1, 2, 3, 4, 5, 6])
def test_each_fuel_holds_the_target_in_simulation(name, seed):
    kind, size, left, kg = KINDS[name]
    r = run(seed=seed, hours=8, fuel=(kind, size, left), fuel_kg=kg)
    assert not r.errors and hold_stats(r, 125)["frac_in"] >= 0.9, hold_stats(r, 125)
    t0 = r.pit_true[0][0]
    assert max(p[1] for p in r.pit_true if p[0] < t0 + 7200) <= 160       # small lump swings most
    assert len(r.advised_moves) < 20


@pytest.mark.parametrize("seed", [1, 2, 3, 4, 5, 6])
def test_dying_leftovers_get_fuel_in_time_in_simulation(seed):
    r = run(seed=seed, hours=9, fuel=("lump", "chunky", True), fuel_kg=1.3)
    assert not r.errors
    added = [e for e in r.events if e["kind"] == "fuel"]
    assert added, "never asked for charcoal"
    t = added[0]["ts"]
    pit = next(p[1] for p in r.pit_true if p[0] >= t)
    assert pit > 95, f"asked only at {pit:.0f} °C"
    moves = [m for m in r.advised_moves if m["direction"] == "open" and m["t"] < t]
    assert len(moves) <= 4, moves


def test_what_is_left_and_relight_through_the_api(client):
    r = client.post("/api/cooks", json={"profile_id": "pork_loin", "source": "manual", "fuel": {"kind": "lump", "lump_kg": 3, "size": "small", "sure": True}})
    assert r.status_code == 200, r.text
    act = lambda k, d=None: client.post("/api/action", json={"kind": k, "data": d or {}})
    act("next")
    f = client.get("/api/state").json()["fuel"]
    assert f["fire"]["stage"] == "fresh" and f["sure"] and f["size"] == "small" and "take off" in f["fire"]["words"]
    assert act("fuel_left", {"fraction": 0.05}).status_code == 200
    f = client.get("/api/state").json()["fuel"]
    assert f["left_kg"] == pytest.approx(0.15, abs=0.02) and f["fire"]["low"] and f["add_text"]
    assert act("fuel_left", {"lump_kg": 1.2, "size": "chunky"}).status_code == 200
    f = client.get("/api/state").json()["fuel"]
    assert f["left_kg"] == pytest.approx(1.2, abs=0.02) and f["size"] == "chunky"
    act("relight")
    assert client.get("/api/state").json()["fuel"]["fire"]["stage"] == "relit"
    assert act("fuel_left", {"fraction": "lots"}).status_code == 400
