"""Phone UI checks beyond the happy-path cook: simulator faults, manual entry,
settings/units, help, dark theme, and an accessibility/readability pass at 390x844."""
from __future__ import annotations

import re

import pytest
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.e2e

BRISKET_SIM = {"profile_id": "brisket_low_slow", "source": "sim", "sim": {"speed": 60, "seed": 5}}
NUM = re.compile(r"-?\d+(\.\d+)?\s*°[CF]")


def start_sim(api) -> int:
    return api.post("/api/cooks", BRISKET_SIM)["id"]


def open_cook(page: Page) -> None:
    page.goto("/")
    expect(page.locator("#step-title")).to_be_visible()
    expect(page.locator("[data-testid=pit-temp]")).to_have_text(NUM, timeout=20_000)


def meat_tile(page: Page):
    return page.locator("#tiles .tile:not(.pit)", has_text="Meat")


# ------------------------------------------------------------------ simulator faults
def test_sim_probe_faults_via_ui(page: Page, api, screens):
    cid = start_sim(api)
    open_cook(page)
    expect(page.locator("#step-title")).to_have_text("Prep")
    page.locator("#step-next").click()                 # light it, so the vent coach is live
    expect(page.locator("#step-title")).to_have_text("Light the fire")
    expect(page.get_by_role("heading", name="Simulator")).to_be_visible()

    page.get_by_role("button", name="Unplug meat probe").click()
    expect(page.locator("#toast")).to_contain_text("Injected")
    expect(meat_tile(page).locator(".badge.bad")).to_have_text("unplugged", timeout=15_000)
    expect(meat_tile(page)).to_have_class(re.compile(r"\bstale\b"))
    # pit still fine, so the coach does not complain about the pit
    expect(page.locator("#tile-pit .badge.bad")).to_have_count(0)

    page.get_by_role("button", name="Unplug pit probe").click()
    expect(page.locator("#tile-pit .badge.bad")).to_have_text("unplugged", timeout=15_000)
    expect(page.locator("#tile-pit")).to_have_class(re.compile(r"\bstale\b"))
    expect(page.locator("#advice-text")).to_contain_text("No pit temperature", timeout=15_000)
    expect(page.locator("#advice")).to_have_class(re.compile(r"\bwarn\b"))
    expect(page.locator("#advice-done")).to_have_count(0)   # never advise a vent move without a pit reading
    page.evaluate("window.scrollTo(0, 0)")
    page.screenshot(path=str(screens / "11-probe-fault.png"))

    faults = api.get(f"/api/cooks/{cid}/events?kinds=sim_fault")
    assert [(e["data"]["fault"], e["data"]["probe"]) for e in faults] == [("unplug", "p2"), ("unplug", "p1")]

    # abort through the UI like the owner would
    page.on("dialog", lambda d: d.accept())
    page.locator("#abort-cook").click()
    expect(page.get_by_role("heading", name="No cook running")).to_be_visible()
    assert not api.state()["active"]
    assert api.get(f"/api/cooks/{cid}")["cook"]["status"] == "aborted"


# ------------------------------------------------------------------ manual entry
def test_manual_entry(page: Page, api, screens):
    api.post("/api/cooks", {"profile_id": "brisket_low_slow", "source": "manual"})
    page.goto("/")
    form = page.locator("#manual-form")
    expect(form).to_be_visible()
    expect(page.get_by_role("heading", name="Simulator")).to_have_count(0)
    # a real (typed-in) cook carries no simulation warning
    expect(page.locator("#simbar")).to_have_count(0)
    expect(page.locator("#simbadge")).to_be_hidden()
    # before any reading: pit shows no number and a stale badge
    expect(page.locator("[data-testid=pit-temp]")).to_have_text("--")
    form.get_by_label("Pit", exact=True).fill("121")
    form.get_by_label("Meat", exact=True).fill("24")
    form.get_by_role("button", name="Save readings").click()
    expect(page.locator("#toast")).to_contain_text("Saved 2 reading(s)")
    expect(page.locator("[data-testid=pit-temp]")).to_have_text("121°C", timeout=10_000)
    expect(meat_tile(page).locator(".temp")).to_have_text("24°C")
    expect(page.locator("#tile-pit .badge.bad")).to_have_count(0)
    expect(page.locator("#m-p1")).to_have_value("")          # form resets after save
    page.evaluate("window.scrollTo(0, 0)")
    page.screenshot(path=str(screens / "12-manual.png"), full_page=True)
    st = api.state()
    pit = next(p for p in st["probes"] if p["role"] == "grate")
    assert abs(pit["temp"] - 121) < 0.6


