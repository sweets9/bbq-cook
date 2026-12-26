"""1.0 in the browser at phone size: the graph, being in control, any cook, charcoal. Light and dark."""
from __future__ import annotations

import csv
import re
import time
from datetime import datetime
from pathlib import Path

import pytest
from playwright.sync_api import Page, expect

from tests.e2e.test_ui_misc import A11Y_JS

pytestmark = pytest.mark.e2e
PROBES = [{"probe": "p1", "role": "grate", "name": "Pit"}, {"probe": "p2", "role": "meat", "name": "Thick end"},
          {"probe": "p3", "role": "meat", "name": "Thin end"}, {"probe": "p4", "role": "exhaust", "name": "Exhaust"}]
ROOT = Path(__file__).resolve().parents[2]


def drive(api, until, timeout=90, speed=900):
    """Follow the coach over the API until `until(state)`; then slow to real time."""
    api.post("/api/sim/speed", {"speed": speed})
    end = time.time() + timeout
    while time.time() < end:
        s = api.state()
        assert s["active"]
        if until(s):
            api.post("/api/sim/speed", {"speed": 1})
            return s
        if s["step"]["id"] == "meat_on" or s["step"].get("ready"):
            api.post("/api/action", {"kind": "next"})
        a = s["advice"]
        if a and a["action"] == "set_vent":
            api.post("/api/action", {"kind": "advice_done", "data": {"key": a["key"]}})
        time.sleep(0.12)
    raise AssertionError(f"not reached; at {s['step']['id']} pit {s['pit']['temp']}")


def quiet(page, api):
    api.post("/api/action", {"kind": "ack_all"})
    page.evaluate("document.querySelector('#alarm-full').hidden = true")
    expect(page.locator("#alarm-banner")).to_be_hidden(timeout=10_000)


def start_pork(api, **kw):
    api.post("/api/cooks", {"profile_id": "pork_crackling_finish", "source": "sim", "sim": {"speed": 1, "seed": 2}, "probes": PROBES,
                            "fuel": {"kind": "beads", "beads": 200}, **kw})
    api.post("/api/action", {"kind": "next"})


def no_overflow(page):
    w = page.evaluate("[document.documentElement.scrollWidth, innerWidth]")
    wide = page.evaluate("""() => [...document.querySelectorAll('#main *, #sheet *')].filter(e => e.getBoundingClientRect().right > 391 && e.getBoundingClientRect().width).slice(0, 4).map(e => e.tagName + '#' + e.id + '.' + e.className)""")
    assert w[0] <= 390 and not wide, (w, wide)


def a11y(page):
    r = page.evaluate(A11Y_JS)
    assert not r["small"] and not r["unlabeled"] and not r["noalt"], r


