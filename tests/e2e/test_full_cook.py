"""Full simulated cook driven through the phone UI, like the owner would.

Whole chicken (short cook) on the simulator at x60 from setup to carve: the
"owner" ticks the prep list, obeys every vent instruction by pressing the
advice button (which in the simulator really moves the vents), puts the meat on,
rests, carves, and then checks the review and history pages.

The whole cook stays at x60 (about 3-5 real minutes); no speed-up is used.
"""
from __future__ import annotations

import re
import time

import pytest
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.e2e

COOK_DEADLINE_S = 12 * 60          # generous: x60 chicken normally takes 3-5 min
POLL_MS = 1000
NUM = re.compile(r"(-?\d+(?:\.\d+)?)\s*°C")


def _num(text: str | None) -> float | None:
    m = NUM.search(text or "")
    return float(m.group(1)) if m else None


class Owner:
    """Polls the cook view about once a second and does what the app says."""

    def __init__(self, page: Page, screens) -> None:
        self.page = page
        self.screens = screens
        self.titles: list[str] = []          # distinct step titles in order seen
        self.pits: list[float] = []          # pit tile readings
        self.advice: list[str] = []          # distinct advice texts in order seen
        self.obeyed: list[str] = []          # advice we pressed "Done" on
        self.full_alarms: list[str] = []     # full-screen alarm titles we acknowledged
        self.shots: set[str] = set()

    # -------------------------------------------------------------- helpers
    def text(self, sel: str) -> str | None:
        loc = self.page.locator(sel)
        try:
            if loc.count() == 0:
                return None
            return loc.first.inner_text(timeout=1500).strip()
        except Exception:      # re-rendered between count and read: try again next poll
            return None

    def shot(self, name: str, full_page: bool = False) -> None:
        if name not in self.shots:
            self.page.evaluate("window.scrollTo(0, 0)")     # advice card + tiles are at the top
            self.page.screenshot(path=str(self.screens / name), full_page=full_page)
            self.shots.add(name)

    def handle_full_alarm(self) -> None:
        full = self.page.locator("#alarm-full")
        if full.is_visible():
            title = self.page.locator("#alarm-full-title").inner_text()
            self.full_alarms.append(title)
            self.shot("07-alarm.png")
            self.page.locator("#alarm-full-ack").click()
            expect(full).to_be_hidden()

    def click(self, loc, attempts: int = 6) -> None:
        """Click, first dismissing any full-screen alarm that may pop up over the page."""
        for i in range(attempts):
            self.handle_full_alarm()
            try:
                loc.click(timeout=3000)
                return
            except Exception:
                if i == attempts - 1:
                    raise

    def obey_advice(self, on_advice=None) -> None:
        btn = self.page.locator("#advice-done")
        if not btn.is_visible():
            return
        txt = self.text("#advice-text") or ""
        if on_advice:
            on_advice(txt)
        try:
            btn.click(timeout=3000)
        except Exception:
            return             # the advice changed under us; it will be re-read next poll
        self.obeyed.append(txt)
        # wait until the app has moved past this instruction (avoid double-recording a move)
        try:
            self.page.wait_for_function(
                """(t) => { const b = document.querySelector('#advice-done');
                            const a = document.querySelector('#advice-text');
                            return !b || (a && a.textContent.trim() !== t); }""", arg=txt, timeout=8000)
        except Exception:
            pass

    def tick(self, on_advice=None) -> str | None:
        self.handle_full_alarm()
        title = self.text("#step-title")
        if title and (not self.titles or self.titles[-1] != title):
            self.titles.append(title)
        pit = _num(self.text("[data-testid=pit-temp]"))
        if pit is not None:
            self.pits.append(pit)
        adv = self.text("#advice-text")
        if adv and (not self.advice or self.advice[-1] != adv):
            self.advice.append(adv)
        self.obey_advice(on_advice)
        return title

    def until(self, target: str, timeout_s: float, on_tick=None, on_advice=None) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            title = self.tick(on_advice)
            if on_tick:
                on_tick(title)
            if title == target:
                return
            self.page.wait_for_timeout(POLL_MS)
        raise AssertionError(f"step {target!r} not reached in {timeout_s:.0f}s; titles seen {self.titles}, "
                             f"last advice {self.advice[-3:]}, last pit {self.pits[-3:]}")


