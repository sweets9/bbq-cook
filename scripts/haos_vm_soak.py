"""THROWAWAY test VM only: real-time soak of the installed add-on (sim cook at x1).

Samples the Supervisor's container stats (/addons/<slug>/stats) every 30 s and reports memory
and CPU; fails if memory grows by more than 15 MB from the 5-minute mark to the end.

    python scripts/haos_vm_soak.py --ha http://127.0.0.1:18080 --token-file tok.json --slug SLUG --minutes 30
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from haos_vm_test import HA, fresh_token  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ha", required=True)
    ap.add_argument("--token-file", required=True)
    ap.add_argument("--slug", required=True)
    ap.add_argument("--minutes", type=float, default=30)
    a = ap.parse_args()
    ha = HA(a.ha, fresh_token(a.ha, a.token_file), a.slug)
    ing = ha.ingress()
    if ing.get("api/state")["active"]:
        ing.post("api/action", {"kind": "abort"})
    cid = ing.post("api/cooks", {"profile_id": "brisket_low_slow", "source": "sim", "sim": {"speed": 1, "seed": 21}})["id"]
    ing.post("api/action", {"kind": "goto", "data": {"step": "light"}})
    t0 = time.time()
    samples = []
    while time.time() - t0 < a.minutes * 60:
        if len(samples) % 20 == 19:
            ha.refresh(a.token_file)
        s = ha.sup(f"/addons/{a.slug}/stats")
        st = ha.state("sensor.bbq_cook_pit_temperature")
        samples.append((time.time() - t0, s["memory_usage"] / 2**20, s["cpu_percent"], st["state"] if st else None))
        print(f"{samples[-1][0]:7.0f}s  mem {samples[-1][1]:6.1f} MB  cpu {samples[-1][2]:5.1f}%  pit {samples[-1][3]}",
              flush=True)
        if len(samples) % 10 == 0:                   # someone opens the panel now and then
            ha.ingress().get("api/state")
        time.sleep(30)
    ha.refresh(a.token_file)
    ing = ha.ingress()
    alive = ing.get("api/state")
    ing.post("api/action", {"kind": "abort"})
    base = [m for t, m, c, _ in samples if t >= 300][:1] or [samples[0][1]]
    end = samples[-1][1]
    cpu = sum(c for _, _, c, _ in samples) / len(samples)
    print(f"\nsoak {a.minutes:g} min, cook {cid}: memory {samples[0][1]:.1f} -> {base[0]:.1f} (5 min) -> {end:.1f} MB, "
          f"max {max(m for _, m, _, _ in samples):.1f} MB; CPU avg {cpu:.1f}% (of the VM's 4 vCPU); "
          f"cook still active at the end: {alive['active']}")
    ok = alive["active"] and end - base[0] < 15
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
