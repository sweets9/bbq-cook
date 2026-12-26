"""Sidekick chef: the guided cook as a state machine.

prep -> light -> stabilise -> hold -> meat_on -> <the cook's own stages> -> rest -> carve -> done

The part between "meat on" and "rest" is data: `profile["stages"]`, a list the owner can edit. A
stage is

    {"id": "crackle", "type": "hot", "name": "Crackling", "pit": 240, "tolerance": 15,
     "until": {"meat": 52} | {"minutes": 30} | {"pit": 240} | {},      # {} = when the owner says so
     "auto": true,                                                     # false = ask first
     "do": "...", "why": "...", "checklist": [...], "next": "button text"}

types: cook (steady), hot (a high-heat stage), sear (vents wide open), check (is it done?). A
profile without stages (0.3.0 profiles, and cooks that were running during the upgrade) gets the
classic cook [-> sear] -> probe_tender, with the same step ids as before. A profile with
`"monitor": true` has no steps at all.

Each step has an instruction, the why, a checklist, and either an automatic
transition (decided by the engine from the temperatures) or a manual "next"
button. The owner can always move on or go back manually.
"""
from __future__ import annotations

import re
from typing import Optional

STEP_ORDER = ["prep", "light", "stabilise", "hold", "meat_on", "cook", "sear", "probe_tender", "rest",
              "carve", "done"]

# Komodo Kamado sizes (grill diameter, inches) -> fuel factor relative to the
# ~23" baseline the profiles are written for. Area-proportional ASSUMPTION;
# the owner can override the fuel amount on the prep screen.
KK_SIZES = {"16": 0.5, "19": 0.7, "21": 0.85, "23": 1.0, "32": 1.9}


PRE_STEPS = ["prep", "light", "stabilise", "hold", "meat_on"]
POST_STEPS = ["rest", "carve", "done"]
STAGE_TYPES = ("cook", "hot", "sear", "check")
PHASE_OF_TYPE = {"cook": "cook", "hot": "cook", "sear": "sear", "check": "probe_tender"}


def stages(profile: dict) -> list[dict]:
    """The cooking stages of a profile (generated for profiles that don't list their own)."""
    if profile.get("monitor"):
        return []
    if profile.get("stages"):
        return profile["stages"]
    ms = profile.get("milestones") or {}
    out = [{"id": "cook", "type": "cook", "name": "Cook", "legacy": True}]
    if profile.get("sear"):
        out.append({"id": "sear", "type": "sear", "name": "Sear", "pit": profile["sear"].get("sear_pit", 260),
                    "legacy": True})
    out.append({"id": "probe_tender", "type": "check", "legacy": True,
                "name": "Probe-tender check" if ms.get("probe_tender_from") else "Done check"})
    return out


def stage(profile: dict, step: str) -> Optional[dict]:
    return next((x for x in stages(profile) if x["id"] == step), None)


def phase_of(profile: dict, step: str) -> str:
    """What kind of step this is, for the vent coach and the alarms: the fixed steps are their
    own phase, a stage maps by its type."""
    g = stage(profile, step)
    return PHASE_OF_TYPE.get(g.get("type", "cook"), "cook") if g else step


def steps_for(profile: dict) -> list[str]:
    if profile.get("monitor"):
        return ["monitor", "done"]
    post = [x for x in POST_STEPS if x != "rest" or (profile.get("rest_min") or [0, 0])[1] > 0]
    return PRE_STEPS + [x["id"] for x in stages(profile)] + post


def planned_pit(profile: dict, step: str) -> tuple[str, float]:
    """(zone, planned pit temperature) of a step. Steps in the same zone share a target, so a
    target the owner changes while heating up still holds for the cook that follows. The steps
    before the food goes on use the first stage's temperature."""
    gs = stages(profile)
    g = stage(profile, step)
    if g is None and gs:
        g = gs[0] if step in PRE_STEPS else gs[-1]
        if step not in PRE_STEPS and g.get("type") == "check":
            g = None
    if g is not None and g.get("pit"):
        return g["id"], float(g["pit"])
    return "main", float(profile["pit"]["target"])


