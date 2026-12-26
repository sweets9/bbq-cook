"""How lively is the fire? Vent advice has to know: the same opening that is dangerous on a fresh load of
small lump does nothing much on a few chunky leftovers.

`vigour` is the fire's strength at a given vent opening compared with a normal, established fire (1.0).
Two sources, and what the pit really does always wins:

* **Expected**, from the fuel estimate: kind (beads burn steadier, small lump flashes), piece size, how much
  of what's in there is fresh (small pieces burn first, so leftovers are the chunky ones), and how much is
  left. The amount is only an estimate, so on its own it moves the advice a little, never a lot.
* **Observed**, from the pit: with the vents left alone for a while and the lid shut, where is the
  temperature heading, compared with what this opening should give? Good for an hour or so, and thrown
  away when charcoal is added or the fire is relit, because then it is a different fire.

All the numbers here are estimates to be tuned by real cooks.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

SIZES = ("small", "mixed", "chunky")
# vigour of a fresh load, and of what is left when the fresh part has burnt off
LIVELY = {("lump", "small"): (1.30, 0.90), ("lump", "mixed"): (1.12, 0.90), ("lump", "chunky"): (0.95, 0.85),
          ("beads", None): (0.95, 0.88), ("mix", None): (1.05, 0.90)}
FULL_BED_KG = 0.8              # below roughly this much (lump equivalent, at 125 C) the fire can't keep up
OBSERVED_VALID_S = 75 * 60
RELIGHT_BLIND_S = 8 * 60       # firelighter flame licks the pit probe for several minutes
NEUTRAL = (0.88, 1.16)         # inside this the normal advice is right


def lively(kind: str, size: Optional[str], fresh: float) -> float:
    k = (kind, (size if size in SIZES else "mixed") if kind == "lump" else None)
    new, old = LIVELY.get(k, LIVELY[("lump", "mixed")])
    return old + (new - old) * min(1.0, max(0.0, fresh))


def capacity(left_kg: float, target_c: float, ambient_c: float = 20.0, size_factor: float = 1.0) -> float:
    """1 = plenty in there. Shrinks as the bed gets too small for this heat."""
    need = FULL_BED_KG * size_factor * max(0.6, (target_c - ambient_c) / 105.0)
    return min(1.0, max(0.3, (max(0.0, left_kg) / need) ** 0.6))


@dataclass
class Fire:
    vigour: float              # what the advice uses
    expected: float
    observed: Optional[float]
    risk: float                # how fast it can take off if given air (expected, or observed if stronger)
    fading: bool
    low: bool                  # so little left that more air won't help for long
    sure: bool                 # the amount came from the owner, not from a plan
    stage: str                 # fresh | steady | low | fading | relit

    def words(self) -> str:
        return {"fresh": "Fresh charcoal: it can take off quickly.", "steady": "A steady, established fire.",
                "low": "Not much left: it will fade, and more air only burns it faster.",
                "fading": "Fading: the pit is dropping at a setting that should hold.",
                "relit": "Just relit: flame can fool the pit probe for a few minutes."}[self.stage]


def assess(*, kind: str, size: Optional[str], left_kg: float, fresh_share: float, sure: bool, target: float,
           ambient: float, size_factor: float, observed: Optional[dict], now: float, relit_at: Optional[float]) -> Fire:
    life = lively(kind, size, fresh_share)
    cap = capacity(left_kg, target, ambient, size_factor)
    if not sure:
        cap = max(cap, 0.75)                       # a planning figure can be badly wrong: don't lean on it
    exp = life * cap
    obs = None
    if observed and now - observed["ts"] <= OBSERVED_VALID_S:
        obs = observed["v"]
    fading = bool(observed and observed.get("fading") and now - observed["ts"] <= 20 * 60)
    # what the pit does outranks the estimate
    v = obs if obs is not None else exp
    low = fading or (sure and cap < 0.75 and (obs is None or obs < 0.9))
    risk = max(exp, obs) if obs is not None else exp
    relit = relit_at is not None and 0 <= now - relit_at < RELIGHT_BLIND_S
    stage = "relit" if relit else "fading" if fading else "low" if low else "fresh" if fresh_share > 0.6 and life > 1.0 else "steady"
    return Fire(round(v, 2), round(exp, 2), None if obs is None else round(obs, 2), round(risk, 2), fading, low, sure, stage)


def opening_scale(v: float) -> float:
    """How much more (or less) airflow than normal this fire needs for the same heat. The pit's rise goes
    with vigour x opening^0.5; limited, because a weak fire needs fuel, not ever wider vents."""
    if NEUTRAL[0] <= v <= NEUTRAL[1]:
        return 1.0
    return min(1.5, max(0.6, 1.0 / (v * v)))