# ------------------------------------------------------------------ settings, units, help
def test_settings_units_and_help(page: Page, api, screens):
    api.post("/api/cooks", {"profile_id": "brisket_low_slow", "source": "manual"})
    api.post("/api/readings", {"temps": {"p1": 100, "p2": 50}, "unit": "C"})
    try:
        page.goto("/")
        expect(page.locator("[data-testid=pit-temp]")).to_have_text("100°C")

        page.get_by_role("link", name="Settings").click()
        expect(page.get_by_role("heading", name="Settings", exact=True)).to_be_visible()
        for h in ("Display", "Probes", "Coach & alarms", "Home Assistant", "Notifications", "Cook profiles"):
            expect(page.get_by_role("heading", name=h, exact=True)).to_be_visible()
        expect(page.locator("#st-units")).to_have_value("C")
        expect(page.locator("#pf-json")).to_have_value(re.compile(r'"pit"'))
        page.screenshot(path=str(screens / "13-settings.png"), full_page=True)

        page.locator("#st-units").select_option("F")
        page.locator("#st-save").click()
        expect(page.locator("#toast")).to_contain_text("Settings saved")
        assert api.get("/api/settings")["units"] == "F"

        page.get_by_role("link", name="Cook", exact=True).click()
        expect(page.locator("[data-testid=pit-temp]")).to_have_text("212°F")
        expect(meat_tile(page).locator(".temp")).to_have_text("122°F")
        expect(page.locator("#tile-pit .sub")).to_contain_text("target 257°F")   # brisket 125 °C

        page.get_by_role("link", name="Help").click()
        expect(page.get_by_role("heading", name="How to use your Komodo")).to_be_visible()
        help_ = page.locator(".help")
        expect(help_).to_contain_text("not the cooking temperature")
        expect(help_).to_contain_text("exhaust probe")
        page.screenshot(path=str(screens / "14-help.png"), full_page=True)
    finally:
        api.req("PUT", "/api/settings", {"units": "C"})


# ------------------------------------------------------------------ dark theme
def test_dark_theme_cook(make_page, api, screens):
    page = make_page(color_scheme="dark")
    start_sim(api)
    api.post("/api/action", {"kind": "next"})          # light it
    open_cook(page)
    expect(page.locator("#graph canvas").first).to_be_attached(timeout=15_000)
    bg = page.evaluate("getComputedStyle(document.body).backgroundColor")
    assert bg == "rgb(18, 13, 10)", f"dark background expected, got {bg}"
    page.wait_for_timeout(1500)                         # let a few readings land on the chart
    page.screenshot(path=str(screens / "15-dark-cook.png"))


