"""Vent coach: a deterministic, explainable rules engine.

Given what the grate probe is doing and where the owner says the vents are,
return exactly ONE instruction (or "leave it alone", the default). Rules are
evaluated in priority order and the first that fires wins; every advice
carries the rule id and a plain-English reason.

Principles (see DESIGN.md):
* A kamado cannot be cooled quickly, so act early on the way up, using the
  smoothed rate of change to predict the pit temperature ~10-15 min ahead.
* Small moves. Wait for the settle time after a move before advising another.
* The bottom vent sets the baseline, the top vent fine-tunes.
* One change at a time for fine control. When the fire is running away, or both vents are
  shut, one vent alone is the wrong answer, so the advice covers both together.
* "Leave it alone" is a first-class answer.
* What the vents and the pit are really doing beats the lid rule: a lid opening never hides
  a pit that is climbing away with the vents wide open, or dying with them shut.
* Advice is driven by the grate probe only; the exhaust probe is never used as
  the cooking temperature.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field, asdict
from typing import Optional

# Phases in which the coach is actively holding a pit target
CONTROL_PHASES = ("stabilise", "hold", "meat_on", "cook", "wrap", "probe_tender")


@dataclass
class CoachConfig:
    settle_min: float = 12.0          # wait after a move before advising another
    deadband_c: float = 5.0           # predicted error we tolerate before acting
    horizon_min: float = 12.0         # prediction horizon for fine control
    max_extrapolation_c: float = 25.0
    approach_top_c: float = 45.0      # close top to its start setting this far below target
    approach_bottom_c: float = 20.0   # close bottom to its start setting this far below target
    approach_horizon_min: float = 8.0
    runaway_over_c: float = 20.0      # pit this far over target = runaway
    runaway_rate_c_per_min: float = 1.5
    flameout_rate_c_per_min: float = -0.5
    top_fine_min: float = 10.0        # below this the top is "closed enough", use bottom
    top_fine_max: float = 60.0        # above this the top is "open enough", use bottom
    bottom_min_mm: float = 2.0
    bottom_max_mm: float = 100.0
    struggle_moves: int = 3           # open moves without recovery before "fire struggling"
    fuel_low_kg: float = 0.5
    surge_rate_c_per_min: float = 1.5 # climbing at least this fast with the vents wide = act now
    surge_horizon_min: float = 8.0

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class CoachInput:
    now: float
    phase: str                        # chef step id
    target: Optional[float]
    tolerance: float = 8.0
    pit: Optional[float] = None       # smoothed grate temp, None if no valid reading
    pit_age_s: Optional[float] = None
    rate5: Optional[float] = None     # deg C / min
    rate10: Optional[float] = None
    rate15: Optional[float] = None
    bottom_mm: float = 100.0
    top_pct: float = 100.0
    last_move_ts: Optional[float] = None
    lid_state: str = "closed"         # closed | open | recovering
    start_bottom_mm: float = 15.0     # starting point for this target (learned or seeded)
    start_top_pct: float = 30.0
    start_reason: str = ""
    fuel_kg_left: Optional[float] = None
    fuel_hours_left: Optional[float] = None
    hours_needed: Optional[float] = None
    exhaust_fading: bool = False      # exhaust-minus-grate delta trending down (fire fading)
    fuel_added_ts: Optional[float] = None
    struggle_min: float = 0.0         # how long the fire has been "struggling" (min)
    ash_poked_ts: Optional[float] = None
    stale_after_s: float = 90.0
    pit_now: Optional[float] = None   # latest raw level (median of the last readings): no smoothing lag
    rate_fast: Optional[float] = None # raw slope over the last ~2 min, deg C / min
    ramp: Optional[str] = None        # "up" / "down": on the way to a new target
    ramp_min: float = 0.0             # how long that has been going on
    ramp_why: str = ""                # e.g. "for the crackling"
    surge_level: int = 0              # hardest surge advice already given (never softens mid-surge)
    lid_closed_min: Optional[float] = None
    risk: float = 1.0                 # how easily this fire takes off (fire.py); 1 = normal
    fire_low: bool = False            # not much left: more air burns it faster and won't hold for long
    fire_fading: bool = False         # dropping at a setting that should hold
    fire_words: str = ""
    fuel_sure: bool = False           # the owner told us the amount; otherwise it is a guess
    add_text: str = "1-2 kg of lump"
    flash: bool = False               # the pit probe was almost cold a few minutes ago
    relit_min: Optional[float] = None # minutes since he relit it


@dataclass
class Advice:
    rule: str                         # rule id, e.g. "R6.close_top"
    action: str                       # none | set_vent | check | add_fuel | shutdown | wait
    message: str                      # the one-line instruction
    reason: str = ""
    severity: str = "info"            # info | warn | urgent
    vent: Optional[str] = None        # "bottom" | "top" | "both"
    to_value: Optional[float] = None  # target setting for the vent
    to_bottom: Optional[float] = None # for "both" (lighting / shutdown only)
    to_top: Optional[float] = None
    direction: Optional[str] = None   # open | close
    predicted: Optional[float] = None

    @property
    def key(self) -> str:
        if self.vent == "both" and self.to_bottom is not None and self.to_top is not None:
            v = f"{self.to_bottom:g}/{self.to_top:g}"
        else:
            v = "" if self.to_value is None else f"{self.to_value:g}"
        return f"{self.rule}:{self.vent or ''}:{v}"

    def to_dict(self) -> dict:
        d = asdict(self)
        d["key"] = self.key
        return d


@dataclass
class CoachState:
    """Persisted coach memory (part of the cook state JSON)."""
    open_moves_while_low: int = 0
    approach_done: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


# --------------------------------------------------------------------------- vent model
TOP_RATIO = 0.6
MODEL_P = 0.5          # coach's own (deliberately simpler) assumption: dT ~ A^0.5
SEED_BOTTOM_MM = 15.0  # owner brief: bottom ~1-2 cm, top ~25-33 % for low and slow
SEED_TOP_PCT = 30.0
SEED_TEMP_C = 125.0
SEED_AMBIENT_C = 20.0


def opening(bottom_mm: float, top_pct: float) -> float:
    b = max(0.0, bottom_mm) / 100.0
    t = max(0.0, top_pct) / 100.0 * TOP_RATIO
    if b <= 0 or t <= 0:
        return 0.0
    return 1.0 / math.sqrt(1.0 / b ** 2 + 1.0 / t ** 2)


def bottom_for(a: float, top_pct: float) -> Optional[float]:
    """Bottom opening (mm) that gives effective opening `a` with the top at top_pct."""
    t = top_pct / 100.0 * TOP_RATIO
    if a <= 0 or t <= 0 or a >= t:
        return None
    inv = 1.0 / a ** 2 - 1.0 / t ** 2
    if inv <= 0:
        return None
    return 100.0 / math.sqrt(inv)


def scaled_vents(bottom: float, top: float, scale: float) -> tuple[float, float]:
    """The same setting with `scale` times the airflow (1 = unchanged)."""
    if abs(scale - 1.0) < 0.01 or bottom <= 0 or top <= 0:
        return bottom, top
    k = math.sqrt(scale)
    return float(max(3, min(100, round(bottom * k)))), float(max(10, min(100, round(top * k / 5) * 5)))


def default_top_for(target: float) -> float:
    if target <= 135:
        return SEED_TOP_PCT
    if target <= 165:
        return 45.0
    if target <= 200:
        return 60.0
    return 100.0


def starting_vents(target: float, learned: list[dict] | None = None,
                   ambient: float = SEED_AMBIENT_C) -> tuple[float, float, str]:
    """Suggested (bottom_mm, top_pct, explanation) to hold `target`.

    Uses the owner's own learned (vent -> steady temp) pairs when available,
    otherwise the seed from the brief. A different target is reached by
    scaling the effective opening with the simple model dT ~ A^0.5.
    """
    best = None
    for p in learned or []:
        if p.get("steady_c") is None:
            continue
        d = abs(p["steady_c"] - target)
        if best is None or d < best[0]:
            best = (d, p)
    if best is not None and best[0] <= 5.0:
        p = best[1]
        when = p.get("label", "last time")
        return (round(p["bottom_mm"]), round(p["top_pct"]),
                f"{when.capitalize()} {p['bottom_mm']:g} mm bottom and {p['top_pct']:g}% top held "
                f"{p['steady_c']:.0f} °C on your Komodo.")
    if best is not None:
        p = best[1]
        ref_a = opening(p["bottom_mm"], p["top_pct"])
        ref_dt = max(10.0, p["steady_c"] - p.get("ambient_c", ambient))
        source = (f"Scaled from {p['bottom_mm']:g} mm / {p['top_pct']:g}% holding "
                  f"{p['steady_c']:.0f} °C on a previous cook")
    else:
        ref_a = opening(SEED_BOTTOM_MM, SEED_TOP_PCT)
        ref_dt = SEED_TEMP_C - SEED_AMBIENT_C
        source = "Based on typical kamado settings (bottom 1-2 cm, top 25-33% for 120-130 °C)"
    need_a = ref_a * ((max(10.0, target - ambient)) / ref_dt) ** (1.0 / MODEL_P)
    top = default_top_for(target)
    bottom = bottom_for(need_a, top)
    while bottom is None and top < 100:
        top = min(100.0, top + 15.0)
        bottom = bottom_for(need_a, top)
    if bottom is None:
        bottom = 100.0
    bottom = max(3.0, min(100.0, bottom))
    return (round(bottom), round(top), f"{source}. The app learns your egg as you cook.")


# --------------------------------------------------------------------------- rules
def _fmt_rate(r: Optional[float]) -> str:
    if r is None:
        return "rate unknown"
    per5 = r * 5.0
    if abs(per5) < 0.5:
        return "steady"
    return f"{'rising' if per5 > 0 else 'falling'} {abs(per5):.0f} °C per 5 min"


def _rate(inp: CoachInput) -> Optional[float]:
    for r in (inp.rate10, inp.rate15, inp.rate5):
        if r is not None:
            return r
    return None


def _predict(inp: CoachInput, horizon_min: float, cfg: CoachConfig) -> Optional[float]:
    if inp.pit is None:
        return None
    r = _rate(inp)
    if r is None:
        return inp.pit
    delta = max(-cfg.max_extrapolation_c, min(cfg.max_extrapolation_c, r * horizon_min))
    return inp.pit + delta


def top_share(bottom_mm: float, top_pct: float) -> float:
    """How much of the air restriction is at the top vent (0..1). A vent only
    makes a difference when it is a real part of the restriction."""
    b = max(0.5, bottom_mm) / 100.0
    t = max(0.5, top_pct) / 100.0 * TOP_RATIO
    rb, rt = 1.0 / b ** 2, 1.0 / t ** 2
    return rt / (rb + rt)


def plan_move(inp: CoachInput, pred: float, tgt: float, cfg: CoachConfig, direction: str):
    """Size one small vent move from the predicted error with the simple
    model dT ~ A^0.5, damped (gain 0.6) because the kamado is still
    responding to earlier moves, and limited to +-35 % of airflow. Returns
    (vent, new_value, explanation) or None if no useful move exists."""
    amb = SEED_AMBIENT_C
    pred_dt = max(10.0, pred - amb)
    want_dt = max(10.0, tgt - amb)
    ratio = (want_dt / pred_dt) ** (1.0 / MODEL_P)
    ratio = math.exp(0.6 * math.log(ratio))
    ratio = min(1.35, max(0.7, ratio))
    if direction == "open":
        ratio = max(ratio, 1.08)
    else:
        ratio = min(ratio, 0.92)
    share = top_share(inp.bottom_mm, inp.top_pct)
    a0 = opening(inp.bottom_mm, inp.top_pct)
    if a0 <= 0:
        if direction == "open":
            return ("bottom", max(cfg.bottom_min_mm, 3.0), "The bottom vent sets the baseline.")
        return None
    need = a0 * ratio
    # top vent first when it is a meaningful part of the restriction and in its fine range
    if share >= 0.3:
        t = _solve_top(need, inp.bottom_mm)
        t = inp.top_pct if t is None else round(t / 5.0) * 5.0
        if direction == "open":
            t = min(max(t, inp.top_pct + 5.0), inp.top_pct + 15.0)
        else:
            t = max(min(t, inp.top_pct - 5.0), inp.top_pct - 15.0)
        t = max(cfg.top_fine_min, min(cfg.top_fine_max, t))
        if (direction == "close" and t < inp.top_pct) or (direction == "open" and t > inp.top_pct):
            return ("top", t, "The top vent fine-tunes.")
    b = bottom_for(need, inp.top_pct)
    if b is None:
        b = cfg.bottom_max_mm if direction == "open" else cfg.bottom_min_mm
    b = float(round(b))
    if direction == "close":
        b = max(b, round(inp.bottom_mm * 0.6))       # small moves only
        b = min(b, inp.bottom_mm - 1)
        b = max(cfg.bottom_min_mm, b)
        if b >= inp.bottom_mm:
            return None
    else:
        b = min(b, max(inp.bottom_mm + 3, round(inp.bottom_mm * 1.5)))
        b = max(b, inp.bottom_mm + 1)
        b = min(cfg.bottom_max_mm, b)
        if b <= inp.bottom_mm:
            if inp.top_pct < 100:
                return ("top", float(min(100, round(inp.top_pct + 10))), "Bottom is already wide open.")
            return None
    why = ("The bottom vent sets the baseline." if share < 0.3 else
           "The top is already at the edge of its fine-tuning range, so this is a bottom-vent job.")
    return ("bottom", b, why)


def _solve_top(a: float, bottom_mm: float) -> Optional[float]:
    b = max(0.5, bottom_mm) / 100.0
    if a <= 0 or a >= b:
        return None
    inv = 1.0 / a ** 2 - 1.0 / b ** 2
    if inv <= 0:
        return None
    return 100.0 / (TOP_RATIO * math.sqrt(inv))


def approach_margins(target: float, cfg: CoachConfig) -> tuple[float, float]:
    """How far below target to close the top / the bottom on the way up. The
    brief's "~20 C below" is right for low-and-slow; a hotter fire carries
    more momentum, so the margins grow with the rise over ambient."""
    rise = max(0.0, target - SEED_AMBIENT_C)
    return (max(cfg.approach_top_c, 0.45 * rise), max(cfg.approach_bottom_c, 0.3 * rise - 10.0))


def diagnose(inp: CoachInput, st: CoachState, cfg: CoachConfig | None = None) -> dict:
    """Fire-health flags, independent of the settle timer (used for alarms too)."""
    cfg = cfg or CoachConfig()
    pit, tgt = inp.pit, inp.target
    out = {"runaway": False, "struggling": False, "fuel_low": False, "fuel_short": False, "flameout": False}
    if pit is None or tgt is None or inp.phase not in CONTROL_PHASES or inp.lid_state != "closed":
        return out
    rate = _rate(inp)
    # While first coming up to temperature a fast rise is expected; only a large absolute
    # overshoot counts as a runaway then. Once stable, climbing fast above target is abnormal.
    fast = rate is not None and rate >= cfg.runaway_rate_c_per_min and inp.phase != "stabilise"
    now_rate = inp.rate_fast if inp.rate_fast is not None else rate
    falling = now_rate is not None and now_rate <= -0.3      # already on its way down: not running away
    if inp.ramp == "down":
        out["runaway"] = now_rate is not None and now_rate >= 1.0 and pit >= tgt + cfg.runaway_over_c \
            and inp.ramp_min >= 15
    else:
        # hot cooks swing more, and 20 C over 260 is not the emergency that 20 C over 120 is
        over = max(cfg.runaway_over_c, 0.13 * (tgt - SEED_AMBIENT_C))
        near = max(cfg.deadband_c, 0.09 * (tgt - SEED_AMBIENT_C)) if tgt >= 200 else cfg.deadband_c
        out["runaway"] = (pit >= tgt + over and not falling) or (pit >= tgt + near and fast)
    out["fuel_low"] = inp.fuel_kg_left is not None and inp.fuel_kg_left < cfg.fuel_low_kg
    out["fuel_short"] = (inp.fuel_hours_left is not None and inp.hours_needed is not None
                         and inp.fuel_hours_left < inp.hours_needed)
    # "struggling" = we've opened up repeatedly, beyond the normal setting, and it's still low
    wide = opening(inp.bottom_mm, inp.top_pct) >= 1.2 * opening(inp.start_bottom_mm, inp.start_top_pct)
    low = pit < tgt - cfg.deadband_c and (rate is None or rate <= 0.1)
    out["struggling"] = low and wide and inp.ramp != "up" and (st.open_moves_while_low >= cfg.struggle_moves or
                                          (out["fuel_low"] and st.open_moves_while_low >= 1))
    out["flameout"] = (pit < tgt - (15 if tgt < 200 else 35) and inp.ramp != "up" and rate is not None and rate <= cfg.flameout_rate_c_per_min
                       and inp.rate15 is not None and inp.rate15 <= cfg.flameout_rate_c_per_min)
    return out


def _mm(v: float) -> str:
    return f"{v:g} mm"


def surge(inp: CoachInput, cfg: CoachConfig) -> int:
    """0 = no. 1-3 = the pit is climbing fast with the vents open far wider than it needs, so
    it will shoot past the target. Works from raw readings, so it neither waits for the
    smoothing to catch up nor cares whether a lid opening came just before (hot coals plus
    wide vents is exactly when that matters). Level 1: on the way; 2: past the target; 3: far past."""
    pit = inp.pit_now if inp.pit_now is not None else inp.pit
    tgt, r = inp.target, inp.rate_fast
    if inp.ramp == "down" and inp.ramp_min < 15:     # just told to cool down: that rule has it
        return 0
    if pit is None or tgt is None or r is None or inp.lid_state == "open" or inp.phase not in CONTROL_PHASES + ("light",):
        return 0
    a, a0 = opening(inp.bottom_mm, inp.top_pct), opening(inp.start_bottom_mm, inp.start_top_pct)
    both_wide = inp.top_pct > inp.start_top_pct + 15 and inp.bottom_mm > 1.8 * inp.start_bottom_mm
    if inp.start_top_pct >= 90:              # very hot targets run with the top open anyway
        both_wide = a > 1.12 * a0
    wide = both_wide or (a > 1.25 * a0 and pit >= tgt)
    # A fresh load of small lump gets less rope than chunky leftovers. Once it is really climbing past
    # the target, though, what the pit does counts and the fuel estimate doesn't.
    need = cfg.surge_rate_c_per_min / min(1.4, max(0.6, inp.risk))
    if pit >= tgt or r >= 3.0:
        need = min(need, cfg.surge_rate_c_per_min)
    if inp.flash and pit < tgt + 10:                 # up from near cold in minutes: a relight or the lid, maybe flame
        return 0
    if not wide or r < need:
        return 0
    # A normal light-up also climbs fast from far below; the approach rule (R5) handles that in two
    # calm steps. This is for a pit that is already close, such as one relit from hot coals.
    if pit < tgt - 12 or pit + min(60.0, r * cfg.surge_horizon_min * min(1.4, max(1.0, inp.risk))) < tgt + cfg.deadband_c:
        return 0
    return 3 if pit >= tgt + 25 else 2 if pit >= tgt else 1


def _both(rule: str, msg: str, why: str, sev: str, b: float, t: float, direction: str, **kw) -> Advice:
    return Advice(rule, "set_vent", msg, why, sev, "both", to_bottom=float(b), to_top=float(t),
                  direction=direction, **kw)


def _with_airflow(a: Advice, inp: CoachInput) -> Advice:
    """Opening one vent does nothing while the other is shut: turn that into both."""
    if a.action != "set_vent" or a.direction != "open" or a.vent not in ("bottom", "top"):
        return a
    if a.vent == "bottom" and inp.top_pct < 5:
        b, t = a.to_value, max(10.0, inp.start_top_pct)
    elif a.vent == "top" and inp.bottom_mm < 2:
        b, t = max(3.0, inp.start_bottom_mm), a.to_value
    else:
        return a
    return _both(a.rule, f"Open both vents: bottom to {_mm(b)}, top to {t:g}%.",
                 "One of them is shut, so air can't flow through whatever the other does. " + a.reason,
                 a.severity, b, t, "open", predicted=a.predicted)


def decide(inp: CoachInput, st: CoachState, cfg: CoachConfig | None = None) -> Advice:
    return _with_airflow(_decide(inp, st, cfg or CoachConfig()), inp)


def _decide(inp: CoachInput, st: CoachState, cfg: CoachConfig | None = None) -> Advice:
    """Evaluate the rules in priority order and return the single current advice.

    Pure: does not modify `st`. The engine updates CoachState when the owner
    records a vent change (see `note_vent_change`)."""
    cfg = cfg or CoachConfig()
    ph = inp.phase
    pit, tgt = inp.pit, inp.target

    # R0: phases without vent control
    if ph == "monitor":
        return Advice("M.watch", "none", "Just watching. No advice, only the alerts you set.", "")
    if ph == "prep":
        if pit is not None and pit >= 70:
            climbing = pit >= 100 and (inp.rate_fast or 0) >= 1.0
            return Advice("R0.already_lit", "check" if climbing else "none", f"The pit is already at {pit:.0f} °C.",
                          "If the fire is going, tap \"Fire is already going\" in the app and I'll pick it up from here.",
                          "warn" if climbing else "info")
        return Advice("R0.prep", "none", "Nothing to adjust yet. Work through the prep checklist.",
                      "The fire is not lit; vents only matter once it is.")
    if ph in ("rest", "carve", "done"):
        if inp.bottom_mm > 0 or inp.top_pct > 0:
            return Advice("R0.shutdown", "shutdown", "Close both vents fully to put the fire out.",
                          "Starving the fire of air snuffs it and saves the unburnt lump for next time.",
                          vent="both", to_bottom=0, to_top=0)
        return Advice("R0.idle", "none", "Vents closed. Nothing to do.", "")

    # R1: no usable pit reading
    if pit is None or (inp.pit_age_s is not None and inp.pit_age_s > inp.stale_after_s):
        return Advice("R1.no_pit", "check", "No pit temperature. Check the grate probe and the Wi-Fi.",
                      "I only give vent advice from a live grate probe reading. Leave the vents where "
                      "they are until it is back.", severity="warn")

    now_pit = inp.pit_now if inp.pit_now is not None else pit
    fast = inp.rate_fast if inp.rate_fast is not None else _rate(inp)
    a_now, a_start = opening(inp.bottom_mm, inp.top_pct), opening(inp.start_bottom_mm, inp.start_top_pct)

    # R2 relight: firelighter flame reaches the pit probe, so for a few minutes its number means nothing
    if inp.relit_min is not None and inp.relit_min < 8 and ph in CONTROL_PHASES + ("light",):
        if a_now < 0.5 * opening(100, 100):
            return _both("R2.relight_open", "Open both vents while it relights.",
                         "Firelighters and new charcoal need air to catch. I'll tell you when to close down.", "info",
                         100, 100, "open")
        return Advice("R2.relight", "none", f"Relighting. Ignore the pit number for about {max(1, 8 - inp.relit_min):.0f} min.",
                      f"It says {now_pit:.0f} °C, but that can be flame on the probe. Lid closed once the firelighters have "
                      f"burnt down, vents open; I'll go by the real temperature after that.")

    # R4 surge: checked before anything that could say "leave it" (lid, settling, lighting)
    lvl = surge(inp, cfg)
    if lvl:
        lvl = max(lvl, inp.surge_level)
        f = {1: 1.0, 2: 0.6, 3: 0.3}[lvl]
        if inp.fire_low and lvl < 3:
            f = min(1.0, f * 1.4)             # a small bed shut down hard goes out
        b = min(inp.bottom_mm, max(3.0 if lvl == 3 else 5.0, round(inp.start_bottom_mm * f)))
        t = min(inp.top_pct, max(5.0 if lvl == 3 else 10.0, round(inp.start_top_pct * f / 5) * 5))
        proj = now_pit + min(60.0, fast * cfg.surge_horizon_min)
        sev = "urgent" if lvl >= 2 or now_pit >= tgt - 15 or proj >= tgt + 20 else "warn"
        return _both("R4.surge", f"Close both vents now: bottom to {_mm(b)}, top to {t:g}%.",
                     f"Pit {now_pit:.0f} °C and climbing {fast:.0f} °C a minute with the vents wide open, target "
                     f"{tgt:.0f}. Hot coals and lots of air run away within minutes, and a kamado is slow to "
                     f"cool again. Do both, bottom first." + (f" {inp.fire_words}" if inp.risk >= 1.15 else ""), sev, b, t, "close", predicted=proj)

    # R2: lighting: everything wide open
    if ph == "light":
        if a_now < 0.6 * opening(100, 100):
            return Advice("R2.light_open", "set_vent", "Open both vents fully for lighting.",
                          "A one-spot fire needs plenty of air to catch; I'll tell you when to start closing.",
                          vent="both", to_bottom=100, to_top=100, direction="open")
        return Advice("R2.light_wait", "none", f"Leave it. Fire is catching, pit {pit:.0f} °C.",
                      "Lid closed, vents wide open until the pit approaches the target.")

    if ph == "sear":
        if inp.bottom_mm < 100 or inp.top_pct < 100:
            return Advice("R2.sear_open", "set_vent", "Open both vents fully for the sear.",
                          "Searing needs the hottest possible fire.", vent="both", to_bottom=100,
                          to_top=100, direction="open")
        return Advice("R2.sear_wait", "none", f"Leave it. Pit {pit:.0f} °C, heating for the sear.", "")

    if tgt is None:
        return Advice("R0.no_target", "none", "Leave it alone.", "No pit target for this step.")

    rate = _rate(inp)
    rate_txt = _fmt_rate(rate)

    # R8s: one vent (or both) is shut, so there is no airflow at all. The answer is always both
    # vents together, and early enough that the fire doesn't die on the way down.
    if a_now <= 0.004:
        lead = max(6.0, min(20.0, -(fast or 0.0) * 6.0))
        if now_pit > tgt + lead:
            return Advice("R8.shut_wait", "none", f"Leave it. Vents are shut and the pit is {now_pit:.0f} °C.",
                          f"Target {tgt:.0f}. I'll say when to open them again, at about {tgt + lead:.0f} °C, so the "
                          f"fire doesn't go out.")
        low = now_pit < tgt - cfg.deadband_c
        b, t = max(3.0, inp.start_bottom_mm), max(10.0, inp.start_top_pct)
        return _both("R8.shut_open", f"Open both vents: bottom to {_mm(b)}, top to {t:g}%.",
                     f"Pit {now_pit:.0f} °C, {rate_txt}, target {tgt:.0f}. With a vent shut there is no airflow and "
                     f"the fire will go out. If you're finished cooking, ignore this.",
                     "warn" if low else "info", b, t, "open")

    # R5 down: a lower target than the pit is at now. The ceramic holds the heat, so this takes time.
    if inp.ramp == "down" and now_pit > tgt + 8 and inp.lid_state != "open":
        if a_now > 0.95 * a_start:
            b = max(4.0, round(inp.start_bottom_mm * 0.6))
            t = max(10.0, round(inp.start_top_pct * 0.6 / 5) * 5)
            return _both("R5.cool_down", f"Close both vents down: bottom to {_mm(b)}, top to {t:g}%.",
                         f"Pit {now_pit:.0f} °C, new target {tgt:.0f}. Less air lets it drift down. Don't shut them "
                         f"fully, or the fire goes out.", "info", b, t, "close")
        if fast is None or fast < 0.8:
            return Advice("R5.cooling", "none", f"Leave it. Coming down: pit {now_pit:.0f} °C, target {tgt:.0f}.",
                          "The ceramic is full of heat, so this can take 30 minutes or more. The food is fine meanwhile.")

    # R3: lid open or recovering from it: do nothing, unless the vents and the trend say otherwise
    if inp.lid_state == "open":
        return Advice("R3.lid_open", "none", "Lid open? Leave the vents alone and close the lid when you're done.",
                      f"Pit dropped fast ({pit:.0f} °C): that's the lid, not the fire. It will recover in a few minutes.")
    climbing_over = now_pit >= tgt + 15 and fast is not None and fast >= 0.5
    dying = now_pit < tgt - cfg.deadband_c and fast is not None and fast <= 0.1 and \
        (a_now < 0.7 * a_start or fast <= -0.3) and (inp.lid_closed_min or 0) >= 3
    if inp.lid_state == "recovering" and not climbing_over and not dying:
        return Advice("R3.lid_recover", "none", f"Leave it. Pit recovering after the lid was opened ({pit:.0f} °C).",
                      "Temperature always bounces back after the lid closes; adjusting now would overshoot.")

    since_move = None if inp.last_move_ts is None else (inp.now - inp.last_move_ts) / 60.0
    settled = since_move is None or since_move >= cfg.settle_min

    diag = diagnose(inp, st, cfg)

    # R4: runaway fire
    if diag["runaway"] and (since_move is None or since_move >= cfg.settle_min / 2):
        why = (f"Pit {pit:.0f} °C, {rate_txt}, target {tgt:.0f}. A kamado can't shed heat fast: cut the air hard "
               f"now. Also check the lid is latched, the ash door is shut and the gasket is sealing.")
        if a_now > 1.25 * a_start and inp.top_pct > 10:
            b = min(inp.bottom_mm, max(3.0, round(inp.start_bottom_mm * 0.4)))
            t = min(inp.top_pct, max(5.0, round(inp.start_top_pct * 0.4 / 5) * 5))
            return _both("R4.runaway_both", f"Close both vents now: bottom to {_mm(b)}, top to {t:g}%.", why, "urgent",
                         b, t, "close")
        if inp.bottom_mm > cfg.bottom_min_mm + 1:
            to = max(cfg.bottom_min_mm, round(inp.bottom_mm * 0.4))
            return Advice("R4.runaway_bottom", "set_vent", f"Close the bottom vent to {to:g} mm. Pit running away.",
                          why, "urgent", "bottom", to, direction="close")
        if inp.top_pct > 5:
            to = max(5.0, round(inp.top_pct * 0.5 / 5) * 5)
            return Advice("R4.runaway_top", "set_vent", f"Close the top vent to {to:g}%. Pit running away.",
                          why, "urgent", "top", to, direction="close")
        return Advice("R4.runaway_closed", "check", "Vents are nearly shut and the pit is still climbing: check for an air leak.",
                      "Lid not latched, ash door open, or a damaged gasket lets air in around the vents.", "urgent")

    # R7b: just refuelled with the vents opened wide while it was struggling: fresh lump will
    # roar, so bring the bottom back to the normal setting straight away.
    if inp.fuel_added_ts is not None and inp.now - inp.fuel_added_ts < 30 * 60 and \
            opening(inp.bottom_mm, inp.top_pct) > 1.3 * opening(inp.start_bottom_mm, inp.start_top_pct):
        if inp.bottom_mm > inp.start_bottom_mm + 1:
            return Advice("R7.after_fuel", "set_vent", f"Set the bottom vent back to {inp.start_bottom_mm:g} mm.",
                          "Fresh lump on a hot bed of coals catches fast; with the vents still wide open from the "
                          "struggle it will overshoot. Back to the normal setting.", "warn", "bottom",
                          inp.start_bottom_mm, direction="close")
        if inp.top_pct > inp.start_top_pct + 4:
            return Advice("R7.after_fuel", "set_vent", f"Set the top vent back to {inp.start_top_pct:g}%.",
                          "Back to the normal setting now the fire has fresh fuel.", "warn", "top",
                          inp.start_top_pct, direction="close")

    # R5 up: a hotter stage (crackling, a new target): give it air first
    if inp.ramp == "up" and now_pit < tgt - 15 and a_now < 0.9 * a_start and ph != "stabilise":
        far = tgt - now_pit > 40
        b, t = (100.0, 100.0) if far else (inp.start_bottom_mm, inp.start_top_pct)
        what = "Open both vents fully" if far else f"Open both vents: bottom to {_mm(b)}, top to {t:g}%"
        return _both("R5.heat_up", f"{what}. Heating to {tgt:.0f} °C{' ' + inp.ramp_why if inp.ramp_why else ''}.",
                     f"Pit {now_pit:.0f} °C, target {tgt:.0f}. It needs a bigger fire to get there. I'll tell you when "
                     f"to close down again.", "info", b, t, "open")

    # R5 top: both vents wide open and it isn't getting any hotter. Say so instead of waiting forever.
    if (ph == "stabilise" or inp.ramp == "up") and a_now >= 0.95 * opening(100, 100) and 150 <= now_pit < tgt - 5 and \
            all(r is not None and abs(r) <= 0.4 for r in (inp.rate10, inp.rate15)):
        return Advice("R5.max_heat", "none", f"This looks like as hot as it will get: {now_pit:.0f} °C.",
                      f"Both vents are wide open and it has stopped climbing below {tgt:.0f}. Carry on at this heat, or "
                      f"clear the ash and add charcoal. You can lower the target to match.")

    # R5: approach after lighting: bring vents down to the starting point early
    if (ph == "stabilise" or inp.ramp == "up") and not st.approach_done:
        pred = _predict(inp, cfg.approach_horizon_min, cfg)
        k = min(1.6, inp.risk ** 1.8) if inp.risk > 1.15 else 1.0          # a flashy load: start closing earlier
        top_margin, bottom_margin = (m * k for m in approach_margins(tgt, cfg))
        top_far = inp.top_pct > inp.start_top_pct + 4
        bot_far = inp.bottom_mm > inp.start_bottom_mm + 2
        near = now_pit >= tgt - 12
        if not top_far and not bot_far:
            pass
        elif top_far and bot_far and near and ((fast or 0) >= 1.0 or now_pit >= tgt - 5):
            return _both("R5.approach_both", f"Close both vents: bottom to {_mm(inp.start_bottom_mm)}, top to "
                         f"{inp.start_top_pct:g}%.",
                         f"Pit {now_pit:.0f} °C, {rate_txt}, target {tgt:.0f}. It's already close with both vents wide "
                         f"open, so bring them down together. {inp.start_reason}",
                         "warn", inp.start_bottom_mm, inp.start_top_pct, "close", predicted=pred)
        elif top_far and (pit >= tgt - top_margin - 10 or (pred or pit) >= tgt - top_margin):
            return Advice("R5.approach_top", "set_vent",
                          f"Close the top vent to {inp.start_top_pct:g}%.",
                          f"Pit {pit:.0f} °C, {rate_txt}, target {tgt:.0f}. Start closing early: it is much easier "
                          f"to creep up to the target than to bring an overshoot down. {inp.start_reason}",
                          "info", "top", inp.start_top_pct, direction="close", predicted=pred)
        elif bot_far and not top_far and (pit >= tgt - bottom_margin - 5
                                          or (pred or pit) >= tgt - bottom_margin):
            return Advice("R5.approach_bottom", "set_vent",
                          f"Close the bottom vent to {inp.start_bottom_mm:g} mm.",
                          f"Pit {pit:.0f} °C, {rate_txt}, about {tgt - pit:.0f} °C below target. Closing the "
                          f"bottom now lets the pit coast up to {tgt:.0f} °C. {inp.start_reason}",
                          "info", "bottom", inp.start_bottom_mm, direction="close", predicted=pred)
        elif top_far or bot_far:
            nxt = tgt - (top_margin if top_far else bottom_margin)
            return Advice("R5.approach_wait", "none",
                          f"Leave it. Heating up: pit {pit:.0f} °C, {rate_txt}.",
                          f"I'll tell you to start closing at about {nxt:.0f} °C.")

    # R6/R7/R8: fine control. Be conservative: only close if every window
    # says "rising" (use the lowest rate), only open if every window says
    # "falling or flat" (use the highest). A dip-and-recover (lid, meat on)
    # inflates short-window slopes; this stops the coach chasing it.
    rates = [r for r in (inp.rate5, inp.rate10, inp.rate15) if r is not None]
    pred = _predict(inp, cfg.horizon_min, cfg)
    cur_err = pit - tgt
    ext = lambda r: max(-cfg.max_extrapolation_c, min(cfg.max_extrapolation_c, r * cfg.horizon_min))
    pred_close = pit + ext(min(rates)) if rates else pit
    # opening looks further ahead (20 min): a slow recovery is allowed to finish on its own
    pred_open = pit + max(-cfg.max_extrapolation_c, min(cfg.max_extrapolation_c, max(rates) * 20.0)) \
        if rates else pit

    # Early correction: a clear overshoot on the way up is worth acting on after half the settle time.
    if not settled and since_move >= cfg.settle_min / 2 and pred_close - tgt > 2 * cfg.deadband_c \
            and rates and min(rates) > 0.2 and cur_err > -cfg.deadband_c:
        settled = True
    if not settled:
        left = cfg.settle_min - since_move
        return Advice("R6.settling", "wait",
                      f"Leave it. Settling after your last change ({since_move:.0f} min ago).",
                      f"Pit {pit:.0f} °C, {rate_txt}. A kamado takes 10-15 min to show what a vent move did; "
                      f"I'll look again in about {math.ceil(left)} min.", predicted=pred)

    # R7 fading: dropping at a setting that should hold. More air only burns what's left faster.
    if inp.fire_fading:
        guess = "" if inp.fuel_sure or not inp.fuel_kg_left or inp.fuel_kg_left < 0.8 else \
            f" I had guessed {inp.fuel_kg_left:.1f} kg left, but the pit says otherwise: go by what you see."
        return Advice("R7.fading", "add_fuel", f"The fire is fading. Add {inp.add_text}.",
                      f"Pit {pit:.0f} °C, {rate_txt}, target {tgt:.0f}, with the vents at a setting that should hold it. Opening "
                      f"wider would only burn the last of it faster. Push the coals together and clear the ash first.{guess}", "warn")

    # R7: fuel / ash
    fuel_low, fuel_short = diag["fuel_low"], diag["fuel_short"]
    if diag["struggling"]:
        why = (f"Pit {pit:.0f} °C and {rate_txt} even though you've opened up {st.open_moves_while_low} times. "
               f"The fire can't keep up: it is running out of lump or the grate is choked with ash.")
        if inp.exhaust_fading:
            why += " The exhaust probe agrees: the gap between exhaust and grate is shrinking."
        poked_long_ago = inp.ash_poked_ts is not None and inp.now - inp.ash_poked_ts >= 15 * 60
        if fuel_low or fuel_short or poked_long_ago or inp.struggle_min >= 25:
            return Advice("R7.add_fuel", "add_fuel",
                          f"Add charcoal: lift the meat and deflector, stir the coals, add {inp.add_text}.",
                          why + (f" Estimated lump left: {inp.fuel_kg_left:.1f} kg." if inp.fuel_kg_left is not None else ""),
                          "warn")
        return Advice("R7.ash", "check", "Poke the ash: run a rod through the bottom vent and grate to clear ash.",
                      why + " If that doesn't help within 15 min, add lump.", "warn", vent=None)
    if fuel_short and fuel_low:
        return Advice("R7.fuel_warn", "add_fuel",
                      f"Charcoal is running low: add {inp.add_text} next time the lid is open.",
                      f"Estimated {inp.fuel_kg_left:.1f} kg left, roughly {inp.fuel_hours_left:.1f} h at this temp, "
                      f"about {inp.hours_needed:.1f} h of cook to go.", "warn")

    # R8: flame-out risk
    if diag["flameout"]:
        if inp.bottom_mm < 100:
            to = min(100.0, max(inp.bottom_mm + 10, inp.bottom_mm * 2))
            return Advice("R8.flameout", "set_vent", f"Open the bottom vent to {to:g} mm. Fire may be going out.",
                          f"Pit {pit:.0f} °C and {rate_txt} with the lid closed. Give it air now; I'll bring it back "
                          f"down once it recovers. If nothing changes in 10 min, check the coals.",
                          "warn", "bottom", to, direction="open", predicted=pred)

    # R6: proportional fine control on the predicted error
    if pred_close - tgt > cfg.deadband_c and cur_err > -2 * cfg.deadband_c and (rate is None or rate >= -0.15):
        pred = pred_close
        mv = plan_move(inp, pred, tgt, cfg, "close")
        if mv is None:
            return Advice("R6.closed_enough", "none",
                          "Leave it. Vents are nearly shut; the ceramic will bring it down slowly.",
                          f"Pit {pit:.0f} °C, target {tgt:.0f}. Closing further risks putting the fire out.")
        vent, to, why_vent = mv
        if vent == "top":
            return Advice("R6.close_top", "set_vent", f"Close the top vent a notch, to {to:g}%.",
                          f"Pit {pit:.0f} °C, {rate_txt}, target {tgt:.0f}: heading for about {pred:.0f} °C in "
                          f"{cfg.horizon_min:.0f} min. {why_vent}", "info", "top", to, direction="close",
                          predicted=pred)
        return Advice("R6.close_bottom", "set_vent", f"Close the bottom vent a little, to {to:g} mm.",
                      f"Pit {pit:.0f} °C, {rate_txt}, target {tgt:.0f}: heading for about {pred:.0f} °C in "
                      f"{cfg.horizon_min:.0f} min. {why_vent}", "info", "bottom", to, direction="close",
                      predicted=pred)

    if pred_open - tgt < -cfg.deadband_c and cur_err < 2 * cfg.deadband_c and (rate is None or rate <= 0.3):
        pred = pred_open
        mv = plan_move(inp, pred, tgt, cfg, "open")
        if inp.fire_low and inp.bottom_mm > 0 and opening(inp.bottom_mm, inp.top_pct) >= 1.1 * a_start:
            return Advice("R7.low_fuel", "add_fuel", f"Add {inp.add_text} rather than opening up more.",
                          f"Pit {pit:.0f} °C, {rate_txt}, target {tgt:.0f}. {inp.fire_words}", "warn")
        if mv is not None:
            vent, to, why_vent = mv
            if vent == "top":
                return Advice("R6.open_top", "set_vent", f"Open the top vent a notch, to {to:g}%.",
                              f"Pit {pit:.0f} °C, {rate_txt}, target {tgt:.0f}. {why_vent}",
                              "info", "top", to, direction="open", predicted=pred)
            return Advice("R6.open_bottom", "set_vent", f"Open the bottom vent a little, to {to:g} mm.",
                          f"Pit {pit:.0f} °C, {rate_txt}, target {tgt:.0f}. {why_vent}",
                          "info", "bottom", to, direction="open", predicted=pred)

    # default: leave it
    if abs(cur_err) <= inp.tolerance:
        msg = f"Leave it alone. Pit {pit:.0f} °C, {rate_txt}, target {tgt:.0f}."
        why = "On target. The best thing you can do for a kamado is not touch it."
    elif cur_err > 0:
        msg = f"Leave it. Pit {pit:.0f} °C is high but already {rate_txt}."
        why = "It's coming down on its own; closing more now would undershoot."
    else:
        msg = f"Leave it. Pit {pit:.0f} °C is low but {rate_txt}."
        why = "It's recovering on its own; opening more now would overshoot."
    return Advice("R9.leave", "none", msg, why, predicted=pred)


def note_vent_change(st: CoachState, pit: Optional[float], target: Optional[float],
                     old_bottom: float, old_top: float, new_bottom: float, new_top: float,
                     start_bottom: float, start_top: float, phase: str,
                     cfg: CoachConfig | None = None) -> None:
    """Update coach memory after the owner reports a vent change."""
    cfg = cfg or CoachConfig()
    opened = opening(new_bottom, new_top) > opening(old_bottom, old_top) + 1e-9
    if opened and pit is not None and target is not None and pit < target - cfg.deadband_c \
            and phase in CONTROL_PHASES:
        st.open_moves_while_low += 1
    if phase in CONTROL_PHASES and new_top <= start_top + 4 and new_bottom <= start_bottom + 2:
        st.approach_done = True


def note_pit(st: CoachState, pit: Optional[float], target: Optional[float],
             cfg: CoachConfig | None = None) -> None:
    """Called on every pit update: recovering to near target clears the struggle counter."""
    cfg = cfg or CoachConfig()
    if pit is not None and target is not None and pit >= target - cfg.deadband_c:
        st.open_moves_while_low = 0