def test_full_simulated_chicken_cook(page: Page, api, screens):
    t_start = time.monotonic()
    page.goto("/")

    # ---------------------------------------------------------------- empty state
    expect(page.get_by_role("heading", name="No cook running")).to_be_visible()
    start = page.locator("#start-cook")
    expect(start).to_be_visible()
    page.screenshot(path=str(screens / "01-empty.png"))
    start.click()

    # ---------------------------------------------------------------- new cook form
    expect(page.get_by_role("heading", name="New cook")).to_be_visible()
    page.locator("#nf-profile").select_option("whole_chicken")
    expect(page.locator("#nf-weight")).to_have_value("1.8")
    page.get_by_label("Simulator (practice)").check()
    expect(page.locator("#nf-sim")).to_be_visible()
    page.locator("#nf-speed").select_option("60")
    light = page.locator("#plan-light")
    expect(light).to_be_visible()
    expect(page.locator("#nf-plan")).to_contain_text("Light the fire")
    expect(light).not_to_have_text(re.compile(r"^\s*(--)?\s*$"))
    expect(page.locator("#nf-profile-info")).to_contain_text("170")
    page.screenshot(path=str(screens / "02-new-cook.png"), full_page=True)
    page.locator("#nf-start").click()

    # ---------------------------------------------------------------- prep
    title = page.locator("#step-title")
    expect(title).to_have_text("Prep", timeout=15_000)
    st = api.state()
    assert st["active"] and st["cook"]["profile"]["id"] == "whole_chicken" and st["sim"]["speed"] == 60
    cook_id = st["cook"]["id"]
    boxes = page.locator("#step [data-check]")
    n = boxes.count()
    assert n >= 2, "prep step should have a checklist"
    for i in range(n):
        cb = page.locator(f'#step [data-check="{i}"]')
        cb.click()
        expect(cb).to_be_checked()
    nxt = page.locator("#step-next")
    expect(nxt).to_have_text("Ready to light")
    nxt.click()

    owner = Owner(page, screens)

    # ---------------------------------------------------------------- light -> stabilise -> hold
    expect(title).to_have_text("Light the fire")
    expect(page.locator("[data-testid=pit-temp]")).to_be_visible()
    owner.until("Light the fire", 30)
    # wait for the first real reading so the screenshot shows a number
    expect(page.locator("[data-testid=pit-temp]")).to_have_text(NUM, timeout=30_000)
    owner.shot("03-light.png")

    def approach_shot(txt: str) -> None:
        if (page.locator("#step-title").inner_text() == "Bring it up to temperature"
                and re.search(r"close the (top|bottom) vent", txt, re.I)):
            owner.shot("04-approach-advice.png")

    owner.until("Bring it up to temperature", 180, on_advice=approach_shot)
    owner.until("Hold steady", 300, on_advice=approach_shot)
    owner.shot("05-hold.png")
    owner.until("Meat on", 300)

    # ---------------------------------------------------------------- meat on: alarm banner + ack
    # it needs the owner, so it is a full-screen alarm (the polling owner may already have pressed OK)
    if "Ready for the meat" not in owner.full_alarms:
        expect(page.locator("#alarm-full-title")).to_have_text("Ready for the meat", timeout=20_000)
        owner.handle_full_alarm()
    assert "Ready for the meat" in owner.full_alarms
    expect(page.locator('#alarm-banner .alarm-item[data-key="ready_for_meat"]')).to_have_count(0, timeout=10_000)
    assert all(a["key"] != "ready_for_meat" for a in api.state()["alarms"])

    expect(nxt).to_have_text("Meat is on")
    owner.click(nxt)

    # ---------------------------------------------------------------- cook until the done check
    cook_ticks = {"n": 0}

    def during_cook(t: str | None) -> None:
        if t == "Cook":
            cook_ticks["n"] += 1
            if cook_ticks["n"] == 25:
                owner.shot("06-cook-chart.png", full_page=True)

    owner.until("Cook", 60)
    owner.until("Done check", COOK_DEADLINE_S - (time.monotonic() - t_start), on_tick=during_cook)
    if "06-cook-chart.png" not in owner.shots:
        owner.shot("06-cook-chart.png", full_page=True)

    # chart, legend and vent log while the cook is still live
    expect(page.locator("#graph canvas").first).to_be_attached()
    legend = page.locator("#graph .g-probes")
    expect(legend).to_contain_text("Pit")
    expect(legend).to_contain_text("Meat")
    vent_items = page.locator("#vent-log li")
    expect(vent_items.first).to_be_visible(timeout=15_000)
    expect(page.locator("#vent-log li .badge.info", has_text="advised").first).to_be_visible()

    # ---------------------------------------------------------------- done check -> rest -> carve
    owner.handle_full_alarm()
    expect(nxt).to_have_text("It's done, rest it")
    owner.click(nxt)
    expect(title).to_have_text("Rest", timeout=15_000)
    owner.handle_full_alarm()
    # rest/carve tell you to shut the vents: obey once so the fire goes out
    owner.obey_advice()
    owner.handle_full_alarm()
    owner.shot("08-rest.png", full_page=True)
    expect(nxt).to_have_text("Ready to carve")
    owner.click(nxt)
    expect(title).to_have_text("Carve", timeout=15_000)
    owner.handle_full_alarm()
    dialogs: list[str] = []

    def on_dialog(d):
        dialogs.append(d.message)
        d.accept()

    page.on("dialog", on_dialog)
    expect(nxt).to_have_text("Finish cook")
    owner.click(nxt)
    page.wait_for_url(re.compile(rf"#/review/{cook_id}$"), timeout=15_000)
    assert dialogs and "Finish" in dialogs[0]

    # ---------------------------------------------------------------- assertions on what we saw
    for a, b in zip(["Light the fire", "Bring it up to temperature", "Hold steady", "Meat on", "Cook", "Done check"],
                    ["Bring it up to temperature", "Hold steady", "Meat on", "Cook", "Done check", None]):
        assert a in owner.titles, f"never saw step {a!r}: {owner.titles}"
        if b:
            assert owner.titles.index(a) < owner.titles.index(b), owner.titles
    assert len(owner.pits) > 20
    assert owner.pits[0] < 60, f"pit should start near ambient, got {owner.pits[:5]}"
    assert max(owner.pits) >= 150, f"pit never reached cooking temperature: max {max(owner.pits)}"
    top = next((i for i, a in enumerate(owner.advice) if re.search(r"close the top vent", a, re.I)), None)
    bottom = next((i for i, a in enumerate(owner.advice) if re.search(r"close the bottom vent", a, re.I)), None)
    assert top is not None, f"never advised closing the top vent: {owner.advice}"
    assert bottom is not None, f"never advised closing the bottom vent: {owner.advice}"
    assert top < bottom, "top vent should be closed down before the bottom on the way up"
    assert owner.obeyed, "never pressed the advice button"
    assert "04-approach-advice.png" in owner.shots, "no vent instruction seen while bringing it up to temperature"

    # cook is over and saved
    assert not api.state()["active"]
    rv = api.get(f"/api/cooks/{cook_id}")
    assert rv["cook"]["status"] == "finished"
    assert rv["summary"]["advised_moves"] >= 2
    assert rv["summary"]["pit_in_band_pct"] is not None

    # ---------------------------------------------------------------- review page
    expect(page.get_by_role("heading", name=re.compile("Whole chicken"))).to_be_visible()
    expect(page.locator("dt", has_text="Pit in band")).to_be_visible()
    expect(page.locator("dt:has-text('Pit in band') + dd")).to_have_text(re.compile(r"\d+(\.\d+)?%"))
    timeline = page.locator(".card", has=page.get_by_role("heading", name="Timeline"))
    expect(timeline).to_be_visible()
    assert timeline.locator("li").count() >= 6
    expect(timeline).to_contain_text("(advised)")
    expect(timeline).to_contain_text("meat on")
    expect(page.locator("#rchart canvas").first).to_be_attached(timeout=10_000)
    expect(page.locator("#toast")).to_be_hidden(timeout=5_000)    # keep the screenshot clean
    page.screenshot(path=str(screens / "09-review.png"), full_page=True)

    # ---------------------------------------------------------------- history
    page.goto("/#/history")
    hist = page.locator("#history-list")
    expect(hist).to_be_visible()
    row = hist.locator("li", has=page.locator(f'a[href="#/review/{cook_id}"]'))
    expect(row).to_have_count(1)
    expect(row).to_contain_text("Whole chicken")
    expect(row).to_contain_text("finished")
    page.screenshot(path=str(screens / "10-history.png"), full_page=True)
