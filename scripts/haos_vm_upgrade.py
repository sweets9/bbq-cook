"""Prove an upgrade on the THROWAWAY HAOS test VM: a cook in progress on the installed old version, then the
Supervisor updates the app, then everything must still be there. Never point this at a household HA.

    python scripts/haos_vm_upgrade.py --ha http://127.0.0.1:18080 --token-file tok.json --slug SLUG \
        --publish "git push ..." --to 1.0.0

--publish is the command that makes the new version visible in the test repository."""
from __future__ import annotations

import argparse
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from haos_vm_test import HA, RESULTS, check, fresh_token, wait  # noqa: E402

SENSORS = {f"p{i}": f"sensor.inkbird_bbq_temperature_probe_{i}" for i in range(1, 5)}
PROBES = [{"probe": "p1", "role": "grate", "name": "Pit"}, {"probe": "p2", "role": "meat", "name": "Neck"},
          {"probe": "p3", "role": "unused", "name": ""}, {"probe": "p4", "role": "meat", "name": "Point"}]


def main() -> int:
    ap = argparse.ArgumentParser()
    for a in ("--ha", "--token-file", "--slug", "--publish", "--to"):
        ap.add_argument(a, required=True)
    a = ap.parse_args()
    ha = HA(a.ha, fresh_token(a.ha, a.token_file), a.slug)
    temps = {"p1": 128.0, "p2": 41.0, "p4": 121.2}
    stop = threading.Event()

    def put(p: str, v: float) -> None:
        ha.c.post(f"{ha.base}/api/states/{SENSORS[p]}", headers=ha.h, json={
            "state": f"{v:.2f}", "attributes": {"unit_of_measurement": "°C", "device_class": "temperature"}})

    def inkbird() -> None:                       # a fake Inkbird: p4 was "unplugged", so it never updates again
        put("p4", temps["p4"])
        n = 0
        while not stop.is_set():
            n += 1
            try:
                put("p1", temps["p1"] + (n % 5) * 0.3)
                put("p2", temps["p2"] + n * 0.02)
            except Exception:  # noqa: BLE001 - HA busy for a moment
                pass
            stop.wait(5)
    threading.Thread(target=inkbird, daemon=True).start()
    time.sleep(2)
    v0 = ha.sup(f"/addons/{a.slug}/info")["version"]
    ing = ha.ingress()
    if ing.get("api/state")["active"]:
        ing.post("api/action", {"kind": "abort"})
    ing.put("api/settings", {"kk_size": "21", "probes": PROBES, "ha": {"mapping": [
        {"probe": p, "entity_id": e, "kind": "celsius", "index": 0, "scale": 1, "offset": 0, "attribute": ""} for p, e in SENSORS.items()]}})
    prof = ing.get("api/profiles/pork_ribs")
    prof["pit"]["target"] = 129
    ing.put("api/profiles/pork_ribs", prof)
    cid = ing.post("api/cooks", {"profile_id": "pork_shoulder", "source": "ha", "weight_kg": 3.4, "fuel_kg": 5, "probes": PROBES})["id"]
    for kind, data in (("goto", {"step": "light"}), ("vents", {"bottom_mm": 13, "top_pct": 22}), ("goto", {"step": "cook"}),
                       ("set_target", {"target": 133}), ("note", {"text": "cherry wood"})):
        ing.post("api/action", {"kind": kind, "data": data})
    check(wait(lambda: ing.get("api/state")["pit"]["temp"], 60), f"on {v0}: cook {cid} running from Home Assistant sensors")
    time.sleep(20)
    before = ing.get("api/state")
    cooks0, n0 = ing.get("api/cooks"), len(ing.get(f"api/cooks/{cid}/readings?max_points=0")["ts"])
    set0 = ing.get("api/settings")
    ents0 = {e for e in ha.states() if "bbq_cook" in e}

    subprocess.run(a.publish, shell=True, check=True)
    ha.refresh(a.token_file)
    ha.sup("/store/reload", "post")
    ok = wait(lambda: ha.sup(f"/addons/{a.slug}/info").get("version_latest") == a.to, 120, 3)
    check(ok, f"Supervisor offers {a.to}")
    t0 = time.time()
    r = ha.sup(f"/store/addons/{a.slug}/update", "post", {"background": False})
    print("update call:", str(r)[:200], flush=True)
    check(wait(lambda: ha.sup(f"/addons/{a.slug}/info")["version"] == a.to and ha.sup(f"/addons/{a.slug}/info")["state"] == "started", 600, 3),
          f"updated {v0} -> {a.to} and started in {time.time() - t0:.0f} s (built on the VM)")
    ha.refresh(a.token_file)
    ing = ha.ingress()
    after = wait(lambda: (lambda s: s if s.get("active") and s["pit"]["temp"] else None)(ing.get("api/state")), 90)
    check(ing.get("healthz")["version"] == a.to, "healthz reports the new version")
    check(after and after["cook"]["id"] == cid, "the same cook is still active")
    if not after:
        print(ha.sup(f"/addons/{a.slug}/logs"))
        return 1
    for name, f in {"step": lambda s: s["step"]["id"], "steps": lambda s: s["steps"], "vents": lambda s: (s["vents"]["bottom_mm"], s["vents"]["top_pct"]),
                    "target": lambda s: s["pit"]["target"], "times": lambda s: s["times"], "fuel loaded": lambda s: s["fuel"]["loaded_kg"],
                    "probe roles": lambda s: [(p["probe"], p["role"], p["name"]) for p in s["probes"]], "weight and eat-by": lambda s: (s["cook"]["weight_kg"], s["cook"]["eat_by"])}.items():
        check(f(before) == f(after), f"kept: {name} = {str(f(after))[:110]}")
    check(abs(before["fuel"]["left_kg"] - after["fuel"]["left_kg"]) < 0.1, f"kept: charcoal estimate {before['fuel']['left_kg']} -> {after['fuel']['left_kg']} kg")
    s1 = ing.get("api/settings")
    check(s1["ha"]["mapping"] == set0["ha"]["mapping"] and s1["kk_size"] == "21" and s1["notify"]["ha_services"] == set0["notify"]["ha_services"], "kept: probe mapping, Komodo size, phone")
    check(ing.get("api/profiles/pork_ribs")["pit"]["target"] == 129, "kept: his edited profile")
    check({c["id"] for c in cooks0} <= {c["id"] for c in ing.get("api/cooks")}, f"kept: all {len(cooks0)} cooks in history")
    check(len(ing.get(f"api/cooks/{cid}/readings?max_points=0")["ts"]) > n0, "readings continue in the same cook")
    ents1 = {e for e in ha.states() if "bbq_cook" in e}
    check(ents0 <= ents1, f"every entity id kept ({len(ents0)} before, {len(ents1)} after; new: {sorted(ents1 - ents0)})")
    check(wait(lambda: abs(float(ha.state("sensor.bbq_cook_pit_temperature")["state"]) - 128.6) < 3, 40), "pit entity is live")

    # new in 1.0, against real Home Assistant
    ing.post("api/action", {"kind": "probes", "data": {"probes": [{**p, "name": "Shoulder"} if p["probe"] == "p2" else p for p in PROBES]}})
    st = ing.get("api/state")
    check(st["probes"][1]["name"] == "Shoulder" and st["cook"]["id"] == cid, "probe renamed mid-cook, same cook")
    print("waiting for the unplugged probe to be recognised (its value is over 100 °C and silent for 5+ minutes)", flush=True)
    temps["p1"] = 145.0                                                    # the pit moves, the unplugged probe cannot
    got = wait(lambda: ing.get("api/state")["probes"][3]["quality"] == "frozen", 420, 5)
    p4 = ing.get("api/state")["probes"][3]
    check(got and p4["temp"] is None, f"unplugged probe still showing {ha.state(SENSORS['p4'])['state']} in HA is marked '{p4['quality']}', not shown as live")
    ing.post("api/action", {"kind": "finish"})
    stop.set()
    bad = [w for ok, w in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(bad)}/{len(RESULTS)} checks passed")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