# ------------------------------------------------------------------ accessibility / readability
A11Y_JS = r"""
() => {
  const vis = (el) => { const r = el.getBoundingClientRect(); const cs = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && cs.visibility !== "hidden" && cs.display !== "none"; };
  const desc = (el) => `${el.tagName.toLowerCase()}${el.id ? "#" + el.id : ""} "${(el.innerText || el.value || el.getAttribute("aria-label") || "").trim().slice(0, 40)}"`;
  const small = [], unlabeled = [], noalt = [];
  for (const el of document.querySelectorAll("button, a[href], .btn, [role=button]")) {
    if (el.classList.contains("skip") || !vis(el)) continue;
    const r = el.getBoundingClientRect();
    if (r.width < 44 - 0.5 || r.height < 44 - 0.5) small.push(`${desc(el)} ${r.width.toFixed(0)}x${r.height.toFixed(0)}`);
  }
  for (const el of document.querySelectorAll("input, select, textarea")) {
    if (el.type === "hidden") continue;
    const named = (el.labels && el.labels.length && Array.from(el.labels).some((l) => l.textContent.trim()))
      || (el.getAttribute("aria-label") || "").trim() || el.getAttribute("aria-labelledby");
    if (!named) unlabeled.push(desc(el));
  }
  for (const img of document.querySelectorAll("img")) if (!img.hasAttribute("alt")) noalt.push(img.src);
  return { small, unlabeled, noalt };
}
"""

CONTRAST_JS = r"""
(sel) => {
  const parse = (c) => { const m = c.match(/rgba?\(([^)]+)\)/); if (!m) return null;
    const p = m[1].split(/[\s,\/]+/).filter(Boolean).map(Number); return [p[0], p[1], p[2], p.length > 3 ? p[3] : 1]; };
  const lin = (v) => { v /= 255; return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); };
  const lum = (c) => 0.2126 * lin(c[0]) + 0.7152 * lin(c[1]) + 0.0722 * lin(c[2]);
  const bgOf = (el) => {           // composite translucent backgrounds up the tree
    const layers = [];
    for (let e = el; e; e = e.parentElement) {
      const c = parse(getComputedStyle(e).backgroundColor);
      if (c && c[3] > 0) { layers.push(c); if (c[3] >= 1) break; }
    }
    let out = [255, 255, 255];
    for (const c of layers.reverse()) out = out.map((v, i) => c[i] * c[3] + v * (1 - c[3]));
    return out;
  };
  return Array.from(document.querySelectorAll(sel)).filter((el) => el.getBoundingClientRect().height > 0).map((el) => {
    const fg = parse(getComputedStyle(el).color), bg = bgOf(el);
    const a = fg[3]; const fgc = fg.slice(0, 3).map((v, i) => v * a + bg[i] * (1 - a));
    const L1 = lum(fgc), L2 = lum(bg);
    return { sel, text: el.textContent.trim().slice(0, 50), fg: getComputedStyle(el).color,
             bg: `rgb(${bg.map(Math.round).join(", ")})`, ratio: (Math.max(L1, L2) + 0.05) / (Math.min(L1, L2) + 0.05) };
  });
}
"""

# required: the two things you read from across the garden; the rest is supporting text we also hold to AA
CONTRAST_REQUIRED = ["#advice-text", ".tile .temp"]
CONTRAST_EXTRA = [".advice .why", ".advice .label", ".tile .name", ".tile .sub", ".badge", "#step-title",
                  ".tabbar a", ".alarm-item .txt", "#conn", "#simbadge", ".simbar span", ".chip .k", ".chip .v",
                  ".chip .to", "#advice-why", "#advice-dismiss", ".g-probe .r", ".g-probe b", ".seg", ".ctl span", ".g-read", ".why-more", ".tile .est", "#advice-reminder"]


def _a11y(page: Page, where: str, report: list) -> None:
    r = page.evaluate(A11Y_JS)
    report.append((where, r))