def tolerance_of(profile: dict, step: str) -> float:
    g = stage(profile, step)
    if g is not None and g.get("tolerance"):
        return float(g["tolerance"])
    if step in PRE_STEPS and stages(profile) and stages(profile)[0].get("tolerance"):
        return float(stages(profile)[0]["tolerance"])
    return float(profile["pit"].get("tolerance", 8))


def clean_stages(raw: list) -> list[dict]:
    """Validate stages typed in the editor (raises ValueError with a readable message)."""
    if not isinstance(raw, list) or not raw:
        raise ValueError("A cook needs at least one stage.")
    if len(raw) > 12:
        raise ValueError("A cook can have at most 12 stages.")
    out, seen = [], set(PRE_STEPS + POST_STEPS + ["monitor"])
    for i, g in enumerate(raw, 1):
        if not isinstance(g, dict):
            raise ValueError(f"Stage {i} is not valid.")
        name = str(g.get("name") or f"Stage {i}").strip()[:40]
        typ = g.get("type") or "cook"
        if typ not in STAGE_TYPES:
            raise ValueError(f"Stage {i}: unknown type {typ!r}.")
        sid = re.sub(r"[^a-z0-9_]+", "_", str(g.get("id") or name).lower()).strip("_") or f"stage_{i}"
        while sid in seen:
            sid += "_2"
        seen.add(sid)
        d: dict = {"id": sid, "type": typ, "name": name}
        if g.get("legacy") and sid in ("cook", "sear", "probe_tender"):
            d["legacy"] = True
        for k, lo, hi in (("pit", 40, 400), ("tolerance", 2, 40)):
            if g.get(k) not in (None, ""):
                v = float(g[k])
                if not lo <= v <= hi:
                    raise ValueError(f"{name}: {k} must be {lo} to {hi}.")
                d[k] = v
        u = g.get("until") or {}
        end = {}
        for k, lo, hi in (("meat", 20, 110), ("minutes", 1, 2880), ("pit", 40, 400)):
            if u.get(k) not in (None, ""):
                v = float(u[k])
                if not lo <= v <= hi:
                    raise ValueError(f"{name}: '{k}' must be {lo} to {hi}.")
                end[k] = v
        if end:
            d["until"] = end
        if g.get("auto") is False:
            d["auto"] = False
        if g.get("off"):
            d["off"] = True                      # the food is off the heat during this stage
        for k in ("do", "why", "next"):
            if g.get(k):
                d[k] = str(g[k])[:1000]
        if g.get("checklist"):
            d["checklist"] = [str(x)[:200] for x in g["checklist"] if str(x).strip()][:12]
        out.append(d)
    return out


def until_text(g: dict, shift: float = 0.0) -> str:
    u = g.get("until") or {}
    bits = []
    if u.get("meat"):
        bits.append(f"the meat reaches {u['meat'] + shift:.0f} °C")
    if u.get("pit"):
        bits.append(f"the pit reaches {u['pit']:.0f} °C")
    if u.get("minutes"):
        bits.append(f"{u['minutes']:.0f} minutes " + ("at that heat" if g.get("type") == "hot" else "are up"))
    return " or ".join(bits)


def next_step(profile: dict, step: str) -> Optional[str]:
    s = steps_for(profile)
    i = s.index(step) if step in s else 0
    return s[i + 1] if i + 1 < len(s) else None


def prev_step(profile: dict, step: str) -> Optional[str]:
    s = steps_for(profile)
    i = s.index(step) if step in s else 0
    return s[i - 1] if i > 0 else None


BRIQUETTE_KG = 0.025          # a typical pillow briquette
BRIQUETTE_WEIGHT_RATIO = 1.3  # briquettes give less heat per kg than lump (estimate)


