"""README screenshots from a simulated brisket cook, at phone size.

    python scripts/demo_screens.py --out docs/screens

The simulator runs fast to the middle of the cook, then at normal speed for the pictures.
The striped simulation bar and badge are hidden in the pictures; the README says it is a demo cook.
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
PROBES = [{"probe": "p1", "role": "grate", "name": "Pit"}, {"probe": "p2", "role": "meat", "name": "Brisket flat"},
          {"probe": "p3", "role": "meat", "name": "Brisket point"}]
CLEAN = """() => { const st = document.createElement('style'); st.textContent = '.demo-hide{display:none!important}'; document.head.append(st);
  const hide = () => document.querySelectorAll('body *').forEach(e => { const t = (e.textContent || '').trim();
    if (/^SIMULATION\\b/i.test(t) && t.length < 80 || /^SIM\\s*×/.test(t) && t.length < 12) e.classList.add('demo-hide'); });
  hide(); new MutationObserver(hide).observe(document.body, { childList: true, subtree: true, characterData: true }); }"""


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(ROOT / "docs" / "screens"))
    out = Path(ap.parse_args().out)
    out.mkdir(parents=True, exist_ok=True)
    port = free_port()
    base = f"http://127.0.0.1:{port}"

    def req(method, path, body=None):
        r = urllib.request.Request(base + path, method=method, data=None if body is None else json.dumps(body).encode(),
                                   headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(r, timeout=15) as x:
            return json.loads(x.read() or "null")

    def drive(until, timeout=240, speed=600):
        req("POST", "/api/sim/speed", {"speed": speed})
        end = time.time() + timeout
        while time.time() < end:
            s = req("GET", "/api/state")
            if until(s):
                req("POST", "/api/sim/speed", {"speed": 1})
                return s
            if s["step"]["id"] == "meat_on" or s["step"].get("ready"):
                req("POST", "/api/action", {"kind": "next"})
            a = s["advice"]
            if a and a["action"] == "set_vent":
                req("POST", "/api/action", {"kind": "advice_done", "data": {"key": a["key"]}})
            time.sleep(0.1)
        raise SystemExit(f"demo state not reached: step {s['step']['id']}, pit {s['pit']['temp']}")

    def steady(s):
        pit, meat = s["probes"][0]["temp"], s["probes"][1]["temp"]
        return (s["times"]["meat_on_at"] and s["pit"]["lid"] == "closed" and pit and meat and 62 <= meat <= 71
                and abs(pit - s["pit"]["target"]) <= 3 and abs(pit - s["pit"]["temp"]) <= 1 and (s["probes"][1]["rate_per_h"] or 0) > 1)

    # a time zone where the cook starts at about six in the morning
    ahead = (6 - datetime.now(timezone.utc).hour + 12) % 24 - 12
    tz = "Etc/GMT" + (f"{-ahead:+d}" if ahead else "")
    env = {k: v for k, v in os.environ.items() if k not in ("SUPERVISOR_TOKEN", "HASSIO_TOKEN", "HA_URL", "HA_TOKEN")}
    with tempfile.TemporaryDirectory() as data:
        srv = subprocess.Popen([sys.executable, "-m", "bbq", "--host", "127.0.0.1", "--port", str(port), "--data", data],
                               cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            for _ in range(150):
                try:
                    req("GET", "/healthz")
                    break
                except OSError:
                    time.sleep(0.2)
            req("POST", "/api/cooks", {"profile_id": "brisket_low_slow", "source": "sim", "sim": {"speed": 1, "seed": 5},
                                       "weight_kg": 5, "eat_by": time.time() + 15 * 3600, "probes": PROBES, "fuel": {"kind": "lump", "lump_kg": 5}})
            req("POST", "/api/action", {"kind": "next"})
            s = drive(steady)
            print("pit", s["pit"]["temp"], "meat", s["probes"][1]["temp"], s["probes"][2]["temp"], "|", s["advice"]["message"])
            with sync_playwright() as pw:
                b = pw.chromium.launch()
                for scheme in ("dark", "light"):
                    ctx = b.new_context(color_scheme=scheme, viewport={"width": 390, "height": 844}, device_scale_factor=2,
                                        is_mobile=True, has_touch=True, locale="en-AU", timezone_id=tz)
                    p = ctx.new_page()

                    def shot(name, sel=None):
                        p.wait_for_timeout(600)
                        p.evaluate("(q) => { const e = q && document.querySelector(q); const h = document.querySelector('header'); scrollTo(0, e ? e.getBoundingClientRect().top + scrollY - (h ? h.getBoundingClientRect().height : 56) - 4 : 0); }", sel)
                        p.wait_for_timeout(600)
                        p.screenshot(path=str(out / f"{name}-{scheme}.png"))

                    req("POST", "/api/action", {"kind": "ack_all"})
                    p.goto(base + "/")
                    p.evaluate(CLEAN)
                    p.wait_for_selector("#graph canvas", state="attached")
                    p.evaluate("document.querySelector('#alarm-full').hidden = true")
                    shot("cook")
                    p.locator('#graph [data-range="all"]').click()
                    shot("graph", ".graph-card")
                    shot("charcoal", "#fuel")
                    p.goto(base + "/#/cooks")
                    p.wait_for_selector(".cooklist li")
                    shot("cooks")
                    ctx.close()
                b.close()
        finally:
            srv.terminate()
            srv.wait(15)


if __name__ == "__main__":
    main()
