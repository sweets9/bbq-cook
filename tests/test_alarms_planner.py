"""Alarm de-duplication / escalation / snooze, and planner maths."""
import json
import math
from pathlib import Path

import pytest

from bbq.alarms import AlarmManager, Cond
from bbq.planner import cook_hours, forecast, make_plan

PROFILES = Path(__file__).parent.parent / "bbq_cook" / "bbq" / "profiles"


def prof(pid):
    return json.loads((PROFILES / f"{pid}.json").read_text())


# ------------------------------------------------------------------ alarms
def hi(level=1):
    return Cond("pit_high", level, "Pit too hot", "msg", "urgent" if level > 1 else "warn")


def run(mgr, timeline):
    """timeline: list of (t, [conds]) -> all notifications."""
    out = []
    for t, conds in timeline:
        out += mgr.update(t, conds)
    return out


def test_condition_alerts_once_while_active():
    m = AlarmManager()
    notes = run(m, [(t, [hi()]) for t in range(0, 3600, 15)])
    assert [n.reason for n in notes] == ["new"]


def test_escalation_alerts_again_then_recovery_once():
    m = AlarmManager(clear_hold_s=120)
    tl = [(t, [hi(1)]) for t in range(0, 600, 15)] + [(t, [hi(2)]) for t in range(600, 900, 15)] + \
         [(t, [hi(1)]) for t in range(900, 1200, 15)] + [(t, []) for t in range(1200, 2000, 15)]
    notes = run(m, tl)
    assert [n.reason for n in notes] == ["new", "escalated", "recovered"]


def test_flapping_condition_does_not_spam():
    m = AlarmManager(clear_hold_s=120, rearm_s=1800)
    tl = []
    for k in range(20):                   # on 1 min, off 1 min, for 40 min
        base = k * 120
        tl += [(base + s, [hi()]) for s in range(0, 60, 15)] + [(base + 60 + s, []) for s in range(0, 60, 15)]
    notes = run(m, tl)
    assert len(notes) == 1                # clear-hold hysteresis keeps it one alarm


def test_rearm_window_after_recovery():
    m = AlarmManager(clear_hold_s=60, rearm_s=1800)
    tl = [(t, [hi()]) for t in range(0, 300, 15)] + [(t, []) for t in range(300, 600, 15)] + \
         [(t, [hi()]) for t in range(600, 900, 15)] + [(t, []) for t in range(900, 1200, 15)] + \
         [(t, [hi()]) for t in range(4000, 4100, 15)]
    notes = [n.reason for n in run(m, tl)]
    # new, recovered, (comes back within 30 min: silent), recovered, (after 30 min: new again)
    assert notes == ["new", "recovered", "recovered", "new"]


def test_snooze_suppresses_then_reminds_once():
    m = AlarmManager()
    assert [n.reason for n in m.update(0, [hi()])] == ["new"]
    m.snooze("pit_high", 0, 10)
    notes = run(m, [(t, [hi()]) for t in range(15, 1200, 15)])
    assert [n.reason for n in notes] == ["snooze_expired"]
    assert notes[0].ts >= 600


def test_snooze_overridden_by_escalation():
    m = AlarmManager()
    m.update(0, [hi(1)])
    m.snooze("pit_high", 0, 30)
    notes = m.update(60, [hi(2)])
    assert [n.reason for n in notes] == ["escalated"]


def test_ack_removes_from_banner_but_keeps_active():
    m = AlarmManager()
    m.update(0, [hi()])
    assert len(m.banner(0)) == 1
    m.ack("pit_high")
    assert m.banner(10) == []
    assert len(m.all_active()) == 1
    assert m.update(30, [hi()]) == []      # still no repeat after ack


def test_events_fire_once():
    m = AlarmManager()
    assert m.fire_event(0, "wrap", "Wrap now?", "msg") is not None
    for t in range(1, 100):
        assert m.fire_event(t, "wrap", "Wrap now?", "msg") is None


def test_alarm_state_round_trips():
    m = AlarmManager()
    m.update(0, [hi()])
    m.fire_event(5, "done:p2", "Done", "msg")
    m.snooze("pit_high", 10, 5)
    m2 = AlarmManager.from_dict(json.loads(json.dumps(m.to_dict())))
    assert m2.update(20, [hi()]) == []                  # no duplicate after a restart
    assert m2.fire_event(30, "done:p2", "Done", "msg") is None