def test_touch_targets_labels_and_alt(page: Page, api):
    report: list = []
    # empty cook view + new-cook form
    page.goto("/")
    expect(page.locator("#recent")).not_to_have_text("Loading…")
    _a11y(page, "cook (empty)", report)
    page.goto("/#/new")
    expect(page.locator("#plan-light")).to_be_visible()
    _a11y(page, "new cook", report)
    # live simulated cook (with the simulator card, steps, vents, notes)
    start_sim(api)
    api.post("/api/action", {"kind": "next"})
    open_cook(page)
    expect(page.locator("#change h2")).to_be_visible()
    expect(page.locator("#ventlog h2")).to_be_visible()
    _a11y(page, "cook (live sim)", report)
    page.get_by_role("link", name="Settings").click()
    expect(page.locator("#pf-json")).to_have_value(re.compile(r'"pit"'))
    _a11y(page, "settings", report)
    page.get_by_role("link", name="History").click()
    expect(page.get_by_role("heading", name="History")).to_be_visible()
    _a11y(page, "history", report)

    problems = []
    for where, r in report:
        print(f"[a11y] {where}: small={r['small']} unlabeled={r['unlabeled']} noalt={r['noalt']}")
        problems += [f"{where}: target < 44x44: {s}" for s in r["small"]]
        problems += [f"{where}: no label: {s}" for s in r["unlabeled"]]
        problems += [f"{where}: img without alt: {s}" for s in r["noalt"]]
    assert not problems, "\n".join(problems)


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_text_contrast(make_page, api, scheme):
    page = make_page(color_scheme=scheme)
    start_sim(api)
    api.post("/api/action", {"kind": "next"})
    open_cook(page)
    expect(page.locator("#advice-text")).to_be_visible()

    def measure(tag: str) -> list[dict]:
        rows = []
        for sel in CONTRAST_REQUIRED + CONTRAST_EXTRA:
            for r in page.evaluate(CONTRAST_JS, sel):
                r["required"] = sel in CONTRAST_REQUIRED
                r["state"] = tag
                rows.append(r)
        return rows

    rows = measure("normal")
    # warn styling: unplug the pit probe so the advice card turns amber and the pit tile goes stale
    api.post("/api/sim/fault", {"fault": "unplug", "probe": "p1"})
    expect(page.locator("#advice-text")).to_contain_text("No pit temperature", timeout=15_000)
    expect(page.locator("#tile-pit.stale")).to_be_visible()
    page.locator("#advice-why").click()                 # the expanded explanation on the amber card
    expect(page.locator("#advice-more")).to_be_visible()
    rows += measure("pit unplugged")

    for r in rows:
        print(f"[contrast {scheme}/{r['state']}] {r['sel']:<16} {r['ratio']:5.2f}  fg {r['fg']} on {r['bg']}  {r['text']!r}")
    req = [r for r in rows if r["required"]]
    assert any(r["sel"] == "#advice-text" for r in req) and any(r["sel"] == ".tile .temp" for r in req)
    bad = [f"{r['state']} {r['sel']} {r['ratio']:.2f} ({r['fg']} on {r['bg']}) {r['text']!r}"
           for r in rows if r["ratio"] < 4.5]
    assert not bad, f"text below 4.5:1 in {scheme} theme:\n" + "\n".join(bad)


# ------------------------------------------------------------------ review findings (UI pass 2)
EMOJI_JS = r"""
(sel) => { const t = document.querySelector(sel).innerText;
  return Array.from(t.matchAll(/[\u{1F000}-\u{1FAFF}\u{2600}-\u{27BF}\u{2B00}-\u{2BFF}\u{FE0F}]/gu)).map((m) => m[0]); }
"""


def test_nav_icons_are_svg_and_status_is_labelled(page: Page, api, screens):
    start_sim(api)
    open_cook(page)
    tabs = page.locator(".tabbar a")
    expect(tabs).to_have_count(4)
    for i, name in enumerate(["Cook", "History", "Settings", "Help"]):
        tab = tabs.nth(i)
        expect(tab).to_have_text(name)                          # no emoji glyphs in the text
        svg = tab.locator("svg")
        expect(svg).to_have_count(1)
        assert svg.get_attribute("aria-hidden") == "true"
        box = svg.bounding_box()
        assert box and box["width"] >= 20 and box["height"] >= 20, box
    assert page.evaluate(EMOJI_JS, ".tabbar") == []
    assert page.evaluate(EMOJI_JS, "#main") == [], "emoji used as an icon on the cook view"
    # the connection dot has a visible word, not only a colour
    expect(page.locator("#conn")).to_have_text("Live")
    expect(page.locator("#conn")).to_have_class(re.compile(r"\bok\b"))


