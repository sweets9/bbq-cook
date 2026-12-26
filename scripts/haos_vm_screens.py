"""THROWAWAY test VM only: screenshots of the BBQ Cook panel inside the real HA frontend.

Logs in to the test VM's HA with the throwaway test user, opens the sidebar panel (the app
is in HA's ingress iframe), and takes 390x844 phone screenshots in light and dark.

    python scripts/haos_vm_screens.py --ha http://127.0.0.1:18080 --user test --password-file pw.txt \
        --panel a2411044_bbq_cook --out test-results/screens/haos
"""
from __future__ import annotations

import argparse
from pathlib import Path

from playwright.sync_api import sync_playwright

PHONE = dict(viewport={"width": 390, "height": 844}, device_scale_factor=2, is_mobile=True, has_touch=True,
             locale="en-AU", timezone_id="Australia/Adelaide")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ha", required=True)
    ap.add_argument("--user", required=True)
    ap.add_argument("--password-file", required=True)
    ap.add_argument("--panel", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    pw_ = Path(a.password_file).read_text().strip()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    errors: list[str] = []
    with sync_playwright() as pw:
        b = pw.chromium.launch()
        for scheme in ("light", "dark"):
            ctx = b.new_context(color_scheme=scheme, **PHONE)
            p = ctx.new_page()
            p.on("console", lambda m: errors.append(f"{scheme}: {m.text}") if m.type == "error" else None)
            p.goto(a.ha + "/")
            p.locator("input[name=username]").fill(a.user)
            p.locator("input[name=password]").fill(pw_)
            p.keyboard.press("Enter")
            p.wait_for_url(lambda u: "auth_callback" not in u and "/auth/" not in u and "onboarding" not in u, timeout=60_000)
            p.wait_for_timeout(2000)
            p.goto(f"{a.ha}/{a.panel}")
            frame = None
            for _ in range(60):
                frame = next((f for f in p.frames if "hassio_ingress" in f.url), None)
                if frame:
                    break
                p.wait_for_timeout(500)
            assert frame, "ingress iframe not found"
            frame.wait_for_selector("#main .card", timeout=30_000)
            p.wait_for_timeout(3000)
            p.screenshot(path=str(out / f"ha-panel-cook-{scheme}.png"))
            if frame.locator(".graph-card").count():
                frame.locator(".graph-card").evaluate("e => e.scrollIntoView()")
                p.wait_for_timeout(1500)
                p.screenshot(path=str(out / f"ha-panel-graph-{scheme}.png"))
            frame.locator("a[data-tab=settings]").click()
            frame.wait_for_selector("#ha-status", timeout=15_000)
            p.wait_for_timeout(2500)
            p.screenshot(path=str(out / f"ha-panel-settings-{scheme}.png"))
            frame.locator("#nt-list").scroll_into_view_if_needed()
            p.wait_for_timeout(500)
            p.screenshot(path=str(out / f"ha-panel-settings-notify-{scheme}.png"))
            frame.locator("[data-pick=p1]").click()
            frame.wait_for_selector(".pick-item, .pick-list li", timeout=15_000)
            p.wait_for_timeout(1500)
            p.screenshot(path=str(out / f"ha-panel-entity-picker-{scheme}.png"))
            frame.locator("a[data-tab=history]").click()
            p.wait_for_timeout(1500)
            p.screenshot(path=str(out / f"ha-panel-history-{scheme}.png"))
            # the HA device page with the BBQ Cook entities
            ctx.close()
        b.close()
    print("screens in", out)
    print("console errors:", errors or "none")


if __name__ == "__main__":
    main()
