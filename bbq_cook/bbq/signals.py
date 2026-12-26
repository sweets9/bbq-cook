"""Signal processing: smoothing, rate of change, lid-open and stall detection.

All functions take timestamps in seconds and temperatures in deg C and are
pure / incrementally updatable so the engine state can be rebuilt from the
readings stored in SQLite after a restart.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Iterable, Optional


# --------------------------------------------------------------------------- smoothing
class Smoother:
    """Median-of-3 spike rejection followed by a time-constant EMA.

    The median removes single-sample spikes (radio glitches); the EMA with a
    time constant (not a sample count) behaves the same whatever the reading
    cadence is. A gap longer than `reset_after_s` restarts the filter so a
    stale value is never blended into fresh data.
    """

    def __init__(self, tau_s: float = 45.0, reset_after_s: float = 180.0) -> None:
        self.tau_s = tau_s
        self.reset_after_s = reset_after_s
        self._raw: deque[float] = deque(maxlen=3)
        self.value: Optional[float] = None
        self.ts: Optional[float] = None

    def update(self, ts: float, temp: Optional[float]) -> Optional[float]:
        if temp is None:
            return self.value
        if self.ts is not None and ts - self.ts > self.reset_after_s:
            self._raw.clear()
            self.value = None
        self._raw.append(temp)
        med = sorted(self._raw)[len(self._raw) // 2] if len(self._raw) == 3 else temp
        if self.value is None or self.ts is None:
            self.value = med
        else:
            dt = max(0.0, ts - self.ts)
            alpha = 1.0 if self.tau_s <= 0 else dt / (self.tau_s + dt)
            self.value = self.value + alpha * (med - self.value)
        self.ts = ts
        return self.value

    def reset(self, ts: float, value: float) -> None:
        self._raw.clear()
        self._raw.append(value)
        self.value, self.ts = value, ts


def slope_lsq(points: Iterable[tuple[float, float]]) -> Optional[float]:
    """Least-squares slope (deg C per second) of (ts, temp) points."""
    pts = list(points)
    n = len(pts)
    if n < 2:
        return None
    mt = sum(p[0] for p in pts) / n
    mv = sum(p[1] for p in pts) / n
    den = sum((p[0] - mt) ** 2 for p in pts)
    if den <= 0:
        return None
    return sum((p[0] - mt) * (p[1] - mv) for p in pts) / den


class Series:
    """Rolling window of smoothed values for rate-of-change queries."""

    def __init__(self, keep_s: float = 3 * 3600) -> None:
        self.keep_s = keep_s
        self.pts: deque[tuple[float, float]] = deque()

    def add(self, ts: float, v: float) -> None:
        self.pts.append((ts, v))
        while self.pts and ts - self.pts[0][0] > self.keep_s:
            self.pts.popleft()

    def window(self, now: float, window_s: float) -> list[tuple[float, float]]:
        out = []
        for p in reversed(self.pts):
            if now - p[0] > window_s:
                break
            out.append(p)
        out.reverse()
        return out

    def rate_per_min(self, now: float, window_s: float, min_coverage: float = 0.6,
                     since: Optional[float] = None) -> Optional[float]:
        """Slope over the last `window_s` seconds in deg C per minute, or None
        if the window is not covered well enough (e.g. after a dropout).
        `since` trims the window to data after a disturbance (lid opening)."""
        if since is not None and now - since < window_s:
            window_s = now - since
            if window_s < 240:
                return None
        pts = self.window(now, window_s)
        if len(pts) < 3:
            return None
        if pts[-1][0] - pts[0][0] < window_s * min_coverage:
            return None
        if now - pts[-1][0] > max(120.0, window_s * 0.25):
            return None
        s = slope_lsq(pts)
        return None if s is None else s * 60.0

    def value_at(self, ts: float) -> Optional[float]:
        """Most recent value at or before ts."""
        best = None
        for p in reversed(self.pts):
            if p[0] <= ts:
                best = p[1]
                break
        return best

    def last(self) -> Optional[tuple[float, float]]:
        return self.pts[-1] if self.pts else None

    def minmax(self, now: float, window_s: float) -> Optional[tuple[float, float]]:
        pts = self.window(now, window_s)
        if not pts:
            return None
        vals = [p[1] for p in pts]
        return min(vals), max(vals)


def fast_trend(raw: "Series", now: float, window_s: float = 120.0, bin_s: float = 10.0
               ) -> tuple[Optional[float], Optional[float]]:
    """(level, rate in deg C per minute) from RAW readings over the last couple of minutes.

    The smoothed series lags by its time constant and its 5-15 minute windows; a fire taking off
    is over in that time. Bins with medians (sensors report in bursts) and a Theil-Sen slope (the
    median of all pairwise slopes) ignore short glitches. Rate is None without enough data."""
    pts = raw.window(now, window_s)
    if not pts:
        return None, None
    bins: dict[int, list] = {}
    for t, v in pts:
        bins.setdefault(int((now - t) // bin_s), []).append((t, v))
    mids = []
    for k in sorted(bins, reverse=True):
        b = sorted(bins[k], key=lambda p: p[1])
        mids.append((sum(p[0] for p in b) / len(b), b[len(b) // 2][1]))
    last = sorted(v for _, v in pts[-3:])
    level = last[len(last) // 2] if now - pts[0][0] > 20 else pts[-1][1]
    if len(mids) < 4 or mids[-1][0] - mids[0][0] < window_s * 0.5 or now - mids[-1][0] > 60:
        return level, None
    sl = sorted((b[1] - a[1]) / (b[0] - a[0]) for i, a in enumerate(mids) for b in mids[i + 1:] if b[0] - a[0] >= bin_s)
    return level, (sl[len(sl) // 2] * 60.0 if sl else None)


# --------------------------------------------------------------------------- lid open
@dataclass
class LidDetector:
    """Detects a lid opening from the pit (grate) temperature signature.

    Opening the lid of a kamado dumps the hot air: the grate probe drops much
    faster (tens of degrees in a minute or two) than any vent change can make
    it. Then the lid closes and the temperature climbs back within minutes. The
    coach must not react to either phase, so the detector reports
    `open` (dropping) and `recovering` until the pit is back near its
    pre-opening value or a timeout passes.
    """
    drop_rate_c_per_min: float = 4.0     # raw drop rate that signals lid open
    min_drop_c: float = 8.0              # and at least this much below the pre-open level
    recover_within_c: float = 6.0        # recovered when within this of pre-open temp
    recover_timeout_s: float = 25 * 60   # give up waiting for recovery after this
    confirm_s: float = 8.0               # the drop must last: a loose plug glitches for a second or two
    settle_after_close_s: float = 8 * 60 # the fire flares after a lid opening: keep hands off this long
    state: str = "closed"                # closed | open | recovering
    pre_temp: Optional[float] = None
    opened_ts: Optional[float] = None
    min_temp: Optional[float] = None
    closed_ts: Optional[float] = None
    ended_ts: Optional[float] = None     # when the last lid event finished
    pending_ts: Optional[float] = None   # first sample of a drop that isn't confirmed yet
    _hist: deque = field(default_factory=lambda: deque(maxlen=600))

    def to_dict(self) -> dict:
        return {"state": self.state, "pre_temp": self.pre_temp, "opened_ts": self.opened_ts,
                "min_temp": self.min_temp, "closed_ts": self.closed_ts, "ended_ts": self.ended_ts}

    def update(self, ts: float, raw: Optional[float]) -> str:
        if raw is None:
            return self.state
        self._hist.append((ts, raw))
        while ts - self._hist[0][0] > 480:
            self._hist.popleft()
        recent = [p for p in self._hist if ts - p[0] <= 150]
        if self.state == "closed":
            older = [p for p in self._hist if 150 < ts - p[0] <= 420]
            ref = max((p[1] for p in recent), default=raw)
            if older:
                ref = max(ref, sum(p[1] for p in older) / len(older))
            # fast drop over the last ~2.5 minutes
            if len(recent) >= 2:
                span = ts - recent[0][0]
                drop = max(p[1] for p in recent) - raw
                rate = drop / max(span / 60.0, 0.25)
                dropping = drop >= self.min_drop_c and rate >= self.drop_rate_c_per_min
                if not dropping:
                    self.pending_ts = None
                elif self.pending_ts is None:
                    self.pending_ts = ts
                elif ts - self.pending_ts >= self.confirm_s:
                    self.pending_ts = None
                    self.state = "open"
                    self.pre_temp = ref
                    self.opened_ts = ts
                    self.min_temp = raw
                    self.closed_ts = None
        elif self.state == "open":
            self.min_temp = min(self.min_temp if self.min_temp is not None else raw, raw)
            if raw >= (self.min_temp or raw) + 3.0:
                self.state = "recovering"
                self.closed_ts = ts
            elif self.opened_ts is not None and ts - self.opened_ts > self.recover_timeout_s:
                self._reset(ts)
            elif self.opened_ts is not None and ts - self.opened_ts > 180 and self.pre_temp is not None:
                # an open lid costs far more than this: a gentle slide is the fire, not the lid
                w = [p[1] for p in self._hist if ts - p[0] <= 120]
                if raw > self.pre_temp - 25 and w and w[0] - raw < 8.0:
                    self._reset(ts)
        elif self.state == "recovering":
            since_close = ts - (self.closed_ts or ts)
            last3 = [p[1] for p in self._hist if ts - p[0] <= 180]
            flat = len(last3) >= 4 and max(last3) - min(last3) < 2.0
            if since_close >= self.settle_after_close_s and (
                    (self.pre_temp is not None and raw >= self.pre_temp - self.recover_within_c) or flat):
                # back near the old value, or levelled out at a new one (cold meat on): done
                self._reset(ts)
            elif self.min_temp is not None and raw < self.min_temp - 2.0 and ts - (self.closed_ts or ts) > 60:
                # dropping again: lid opened again
                self.state = "open"
                self.min_temp = raw
            elif self.opened_ts is not None and ts - self.opened_ts > self.recover_timeout_s:
                self._reset(ts)
        return self.state

    def _reset(self, ts: Optional[float] = None) -> None:
        if ts is not None:
            self.ended_ts = ts
        self.state = "closed"
        self.closed_ts = None
        self.min_temp = None

    @property
    def active(self) -> bool:
        return self.state != "closed"


# --------------------------------------------------------------------------- stall
@dataclass
class StallDetector:
    """Detects the evaporative stall from a meat probe.

    Stalled = meat temp within the profile's stall zone and its rise over the
    last `window_s` is below `stall_rate` deg C/hour, held for `confirm_s`.
    Ends when the rise rate exceeds `exit_rate` or the meat leaves the zone
    upwards.
    """
    zone_lo: float = 60.0
    zone_hi: float = 80.0
    window_s: float = 40 * 60
    stall_rate: float = 3.0       # deg C per hour
    exit_rate: float = 6.0        # deg C per hour
    confirm_s: float = 20 * 60
    state: str = "none"           # none | candidate | stalled | done
    since: Optional[float] = None
    started_ts: Optional[float] = None
    ended_ts: Optional[float] = None
    entry_temp: Optional[float] = None

    def to_dict(self) -> dict:
        return {"state": self.state, "since": self.since, "started_ts": self.started_ts,
                "ended_ts": self.ended_ts, "entry_temp": self.entry_temp}

    def update(self, ts: float, temp: Optional[float], series: Series) -> str:
        if temp is None:
            return self.state
        r = series.rate_per_min(ts, self.window_s)
        rate_h = None if r is None else r * 60.0
        in_zone = self.zone_lo <= temp <= self.zone_hi
        if self.state in ("none", "candidate"):
            if in_zone and rate_h is not None and rate_h < self.stall_rate:
                if self.state == "none":
                    self.state, self.since = "candidate", ts
                elif ts - (self.since or ts) >= self.confirm_s:
                    self.state = "stalled"
                    self.started_ts = self.since
                    self.entry_temp = temp
            else:
                self.state, self.since = "none", None
        elif self.state == "stalled":
            if temp > self.zone_hi or (rate_h is not None and rate_h > self.exit_rate):
                self.state = "done"
                self.ended_ts = ts
        return self.state