def test_sim_cook_is_unmissable(page: Page, api, screens):
    start_sim(api)
    open_cook(page)
    bar = page.locator("#simbar")
    expect(bar).to_be_visible()
    expect(bar).to_have_text("SIMULATION, not real temperatures")
    box = bar.bounding_box()
    assert box["width"] > 340, box                            # full width of the phone
    assert box["y"] < page.locator("#advice").bounding_box()["y"]   # above everything else
    badge = page.locator("#simbadge")
    expect(badge).to_be_visible()
    expect(badge).to_have_text(re.compile(r"^SIM ×60$"))
    # the badge stays in the top bar on every page while the sim runs
    page.get_by_role("link", name="History").click()
    expect(page.get_by_role("heading", name="History")).to_be_visible()
    expect(badge).to_be_visible()


def test_vent_chips_snooze_and_done(page: Page, api, screens):
    start_sim(api)
    api.post("/api/action", {"kind": "next"})                 # light: the coach wants both vents fully open
    open_cook(page)
    chips = page.locator("#vent-chips .chip")
    expect(chips).to_have_count(2)
    bottom, top = page.locator("#chip-bottom"), page.locator("#chip-top")
    expect(bottom).to_be_visible()
    expect(top).to_be_visible()
    expect(bottom).to_contain_text("Bottom 100 mm")
    expect(top).to_contain_text("Top 100%")
    for c in (bottom, top):
        b = c.bounding_box()
        assert b["height"] >= 44 and b["width"] >= 44, b

    # tap the bottom chip -> inline editor -> save: the owner moved the bottom vent to 20 mm
    bottom.click()
    expect(bottom).to_have_attribute("aria-expanded", "true")
    edit = page.locator("#vent-edit")
    expect(edit).to_be_visible()
    inp = edit.get_by_label("Bottom vent is now open (mm)")
    expect(edit.locator("[data-preset]").first).to_be_visible()
    inp.fill("20")
    edit.get_by_role("button", name="Save").click()
    expect(page.locator("#toast")).to_contain_text("Bottom vent saved: 20 mm")
    expect(edit).to_be_hidden()
    assert api.state()["vents"]["bottom_mm"] == 20

    # the coach now asks to open up: "from -> to" on the bottom chip, the top chip still shown
    expect(page.locator("#advice-text")).to_have_text("Open both vents fully for lighting.", timeout=10_000)
    expect(bottom).to_contain_text("20 mm → 100 mm")
    expect(bottom).to_have_class(re.compile(r"\bchg\b"))
    expect(top).to_contain_text("Top 100%")
    expect(top).not_to_have_class(re.compile(r"\bchg\b"))

    # tap the top chip and cancel: nothing changes
    top.click()
    expect(edit.get_by_label("Top vent is now open (%)")).to_have_value("100")
    edit.get_by_role("button", name="Cancel").click()
    expect(edit).to_be_hidden()

    # "Can't right now": reminder time shown, both buttons kept
    done, snooze = page.locator("#advice-done"), page.locator("#advice-snooze")
    expect(done).to_have_text("Done, I did it")
    expect(snooze).to_have_text("Can't right now")
    snooze.click()
    reminder = page.locator("#advice-reminder")
    expect(reminder).to_have_text(re.compile(r"^Reminder at \d{1,2}:\d{2}"), timeout=10_000)
    st = api.state()
    assert st["advice"]["snoozed_until"] and st["advice"]["snoozed_until"] > st["now"]
    expect(done).to_be_visible()
    expect(snooze).to_be_visible()
    for b in (done, snooze):
        bb = b.bounding_box()
        assert bb["height"] >= 44 and bb["width"] >= 44, bb
    page.evaluate("window.scrollTo(0, 0)")
    page.screenshot(path=str(screens / "16-advice-snoozed.png"))

    # "Done, I did it": the server applies the advice (both vents to 100)
    done.click()
    expect(page.locator("#advice-text")).not_to_have_text("Open both vents fully for lighting.", timeout=10_000)
    expect(bottom).to_contain_text("Bottom 100 mm")
    expect(bottom).not_to_contain_text("→")
    vents = api.state()["vents"]
    assert (vents["bottom_mm"], vents["top_pct"]) == (100, 100)
    ev = api.get(f"/api/cooks/{api.state()['cook']['id']}/events?kinds=vent")
    assert ev[-1]["data"]["advised"] is True and ev[-1]["data"]["bottom_mm"] == 100


