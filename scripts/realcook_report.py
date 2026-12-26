"""The 25 Dec real cook replayed through the engine: what it says, and when.

    python scripts/realcook_report.py > docs/REALCOOK_REPLAY.md
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "bbq_cook"), str(ROOT)]
from tests.test_v1 import RealCook, at, hms  # noqa: E402

print("""# The 25 Dec 2026 cook, replayed

Real probe history (`realcook/probes-20261225.csv`), pit target 135 °C, both vents wide open and left there, relit
from hot coals. The pit went from 135 °C at 09:14 to 187 °C at 09:21. Live, 0.3.0 said "close top to 30%" at 09:15 and
its urgent advice came at 09:17:40: bottom to 40 mm only. (The replay assumes the vents and target; they aren't in the export.)

## If nobody touches the vents

| Time | Raw pit | Urgency | Advice |
|---|---|---|---|""")
r = RealCook("09:12:30", {"p1": "grate", "p2": "meat"}, 135).to("09:23:30")
raw = {hms(t): v for t, p, v in r.rows if p == "p1" and v is not None}


def pit(t):
    return max((k, v) for k, v in raw.items() if k <= hms(t))[1]


for t, a in r.log:
    print(f"| {hms(t)} | {pit(t):.0f} °C | {a.severity} | {a.message} |")
print("\n## If he then shuts the top vent (bottom 10 mm, top 0 %) at 09:22\n\n| Time | Raw pit | Advice |\n|---|---|---|")
r = RealCook("09:12:30", {"p1": "grate", "p2": "meat"}, 135).to("09:22:00")
r.e.act("vents", {"bottom_mm": 10, "top_pct": 0}, r.t)
n = len(r.log)
r.to("09:52:00")
for t, a in r.log[n:]:
    print(f"| {hms(t)} | {pit(t):.0f} °C | {a.message} |")
assert at("09:14:30") > 0

from tests.test_fire import clock, cook, trace  # noqa: E402

print("""
## The slow fade later that morning

Not in the export: pit values are the ones noted during the cook, joined by straight lines. 20 mm / 20 %, target 135 °C,
and an amount left (2.7 kg) that was only a planning figure.

| Time | Advice |
|---|---|""")
e = cook(target=135, kg=2.7, start="10:00", vents=(20, 20))
for t, a in trace(e, [("10:00", 140), ("10:44", 134), ("10:52", 127), ("11:36", 112), ("12:01", 95)])[0]:
    if t >= clock("10:44"):
        print(f"| {t // 3600:02d}:{t % 3600 // 60:02d} | {a.message} |")
