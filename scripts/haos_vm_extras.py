"""THROWAWAY test VM only: HA backup with the add-on (backup_pre snapshot under AppArmor), and the
DOCS.md dashboard card rendered in a NEW test dashboard (never the default one).

    python scripts/haos_vm_extras.py --ha URL --token-file tok.json --slug SLUG --user test \
        --password-file pw.txt --out test-results/screens/haos
"""
from __future__ import annotations

import argparse
import re
import sys
import time
from pathlib import Path

import json
import subprocess
from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).parent))
from haos_vm_test import HA, RESULTS, check, fresh_token  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ha", required=True)
    ap.add_argument("--token-file", required=True)
    ap.add_argument("--slug", required=True)
    ap.add_argument("--user", required=True)
    ap.add_argument("--password-file", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    ha = HA(a.ha, fresh_token(a.ha, a.token_file), a.slug)

    # ---- backup: partial backup of just the add-on, hot
    t0 = time.time()
    r = ha.sup("/backups/new/partial", "post", {"name": "bbq-test", "addons": [a.slug], "homeassistant": False})
    slug = (r or {}).get("slug")
    check(bool(slug), f"HA partial backup with the add-on created in {time.time() - t0:.1f} s: {r}")
    if slug:
        info = ha.sup(f"/backups/{slug}/info")
        apps = info.get("addons") or info.get("apps") or []
        check(any(x.get("slug") == a.slug for x in apps), f"backup contains the add-on ({info.get('size')} MB)")
        ha.sup(f"/backups/{slug}", "delete")
    sup_log = ha.c.get(f"{ha.base}/api/hassio/supervisor/logs", headers=ha.h).text
    tail = sup_log[sup_log.rfind("bbq-test") - 4000:] if "bbq-test" in sup_log else sup_log[-6000:]
    bad = [ln for ln in tail.splitlines() if a.slug in ln and ("ERROR" in ln or "rror" in ln and "pre" in ln)]
    check(not bad, f"no errors from the add-on's backup_pre in the Supervisor log {bad[:2]}")
    state = ha.sup(f"/addons/{a.slug}/info")["state"]
    check(state == "started", f"add-on still running after the hot backup ({state})")

    # ---- dashboard card from DOCS.md in a new test dashboard
    docs = (ROOT / "bbq_cook" / "DOCS.md").read_text()
    snippet = re.search(r"## Dashboard card.*?```yaml\n(.*?)```", docs, re.S).group(1)
    # YAML -> JSON with the system Python's PyYAML (kept out of the app's dependencies)
    card = json.loads(subprocess.run(["/usr/bin/python3", "-c", "import sys,json,yaml; print(json.dumps(yaml.safe_load(sys.stdin)))"],
                                     input=snippet, capture_output=True, text=True, check=True).stdout)
    res = ha.ws({"type": "lovelace/dashboards/create", "url_path": "bbq-test", "title": "BBQ test",
                 "mode": "storage", "show_in_sidebar": False, "require_admin": True})
    check("error" not in (res[0] or {}) or "already" in str(res[0]), f"test dashboard created: {str(res[0])[:80]}")
    res = ha.ws({"type": "lovelace/config/save", "url_path": "bbq-test",
                 "config": {"views": [{"title": "BBQ", "path": "bbq", "cards": [card]}]}})
    check(res[0] is None, "dashboard card YAML accepted by HA")
    pw_ = Path(a.password_file).read_text().strip()
    out = Path(a.out)
    errors: list[str] = []
    ing = ha.ingress()            # before Playwright: its sync API owns the event loop
    with sync_playwright() as pw:
        b = pw.chromium.launch()
        ctx = b.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=2, is_mobile=True,
                            has_touch=True, locale="en-AU", timezone_id="Australia/Adelaide")
        p = ctx.new_page()
        p.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
        p.goto(a.ha + "/")
        p.locator("input[name=username]").fill(a.user)
        p.locator("input[name=password]").fill(pw_)
        p.keyboard.press("Enter")
        p.wait_for_url(lambda u: "auth_callback" not in u and "/auth/" not in u, timeout=60_000)
        texts = {}
        for phase in ("idle", "cooking"):
            if phase == "cooking":
                ing.post("api/cooks", {"profile_id": "whole_chicken", "source": "sim", "sim": {"speed": 60, "seed": 4}})
                ing.post("api/action", {"kind": "vents", "data": {"bottom_mm": 5, "top_pct": 10}})
                ing.post("api/action", {"kind": "goto", "data": {"step": "light"}})
                time.sleep(25)
            p.goto(a.ha + "/bbq-test/bbq")
            p.wait_for_timeout(6000)
            p.screenshot(path=str(out / f"ha-dashboard-card-{phase}.png"), full_page=True)
            texts[phase] = p.evaluate("() => { const walk = (n) => n.shadowRoot ? walk(n.shadowRoot) + [...n.shadowRoot.children].map(walk).join(' ') : ''; return document.body.innerText + walk(document.querySelector('home-assistant')); }")
        ing.post("api/action", {"kind": "abort"})
        b.close()
    bad = [e for e in errors if "Custom element" in e or "Configuration error" in e]
    check(not bad, f"card renders without configuration errors {bad[:2]}")
    for phase, t in texts.items():
        check("non-numeric" not in t and "Entity not available" not in t, f"card shows no entity warnings ({phase})")
    ha.ws({"type": "lovelace/dashboards/delete", "dashboard_id": "bbq_test"})
    fails = [w for ok, w in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(fails)}/{len(RESULTS)} checks passed")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
