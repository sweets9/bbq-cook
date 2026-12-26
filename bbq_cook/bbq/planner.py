"""Cook planner and live re-forecast. Every number here is an ESTIMATE.

Plan (before the cook): work back from the eat-by time:
    eat_by - carve buffer - rest - cook duration (pessimistic) - fire-up = light time
using the profile's hours-per-kg range. We plan on the slow end of the range
because finishing early is easy to absorb (hold the meat wrapped in a cooler)
while finishing late is not.

Live forecast (during the cook): from the lead meat probe's trend.
* Not stalled: Newtonian approach to the pit temperature,
      T(t) = Tpit - (Tpit - T0) * exp(-t / tau),  tau = (Tpit - T) / rate,
  so remaining = tau * ln((Tpit - T) / (Tpit - Tdone)).
* In the stall (or before it, for meats that stall): add the remaining
  expected stall time, which is shortened by wrapping.
* Blend with the plan's remaining time early on, when the trend is noisy.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, asdict
from typing import Optional

FIRE_UP_H = 1.0          # light -> stable -> 30-45 min hold
CARVE_BUFFER_H = 0.25
TYPICAL_STALL_H = {"brisket": 3.5, "pork": 2.5, "lamb": 2.0, "ribs": 1.5, "belly": 1.5}
WRAPPED_STALL_FACTOR = 0.35


@dataclass
class Plan:
    light_at: float
    meat_on_at: float
    wrap_at: Optional[float]
    done_at: float
    done_lo: float
    done_hi: float
    rest_from: float
    rest_to: float
    eat_by: float
    cook_hours: tuple
    slack_h: float                  # >0: time to spare if cook runs to the slow estimate
    late: bool
    notes: list

    def to_dict(self) -> dict:
        d = asdict(self)
        d["estimate"] = True
        return d


def cook_hours(profile: dict, weight_kg: float) -> tuple[float, float, float]:
    lo, typ, hi = profile["hours_per_kg"]
    base = profile.get("base_hours", 0.0)
    w = max(0.1, weight_kg)
    return (base + lo * w, base + typ * w, base + hi * w)


def make_plan(profile: dict, weight_kg: float, eat_by: float, now: float,
              lit_at: Optional[float] = None, meat_on_at: Optional[float] = None) -> Plan:
    lo, typ, hi = cook_hours(profile, weight_kg)
    rest_lo, rest_hi = profile.get("rest_min", [30, 60])
    rest_h = rest_lo / 60.0
    fire_up = profile.get("fire_up_h", FIRE_UP_H)
    notes: list[str] = []
    h = 3600.0
    if meat_on_at is not None:
        meat_on = meat_on_at
        light = lit_at if lit_at is not None else meat_on - fire_up * h
    else:
        # plan on the slow end so the owner is early, not late
        latest_meat_on = eat_by - CARVE_BUFFER_H * h - rest_h * h - hi * h
        light = lit_at if lit_at is not None else latest_meat_on - fire_up * h
        if lit_at is None and light < now:
            light = now          # already behind: light as soon as possible
        meat_on = light + fire_up * h
    done_lo, done_at, done_hi = meat_on + lo * h, meat_on + typ * h, meat_on + hi * h
    wrap_at = None
    ms = profile.get("milestones", {})
    if ms.get("wrap"):
        wrap_at = meat_on + typ * h * 0.55
    needed_by = eat_by - CARVE_BUFFER_H * h - rest_h * h
    slack_h = (needed_by - done_hi) / h
    late = done_lo > needed_by
    if slack_h < 0:
        notes.extend(running_late_advice(profile, -slack_h, wrapped=False, stalled=False))
    elif slack_h > 1.0:
        notes.extend(running_early_advice(profile, slack_h))
    rest_from = done_at
    rest_to = eat_by - CARVE_BUFFER_H * h
    return Plan(light, meat_on, wrap_at, done_at, done_lo, done_hi, rest_from, rest_to, eat_by,
                (lo, typ, hi), round(slack_h, 2), late, notes)


def running_late_advice(profile: dict, late_h: float, wrapped: bool, stalled: bool) -> list[str]:
    pit = profile["pit"]
    out = [f"Estimate says you could be about {late_h:.1f} h late (estimate, not a promise)."]
    if pit["target"] < pit["max"]:
        out.append(f"Raise the pit to {pit['max']} °C (the top of this profile's range); "
                   f"that typically cuts the remaining time by 15-25%.")
    ms = profile.get("milestones", {})
    if ms.get("wrap") and not wrapped:
        out.append("Wrap as soon as the bark is set: wrapping shortens the stall a lot.")
    out.append("Rest can be shortened to the minimum, but don't skip it.")
    return out


def running_early_advice(profile: dict, early_h: float) -> list[str]:
    pit = profile["pit"]
    hold = profile.get("max_hold_min", 120) / 60.0
    out = [f"You have about {early_h:.1f} h to spare on the slow estimate."]
    if hold >= 1.0:
        out.append(f"If it finishes early, hold it wrapped in towels in a dry cooler (up to ~{hold:.0f} h).")
    if pit["target"] > pit["min"]:
        out.append(f"Or run the pit at the low end ({pit['min']} °C) to slow things down.")
    return out


@dataclass
class Forecast:
    remaining_h: Optional[float]
    lo_h: Optional[float]
    hi_h: Optional[float]
    done_at: Optional[float]
    method: str
    message: str

    def to_dict(self) -> dict:
        d = asdict(self)
        d["estimate"] = True
        return d


def forecast(profile: dict, weight_kg: float, now: float, meat_on_at: Optional[float],
             meat_c: Optional[float], meat_rate_c_per_h: Optional[float], pit_c: Optional[float],
             stall_state: str = "none", stall_started: Optional[float] = None,
             wrapped: bool = False, plan_remaining_h: Optional[float] = None,
             done_c: Optional[float] = None) -> Forecast:
    """Remaining time to the profile's done temperature (estimate with a range)."""
    ms = profile.get("milestones", {})
    done_c = done_c if done_c is not None else (ms.get("done") or [93, 96])[0]
    if meat_on_at is None:
        lo, typ, hi = cook_hours(profile, weight_kg)
        return Forecast(typ, lo, hi, None, "plan", f"Cook ~{typ:.1f} h after the meat goes on (estimate {lo:.1f}-{hi:.1f} h).")
    elapsed = (now - meat_on_at) / 3600.0
    lo, typ, hi = cook_hours(profile, weight_kg)
    plan_rem = plan_remaining_h if plan_remaining_h is not None else max(0.0, typ - elapsed)
    if meat_c is None:
        return Forecast(plan_rem, max(0, lo - elapsed), max(0, hi - elapsed), now + plan_rem * 3600, "plan",
                        f"No meat reading. Plan says ~{plan_rem:.1f} h left (estimate).")
    if meat_c >= done_c:
        return Forecast(0.0, 0.0, 0.0, now, "done", "At the done temperature: time for the tender check.")
    stall_zone = ms.get("stall")
    kind = profile.get("meat_kind", "brisket")
    stall_h = TYPICAL_STALL_H.get(kind, 0.0) if stall_zone else 0.0
    if wrapped:
        stall_h *= WRAPPED_STALL_FACTOR
    stall_left = 0.0
    if stall_zone:
        if stall_state == "stalled" and stall_started is not None:
            in_stall = (now - stall_started) / 3600.0
            stall_left = max(0.4 * (WRAPPED_STALL_FACTOR if wrapped else 1.0), stall_h - in_stall)
        elif stall_state in ("none", "candidate") and meat_c < stall_zone[1]:
            stall_left = stall_h * (1.0 if meat_c < stall_zone[0] else 0.7)
    trend_rem = None
    if pit_c is not None and meat_rate_c_per_h is not None and meat_rate_c_per_h > 0.5 and pit_c > done_c + 2 \
            and stall_state != "stalled":
        gap = pit_c - meat_c
        tau_h = gap / meat_rate_c_per_h
        trend_rem = tau_h * math.log(gap / (pit_c - done_c))
        # the Newtonian fit can't see the stall coming, so add what is left of it
        if stall_zone and meat_c < stall_zone[1]:
            trend_rem += stall_left
    elif stall_state == "stalled" and pit_c is not None and pit_c > done_c + 2:
        # post-stall finish at a modest rate (~ 4-6 C/h unwrapped, faster wrapped)
        post_rate = 7.0 if wrapped else 4.5
        trend_rem = stall_left + max(0.0, done_c - max(meat_c, stall_zone[1] if stall_zone else meat_c)) / post_rate
    if trend_rem is None:
        rem = plan_rem
        method = "plan"
    else:
        progress = min(1.0, elapsed / max(0.5, typ * 0.4))
        w = 0.3 + 0.6 * progress           # trust the trend more as the cook goes on
        rem = w * trend_rem + (1 - w) * plan_rem
        method = "trend"
    rem = max(0.1, rem)
    spread = 0.35 if method == "plan" else (0.30 if stall_state == "stalled" else 0.2)
    lo_h, hi_h = rem * (1 - spread), rem * (1 + spread)
    if stall_state == "stalled":
        msg = f"In the stall. Done in ~{rem:.1f} h (estimate {lo_h:.1f}-{hi_h:.1f} h)."
    else:
        msg = f"Done in ~{rem:.1f} h (estimate {lo_h:.1f}-{hi_h:.1f} h)."
    return Forecast(round(rem, 2), round(lo_h, 2), round(hi_h, 2), now + rem * 3600, method, msg)
