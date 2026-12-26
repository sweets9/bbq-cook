"""Alarm manager: de-duplicated, escalating, ack/snooze-able alerts.

Two kinds of alarm:
* Conditions (pit too high, sensor lost, ...). The engine passes the set of
  conditions that are currently true on every evaluation. A condition
  notifies once when it becomes active, again only if it escalates to a
  higher level, once more when a snooze expires while it is still active,
  and once when it recovers (if it had notified). Clearing needs the
  condition to stay false for `clear_hold_s` (hysteresis against flapping),
  and a condition that comes back within `rearm_s` of recovering does not
  re-notify at the same level.
* Events (wrap now, done, ...): one-shot, keyed, never repeated.

Everything is plain data so it is persisted with the cook state.
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Optional


@dataclass
class Cond:
    key: str
    level: int                      # 1 = warn, 2 = urgent/escalated
    title: str
    message: str
    severity: str = "warn"          # info | warn | urgent


@dataclass
class AlarmRecord:
    key: str
    kind: str                       # condition | event
    title: str
    message: str
    severity: str
    level: int
    first_ts: float
    last_ts: float
    notified_level: int = 0
    acked: bool = False
    snoozed_until: Optional[float] = None
    false_since: Optional[float] = None
    active: bool = True


@dataclass
class Notification:
    key: str
    title: str
    message: str
    severity: str
    ts: float
    reason: str                     # new | escalated | snooze_expired | recovered | event

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class AlarmManager:
    clear_hold_s: float = 120.0
    rearm_s: float = 1800.0
    records: dict = field(default_factory=dict)          # key -> AlarmRecord
    recovered_at: dict = field(default_factory=dict)     # key -> (ts, level)
    fired_events: list = field(default_factory=list)     # one-shot keys already fired

    # ------------------------------------------------------------- persistence
    def to_dict(self) -> dict:
        return {"clear_hold_s": self.clear_hold_s, "rearm_s": self.rearm_s,
                "records": {k: asdict(v) for k, v in self.records.items()},
                "recovered_at": self.recovered_at, "fired_events": list(self.fired_events)}

    @classmethod
    def from_dict(cls, d: dict) -> "AlarmManager":
        m = cls(clear_hold_s=d.get("clear_hold_s", 120.0), rearm_s=d.get("rearm_s", 600.0))
        m.records = {k: AlarmRecord(**v) for k, v in d.get("records", {}).items()}
        m.recovered_at = {k: tuple(v) for k, v in d.get("recovered_at", {}).items()}
        m.fired_events = list(d.get("fired_events", []))
        return m

    # ------------------------------------------------------------- API
    def update(self, now: float, active: list[Cond]) -> list[Notification]:
        out: list[Notification] = []
        seen = set()
        for c in active:
            seen.add(c.key)
            r = self.records.get(c.key)
            if r is None or r.kind != "condition":
                prev = self.recovered_at.get(c.key)
                r = AlarmRecord(c.key, "condition", c.title, c.message, c.severity, c.level, now, now)
                if prev is not None and now - prev[0] < self.rearm_s:
                    r.notified_level = prev[1]         # flapping: don't re-notify at same level
                self.records[c.key] = r
            r.active = True
            r.false_since = None
            r.title, r.message, r.severity, r.level, r.last_ts = c.title, c.message, c.severity, c.level, now
            if r.snoozed_until is not None and now < r.snoozed_until and r.level <= r.notified_level:
                continue
            if r.level > r.notified_level:
                reason = "new" if r.notified_level == 0 else "escalated"
                r.notified_level = r.level
                r.acked = False
                r.snoozed_until = None
                out.append(Notification(c.key, c.title, c.message, c.severity, now, reason))
            elif r.snoozed_until is not None and now >= r.snoozed_until:
                r.snoozed_until = None
                r.acked = False
                out.append(Notification(c.key, c.title, c.message, c.severity, now, "snooze_expired"))
        for key, r in list(self.records.items()):
            if r.kind != "condition" or key in seen:
                continue
            if r.false_since is None:
                r.false_since = now
            if now - r.false_since >= self.clear_hold_s:
                if r.notified_level > 0:
                    out.append(Notification(key, f"Recovered: {r.title}", "Back to normal.", "info", now,
                                            "recovered"))
                    self.recovered_at[key] = (now, r.notified_level)
                del self.records[key]
        return out

    def fire_event(self, now: float, key: str, title: str, message: str,
                   severity: str = "info") -> Optional[Notification]:
        """One-shot alarm (milestones). Returns None if this key already fired."""
        if key in self.fired_events:
            return None
        self.fired_events.append(key)
        self.records[key] = AlarmRecord(key, "event", title, message, severity, 1, now, now, notified_level=1)
        return Notification(key, title, message, severity, now, "event")

    def ack(self, key: str) -> bool:
        r = self.records.get(key)
        if r is None:
            return False
        r.acked = True
        if r.kind == "event":
            r.active = False
        return True

    def snooze(self, key: str, now: float, minutes: float) -> bool:
        r = self.records.get(key)
        if r is None:
            return False
        r.snoozed_until = now + minutes * 60.0
        r.acked = True
        if r.kind == "event":
            r.active = False
        return True

    def forget(self, key: str) -> None:
        """Drop an alarm and let it fire again (the probe or the target it was about changed)."""
        self.records.pop(key, None)
        self.recovered_at.pop(key, None)
        if key in self.fired_events:
            self.fired_events.remove(key)

    def ack_all(self) -> None:
        for k in list(self.records):
            self.ack(k)

    def clear_events(self, prefix: str = "") -> None:
        for k, r in list(self.records.items()):
            if r.kind == "event" and k.startswith(prefix) and not r.active:
                del self.records[k]

    def banner(self, now: float) -> list[dict]:
        """Unacknowledged active alarms, most severe first."""
        order = {"urgent": 0, "warn": 1, "info": 2}
        items = [r for r in self.records.values()
                 if r.active and not r.acked and (r.snoozed_until is None or now >= r.snoozed_until)]
        items.sort(key=lambda r: (order.get(r.severity, 3), -r.last_ts))
        return [asdict(r) for r in items]

    def all_active(self) -> list[dict]:
        return [asdict(r) for r in self.records.values() if r.active]
