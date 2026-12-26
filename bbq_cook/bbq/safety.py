"""Food-safety temperatures and rests, with their sources.

Every number was read from the page listed next to it on 25 Dec 2026. Australian guidance is
used where it exists; where two Australian bodies differ, the higher number is used (poultry:
NSW Food Authority says 74 °C, the Food Safety Information Council says 75 °C, so 75).

This module only informs. The owner can set any temperature; below the safe one the app says so
once, on screen, and does what it is told.
"""
from __future__ import annotations

from typing import Optional

SOURCES = {
    "nsw": {"name": "NSW Food Authority, Cooking temperatures",
            "url": "https://www.foodauthority.nsw.gov.au/consumer/food-safety-home/cooking-temperatures"},
    "fsic": {"name": "Food Safety Information Council (Australia), Meat thermometers",
             "url": "https://www.foodsafety.asn.au/topic/meat-thermometers/"},
    "fsic_poultry": {"name": "Food Safety Information Council (Australia), Poultry",
                     "url": "https://www.foodsafety.asn.au/topic/tips-poultry/"},
    "fsic_danger": {"name": "Food Safety Information Council (Australia), Temperature danger zone",
                    "url": "https://www.foodsafety.asn.au/topic/temperature-danger-zone/"},
    "nsw_raw": {"name": "NSW Food Authority, Raw meat safe eating",
                "url": "https://www.foodauthority.nsw.gov.au/consumer/food-extra-care/raw-meat-safe-eating"},
}

# class -> minimum centre temperature (°C), minimum rest (min) that is part of the guidance, why, sources
CLASSES = {
    "whole_cut": {"label": "Whole cuts of pork, beef, lamb and veal", "min_c": 63, "rest_min": 3,
                  "text": "63 °C in the centre, then at least 3 minutes' rest (medium rare). 71 °C is medium, 77 °C well done.",
                  "sources": ["nsw"]},
    "steak": {"label": "Steaks and other solid beef or lamb", "min_c": 63, "rest_min": 3,
              "text": "The safe temperature is 63 °C and a 3 minute rest. A solid steak seared all over is commonly "
                      "eaten rarer; don't serve it that way to young children, pregnant women, older people or "
                      "anyone with a weak immune system.",
              "sources": ["nsw", "nsw_raw"]},
    "processed": {"label": "Rolled, stuffed, minced, tenderised, marinated or moisture-infused meat", "min_c": 75,
                  "rest_min": 0,
                  "text": "75 °C in the centre: bacteria can be right through this meat, not only on the surface. Check the "
                          "label, a lot of supermarket pork is moisture-infused.",
                  "sources": ["fsic"]},
    "poultry": {"label": "Chicken, turkey and other poultry", "min_c": 75, "rest_min": 0,
                "text": "75 °C in the thickest part of the breast and thigh, not touching bone.",
                "sources": ["fsic_poultry", "nsw"]},
    "fish": {"label": "Fish", "min_c": 63, "rest_min": 0, "text": "63 °C in the thickest part.", "sources": ["nsw"]},
    "ham_raw": {"label": "Fresh (raw) ham", "min_c": 71, "rest_min": 0, "text": "71 °C in the centre.",
                "sources": ["nsw"]},
    "ham_cooked": {"label": "Ready-to-eat ham, reheated", "min_c": 60, "rest_min": 0,
                   "text": "It's already cooked: reheat to 60 °C in the centre.", "sources": ["nsw"]},
}
HOLD_MIN_C = 60
HOLD_TEXT = ("Keep cooked meat at 60 °C or hotter while it waits. Between 5 and 60 °C is the danger zone where "
             "bacteria grow.")

# default class by meat kind, for profiles without a "safety" field (custom cooks, 0.3.0 profiles)
KIND_CLASS = {"brisket": "whole_cut", "pork": "whole_cut", "lamb": "whole_cut", "ribs": "whole_cut",
              "roast": "whole_cut", "belly": "whole_cut", "chicken": "poultry", "steak": "steak", "fish": "fish",
              "ham": "ham_cooked", "mince": "processed"}


def class_for(profile: dict) -> Optional[str]:
    c = profile.get("safety")
    if c in CLASSES:
        return c
    return None if c == "none" else KIND_CLASS.get(profile.get("meat_kind") or "")


def info(profile: dict) -> Optional[dict]:
    """The guidance shown for a cook: numbers, words and links."""
    c = class_for(profile)
    if c is None:
        return None
    d = CLASSES[c]
    return {"class": c, **{k: d[k] for k in ("label", "min_c", "rest_min", "text")},
            "hold": HOLD_TEXT, "sources": [SOURCES[s] for s in d["sources"]] + [SOURCES["fsic_danger"]]}


def warning(profile: dict, done_c: Optional[float], rest_min: Optional[float] = None) -> Optional[str]:
    """A plain sentence if this target is below the guidance, else None."""
    c = class_for(profile)
    if c is None or done_c is None:
        return None
    d = CLASSES[c]
    if done_c < d["min_c"] - 0.05:
        return (f"{done_c:.0f} °C is below the {d['min_c']} °C food-safety temperature for "
                f"{d['label'][0].lower() + d['label'][1:]}. Your call.")
    if rest_min is not None and rest_min < d["rest_min"]:
        return f"Food-safety guidance includes a rest of at least {d['rest_min']} minutes for this meat."
    return None


def all_info() -> dict:
    return {"classes": [{"id": k, **{x: v[x] for x in ("label", "min_c", "rest_min", "text")},
                         "sources": [SOURCES[s] for s in v["sources"]]} for k, v in CLASSES.items()],
            "hold": {"min_c": HOLD_MIN_C, "text": HOLD_TEXT, "sources": [SOURCES["fsic_danger"]]},
            "checked": "2026-12-25"}
