"""Copy check: the words the owner reads (advice, step text, alarms, timing hints)
never stutter. Catches a word repeated straight after itself ("the the") and a
phrase pasted in twice by an f-string ("Starting point a typical kamado starting
point ...") in the strings the engine really produces during simulated cooks."""
from __future__ import annotations

import re

import pytest

from bbq import chef, closedloop, planner
from bbq.closedloop import Fault, load_profile
from bbq.coach import starting_vents
from bbq.engine import CookEngine

PROFILES = ["brisket_low_slow", "whole_chicken", "pork_ribs", "steak_reverse_sear", "lamb_shoulder",
            "pork_shoulder", "brisket_hot_fast"]


def stutters(text: str) -> list[str]:
    """Problems in one string: a word or a short phrase repeated straight after itself
    ("the the", "close the close the"), or "starting point ... starting point" (a
    phrase pasted into a sentence that already says it)."""
    out = []
    for m in re.finditer(r"(?i)\b([a-z]+(?:\s+[a-z]+){0,5})\s+\1\b", text):
        out.append(f"repeated {m.group(1)!r}")
    if re.search(r"starting point\b.*\bstarting point", text, re.I):
        out.append("'starting point' twice")
    return out


def test_stutters_detector():
    assert stutters("Close the the top vent.")
    assert stutters("Starting point a typical kamado starting point (bottom 1-2 cm).")
    assert stutters("Close the top vent vent to 25%.")
    assert stutters("Pit is is steady")
    assert not stutters("Close the top vent to 25%. Pit 110 °C, rising 6 °C per 5 min.")
    assert not stutters("Done is about 93-96 °C, but tenderness decides.")


def _texts_from_snapshot(snap: dict) -> list[str]:
    out = []
    s = snap["step"]
    out += [s.get("title", ""), s.get("instruction", ""), s.get("why", ""), s.get("auto_hint", "") or ""]
    out += list(s.get("checklist") or []) + [b["label"] for b in s.get("buttons") or []]
    a = snap.get("advice")
    if a:
        out += [a["message"], a["reason"]]
    out += [snap["start_vents"]["reason"], snap["forecast"].get("message") or ""]
    out += list(snap.get("timing_advice") or [])
    out += [x["title"] + ". " + x["message"] for x in snap.get("alarms") or []]
    return out


def _collect_run(monkeypatch, **kw) -> set[str]:
    """Run a closed-loop cook and record every advice line and (sampled) screen text."""
    texts: set[str] = set()
    orig = CookEngine.evaluate
    n = {"i": 0}

    def evaluate(self, now):
        evs, notes = orig(self, now)
        n["i"] += 1
        if self.advice is not None:
            texts.add(self.advice.message)
            texts.add(self.advice.reason)
        for x in notes:
            texts.add(f"{x.title}. {x.message}")
        if n["i"] % 20 == 0:
            texts.update(_texts_from_snapshot(self.snapshot(now)))
        return evs, notes

    monkeypatch.setattr(CookEngine, "evaluate", evaluate)
    res = closedloop.run(**kw)
    assert not res.errors
    return texts


SCENARIOS = [
    dict(seed=3, profile_id="brisket_low_slow", hours=13, finish=True,
         faults=[Fault(4.0, "lid_open", 240), Fault(6.0, "fuel_low", 0.3), Fault(9.0, "unplug_grate", 300)]),
    dict(seed=5, profile_id="whole_chicken", weight=1.8, hours=6, finish=True, exhaust=True),
    dict(seed=7, profile_id="pork_ribs", weight=2.0, hours=9, finish=True, two_meat=True,
         faults=[Fault(2.0, "runaway", 0.15), Fault(3.0, "fix_runaway")]),
    dict(seed=9, profile_id="steak_reverse_sear", weight=0.8, hours=5, finish=True, mode="random"),
]


@pytest.mark.parametrize("kw", SCENARIOS, ids=[s["profile_id"] for s in SCENARIOS])
def test_no_stutter_in_live_cook_text(monkeypatch, kw):
    texts = _collect_run(monkeypatch, **kw)
    assert len(texts) > 10
    bad = [f"{p}: {t!r}" for t in sorted(texts) for p in stutters(t)]
    assert not bad, "\n".join(bad)


def test_no_stutter_in_plans_steps_and_starting_points():
    texts: list[str] = []
    for target in (110, 125, 160, 200):
        texts.append(starting_vents(target)[2])
        texts.append(starting_vents(target, [{"bottom_mm": 12, "top_pct": 30, "steady_c": 118,
                                              "label": "last time"}])[2])
        texts.append(starting_vents(target, [{"bottom_mm": 12, "top_pct": 30, "steady_c": target - 2}])[2])
    for pid in PROFILES:
        prof = load_profile(pid)
        now = 1_750_000_000.0
        for eat_in_h in (2, 10, 30):
            plan = planner.make_plan(prof, prof.get("default_weight_kg", 4), now + eat_in_h * 3600, now)
            texts += plan.notes
        texts += planner.running_late_advice(prof, 1.5, False, True)
        texts += planner.running_early_advice(prof, 3.0)
        ctx = {"target": prof["pit"]["target"], "start_bottom": 15, "start_top": 30, "fuel_kg": 4,
               "meat_names": ["Flat", "Point"], "hold_min": 30, "hold_left_min": 12, "rest_left_min": 20}
        for step in chef.steps_for(prof):
            d = chef.step_info(step, prof, ctx)
            texts += [d["title"], d["instruction"], d.get("why", ""), d.get("auto_hint", "") or ""]
            texts += list(d["checklist"])
    for line in texts:
        assert "starting point" not in line.lower() or line.lower().count("starting point") == 1, line
    bad = [f"{p}: {t!r}" for t in texts for p in stutters(t)]
    assert not bad, "\n".join(bad)


def test_no_stutter_in_static_help_and_ui_copy():
    from pathlib import Path
    static = Path(closedloop.__file__).parent / "static"
    for name in ("help.js", "app.js"):
        src = (static / name).read_text()
        # visible copy: text between tags, and string literals in app.js
        chunks = re.findall(r">([^<>]{12,})<", src) + re.findall(r'"([^"\n]{12,})"', src)
        bad = [f"{name}: {p}: {c.strip()!r}" for c in chunks for p in stutters(c)
               if not re.search(r"[{}$()=;]", c)]
        assert not bad, "\n".join(bad)