def fuel_kg(profile: dict, kk_size: str = "23", weight_kg: Optional[float] = None, pieces: int = 1,
            burn_factor: float = 1.0) -> float:
    """Lump to load (kg, an estimate). The profile's amount is for its default weight; it is
    scaled by how long this cook runs at the slow end of the estimate, plus a little for
    heating each extra piece. Never below 60 % of the profile amount. `burn_factor` is what this
    owner's own cooks burned compared with the model (see fuel.py)."""
    base = profile.get("fuel", {}).get("kg", 4.0)
    default_w = profile.get("default_weight_kg", 4.0)
    w = weight_kg or default_w

    def need(kg: float) -> float:
        hours = profile.get("base_hours", 0.0) + profile["hours_per_kg"][2] * kg + 1.0     # + fire-up
        return 0.3 + hours * 0.0022 * max(10.0, profile["pit"]["target"] - 20.0)
    kg = max(0.6 * base, base * need(w) / need(default_w)) + 0.05 * w * (max(1, pieces) - 1)
    return round(kg * KK_SIZES.get(str(kk_size), 1.0) * burn_factor, 1)


def briquettes(lump_kg: float) -> int:
    """Roughly how many standard briquettes replace this much lump (estimate, nearest 10)."""
    return int(round(lump_kg * BRIQUETTE_WEIGHT_RATIO / BRIQUETTE_KG / 10.0) * 10)


def step_info(step: str, profile: dict, ctx: dict) -> dict:
    """The step as shown to the owner: the general text, then this cook's own words."""
    if step == "monitor":
        return {"id": step, "title": "Watching your probes", "instruction": "No steps and no advice. Set your own alerts "
                "below; everything is recorded and charted.", "why": "", "checklist": [], "buttons": [], "auto": False,
                "next_label": "Finish"}
    g = stage(profile, step)
    if g is not None and not g.get("legacy"):
        return _stage_info(g, profile, ctx)
    d = _step_info(step, profile, ctx)
    rest = profile.get("rest_min") or [0, 0]
    ctx = {**ctx, "rest_lo": rest[0], "rest_hi": rest[1]}
    own = (profile.get("text") or {}).get(step) or {}
    if own.get("title"):
        d["title"] = own["title"]
    if own.get("do"):
        d["instruction"] = own["do"].format(**{k: f"{v:g}" for k, v in ctx.items() if isinstance(v, (int, float))}) \
            if "{" in own["do"] else own["do"]
        left = ctx.get("rest_left_min") if step == "rest" else None
        if left is not None and left > 0:
            d["instruction"] += f" About {left:.0f} min to go."
    if own.get("why"):
        d["why"] = own["why"]
    if own.get("checklist"):
        d["checklist"] = list(own["checklist"])
    if own.get("extra"):
        at = 1 if step == "prep" else 0
        d["checklist"] = d["checklist"][:-1] + list(own["extra"]) + d["checklist"][-1:] if at else \
            list(own["extra"]) + d["checklist"]
    if own.get("next"):
        d["next_label"] = own["next"]
    if step == "prep" and ctx.get("fuel_text"):
        d["instruction"] = f"Clean out the old ash, load {ctx['fuel_text']}, set up for {profile.get('setup', 'indirect')}."
        d["checklist"] = [f"Charcoal loaded: {ctx['fuel_text']}. {(profile.get('fuel') or {}).get('guidance', '')}".strip()
                          if c.startswith("Lump loaded") else c for c in d["checklist"]]
    return d


def _stage_info(g: dict, profile: dict, ctx: dict) -> dict:
    typ = g.get("type", "cook")
    end = until_text(g, ctx.get("meat_shift", 0.0))
    auto = bool(end) and g.get("auto", True)
    d = {"id": g["id"], "title": g["name"], "instruction": g.get("do") or "Lid closed, hands off. I'm watching the "
         "pit and the meat.", "why": g.get("why", ""), "checklist": list(g.get("checklist") or []), "auto": auto,
         "next_label": g.get("next") or "Next stage", "buttons": []}
    if end:
        d["auto_hint"] = f"Moves on when {end}." if auto else f"I'll ask you when {end}."
    left = ctx.get("stage_left_min")
    if left is not None and left > 0:
        d["instruction"] += f" About {left:.0f} min to go."
    if typ == "check":
        lo, hi = ctx.get("done") or (profile.get("milestones") or {}).get("done") or [0, 0]
        if not g.get("do"):
            d["instruction"] = f"Check the thickest part in a couple of places: {lo:.0f}-{hi:.0f} °C."
        d["next_label"] = g.get("next") or "It's done"
        d["buttons"] = [{"action": "not_yet", "label": "Not yet, check again later"}]
    return d