def test_advice_why_toggle(page: Page, api, screens):
    start_sim(api)
    api.post("/api/action", {"kind": "next"})
    open_cook(page)
    api.post("/api/sim/fault", {"fault": "unplug", "probe": "p1"})
    expect(page.locator("#advice-text")).to_contain_text("No pit temperature", timeout=15_000)
    # one short reason line up front, the rest behind "Why?"
    short = page.locator("#advice-why-short")
    expect(short).to_have_text("I only give vent advice from a live grate probe reading.")
    why = page.get_by_role("button", name="Why?")
    expect(why).to_have_attribute("aria-expanded", "false")
    more = page.locator("#advice-more")
    expect(more).to_be_hidden()
    b = why.bounding_box()
    assert b["height"] >= 44 and b["width"] >= 44, b
    why.click()
    expect(why).to_have_attribute("aria-expanded", "true")
    expect(more).to_be_visible()
    expect(more).to_contain_text("Leave the vents where they are until it is back.")
    page.wait_for_timeout(2500)                               # stays open across live updates
    expect(more).to_be_visible()
    why.click()
    expect(why).to_have_attribute("aria-expanded", "false")
    expect(more).to_be_hidden()


def test_meat_target_eta_and_rate_units(page: Page, api, screens):
    api.post("/api/cooks", {"profile_id": "whole_chicken", "source": "sim", "sim": {"speed": 60, "seed": 5}})
    api.post("/api/action", {"kind": "next"})
    open_cook(page)
    tile = meat_tile(page)
    expect(tile.locator("[data-testid=meat-target]")).to_have_text("target 75–80°C")   # whole_chicken done [75, 80]
    eta = tile.locator("[data-testid=meat-eta]")
    expect(eta).to_contain_text("estimate")                   # before meat on: the plan's window
    expect(eta).to_have_text(re.compile(r"done \d{1,2}:\d{2}.*–\d{1,2}:\d{2}"))
    expect(page.locator("#tile-pit .sub")).to_contain_text(re.compile(r"(rising|falling) \d+°C per 5 min"),
                                                            timeout=20_000)
    # meat on: the live forecast
    api.post("/api/action", {"kind": "goto", "data": {"step": "cook"}})
    expect(page.locator("#step-title")).to_have_text("Cook", timeout=10_000)
    expect(eta).to_have_text(re.compile(r"done ~\d{1,2}:\d{2}.*estimate.*\(.+–.+\)"), timeout=10_000)
    expect(tile).to_contain_text(re.compile(r"(rate --|steady|(rising|falling) [\d.]+°C per hour)"))
    page.evaluate("window.scrollTo(0, 0)")
    page.screenshot(path=str(screens / "17-meat-eta.png"))
    # °F toggle reaches the target and the rates
    try:
        api.req("PUT", "/api/settings", {"units": "F"})
        page.reload()
        expect(meat_tile(page).locator("[data-testid=meat-target]")).to_have_text("target 167–176°F")
        expect(page.locator("#tile-pit .sub")).to_contain_text("°F")
        expect(page.locator("#tile-pit .sub")).not_to_contain_text("°C")
    finally:
        api.req("PUT", "/api/settings", {"units": "C"})