# ------------------------------------------------------------------ the whole crackling cook, and the graph
@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_crackling_cook_and_graph(make_page, api, screens, scheme):
    page = make_page(color_scheme=scheme)
    start_pork(api)
    drive(api, lambda s: s["step"]["id"] == "crackle" and s["pit"]["temp"] and s["pit"]["temp"] > 215)
    page.goto("/")
    expect(page.locator("#step-title")).to_have_text("Crackling")
    expect(page.locator("#graph canvas").first).to_be_attached(timeout=15_000)
    quiet(page, api)
    page.wait_for_timeout(1500)
    toggles = page.locator("#graph [data-toggle]")
    expect(toggles).to_have_count(4)                                   # every connected probe
    expect(toggles.nth(0)).to_contain_text(re.compile(r"Pit\s*\d+°C"))
    expect(toggles.nth(1)).to_contain_text("per hour")
    expect(page.locator(".g-insight")).to_contain_text(re.compile("Pit is (climbing|falling|holding)"))
    page.evaluate("window.scrollTo(0, 0)")
    page.screenshot(path=str(screens / f"20-crackling-{scheme}.png"))
    page.locator('#graph [data-range="all"]').click()
    page.locator(".graph-card").screenshot(path=str(screens / f"21-graph-{scheme}.png"))
    page.locator("#step").screenshot(path=str(screens / f"22-crackling-step-{scheme}.png"))

    # read a value with a finger, ranges, zoom, hide a probe
    span = lambda: page.evaluate("S.graph.u.scales.x.max - S.graph.u.scales.x.min")
    whole = span()
    page.locator('#graph [data-range="1"]').click()
    assert span() < whole and 3000 < span() < 4600
    page.locator('#graph [data-z="in"]').click()
    assert span() < 2400
    over = page.locator("#graph .u-over")
    over.scroll_into_view_if_needed()
    over.tap(position={"x": 120, "y": 60})
    expect(page.locator("#g-read")).to_contain_text(re.compile(r"\d+\.\d°C\s*Pit"))
    page.locator('#graph [data-range="all"]').click()
    toggles.nth(3).click()
    expect(toggles.nth(3)).to_have_attribute("aria-pressed", "false")
    assert page.evaluate("S.graph.u.series[4].show") is False
    page.reload()                                                      # remembered
    expect(page.locator('#graph [data-toggle="p4"]')).to_have_attribute("aria-pressed", "false")
    page.locator('#graph [data-toggle="p4"]').click()
    # marks for what happened, and the target band followed the stages
    ev = page.evaluate("(async () => { while (!S.graph.u) await new Promise(r => setTimeout(r, 100)); return { kinds: [...new Set(S.graph.events.map(e => e.kind))], targets: S.graph.targets.map(t => t.t) }; })()")
    assert {"vent", "lid", "meat_on", "lit", "step"} <= set(ev["kinds"]) and 160 in ev["targets"] and 240 in ev["targets"], ev
    # pinch zoom
    before = span()
    page.evaluate("""() => { const o = S.graph.u.over, r = o.getBoundingClientRect(), T = (x, id) => new Touch({ identifier: id, target: o, clientX: r.left + x, clientY: r.top + 50 });
      const f = (n, a, b) => o.dispatchEvent(new TouchEvent(n, { touches: [T(a, 1), T(b, 2)], bubbles: true, cancelable: true })); f("touchstart", 100, 160); f("touchmove", 60, 240); }""")
    assert span() < before / 2
    # bigger, and the table
    page.locator("#graph [data-full]").click()
    page.locator('#graph [data-range="3"]').click()
    page.screenshot(path=str(screens / f"23-graph-full-{scheme}.png"))
    page.locator("#graph [data-full]").click()
    page.locator(".g-table summary").click()
    expect(page.locator(".g-table tbody tr").first).to_contain_text("°C")
    no_overflow(page)
    a11y(page)


def test_real_cook_on_the_graph(page: Page, api, screens):
    """Today's cook: each probe reports at its own times, so lines must not break into dots."""
    rows = []
    with open(ROOT / "realcook" / "probes-20261225.csv") as f:
        for r in csv.DictReader(f):
            if r["state_c"] not in ("unknown", "unavailable"):
                rows.append([datetime.fromisoformat(r["time_utc"]).timestamp(), "p" + r["entity_id"][-1], float(r["state_c"]), "ok"])
    prof = api.get("/api/profiles/pork_crackling_finish")
    cook = {"name": "25 Dec, real probes", "profile": prof, "probes": [{**p, "name": n, "role": r} for p, n, r in zip(PROBES, ("Pit", "Meat", "", "Probe 4"), ("grate", "meat", "unused", "meat"))],
            "weight_kg": 2.5, "eat_by": rows[-1][0] + 9000, "settings": {}}
    cid = api.post("/api/cooks/import?fmt=json", {"cook": cook, "readings": rows, "events": []})["id"]
    page.goto(f"/#/review/{cid}")
    expect(page.locator("#rchart canvas").first).to_be_attached(timeout=15_000)
    page.wait_for_timeout(500)
    assert page.evaluate("S.graph.data()[1].filter(v => v === null).length") == 0
    page.locator("#rchart").screenshot(path=str(screens / "24-graph-real-cook.png"))
    api.req("DELETE", f"/api/cooks/{cid}")