def _step_info(step: str, profile: dict, ctx: dict) -> dict:
    """Text, checklist and transition mode for a step. ctx carries live values
    (pit, target, start vents, fuel, meat temps, timers) for the wording."""
    pit = profile["pit"]
    ms = profile.get("milestones", {})
    tgt = ctx.get("target", pit["target"])
    sb, st = ctx.get("start_bottom", 15), ctx.get("start_top", 30)
    kg = ctx.get("fuel_kg", fuel_kg(profile))
    meat_names = ctx.get("meat_names") or ["meat"]
    d: dict = {"id": step, "auto": False, "next_label": "Next", "checklist": [], "buttons": []}
    if step == "prep":
        d.update(
            title="Prep",
            instruction=f"Clean out the old ash, load about {kg:g} kg of lump, set up for indirect.",
            why="Ash blocks airflow, which makes the vents unpredictable. Enough lump for the whole cook means "
                "no refuelling mid-cook. Big lumps at the bottom, small on top, so air can get through.",
            checklist=["Ash cleared from the firebox and ash pit (stir it through the grate)",
                       "Gasket and ash door checked",
                       f"Lump loaded: about {kg:g} kg (or roughly {briquettes(kg)} briquettes). {profile.get('fuel', {}).get('guidance', '')}",
                       "Heat deflector / stone in place, drip pan on it",
                       "Meat trimmed and seasoned, in the fridge until it goes on",
                       f"Probes ready: pit probe clipped at grate level, away from the meat; "
                       f"meat probe(s) for {', '.join(meat_names)}"],
            next_label="Ready to light")
    elif step == "light":
        d.update(
            title="Light the fire",
            instruction="Light ONE spot in the middle-top of the lump with a fire starter. Lid open about "
                        "10 minutes, then close it with both vents fully open.",
            why="A single lit spot spreads slowly, so the fire stays small and easy to hold at low-and-slow "
                "temperatures. Lighting several spots makes a big fire that overshoots.",
            checklist=["Starter lit in one spot", "Lid open ~10 min until the starter has burned down",
                       "Lid closed, bottom vent fully open, top vent fully open"],
            next_label="Fire is going", auto=True,
            auto_hint="Moves on by itself once the pit starts climbing.")
    elif step == "stabilise":
        d.update(
            title="Bring it up to temperature",
            instruction=f"Let the pit climb to {tgt:.0f} °C. I'll tell you when to close the top (to ~{st:g}%) "
                        f"and the bottom (to ~{sb:g} mm). Close early: about 20 °C below target.",
            why="Ceramic stores a lot of heat. If you overshoot, it takes an hour or more to come back down, "
                "so creep up to the target instead.",
            checklist=["Top vent closed to the starting point when told",
                       "Bottom vent closed to the starting point when told"],
            next_label="It's stable", auto=True,
            auto_hint=f"Moves on when the pit has been within ±{pit['tolerance']} °C of {tgt:.0f} for 10 minutes.")
    elif step == "hold":
        left = ctx.get("hold_left_min")
        d.update(
            title="Hold steady",
            instruction=f"Hold {tgt:.0f} °C for {ctx.get('hold_min', 30):.0f} minutes before the meat goes on."
                        + (f" About {left:.0f} min to go." if left is not None else ""),
            why="This proves the setting holds, heats the ceramic through and lets the thick white start-up "
                "smoke turn into thin blue smoke, which tastes much better.",
            checklist=["Smoke is thin and blue-ish, not thick and white", "Meat out of the fridge, probes ready"],
            next_label="Skip the hold", auto=True,
            auto_hint="Moves on by itself after the hold time in the band.")
    elif step == "meat_on":
        d.update(
            title="Meat on",
            instruction="Put the meat on fat side as you like, insert the meat probe(s) into the thickest part "
                        "(not touching bone or fat seams) and close the lid quickly.",
            why="The pit will dip when the lid opens and the cold meat goes on. That's expected: don't touch the "
                "vents, it recovers.",
            checklist=["Meat on the grate, away from the pit probe", "Meat probe(s) in the thickest part",
                       "Lid closed"],
            next_label="Meat is on")
    elif step == "cook":
        lines = []
        if ms.get("stall"):
            lines.append(f"Expect the stall around {ms['stall'][0]}-{ms['stall'][1]} °C: the meat can sit there "
                         f"for hours. That's normal; don't chase it with the vents.")
        if ms.get("wrap"):
            w = ms["wrap"]
            lines.append(f"Wrap in {w.get('material', 'paper')} at about {w['temp'][0]}-{w['temp'][1]} °C. "
                         f"{w.get('hint', '')}")
        d.update(
            title="Cook",
            instruction="Lid closed, hands off. I'm watching the pit and the meat." ,
            why=" ".join(lines) or "Every time you open the lid you add time to the cook.",
            checklist=["Don't open the lid unless you're spritzing or wrapping"],
            next_label="Check for doneness", auto=True,
            auto_hint="Moves on when the meat reaches the doneness check temperature.")
    elif step == "sear":
        s = profile.get("sear", {})
        d.update(
            title="Sear",
            instruction=s.get("instruction", "Open up for a hot sear."),
            why="Reverse sear: the gentle smoke cooks it evenly edge to edge, the hot sear adds the crust at "
                "the very end so it doesn't overcook.",
            checklist=["Steak off and tented", "Deflector out", "Vents fully open", "Seared both sides"],
            next_label="Seared, rest it")
    elif step == "probe_tender":
        tender = ms.get("tender_test") or ("Slide a probe or skewer into the thickest part in a few places: it "
                                           "should go in like into soft butter with almost no resistance.")
        if ms.get("probe_tender_from") is None:
            tender = ms.get("doneness_note", "Check the temperature in the thickest part.")
            title = "Done check"
        else:
            title = "Probe-tender check"
        d.update(
            title=title,
            instruction=tender,
            why=f"Done is about {ms.get('done', [0, 0])[0]}-{ms.get('done', [0, 0])[1]} °C, but tenderness, not the "
                    f"number, decides. If it's still tight, give it another 20-30 minutes and check again."
            if ms.get("probe_tender_from") else f"Target {ms.get('done', [0, 0])[0]}-{ms.get('done', [0, 0])[1]} °C in the "
                f"thickest part, not touching bone.",
            checklist=["Checked in more than one spot"],
            next_label="It's done, rest it",
            buttons=[{"action": "not_yet", "label": "Not yet, check again later"}])
    elif step == "rest":
        lo, hi = profile.get("rest_min", [30, 60])
        left = ctx.get("rest_left_min")
        d.update(
            title="Rest",
            instruction=f"Rest {lo}-{hi} min" + (" wrapped in a towel in a dry cooler." if hi >= 60 else
                                                 " loosely tented.") +
            (f" About {left:.0f} min to go." if left is not None and left > 0 else "") +
            " Then close both vents fully to put the fire out.",
            why="Resting lets the juices settle back and the temperature even out; a long rest in a cooler "
                "makes brisket and pork more tender, and holds them hot for hours if you finished early.",
            checklist=["Meat resting", "Both vents fully closed (saves the leftover lump)"],
            next_label="Ready to carve")
    elif step == "carve":
        d.update(
            title="Carve",
            instruction="Slice against the grain. Brisket: separate the point from the flat first; flat in "
                        "pencil-thick slices, point a little thicker." if str(profile.get("id", "")).startswith("brisket") else
                        "Slice across the grain, or pull it apart if it was cooked to pull. Both vents shut?",
            why="Cutting across the muscle fibres makes every slice tender.",
            checklist=["Note what worked for next time"],
            next_label="Finish cook")
    else:
        d.update(title="Done", instruction="Cook finished. Have a look at the review page and add notes for next time.",
                 why="", next_label="")
    return d
