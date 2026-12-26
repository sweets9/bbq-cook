"""Print a timeline of one closed-loop run. Usage: trace.py seed [profile] [hours] [every_min]"""
import sys
from bbq.closedloop import run
seed = int(sys.argv[1]); pid = sys.argv[2] if len(sys.argv) > 2 else "brisket_low_slow"
hours = float(sys.argv[3]) if len(sys.argv) > 3 else 12; every = float(sys.argv[4]) if len(sys.argv) > 4 else 10
from bbq.closedloop import load_profile
r = run(seed=seed, profile_id=pid, hours=hours, weight=load_profile(pid)["default_weight_kg"], finish=(pid != "brisket_low_slow"))
t0 = r.pit_true[0][0]
evs = sorted(r.events, key=lambda e: e["ts"])
nxt = 0
ei = 0
for (t, pit, step) in r.pit_true:
    while ei < len(evs) and evs[ei]["ts"] <= t:
        e = evs[ei]; ei += 1
        d = e["data"]
        if e["kind"] == "advice":
            if d["action"] in ("none", "wait"): continue
            s = f"ADVICE {d['rule']} {d['message']}"
        elif e["kind"] == "vent": s = f"VENT b{d['bottom_mm']:g} t{d['top_pct']:g} (pit {d['pit']})"
        elif e["kind"] == "alarm": s = f"ALARM {d['reason']} {d['key']}: {d['message'][:90]}"
        else: s = f"{e['kind'].upper()} {d}"
        print(f"   {(e['ts']-t0)/3600:6.2f}h  {s}")
    if t >= nxt:
        nxt = t + every * 60
        print(f"{(t-t0)/3600:6.2f}h pit {pit:6.1f} {step}")