# ------------------------------------------------------------------ in control
@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_change_anything_mid_cook(make_page, api, screens, scheme):
    page = make_page(color_scheme=scheme)
    start_pork(api)
    drive(api, lambda s: s["step"]["id"] == "roast" and s["probes"][1]["temp"] and s["probes"][1]["temp"] > 25)
    page.goto("/")
    expect(page.locator("#step-title")).to_have_text("Roast")
    quiet(page, api)
    ok = page.locator("#sheet-ok")

    # vents: two taps
    page.locator("#chip-bottom").click()
    page.locator('[data-preset="10"]').click()
    expect(page.locator("#toast")).to_contain_text("Bottom vent saved: 10 mm")
    page.locator("#chip-top").click()
    page.evaluate("window.scrollTo(0, 0)")
    page.screenshot(path=str(screens / f"25-vents-{scheme}.png"))
    page.locator('[data-preset="10"]').click()
    expect(page.locator("#chip-top")).to_contain_text("10%")
    v = api.state()["vents"]
    assert (v["bottom_mm"], v["top_pct"]) == (10, 10)
    page.locator("#change").screenshot(path=str(screens / f"26-change-{scheme}.png"))

    page.locator("#ch-pit").click()
    page.locator("#sh-pit").fill("172")
    ok.click()
    expect(page.locator("#tile-pit .sub")).to_contain_text("target 172°C")

    page.locator("#ch-meat").click()
    a11y(page)
    page.locator("#sh-m-p2").fill("60")
    page.locator("#sh-m-p3").fill("60")
    ok.click()
    expect(page.locator("#safety-warn")).to_contain_text("63 °C food-safety")   # says so once, and does it
    assert api.state()["done_range"][0] == 60

    # swap two sockets
    page.locator("#ch-probes").click()
    page.wait_for_timeout(1200)
    page.screenshot(path=str(screens / f"27-probes-{scheme}.png"))
    page.locator("#sh-role-p4").select_option("unused")
    page.locator("#sh-name-p3").fill("Neck")
    ok.click()
    expect(page.locator("#graph [data-toggle]")).to_have_count(3)
    expect(page.locator("#tiles")).to_contain_text("Neck")

    # my alerts
    page.locator("#ch-alerts").click()
    page.locator("#al-v-0").fill("55")
    page.locator("#al-n-0").fill("Baste")
    page.locator("#al-add").click()
    page.locator("#al-k-1").select_option("time")
    page.locator("#al-c-1").fill("20")
    no_overflow(page)
    page.screenshot(path=str(screens / f"28-alerts-{scheme}.png"))
    ok.click()
    expect(page.locator("#ch-alerts")).to_contain_text("2")
    al = api.state()["alerts"]
    assert al[0]["name"] == "Baste" and al[0]["temp"] == 55 and al[1]["kind"] == "time"

    # stages of the running cook
    page.locator("#ch-stages").click()
    page.locator("#sg-meat-0").fill("50")
    page.locator("#sg-name-0").fill("Low roast")
    page.screenshot(path=str(screens / f"29-stages-{scheme}.png"))
    a11y(page)
    ok.click()
    expect(page.locator("#step-title")).to_have_text("Low roast")

    # times, vent advice off and on, jump to any step
    page.locator("#ch-times").click()
    page.locator("#sh-eat").fill("2030-01-01T18:00")
    ok.click()
    page.locator("#ch-coach").click()
    expect(page.locator("#advice-text")).to_have_text("Vent advice is off. You're driving.")
    page.locator("#coach-on").click()
    expect(page.locator("#ch-coach")).to_contain_text("on")
    page.locator("#step-jump").click()
    page.get_by_role("button", name="Rest", exact=True).click()
    expect(page.locator("#step-title")).to_have_text("Rest")
    no_overflow(page)


def test_pass_on_advice(page: Page, api):
    api.post("/api/cooks", {"profile_id": "brisket_low_slow", "source": "sim", "sim": {"speed": 5, "seed": 5}})
    api.post("/api/action", {"kind": "vents", "data": {"bottom_mm": 20, "top_pct": 30}})
    api.post("/api/action", {"kind": "next"})
    page.goto("/")
    expect(page.locator("#advice-text")).to_have_text("Open both vents fully for lighting.", timeout=20_000)
    page.locator("#advice-dismiss").click()
    expect(page.locator("#advice-text")).to_have_text("OK, leaving it to you.")
    page.wait_for_timeout(2500)
    expect(page.locator("#advice-text")).to_have_text("OK, leaving it to you.")
    v = api.state()["vents"]
    assert (v["bottom_mm"], v["top_pct"]) == (20, 30)


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_just_monitor_probes(make_page, api, screens, scheme):
    page = make_page(color_scheme=scheme)
    page.goto("/")
    page.locator("#start-monitor").click()
    expect(page.locator("#nf-profile")).to_have_value("monitor")
    expect(page.locator("#nf-plan")).to_be_hidden()
    page.get_by_label("Type them in").check()
    page.locator("#nf-start").click()
    expect(page.locator("#graph")).to_be_visible(timeout=15_000)
    for sel in ("#advice", "#step", "#fuel", "#forecast"):
        expect(page.locator(sel)).to_have_count(0)
    page.locator("#ch-alerts").click()
    page.locator("#al-v-0").fill("63")
    page.locator("#al-n-0").fill("Lamb ready")
    page.locator("#sheet-ok").click()
    api.post("/api/readings", {"temps": {"p1": 171, "p2": 58}})
    expect(page.locator("[data-testid=pit-temp]")).to_have_text("171°C")
    api.post("/api/readings", {"temps": {"p1": 172, "p2": 64}})
    expect(page.locator("#alarm-full-title")).to_have_text("Lamb ready", timeout=10_000)
    page.locator("#alarm-full-ack").click()
    page.screenshot(path=str(screens / f"30-monitor-{scheme}.png"), full_page=True)
    kinds = {e["kind"] for e in api.get(f"/api/cooks/{api.state()['cook']['id']}/events") if e["kind"] == "vent"}
    assert not kinds


