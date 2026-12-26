"""1.0.1: lessons from the 25 Dec brisket."""
import pytest

from bbq import chef
from bbq.closedloop import load_profile
from bbq.engine import CookEngine
from tests.test_api import start


def test_next_time_notes_show_for_the_same_meat_only(client):
    cid = start(client)
    client.patch(f"/api/cooks/{cid}", json={"next_time": "Slice at 60-65 C"})
    plan = lambda pid: client.post("/api/plan", json={"profile_id": pid}).json()["lessons"]
    assert plan("brisket_low_slow") == []                     # still cooking
    client.post("/api/action", json={"kind": "finish"})
    assert [x["text"] for x in plan("brisket_low_slow")] == ["Slice at 60-65 C"]
    assert [x["id"] for x in plan("brisket_hot_fast")] == [cid]
    assert plan("whole_chicken") == []


@pytest.mark.parametrize("pid", ["brisket_low_slow", "brisket_hot_fast"])
def test_brisket_words(pid):
    p = load_profile(pid)
    assert "rub off" in p["milestones"]["wrap"]["hint"]
    assert "60-65" in chef.step_info("rest", p, {})["instruction"]
    assert "60-65" in chef.step_info("carve", p, {})["instruction"]


def test_rest_ends_on_temperature(monkeypatch):
    eng = CookEngine({"profile": load_profile("brisket_low_slow"), "weight_kg": 1.8, "eat_by": 1e6 + 9e4, "created_at": 1e6 - 3e4,
                      "settings": {}, "probes": [{"probe": "p1", "role": "grate", "name": "Pit"},
                                                 {"probe": "p2", "role": "meat", "name": "Meat"}]})
    eng.st.update(step="rest", meat_on_at=1e6 - 2e4, rest_at=1e6)
    live = [("p2", 74.0)]
    monkeypatch.setattr(eng, "_live_meats", lambda now: live)
    keys = lambda now: {n.key for n in eng._milestones(now, None)} & {"rest_hot", "rest_done"}
    assert keys(1e6 + 1800) == set()                          # still inside the minimum rest
    assert keys(1e6 + 3700) == {"rest_hot"}
    live[:] = [("p2", 63.0)]
    assert keys(1e6 + 7200) == {"rest_done"}                  # cooled: now it says carve
    assert not eng.alarms.records["rest_hot"].active          # and the old warning is gone


def test_rest_without_a_meat_reading_still_ends(monkeypatch):
    eng = CookEngine({"profile": load_profile("brisket_low_slow"), "weight_kg": 1.8, "eat_by": 1e6 + 9e4, "created_at": 1e6 - 3e4,
                      "settings": {}, "probes": [{"probe": "p1", "role": "grate", "name": "Pit"}]})
    eng.st.update(step="rest", meat_on_at=1e6 - 2e4, rest_at=1e6)
    assert "rest_done" in {n.key for n in eng._milestones(1e6 + 3700, None)}
