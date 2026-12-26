"""Regenerate the replay fixtures in tests/fixtures (deterministic)."""
import csv
import json
import math
import random
from pathlib import Path

from bbq.closedloop import run

OUT = Path(__file__).resolve().parent.parent / "tests" / "fixtures"
HEADER = ["type", "ts", "local_time", "probe", "role", "name", "temp_c", "quality", "event_kind", "event_data"]
ROLES = {"p1": ("grate", "Pit"), "p2": ("meat", "Flat"), "p3": ("meat", "Point"), "p4": ("exhaust", "Exhaust")}


def write(path, readings, events):
    rows = [("reading", r[0], r[1], r[2], r[3], "", "") for r in readings]
    rows += [("event", e["ts"], "", None, "", e["kind"], json.dumps(e["data"])) for e in events]
    rows.sort(key=lambda r: (r[1], r[0] != "event"))
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(HEADER)
        for typ, ts, probe, temp, q, kind, data in rows:
            role, name = ROLES.get(probe, ("", ""))
            w.writerow([typ, f"{ts:.1f}", "", probe, role, name, "" if temp is None else f"{temp:.1f}", q, kind, data])


def synthetic_stall():
    """Hand-made brisket: pit ramps to 125 and holds; meat rises, stalls 65-70 C
    from 5 h to 8.5 h after meat-on, then climbs to 95 C. One probe dropout."""
    rng = random.Random(42)
    t0 = 1_760_000_000.0
    readings, events = [], []
    events.append({"ts": t0, "kind": "step", "data": {"from": "prep", "to": "light", "auto": False}})
    meat_on = t0 + 1.5 * 3600
    events.append({"ts": meat_on, "kind": "step", "data": {"from": "meat_on", "to": "cook", "auto": False}})
    for i in range(int(14 * 3600 / 30)):
        t = t0 + i * 30
        h = (t - t0) / 3600
        pit = 20 + 105 * min(1.0, h / 0.6) + rng.gauss(0, 0.4)
        if meat_on <= t <= meat_on + 60:
            pit -= 40                                       # lid open for meat on
        readings.append((t, "p1", round(pit, 1), "ok"))
        if t < meat_on:
            meat = 20.0
        else:
            m = (t - meat_on) / 3600
            if m < 5:
                meat = 4 + 61 * (1 - math.exp(-m / 2.0)) / (1 - math.exp(-2.5))
            elif m < 8.5:
                meat = 65 + 5 * (m - 5) / 3.5               # the stall: ~1.4 C/h
            else:
                meat = min(97.0, 70 + 8 * (m - 8.5))
        q = "ok"
        if 7.0 * 3600 <= t - t0 <= 7.0 * 3600 + 300:
            readings.append((t, "p2", None, "unavailable"))  # 5 min dropout
            continue
        readings.append((t, "p2", round(meat + rng.gauss(0, 0.05), 1), q))
    write(OUT / "synthetic_stall.csv", readings, events)


def recorded_sim():
    rec = []
    r = run(seed=3, hours=13, finish=True, record=rec)
    t0 = rec[0].ts
    readings = [(x.ts, x.probe, x.temp_c, x.quality) for x in rec
                if int(round((x.ts - t0) / 15)) % 2 == 0]           # every 30 s to keep it small
    events = [e for e in r.events if e["kind"] in ("step", "vent", "wrap", "meat_on", "fuel", "tender_check")]
    write(OUT / "brisket_sim_seed3.csv", readings, events)


if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    synthetic_stall()
    recorded_sim()
    for f in sorted(OUT.glob("*.csv")):
        print(f.name, f.stat().st_size)