# ------------------------------------------------------------------ starting part-way
def test_start_with_the_meat_already_on(page: Page, api, screens):
    page.goto("/#/new")
    page.locator("#nf-profile").select_option("pork_shoulder")
    page.get_by_label("Meat is on", exact=True).check()
    page.locator("#nf-lit").fill("3")
    page.locator("#nf-on").fill("2")
    page.locator("#nf-b").fill("10")
    page.locator("#nf-t").fill("10")
    page.get_by_label("Lump charcoal", exact=True).check()
    page.locator("#nf-lkg").fill("2.5")
    page.get_by_label("Type them in").check()
    page.wait_for_timeout(500)
    page.screenshot(path=str(screens / "31-part-way.png"), full_page=True)
    page.locator("#nf-start").click()
    expect(page.locator("#step-title")).to_have_text("Cook", timeout=15_000)
    s = api.state()
    assert s["vents"]["bottom_mm"] == 10 and s["vents"]["top_pct"] == 10 and s["fuel"]["left_kg"] == 2.5
    assert abs((s["now"] - s["times"]["meat_on_at"]) / 3600 - 2) < 0.05


# ------------------------------------------------------------------ any cook
@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_cook_library_copy_and_edit(make_page, api, screens, scheme):
    page = make_page(color_scheme=scheme)
    page.goto("/#/new")
    page.locator("#nf-profile").select_option("pork_belly")
    expect(page.locator("#nf-stages")).to_contain_text("Crackling")
    expect(page.locator("#nf-safety")).to_contain_text("63°C + 3 min rest")
    page.locator("#nf-proc").check()
    expect(page.locator("#nf-safety")).to_contain_text("75°C")
    a11y(page)
    no_overflow(page)
    page.screenshot(path=str(screens / f"32-new-pork-{scheme}.png"), full_page=True)
    page.goto("/#/cooks")
    expect(page.locator(".cooklist li")).to_have_count(32)
    a11y(page)
    no_overflow(page)
    page.screenshot(path=str(screens / f"33-all-cooks-{scheme}.png"))
    page.locator('a[href="#/edit/copy:pork_belly"]').click()
    page.locator("#ed-name").fill(f"Sunday belly {scheme}")
    page.locator('[data-add="cook"]').click()
    n = page.locator(".stage").count()
    page.locator(f"#sg-name-{n - 2}").fill("Sticky glaze")
    page.locator(f"#sg-min-{n - 2}").fill("12")
    a11y(page)
    no_overflow(page)
    page.screenshot(path=str(screens / f"34-edit-cook-{scheme}.png"), full_page=True)
    page.locator("#ed-save").click()
    mine = page.locator(".cooklist li", has_text=f"Sunday belly {scheme}")
    expect(mine).to_be_visible()
    p = next(x for x in api.get("/api/profiles") if x["name"] == f"Sunday belly {scheme}")
    assert p["custom"] and [g["name"] for g in p["stages"]][-2:] == ["Sticky glaze", "Done check"] and p["stages"][-2]["until"] == {"minutes": 12}
    page.on("dialog", lambda d: d.accept())
    mine.get_by_role("link", name="Edit").click()
    page.locator("#ed-del").click()
    expect(mine).to_have_count(0)


