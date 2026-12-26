"""Shared data types. Everything internal is degrees Celsius and epoch seconds."""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Optional

PROBE_IDS = ("p1", "p2", "p3", "p4")
ROLES = ("grate", "meat", "exhaust", "ambient", "unused")

# Reading quality values. Anything other than "ok" means "no reading": the
# temperature must be None and must never be treated as 0 or as the last value.
Q_OK = "ok"
Q_UNPLUGGED = "unplugged"
Q_UNAVAILABLE = "unavailable"   # source says unavailable / unknown
Q_INVALID = "invalid"           # could not parse / out of physical range
Q_FROZEN = "frozen"             # the source still shows a value, but the probe stopped updating it
QUALITIES = (Q_OK, Q_UNPLUGGED, Q_UNAVAILABLE, Q_INVALID, Q_FROZEN)

# Physically plausible probe range for a kamado (deg C). Outside -> invalid.
MIN_VALID_C = -30.0
MAX_VALID_C = 450.0


@dataclass
class Reading:
    """A normalised probe reading as published by every adapter."""
    probe: str                 # "p1".."p4"
    temp_c: Optional[float]    # None unless quality == "ok"
    ts: float                  # epoch seconds (cook clock)
    quality: str = Q_OK

    def __post_init__(self) -> None:
        if self.quality != Q_OK:
            self.temp_c = None
        elif self.temp_c is None:
            self.quality = Q_UNAVAILABLE
        elif not (MIN_VALID_C <= self.temp_c <= MAX_VALID_C):
            self.temp_c = None
            self.quality = Q_INVALID

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class ProbeConfig:
    probe: str
    role: str = "unused"       # one of ROLES
    name: str = ""             # e.g. "point", "flat", "pit"

    def label(self) -> str:
        return self.name or {"grate": "Pit", "meat": "Meat", "exhaust": "Exhaust",
                             "ambient": "Ambient"}.get(self.role, self.probe)


def default_probes() -> list[ProbeConfig]:
    return [ProbeConfig("p1", "grate", "Pit"), ProbeConfig("p2", "meat", "Meat"),
            ProbeConfig("p3", "unused", ""), ProbeConfig("p4", "unused", "")]


def c_to_f(c: Optional[float]) -> Optional[float]:
    return None if c is None else c * 9.0 / 5.0 + 32.0


def f_to_c(f: Optional[float]) -> Optional[float]:
    return None if f is None else (f - 32.0) * 5.0 / 9.0


@dataclass
class Vents:
    bottom_mm: float = 100.0   # Komodo Kamado bottom slider opening in mm (0 = shut)
    top_pct: float = 100.0     # top vent / daisy wheel, % open

    def to_dict(self) -> dict:
        return {"bottom_mm": round(self.bottom_mm, 1), "top_pct": round(self.top_pct, 1)}


@dataclass
class AdapterStatus:
    name: str
    state: str = "idle"        # idle | connecting | ok | error | stopped
    message: str = ""
    last_reading_ts: Optional[float] = None
    extra: dict = field(default_factory=dict)
