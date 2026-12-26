"""Kamado + meat thermal simulator.

This is a *model*, calibrated to be plausible, not a physical truth. See
DESIGN.md for the assumptions. Summary:

Air path: bottom slider (mm open, 0..100) and top vent (% open) act like two
orifices in series, so the effective opening is
    A = 1 / sqrt(1/b^2 + 1/(r*t)^2) + leak
with b = bottom_mm/100, t = top_pct/100 and r = top-to-bottom full-area ratio.
That is why the bottom vent sets the baseline and the top fine-tunes once it
is the smaller of the two.

Fire: the heat output the air supply can sustain is Q_air(A); the steady pit
rise over ambient is calibrated to dT = C * A^p (p ~ 0.55, so small openings
give 90-110 C and wide open gives 250+ C, matching community vent charts).
A one-spot fire starts small (lit fraction L ~ 3 %) and spreads at a rate
that grows with airflow, which caps output early in the cook. The fire output
follows its target with a first-order lag (faster up than down: glowing coals
keep burning after you close a vent). Fuel burns in proportion to output; as
the load runs low the fire capacity drops so vents can no longer hold temp.

Heat network: pit air/grate/deflector node (small capacity) coupled to the
ceramic shell (large capacity, slow: ~25 min time constant) which loses heat
to ambient; exhaust gas loss grows with airflow; the meat draws heat from the
pit; an open lid adds a large loss and floods the fire with air.

Meat: two nodes (shell and core) with convective input and evaporative
cooling at the surface that rises steeply with surface temperature and is
limited by surface moisture; this produces the stall. Wrapping cuts
evaporation by ~90 % (paper) and convective input a little.
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass, field, asdict
from typing import Optional

from .models import Reading, Q_OK, Q_UNPLUGGED

LATENT_J_PER_KG = 2.26e6
CP_MEAT = 3500.0

# per-kind meat parameters: area coefficient (m^2 per kg^(2/3)), internal
# conductance coefficient (W/K per kg^(1/3)), surface moisture fraction of mass,
# evaporation scale, and the rough wet-bulb pivot (deg C)
MEAT_KINDS = {
    "brisket":   dict(area=0.050, kint=1.6, moist=0.14, evap=80.0, pivot=70.0),
    "pork":      dict(area=0.055, kint=2.2, moist=0.10, evap=55.0, pivot=70.0),
    "lamb":      dict(area=0.058, kint=2.4, moist=0.09, evap=50.0, pivot=70.0),
    "ribs":      dict(area=0.060, kint=2.6, moist=0.10, evap=70.0, pivot=70.0),
    "chicken":   dict(area=0.055, kint=2.2, moist=0.03, evap=25.0, pivot=72.0),
    "roast":     dict(area=0.050, kint=1.9, moist=0.05, evap=30.0, pivot=72.0),
    "belly":     dict(area=0.070, kint=3.4, moist=0.06, evap=35.0, pivot=70.0),
    "ham":       dict(area=0.045, kint=1.7, moist=0.03, evap=20.0, pivot=72.0),
    "fish":      dict(area=0.080, kint=4.0, moist=0.03, evap=20.0, pivot=72.0),
    "steak":     dict(area=0.110, kint=5.0, moist=0.02, evap=20.0, pivot=72.0),
}


@dataclass
class Meat:
    name: str
    kind: str = "brisket"
    mass_kg: float = 5.0
    t_shell: float = 4.0
    t_core: float = 4.0
    moisture_kg: float = 0.0
    moisture0_kg: float = 0.0
    wrapped: bool = False
    off: bool = False          # taken off the heat and tented (reverse sear, crackling)
    offset_c: float = 0.0      # probe placement bias (thicker part reads a bit lower)

    def __post_init__(self) -> None:
        if self.moisture0_kg <= 0:
            self.moisture0_kg = MEAT_KINDS[self.kind]["moist"] * self.mass_kg
            self.moisture_kg = self.moisture0_kg


@dataclass
class KamadoParams:
    ambient_c: float = 20.0
    c_pit: float = 4000.0          # J/K pit air + grate + deflector (effective)
    c_ceramic: float = 30000.0     # J/K effective ceramic mass
    h_pit_ceramic: float = 80.0    # W/K
    u_out: float = 12.0            # W/K ceramic to ambient
    h_exhaust: float = 30.0        # W/K per unit effective opening
    top_ratio: float = 0.6         # top full-open area relative to bottom full-open
    leak: float = 0.008            # gasket/ash-door leak (effective opening)
    cal_c: float = 361.0           # steady dT = cal_c * A^p
    cal_p: float = 0.55
    q_max: float = 9000.0          # W, full firebox fully lit
    spread_rate: float = 0.0028    # 1/s fire spread at wide-open airflow
    tau_fire_up: float = 240.0     # s
    tau_fire_down: float = 600.0   # s
    hv_eff: float = 22e6           # J/kg effective lump heat value
    fuel_low_kg: float = 0.5       # below this the fire capacity shrinks
    lid_loss: float = 250.0        # W/K when the lid is open
    lid_air: float = 0.25          # extra opening when the lid is open
    h_meat: float = 10.0           # W/m^2K convective + radiative

    def for_fuel(self, kind: str = "lump", size: Optional[str] = "mixed", leftovers: bool = False) -> "KamadoParams":
        """Small lump catches and flares fast; beads are steadier; chunky leftovers have little surface
        left, so they give up much earlier as the load runs down. (Plausible, not measured.)"""
        if kind == "lump" and size == "small":
            self.spread_rate *= 1.8
            self.q_max *= 1.4
            self.tau_fire_up *= 0.6
            self.cal_c *= 1.10
        elif kind == "beads":
            self.spread_rate *= 0.8
            self.tau_fire_up *= 1.3
        if leftovers or (kind == "lump" and size == "chunky"):
            self.spread_rate *= 0.7
            self.q_max *= 0.7
            self.fuel_low_kg = 1.4
            self.cal_c *= 0.95
        return self

    def for_target(self, target_c: float) -> "KamadoParams":
        """The default calibration tops out near 270 C wide open. A real kamado goes well past
        that with a full, clean firebox, so hot cooks (pizza, steaks) get a stronger fire."""
        if target_c >= 230:
            self.cal_c *= 1.0 + min(0.5, (target_c - 200) / 240.0)
            self.q_max *= 1.6
        return self

    @property
    def u_eff(self) -> float:
        return self.h_pit_ceramic * self.u_out / (self.h_pit_ceramic + self.u_out)


@dataclass
class Faults:
    lid_open_until: Optional[float] = None
    wifi_drop_until: Optional[float] = None
    unplugged: list = field(default_factory=list)       # probe ids
    touching: list = field(default_factory=list)        # meat probe ids touching grate
    extra_leak: float = 0.0                              # runaway (lid not latched / gasket)
    dropout_prob: float = 0.003                         # random single-sample loss


@dataclass
class SimState:
    t: float = 0.0                 # epoch seconds (sim clock)
    t_pit: float = 20.0
    t_ceramic: float = 20.0
    t_exhaust: float = 20.0
    q: float = 0.0
    lit: float = 0.0               # lit fraction 0..1
    fuel_kg: float = 4.0
    fuel0_kg: float = 4.0
    bottom_mm: float = 100.0
    top_pct: float = 100.0
    meats: list = field(default_factory=list)
    faults: Faults = field(default_factory=Faults)
    ambient_c: float = 20.0


class KamadoSim:
    """Deterministic (seeded) kamado simulator.

    probe_map maps probe id -> ("grate"|"exhaust"|"ambient"|"meat:<name>"|"none").
    """

    def __init__(self, start_ts: float, seed: int = 1, params: Optional[KamadoParams] = None,
                 fuel_kg: float = 4.0, probe_map: Optional[dict] = None,
                 noise_c: float = 0.3, dt: float = 2.0, probe_offsets: Optional[dict] = None) -> None:
        self.p = params or KamadoParams()
        self.rng = random.Random(seed)
        self.seed = seed
        self.dt = dt
        self.noise_c = noise_c
        self.s = SimState(t=start_ts, t_pit=self.p.ambient_c, t_ceramic=self.p.ambient_c,
                          t_exhaust=self.p.ambient_c, fuel_kg=fuel_kg, fuel0_kg=fuel_kg,
                          ambient_c=self.p.ambient_c)
        self.probe_map = probe_map or {"p1": "grate", "p2": "meat:Meat", "p3": "none", "p4": "none"}
        # several probes in one piece of meat read slightly differently (point vs flat)
        self.probe_offsets = probe_offsets or {}

    # ------------------------------------------------------------------ physics
    def opening(self, lid_open: bool = False) -> float:
        b = max(0.0, min(1.0, self.s.bottom_mm / 100.0))
        t = max(0.0, min(1.0, self.s.top_pct / 100.0)) * self.p.top_ratio
        if b <= 0 or t <= 0:
            a = 0.0
        else:
            a = 1.0 / math.sqrt(1.0 / b ** 2 + 1.0 / t ** 2)
        a += self.p.leak + self.s.faults.extra_leak
        if lid_open:
            a += self.p.lid_air
        return a

    def q_air(self, a: float) -> float:
        """Heat output the airflow can sustain (W)."""
        p = self.p
        return (p.u_eff + p.h_exhaust * a) * p.cal_c * (a ** p.cal_p)

    def steady_pit_for(self, bottom_mm: float, top_pct: float) -> float:
        """Steady pit temp with a fully established fire and no meat (for docs/tests)."""
        saved = (self.s.bottom_mm, self.s.top_pct)
        self.s.bottom_mm, self.s.top_pct = bottom_mm, top_pct
        a = self.opening()
        self.s.bottom_mm, self.s.top_pct = saved
        return self.p.ambient_c + self.p.cal_c * a ** self.p.cal_p

    def lid_is_open(self) -> bool:
        u = self.s.faults.lid_open_until
        return u is not None and self.s.t < u

    def step(self, dt: float) -> None:
        s, p = self.s, self.p
        lid = self.lid_is_open()
        a = self.opening(lid)
        amb = s.ambient_c
        # fire
        if s.lit > 0 and s.fuel_kg > 0:
            s.lit += p.spread_rate * min(1.0, a / 0.5) * s.lit * (1.0 - s.lit) * dt
            s.lit = min(1.0, s.lit)
            fuel_factor = min(1.0, s.fuel_kg / p.fuel_low_kg) ** 0.8
            cap = s.lit * p.q_max * fuel_factor
            qa = self.q_air(a)
            # smooth minimum of the two limits
            target = (cap * qa) / ((cap ** 4 + qa ** 4) ** 0.25) if cap > 0 and qa > 0 else 0.0
            tau = p.tau_fire_up if target > s.q else p.tau_fire_down
            s.q += (target - s.q) * min(1.0, dt / tau)
            s.fuel_kg = max(0.0, s.fuel_kg - s.q * dt / p.hv_eff)
        else:
            s.q += (0.0 - s.q) * min(1.0, dt / p.tau_fire_down)
        # meat heat draw
        meat_w = 0.0
        for m in s.meats:
            if m.off:
                self._step_meat(m, dt, amb + 0.4 * max(0.0, m.t_shell - amb))
            else:
                meat_w += self._step_meat(m, dt, s.t_pit)
        loss_exh = p.h_exhaust * a * (s.t_pit - amb)
        loss_lid = p.lid_loss * (s.t_pit - amb) if lid else 0.0
        to_cer = p.h_pit_ceramic * (s.t_pit - s.t_ceramic)
        s.t_pit += (s.q - to_cer - loss_exh - loss_lid - meat_w) / p.c_pit * dt
        s.t_ceramic += (to_cer - p.u_out * (s.t_ceramic - amb)) / p.c_ceramic * dt
        # exhaust gas: hotter than the grate by an amount that tracks fire output (lagging)
        ex_target = s.t_pit + 15.0 * s.q / 1000.0
        s.t_exhaust += (ex_target - s.t_exhaust) * min(1.0, dt / 120.0)
        # slow ambient wander
        s.ambient_c += (p.ambient_c - s.ambient_c) * dt / 3600.0 + self.rng.gauss(0, 0.01) * math.sqrt(dt)
        s.t += dt

    def _step_meat(self, m: Meat, dt: float, t_pit: float) -> float:
        k = MEAT_KINDS[m.kind]
        area = k["area"] * m.mass_kg ** (2.0 / 3.0)
        h = self.p.h_meat * area * (0.85 if m.wrapped else 1.0)
        kint = k["kint"] * m.mass_kg ** (1.0 / 3.0)
        c_shell = CP_MEAT * m.mass_kg * 0.35
        c_core = CP_MEAT * m.mass_kg * 0.65
        q_in = h * (t_pit - m.t_shell)
        moist = 0.0 if m.moisture0_kg <= 0 else max(0.0, m.moisture_kg / m.moisture0_kg)
        evap = h * k["evap"] * moist * math.exp((m.t_shell - k["pivot"]) / 8.0)
        evap = min(evap, max(0.0, q_in) * 0.97 + 5.0)
        if m.wrapped:
            evap *= 0.1
        m.moisture_kg = max(0.0, m.moisture_kg - evap * dt / LATENT_J_PER_KG)
        q_int = kint * (m.t_shell - m.t_core)
        m.t_shell += (q_in - evap - q_int) / c_shell * dt
        m.t_core += q_int / c_core * dt
        return q_in

    def advance_to(self, t_end: float) -> None:
        while self.s.t + 1e-9 < t_end:
            self.step(min(self.dt, t_end - self.s.t))

    # ------------------------------------------------------------------ owner actions
    def set_vents(self, bottom_mm: Optional[float] = None, top_pct: Optional[float] = None) -> None:
        if bottom_mm is not None:
            self.s.bottom_mm = max(0.0, min(100.0, float(bottom_mm)))
        if top_pct is not None:
            self.s.top_pct = max(0.0, min(100.0, float(top_pct)))

    def light(self, lid_open_s: float = 600.0) -> None:
        self.s.lit = max(self.s.lit, 0.03)
        self.open_lid(lid_open_s)

    def open_lid(self, seconds: float) -> None:
        self.s.faults.lid_open_until = self.s.t + seconds

    def add_meat(self, name: str, kind: str, mass_kg: float, start_c: float = 4.0,
                 offset_c: float = 0.0, lid_s: float = 90.0) -> None:
        if kind not in MEAT_KINDS:               # pizza, or a cook without a meat: only the lid opens
            self.open_lid(lid_s)
            return
        self.s.meats.append(Meat(name=name, kind=kind, mass_kg=mass_kg, t_shell=start_c,
                                 t_core=start_c, offset_c=offset_c))
        self.open_lid(lid_s)

    def lift_meat(self, off: bool, lid_s: float = 45.0) -> None:
        """Take the meat off the heat (tented on a tray) or put it back."""
        if any(m.off != off for m in self.s.meats):
            for m in self.s.meats:
                m.off = off
            self.open_lid(lid_s)

    def wrap(self, lid_s: float = 150.0) -> None:
        for m in self.s.meats:
            m.wrapped = True
        self.open_lid(lid_s)

    def add_fuel(self, kg: float = 2.0, lid_s: float = 180.0) -> None:
        self.s.fuel_kg += kg
        self.s.fuel0_kg += kg
        self.open_lid(lid_s)

    def remove_meat(self) -> None:
        self.s.meats = []

    def inject(self, fault: str, value: Optional[float] = None, probe: Optional[str] = None) -> str:
        f = self.s.faults
        if fault == "lid_open":
            self.open_lid(value or 120.0)
        elif fault == "fuel_low":
            self.s.fuel_kg = min(self.s.fuel_kg, value if value is not None else 0.3)
        elif fault == "runaway":
            f.extra_leak = value if value is not None else 0.2
        elif fault == "fix_runaway":
            f.extra_leak = 0.0
        elif fault == "unplug":
            pr = probe or "p2"
            if pr not in f.unplugged:
                f.unplugged.append(pr)
        elif fault == "replug":
            if probe:
                f.unplugged = [x for x in f.unplugged if x != probe]
            else:
                f.unplugged = []
        elif fault == "wifi_drop":
            f.wifi_drop_until = self.s.t + (value or 600.0)
        elif fault == "touching":
            pr = probe or "p2"
            if pr not in f.touching:
                f.touching.append(pr)
        elif fault == "untouch":
            f.touching = []
        elif fault == "clear":
            self.s.faults = Faults(dropout_prob=f.dropout_prob)
        else:
            raise ValueError(f"unknown fault {fault}")
        return fault

    # ------------------------------------------------------------------ probes
    def readings(self) -> list[Reading]:
        s, f = self.s, self.s.faults
        if f.wifi_drop_until is not None and s.t < f.wifi_drop_until:
            return []
        out = []
        for probe, src in self.probe_map.items():
            if src == "none":
                continue
            if probe in f.unplugged:
                out.append(Reading(probe, None, s.t, Q_UNPLUGGED))
                continue
            if self.rng.random() < f.dropout_prob:
                continue
            if src == "grate":
                v = s.t_pit + self.rng.gauss(0, self.noise_c)
            elif src == "exhaust":
                v = s.t_exhaust + self.rng.gauss(0, self.noise_c * 1.5)
            elif src == "ambient":
                v = s.ambient_c + self.rng.gauss(0, 0.1)
            elif src.startswith("meat:"):
                name = src.split(":", 1)[1]
                m = next((x for x in s.meats if x.name == name), None)
                if probe in f.touching:
                    v = s.t_pit - 3.0 + self.rng.gauss(0, 0.5)
                elif m is None:
                    v = s.ambient_c + self.rng.gauss(0, 0.1)   # probe lying on the bench
                else:
                    v = m.t_core + m.offset_c + self.probe_offsets.get(probe, 0.0) + self.rng.gauss(0, 0.08)
            else:
                continue
            out.append(Reading(probe, round(v, 1), s.t, Q_OK))
        return out

    # ------------------------------------------------------------------ persistence
    def to_dict(self) -> dict:
        d = asdict(self.s)
        return {"state": d, "params": asdict(self.p), "probe_map": self.probe_map,
                "probe_offsets": self.probe_offsets,
                "seed": self.seed, "rng": _rng_state(self.rng), "noise_c": self.noise_c, "dt": self.dt}

    @classmethod
    def from_dict(cls, d: dict) -> "KamadoSim":
        sim = cls(start_ts=d["state"]["t"], seed=d.get("seed", 1), params=KamadoParams(**d["params"]),
                  probe_map=d.get("probe_map"), noise_c=d.get("noise_c", 0.3), dt=d.get("dt", 2.0),
                  probe_offsets=d.get("probe_offsets"))
        st = dict(d["state"])
        meats = [Meat(**m) for m in st.pop("meats", [])]
        faults = Faults(**st.pop("faults", {}))
        sim.s = SimState(**st, meats=meats, faults=faults)
        if d.get("rng"):
            sim.rng.setstate(_rng_restore(d["rng"]))
        return sim

    def snapshot(self) -> dict:
        s = self.s
        return {"t": s.t, "pit": round(s.t_pit, 2), "ceramic": round(s.t_ceramic, 2),
                "exhaust": round(s.t_exhaust, 2), "fire_w": round(s.q), "lit": round(s.lit, 3),
                "fuel_kg": round(s.fuel_kg, 3), "bottom_mm": s.bottom_mm, "top_pct": s.top_pct,
                "lid_open": self.lid_is_open(), "ambient": round(s.ambient_c, 2),
                "meats": [{"name": m.name, "core": round(m.t_core, 2), "shell": round(m.t_shell, 2),
                           "moisture": round(m.moisture_kg / m.moisture0_kg, 3) if m.moisture0_kg else 0,
                           "wrapped": m.wrapped} for m in s.meats],
                "faults": asdict(s.faults)}


def _rng_state(rng: random.Random) -> list:
    v, internal, g = rng.getstate()
    return [v, list(internal), g]


def _rng_restore(st: list):
    return (st[0], tuple(st[1]), st[2])
