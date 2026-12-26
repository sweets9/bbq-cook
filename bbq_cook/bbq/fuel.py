"""Charcoal: heat beads (briquettes), lump, or a mix. By weight or by count.

Everything the engine calculates is in kg of *lump equivalent*: 1 kg of lump counts as 1, and
`BEAD_KG_PER_LUMP_KG` kg of briquettes give about the same heat as 1 kg of lump (briquettes carry
binder, ash and minerals). That ratio, the default bead weight and the burn rate are estimates;
the owner weighs his own beads (settings) and his own cooks correct the burn rate:

    used = loaded + added - left over (measured)      factor = used / what the model expected

The suggestion for the next cook is multiplied by the median factor of his last cooks.
"""
from __future__ import annotations

from statistics import median
from typing import Optional

TYPES = ("beads", "lump", "mix")
DEFAULT_BEAD_G = 25.0             # generic pillow briquette; weigh yours (Settings, Charcoal)
BEAD_KG_PER_LUMP_KG = 1.3         # kg of beads for the heat of 1 kg of lump (estimate)
HISTORY_KEY, STOCK_KEY = "fuel_history", "fuel_stock"
KEEP = 20


def bead_g(settings: Optional[dict]) -> float:
    v = float(((settings or {}).get("fuel") or {}).get("bead_g") or DEFAULT_BEAD_G)
    return min(200.0, max(5.0, v))


def parse(d: dict, bead: float) -> dict:
    """{"lump_kg", "beads_kg", "beads"} -> kg of each. `beads` is a count. Raises ValueError."""
    def num(k: str) -> float:
        v = d.get(k)
        v = 0.0 if v in (None, "") else float(v)
        if not 0 <= v <= (2000 if k == "beads" else 50):
            raise ValueError("That charcoal amount doesn't look right.")
        return v
    beads_kg = num("beads_kg") + num("beads") * bead / 1000.0
    return {"lump_kg": round(num("lump_kg"), 3), "beads_kg": round(beads_kg, 3)}


def lump_eq(a: dict) -> float:
    return (a.get("lump_kg") or 0.0) + (a.get("beads_kg") or 0.0) / BEAD_KG_PER_LUMP_KG


def split(eq_kg: float, kind: str) -> dict:
    """A lump-equivalent amount as real charcoal of the chosen kind (a mix is half the heat each)."""
    if kind == "beads":
        return {"lump_kg": 0.0, "beads_kg": eq_kg * BEAD_KG_PER_LUMP_KG}
    if kind == "mix":
        return {"lump_kg": eq_kg / 2, "beads_kg": eq_kg / 2 * BEAD_KG_PER_LUMP_KG}
    return {"lump_kg": eq_kg, "beads_kg": 0.0}


def count(beads_kg: float, bead: float) -> int:
    return int(round(beads_kg * 1000.0 / bead))


def describe(a: dict, bead: float) -> str:
    out = []
    if a.get("beads_kg", 0) > 0.005:
        out.append(f"about {count(a['beads_kg'], bead)} heat beads ({a['beads_kg']:.1f} kg)")
    if a.get("lump_kg", 0) > 0.005:
        out.append(f"about {a['lump_kg']:.1f} kg of lump")
    return " and ".join(out).replace("and about", "and") or "no charcoal"


def suggest(eq_kg: float, kind: str, bead: float, stock: Optional[dict]) -> dict:
    """What to load for a cook that needs `eq_kg`, and how much of it is new charcoal if the
    leftovers in the firebox are reused."""
    kind = kind if kind in TYPES else "lump"
    total = split(eq_kg, kind)
    left = lump_eq(stock or {})
    new = split(max(0.0, eq_kg - left), kind)
    r = lambda a: {k: round(v, 2) for k, v in a.items()}
    return {"kind": kind, "lump_eq_kg": round(eq_kg, 2), "total": r(total), "new": r(new),
            "total_beads": count(total["beads_kg"], bead), "new_beads": count(new["beads_kg"], bead),
            "leftover": r(stock or {"lump_kg": 0.0, "beads_kg": 0.0}) | {"measured": bool((stock or {}).get("measured"))},
            "total_text": describe(total, bead), "new_text": describe(new, bead),
            "leftover_text": describe(stock or {}, bead) if left > 0.05 else "", "bead_g": bead, "estimate": True}


def factor(history: Optional[list]) -> tuple[float, int]:
    """(burn factor, number of cooks behind it). One cook only counts half: it could be a fluke."""
    fs = [h["factor"] for h in (history or []) if h.get("factor")][-8:]
    if not fs:
        return 1.0, 0
    f = median(fs)
    if len(fs) == 1:
        f = 1.0 + (f - 1.0) * 0.5
    return round(min(2.0, max(0.5, f)), 2), len(fs)


def record(history: Optional[list], cook_id: int, ts: float, loaded_eq: float, added_eq: float, left_eq: float,
           model_eq: float, name: str = "") -> tuple[list, dict]:
    """Add (or replace) one cook's measured result. model_eq: what the engine's plain model
    (factor 1) says was used, lighting included."""
    used = max(0.0, loaded_eq + added_eq - left_eq)
    ok = model_eq >= 0.4 and used >= 0.2           # too short to learn anything from otherwise
    rec = {"cook_id": cook_id, "ts": ts, "name": name, "used_kg": round(used, 2), "model_kg": round(model_eq, 2),
           "left_kg": round(left_eq, 2), "factor": round(min(3.0, max(0.33, used / model_eq)), 2) if ok else None}
    out = [h for h in (history or []) if h.get("cook_id") != cook_id] + [rec]
    return out[-KEEP:], rec