# ------------------------------------------------------------------ charcoal
@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_charcoal_from_weighing_beads_to_leftovers(make_page, api, screens, scheme):
    page = make_page(color_scheme=scheme)
    try:
        page.goto("/#/settings")
        page.get_by_text("Weigh your beads (one minute)").click()
        page.locator("#fu-10g").fill("262")
        expect(page.locator("#fu-g")).to_have_value("26.2")
        page.locator("#st-fuel").screenshot(path=str(screens / f"35-weigh-beads-{scheme}.png"))
        page.locator("#nt-rep").select_option("5")
        page.locator("#st-save").click()
        expect(page.locator("#toast")).to_contain_text("Settings saved")
        s = api.get("/api/settings")
        assert s["fuel"]["bead_g"] == 26.2 and s["fuel"]["bead_weighed"] and s["notify"]["repeat_min"] == 5
        cid = api.post("/api/cooks", {"profile_id": "pork_loin", "source": "manual", "fuel": {"kind": "beads", "beads": 150}})["id"]
        api.post("/api/action", {"kind": "next"})
        page.goto("/#/")
        page.locator("#fuel-add").click()
        page.locator("#fa-n").fill("40")
        page.screenshot(path=str(screens / f"36-add-charcoal-{scheme}.png"))
        page.locator("#sheet-ok").click()
        expect(page.locator("#fuel")).to_contain_text("heat beads")
        assert api.state()["fuel"]["added_kg"] == pytest.approx(40 * .0262 / 1.3, abs=0.02)
        page.locator("#fuel").screenshot(path=str(screens / f"37-charcoal-card-{scheme}.png"))
        api.post("/api/action", {"kind": "finish"})
        page.goto(f"/#/review/{cid}")
        page.locator("#lo-n").fill("90")
        page.locator("#lo-form button").click()
        expect(page.locator("#leftover")).to_contain_text("You recorded 90 heat beads")
        page.locator("#leftover").screenshot(path=str(screens / f"38-leftover-{scheme}.png"))
        page.goto("/#/new/pork_loin")
        expect(page.locator("#nf-fuel-info")).to_contain_text("You have about 90 heat beads", timeout=10_000)
        expect(page.locator("#nf-fuel-info")).to_contain_text("so add about")
    finally:
        api.req("PUT", "/api/settings", {"fuel": {"bead_g": 25, "bead_weighed": False}, "notify": {"repeat_min": 0}})
        api.post("/api/fuel/stock", {})


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_say_what_is_left_and_relight(make_page, api, screens, scheme):
    page = make_page(color_scheme=scheme)
    api.post("/api/cooks", {"profile_id": "pork_shoulder", "source": "manual", "fuel": {"kind": "lump", "lump_kg": 4, "size": "mixed"}, "start": {"at": "meat", "meat_ago_h": 2, "lit_ago_h": 3, "bottom_mm": 20, "top_pct": 20}})
    page.goto("/")
    card = page.locator("#fuel")
    expect(card).to_contain_text("(my guess)")
    card.locator('[data-left="0.05"]').click()                          # one tap
    expect(card.locator("#fire-stage")).to_contain_text("Not much left")
    expect(card).to_contain_text("To finish the cook:")
    expect(card).not_to_contain_text("(my guess)")
    a11y(page)
    no_overflow(page)
    card.screenshot(path=str(screens / f"39-charcoal-low-{scheme}.png"))
    page.locator("#fuel-exact").click()
    page.locator("#fl-lkg").fill("1.5")
    page.get_by_label("Big chunks").check()
    page.screenshot(path=str(screens / f"40-whats-left-{scheme}.png"))
    page.locator("#sheet-ok").click()
    expect(card).to_contain_text("1.5 kg of lump")
    assert api.state()["fuel"]["size"] == "chunky"
    page.locator("#fuel-relight").click()
    expect(card.locator("#fire-stage")).to_contain_text("Just relit")


def test_lessons_on_new_cook(make_page, api, screens):
    api.post("/api/cooks", {"profile_id": "brisket_low_slow", "source": "sim", "sim": {"speed": 1, "seed": 2}, "probes": PROBES})
    cid = api.state()["cook"]["id"]
    api.req("PATCH", f"/api/cooks/{cid}", {"next_time": "1. Wrap when the bark is dry.\n2. Skewer test from 90 C.\n3. Slice at 60-65 C."})
    api.post("/api/action", {"kind": "finish"})
    page = make_page()
    page.goto("/#/new/brisket_low_slow")
    expect(page.locator("#nf-lessons")).to_contain_text("Slice at 60-65 C")
    no_overflow(page)
    a11y(page)
    page.screenshot(path=str(Path("/tmp") / "bbq-lessons.png"))
    page.select_option("#nf-profile", "whole_chicken")
    expect(page.locator("#nf-lessons")).to_be_empty()
