"""Run closed-loop simulated cooks and print stats (tuning aid).
Usage: python scripts/closedloop.py [n_seeds] [profile] [mode] [hours]"""
import sys, time
from collections import Counter
from bbq.closedloop import run, hold_stats, load_profile

n = int(sys.argv[1]) if len(sys.argv) > 1 else 5
pid = sys.argv[2] if len(sys.argv) > 2 else "brisket_low_slow"
mode = sys.argv[3] if len(sys.argv) > 3 else "obey"
hours = float(sys.argv[4]) if len(sys.argv) > 4 else 12
tgt = load_profile(pid)["pit"]["target"]
for seed in range(1, n + 1):
    t = time.time()
    r = run(seed=seed, profile_id=pid, hours=hours, mode=mode)
    hs = hold_stats(r, tgt)
    rules = Counter(m["rule"] for m in r.advised_moves)
    keys = Counter(n["key"] for n in r.notifications)
    print(f"seed {seed}: moves {len(r.advised_moves)} {dict(rules)} | stab {hs.get('stabilised_h', 0):.2f}h "
          f"in-band {hs.get('frac_in', 0):.3f} min {hs.get('min', 0):.0f} max {hs.get('max', 0):.0f} "
          f"ovs_open {r.max_overshoot_after_open:.1f} | step {r.final_step} | notes {dict(keys)} "
          f"| err {r.errors} | {time.time()-t:.1f}s")
