"""THROWAWAY test VM only: availability on stop, then a hard power cut mid-cook.

    python scripts/haos_vm_powercut.py --ha http://127.0.0.1:18080 --token-file tok.json --slug SLUG \
        --reset-cmd "docker exec haos-test perl /w/mon.pl system_reset"
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from haos_vm_test import HA, RESULTS, check, fresh_token, wait  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ha", required=True)
    ap.add_argument("--token-file", required=True)
    ap.add_argument("--slug", required=True)
    ap.add_argument("--reset-cmd", required=True)
    a = ap.parse_args()
    ha = HA(a.ha, fresh_token(a.ha, a.token_file), a.slug)

    # --- availability: stop the add-on -> entities unavailable; start -> available
    ha.sup(f"/addons/{a.slug}/stop", "post")
    check(wait(lambda: ha.state("sensor.bbq_cook_step")["state"] == "unavailable", 20),
          "add-on stopped -> sensor.bbq_cook_step unavailable (availability topic)")
    ha.sup(f"/addons/{a.slug}/start", "post")
    check(wait(lambda: ha.state("sensor.bbq_cook_step")["state"] != "unavailable", 60), "started -> available")

    # --- power cut mid-cook
    ing = wait(lambda: ha.ingress(), 30)
    st = ing.get("api/state")
    if st["active"]:
        ing.post("api/action", {"kind": "abort"})
    cid = ing.post("api/cooks", {"profile_id": "brisket_low_slow", "source": "sim", "sim": {"speed": 60, "seed": 11}})["id"]
    ing.post("api/action", {"kind": "goto", "data": {"step": "light"}})
    ing.post("api/action", {"kind": "advice_done", "data": {}})
    time.sleep(15)
    before = ing.get("api/state")
    n_before = len(ing.get(f"api/cooks/{cid}/events"))
    print(f"before cut: step={before['step']['id']} vents={before['vents']} sim_t={before['now']:.0f} events={n_before}")
    subprocess.run(a.reset_cmd, shell=True, check=True, capture_output=True, timeout=60)
    t0 = time.time()
    time.sleep(10)
    back = wait(lambda: ha.state("sensor.bbq_cook_step") and ha.state("sensor.bbq_cook_step")["state"]
                not in ("unavailable", "unknown"), 600, 3)
    check(bool(back), f"HA + add-on back after power cut ({time.time() - t0:.0f} s, boot: auto)")
    ing = wait(lambda: ha.ingress(), 120, 3)
    after = wait(lambda: (s := ing.get("api/state"))["active"] and s, 120, 2)
    check(bool(after) and after["cook"]["id"] == cid, f"cook {cid} still active after the power cut")
    if after:
        check(after["step"]["id"] == before["step"]["id"], f"same step ({after['step']['id']})")
        check(after["vents"]["bottom_mm"] == before["vents"]["bottom_mm"]
              and after["vents"]["top_pct"] == before["vents"]["top_pct"], f"vents kept ({after['vents']})")
        check(after["now"] >= before["now"] - 120, f"sim clock continued (lost at most 2 s of saves): "
                                                   f"{before['now']:.0f} -> {after['now']:.0f}")
        ev = ing.get(f"api/cooks/{cid}/events?kinds=resume")
        check(len(ev) >= 1, "resume event logged")
        al = ing.get(f"api/cooks/{cid}/events?kinds=alarm")
        keys = [e["data"].get("key") for e in al]
        check(len(keys) == len(set((e["data"].get("key"), e["data"].get("level"), e["data"].get("reason"))
                                   for e in al)), f"no alarm repeated after the cut ({len(keys)} alarm events)")
        ing.post("api/action", {"kind": "abort"})
    bad = [w for ok, w in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(bad)}/{len(RESULTS)} checks passed")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