# ------------------------------------------------------------------ planner
def test_cook_hours_scale_with_weight():
    p = prof("brisket_low_slow")
    lo, typ, hi_ = cook_hours(p, 5.0)
    assert lo < typ < hi_
    assert 9 <= typ <= 13          # whole packer ~10-14 h
    assert cook_hours(p, 6.0)[1] > typ


def test_plan_works_back_from_eat_by_on_slow_end():
    p = prof("brisket_low_slow")
    now = 1_000_000.0
    eat = now + 20 * 3600
    plan = make_plan(p, 5.0, eat, now)
    lo, typ, hi_ = cook_hours(p, 5.0)
    rest_h = p["rest_min"][0] / 60
    # light + 1 h fire-up + slow cook + rest + 15 min carve buffer == eat-by
    assert plan.light_at + 3600 + hi_ * 3600 + rest_h * 3600 + 0.25 * 3600 == pytest.approx(eat)
    assert plan.done_lo < plan.done_at < plan.done_hi
    assert plan.slack_h == pytest.approx(0.0, abs=1e-6)
    assert not plan.late
    assert plan.meat_on_at < plan.wrap_at < plan.done_at
    assert plan.to_dict()["estimate"] is True


def test_plan_late_gives_advice():
    p = prof("brisket_low_slow")
    now = 1_000_000.0
    plan = make_plan(p, 5.0, now + 8 * 3600, now)       # impossible: 12 h cook in 8 h
    assert plan.light_at == now
    assert plan.slack_h < 0 and plan.late
    txt = " ".join(plan.notes)
    assert "Raise the pit to 135" in txt and "Wrap" in txt


def test_plan_early_gives_hold_advice():
    p = prof("brisket_low_slow")
    now = 1_000_000.0
    plan = make_plan(p, 5.0, now + 30 * 3600, now, lit_at=now)
    assert plan.slack_h > 1
    assert any("cooler" in n for n in plan.notes)


def test_plan_after_meat_on_uses_actual_times():
    p = prof("whole_chicken")
    now = 1_000_000.0
    plan = make_plan(p, 1.8, now + 5 * 3600, now, lit_at=now - 3600, meat_on_at=now)
    assert plan.meat_on_at == now and plan.light_at == now - 3600
    assert plan.wrap_at is None


def test_forecast_newtonian_and_range():
    p = prof("whole_chicken")
    now = 1_000_000.0
    # chicken at 50 C rising 20 C/h, pit 170, done 74 -> tau = 6 h, remaining = 6 ln(120/96) ~ 1.34 h
    fc = forecast(p, 1.8, now, now - 3 * 3600, 50.0, 20.0, 170.0)
    assert fc.method == "trend"
    expected = 6 * math.log(120 / 96)
    assert fc.remaining_h == pytest.approx(expected, rel=0.35)
    assert fc.lo_h < fc.remaining_h < fc.hi_h
    assert "estimate" in fc.message


def test_forecast_stall_adds_time_and_wrap_shortens():
    p = prof("brisket_low_slow")
    now = 1_000_000.0
    meat_on = now - 6 * 3600
    stalled = forecast(p, 5.0, now, meat_on, 68.0, 0.5, 125.0, "stalled", now - 1800)
    wrapped = forecast(p, 5.0, now, meat_on, 68.0, 0.5, 125.0, "stalled", now - 1800, wrapped=True)
    assert stalled.remaining_h > wrapped.remaining_h > 0.5
    assert "stall" in stalled.message.lower()


def test_forecast_before_meat_and_when_done():
    p = prof("brisket_low_slow")
    now = 1_000_000.0
    assert forecast(p, 5.0, now, None, None, None, 125).method == "plan"
    assert forecast(p, 5.0, now, now - 3600, 94.0, 3.0, 125).remaining_h == 0.0
    assert forecast(p, 5.0, now, now - 3600, None, None, 125).method == "plan"


@pytest.mark.parametrize("pid", [f.stem for f in PROFILES.glob("*.json")])
def test_profiles_are_valid(pid):
    p = prof(pid)
    pit = p["pit"]
    assert pit["min"] <= pit["target"] <= pit["max"]
    assert p["hours_per_kg"][0] <= p["hours_per_kg"][1] <= p["hours_per_kg"][2]
    assert p["notes"]                                     # every profile cites where its numbers came from
    ms = p["milestones"]
    if ms["done"] is None:                                # nothing to probe: pizza, or just monitoring
        assert pid in ("pizza", "monitor")
        return
    assert ms["done"][0] <= ms["done"][1]
    if ms.get("wrap"):
        assert ms["wrap"]["temp"][0] < ms["done"][0]
