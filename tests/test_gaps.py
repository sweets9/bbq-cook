"""Regressions from the requirements review: pieces, charcoal, slowest piece, phone alerts, steady probes."""
import pytest

from bbq import chef
from bbq.adapters.ha import LatestCache
from bbq.closedloop import load_profile, run
from bbq.engine import CookEngine
from bbq.manager import _probe_ages
from bbq.models import Reading
from bbq.notify import Notifier

BRISKET = load_profile("brisket_low_slow")
PROBES = [{"probe": "p1", "role": "grate", "name": "Pit"}, {"probe": "p2", "role": "meat", "name": "A"},
          {"probe": "p3", "role": "meat", "name": "B"}, {"probe": "p4", "role": "unused", "name": ""}]


def engine(**settings):
    return CookEngine({"profile": load_profile("brisket_low_slow"), "weight_kg": 5, "eat_by": 60000, "created_at": 0,
                       "settings": settings, "probes": PROBES})


def feed(e, start, stop, a, b, pit=125.0):
    notes = []
    for t in range(start, stop, 10):
        e.ingest([Reading("p1", pit + (t % 3) * 0.2, t), Reading("p2", a, t), Reading("p3", b, t)])
        notes += e.evaluate(t)[1]
    return notes


def test_charcoal_follows_weight_pieces_and_size():
    def kg(**k):
        return chef.fuel_kg(BRISKET, **k)
    assert kg() == kg(weight_kg=5) == 4.5
    assert kg(weight_kg=2) < kg(weight_kg=5) < kg(weight_kg=8)
    assert kg(weight_kg=5) < kg(weight_kg=5, pieces=2) < kg(weight_kg=10)
    assert kg(kk_size="32") > kg() > kg(kk_size="19")
    assert 200 <= chef.briquettes(4.5) <= 260


def test_plan_times_one_piece_not_the_total(client):
    def plan(**k):
        r = client.post("/api/plan", json={"profile_id": "brisket_low_slow", "weight_kg": 5, **k})
        assert r.status_code == 200, r.text
        return r.json()
    one, two = plan(), plan(pieces=2)
    assert one["cook_hours"] == two["cook_hours"] and two["fuel_kg"] > one["fuel_kg"] and two["briquettes"] > 0
    assert client.post("/api/plan", json={"profile_id": "brisket_low_slow", "pieces": 99}).status_code == 400


def test_two_piece_sim_cook_through_the_api(client):
    r = client.post("/api/cooks", json={"profile_id": "brisket_low_slow", "source": "sim", "pieces": 2, "weight_kg": 4,
                                        "probes": PROBES, "sim": {"speed": 1, "seed": 2}})
    assert r.status_code == 200, r.text
    client.post("/api/action", json={"kind": "goto", "data": {"step": "cook"}})
    s = client.get("/api/state").json()
    assert s["cook"]["pieces"] == 2 and len(s["sim"]["meats"]) == 2
    client.post("/api/action", json={"kind": "abort"})


def test_done_check_and_forecast_wait_for_the_slowest_piece():
    e = engine(pieces=2)
    e.goto("light", 0)
    e.goto("cook", 10)
    notes = feed(e, 20, 600, 94, 80)
    assert e.st["step"] == "cook" and e.forecast(590)["probe"] == "p3" and e.forecast(590)["remaining_h"] > 0
    assert [n.key for n in notes].count("done:p2") == 1      # the finished piece is still announced
    feed(e, 600, 1800, 94, 94)
    assert e.st["step"] == "probe_tender"


def test_probe_left_on_the_bench_does_not_block_the_done_check():
    e = engine()
    e.goto("light", 0)
    e.goto("cook", 10)
    feed(e, 20, 600, 94, 22)
    assert e.st["step"] == "probe_tender"


def test_ready_for_meat_reaches_the_phone_once():
    e = engine()
    e.goto("light", 0)
    e.goto("hold", 10)
    ready = [n for n in feed(e, 20, 3000, 20, 20) if n.key == "ready_for_meat"]
    assert e.st["step"] == "meat_on" and len(ready) == 1 and ready[0].severity == "warn"


def test_steady_meat_probe_survives_the_stall():
    c = LatestCache(300, 10, _probe_ages(PROBES))
    c.update("p2", 68.0, "ok", 1000, 1000)
    c.update("p1", 125.0, "ok", 1000, 1000)
    assert c.reading("p2", 1000 + 3000).temp_c == 68.0
    assert c.reading("p1", 1000 + 600).temp_c == 125.0
    assert c.reading("p1", 1000 + 1000).temp_c is None and c.reading("p2", 1000 + 4000).temp_c is None


def test_new_target_gets_its_own_vents_and_still_closes_down():
    e = engine()
    e.goto("light", 0)
    e.goto("stabilise", 10)
    low = e.st["start_bottom"], e.st["start_top"]
    e.act("set_target", {"target": 150}, 20)
    assert (e.st["start_bottom"], e.st["start_top"]) != low and e.coach_state.approach_done is False
    feed(e, 30, 600, 20, 20, pit=130)
    assert e.advice.rule.startswith("R5") and e.advice.to_value == e.st["start_top"]


def test_only_urgent_alerts_use_the_alarm_sound():
    n = Notifier({"ha_data": {"priority": "high", "ttl": 0}})
    assert n._mobile_data("advice", [], False)["channel"] == "BBQ Cook"
    assert n._mobile_data("alarm_x", [], True)["channel"] == "alarm_stream"


@pytest.mark.parametrize("seed", range(1, 9))
def test_two_briskets_closed_loop(seed):
    kg = chef.fuel_kg(BRISKET, weight_kg=4.0, pieces=2)
    r = run(seed=seed, weight=4.0, hours=24, finish=True, two_meat=True, pieces=2, fuel_kg=kg)
    assert not r.errors and r.finished_at, r.final_step
    assert r.sim.s.fuel_kg > 0.2, f"{kg} kg left only {r.sim.s.fuel_kg:.2f}"


@pytest.mark.parametrize("weight", [2.0, 5.0, 8.0])
@pytest.mark.parametrize("seed", range(1, 5))
def test_suggested_charcoal_lasts_the_cook(seed, weight):
    kg = chef.fuel_kg(BRISKET, weight_kg=weight)
    r = run(seed=seed, weight=weight, hours=32, finish=True, fuel_kg=kg)
    assert not r.errors and r.finished_at, r.final_step
    assert r.sim.s.fuel_kg > 0.2, f"{kg} kg left only {r.sim.s.fuel_kg:.2f}"