BOTTOM_CLEAR_JS = r"""
() => { const cards = Array.from(document.querySelectorAll("#main > *")).filter((e) => e.getBoundingClientRect().height > 0);
  const last = cards[cards.length - 1], r = last.getBoundingClientRect(), bar = document.querySelector(".tabbar").getBoundingClientRect();
  return { lastBottom: r.bottom, barTop: bar.top, vh: innerHeight, last: last.textContent.trim().slice(0, 30),
           atEnd: Math.ceil(scrollY + innerHeight) >= document.documentElement.scrollHeight - 1 }; }
"""


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_cook_view_bottom_not_hidden_by_tabbar(make_page, api, screens, scheme):
    page = make_page(color_scheme=scheme)
    start_sim(api)
    api.post("/api/action", {"kind": "next"})
    open_cook(page)
    expect(page.locator("#graph canvas").first).to_be_attached(timeout=15_000)
    expect(page.locator("#vent-log, #ventlog p")).not_to_have_count(0)
    for a in api.state()["alarms"]:                           # clear the sticky banner for a clean screenshot
        api.post("/api/action", {"kind": "ack", "data": {"key": a["key"]}})
    expect(page.locator("#alarm-banner")).to_be_hidden(timeout=10_000)
    page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight)")
    page.wait_for_timeout(400)
    r = page.evaluate(BOTTOM_CLEAR_JS)
    assert r["atEnd"], r
    assert r["lastBottom"] <= r["barTop"] - 4, f"last card hidden behind the tab bar: {r}"
    # the last card's buttons are really clickable, not covered by the nav
    page.locator("#abort-cook").click(trial=True, timeout=3000)
    page.screenshot(path=str(screens / f"18-cook-bottom-{scheme}.png"))


# ------------------------------------------------------------------ no sideways scrolling (phones, HA iframe)
def test_no_horizontal_overflow_on_any_page(page: Page, api):
    """Nothing may widen the 390 px layout (on a phone that zooms the page out and taps miss)."""
    api.post("/api/cooks", {"profile_id": "brisket_low_slow", "source": "sim", "sim": {"speed": 1, "seed": 2}})
    page.goto("/")
    for route in ("#/", "#/new", "#/history", "#/settings", "#/help"):
        page.goto("/" + route)
        page.wait_for_timeout(1200)           # async parts (status, notify list) filled in
        w = page.evaluate("() => [document.documentElement.scrollWidth, window.innerWidth]")
        wide = page.evaluate("""() => [...document.querySelectorAll('body *')]
            .filter(e => e.getBoundingClientRect().right > 391).slice(0, 5)
            .map(e => e.tagName + '#' + e.id + '.' + e.className)""")
        assert w[0] <= 390 and w[1] == 390 and not wide, (route, w, wide)


# ------------------------------------------------------------------ pieces and charcoal
def test_new_cook_pieces_and_charcoal(page: Page, api, screens):
    page.goto("/#/new")
    beads, kg, info = page.locator("#nf-n"), page.locator("#nf-bkg"), page.locator("#nf-fuel-info")
    expect(info).to_contain_text("heat beads", timeout=10_000)
    one = float(beads.input_value())
    page.get_by_label("How many pieces?").fill("2")
    expect(beads).not_to_have_value(f"{one:g}", timeout=10_000)
    assert float(beads.input_value()) > one
    page.screenshot(path=str(screens / "19-pieces-charcoal.png"), full_page=True)
    beads.fill("240")                                   # count and weight follow each other
    expect(kg).to_have_value("6.00")
    with page.expect_response(lambda r: r.url.endswith("/api/plan")):
        page.get_by_label("Weight of each (kg)").fill("4")
    expect(info).to_contain_text("Suggested")
    expect(beads).to_have_value("240")                  # his own amount is never overwritten
    page.locator("#nf-start").click()
    expect(page.locator("#step-title")).to_have_text("Prep", timeout=15_000)
    st = api.state()
    assert st["cook"]["pieces"] == 2 and st["cook"]["weight_kg"] == 4 and st["fuel"]["loaded_kg"] == pytest.approx(6 / 1.3, abs=0.02)
    expect(page.locator("#fuel")).to_contain_text("240 heat beads")
    api.post("/api/action", {"kind": "abort"})
