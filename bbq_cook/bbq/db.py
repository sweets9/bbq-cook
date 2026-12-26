"""SQLite persistence (stdlib sqlite3, WAL). One connection, used from the
event-loop thread only (guarded by a lock for the odd threadpool call)."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS cooks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    profile_id TEXT NOT NULL,
    profile_json TEXT NOT NULL,
    weight_kg REAL NOT NULL,
    eat_by REAL NOT NULL,
    source TEXT NOT NULL,
    probes_json TEXT NOT NULL,
    settings_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',      -- active | finished | aborted
    created_at REAL NOT NULL,
    ended_at REAL,
    state_json TEXT,
    source_state_json TEXT,                     -- simulator / replay state for resume
    notes TEXT DEFAULT '',
    next_time TEXT DEFAULT '',
    rating INTEGER,
    updated_at REAL
);
CREATE TABLE IF NOT EXISTS readings (
    cook_id INTEGER NOT NULL,
    ts REAL NOT NULL,
    probe TEXT NOT NULL,
    temp_c REAL,
    quality TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS readings_cook_ts ON readings(cook_id, ts);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cook_id INTEGER NOT NULL,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,
    data_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_cook_ts ON events(cook_id, ts);
CREATE TABLE IF NOT EXISTS learned (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cook_id INTEGER,
    ts REAL NOT NULL,
    bottom_mm REAL NOT NULL,
    top_pct REAL NOT NULL,
    steady_c REAL NOT NULL,
    ambient_c REAL,
    meat_on INTEGER
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS profiles (
    id TEXT PRIMARY KEY,
    json TEXT NOT NULL,
    updated_at REAL
);
"""


class DB:
    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        # FULL, not NORMAL: in WAL mode NORMAL only fsyncs at checkpoints, so a power cut
        # (or the HA host being reset) can lose the last minute of a cook. Found on a real
        # HAOS VM reset mid-cook; FULL costs one fsync per commit (a few per second at most).
        self.conn.execute("PRAGMA synchronous=FULL")
        self.conn.executescript(SCHEMA)

    def close(self) -> None:
        with self.lock:
            self.conn.close()

    def q(self, sql: str, args: Iterable[Any] = ()) -> list[sqlite3.Row]:
        with self.lock:
            return self.conn.execute(sql, tuple(args)).fetchall()

    def x(self, sql: str, args: Iterable[Any] = ()) -> int:
        with self.lock:
            cur = self.conn.execute(sql, tuple(args))
            return cur.lastrowid

    # ------------------------------------------------------------------ settings
    def get_setting(self, key: str, default: Any = None) -> Any:
        r = self.q("SELECT value_json FROM settings WHERE key=?", (key,))
        return json.loads(r[0]["value_json"]) if r else default

    def set_setting(self, key: str, value: Any) -> None:
        self.x("INSERT INTO settings(key, value_json) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET "
               "value_json=excluded.value_json", (key, json.dumps(value)))

    # ------------------------------------------------------------------ profiles
    def custom_profiles(self) -> dict[str, dict]:
        return {r["id"]: json.loads(r["json"]) for r in self.q("SELECT id, json FROM profiles")}

    def save_profile(self, p: dict) -> None:
        self.x("INSERT INTO profiles(id, json, updated_at) VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET "
               "json=excluded.json, updated_at=excluded.updated_at", (p["id"], json.dumps(p), time.time()))

    def delete_profile(self, pid: str) -> None:
        self.x("DELETE FROM profiles WHERE id=?", (pid,))

    # ------------------------------------------------------------------ cooks
    def create_cook(self, *, name: str, profile: dict, weight_kg: float, eat_by: float, source: str,
                    probes: list[dict], settings: dict, created_at: float) -> int:
        return self.x(
            "INSERT INTO cooks(name, profile_id, profile_json, weight_kg, eat_by, source, probes_json, settings_json,"
            " status, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,'active',?,?)",
            (name, profile["id"], json.dumps(profile), weight_kg, eat_by, source, json.dumps(probes),
             json.dumps(settings), created_at, time.time()))

    def save_state(self, cook_id: int, state: dict, source_state: Optional[dict] = None) -> None:
        if source_state is None:
            self.x("UPDATE cooks SET state_json=?, updated_at=? WHERE id=?", (json.dumps(state), time.time(), cook_id))
        else:
            self.x("UPDATE cooks SET state_json=?, source_state_json=?, updated_at=? WHERE id=?",
                   (json.dumps(state), json.dumps(source_state), time.time(), cook_id))

    def save_cook(self, cook_id: int, *, profile: dict, probes: list[dict], eat_by: float) -> None:
        """The parts of a cook the owner can change while it runs."""
        self.x("UPDATE cooks SET profile_json=?, probes_json=?, eat_by=?, updated_at=? WHERE id=?",
               (json.dumps(profile), json.dumps(probes), eat_by, time.time(), cook_id))

    def cook_row(self, cook_id: int) -> Optional[dict]:
        r = self.q("SELECT * FROM cooks WHERE id=?", (cook_id,))
        return _cook_dict(r[0]) if r else None

    def active_cook(self) -> Optional[dict]:
        r = self.q("SELECT * FROM cooks WHERE status='active' ORDER BY id DESC LIMIT 1")
        return _cook_dict(r[0]) if r else None

    def list_cooks(self, limit: int = 100) -> list[dict]:
        rows = self.q("SELECT id, name, profile_id, weight_kg, eat_by, source, status, created_at, ended_at, rating, "
                      "notes, next_time FROM cooks ORDER BY id DESC LIMIT ?", (limit,))
        return [dict(r) for r in rows]

    def end_cook(self, cook_id: int, status: str, ts: float) -> None:
        self.x("UPDATE cooks SET status=?, ended_at=?, updated_at=? WHERE id=?", (status, ts, time.time(), cook_id))

    def update_cook_meta(self, cook_id: int, **kw: Any) -> None:
        allowed = {"name", "notes", "next_time", "rating"}
        sets = [(k, v) for k, v in kw.items() if k in allowed and v is not None]
        if not sets:
            return
        self.x(f"UPDATE cooks SET {', '.join(k + '=?' for k, _ in sets)}, updated_at=? WHERE id=?",
               [v for _, v in sets] + [time.time(), cook_id])

    def delete_cook(self, cook_id: int) -> None:
        with self.lock:
            self.conn.execute("BEGIN")
            for t in ("readings", "events", "learned"):
                self.conn.execute(f"DELETE FROM {t} WHERE cook_id=?", (cook_id,))
            self.conn.execute("DELETE FROM cooks WHERE id=?", (cook_id,))
            self.conn.execute("COMMIT")

    # ------------------------------------------------------------------ readings / events
    def add_readings(self, cook_id: int, rows: list[tuple]) -> None:
        if not rows:
            return
        with self.lock:
            self.conn.execute("BEGIN")
            self.conn.executemany("INSERT INTO readings(cook_id, ts, probe, temp_c, quality) VALUES(?,?,?,?,?)",
                                  [(cook_id, *r) for r in rows])
            self.conn.execute("COMMIT")

    def readings(self, cook_id: int, since: Optional[float] = None, until: Optional[float] = None) -> list[sqlite3.Row]:
        sql = "SELECT ts, probe, temp_c, quality FROM readings WHERE cook_id=?"
        args: list = [cook_id]
        if since is not None:
            sql += " AND ts>?"
            args.append(since)
        if until is not None:
            sql += " AND ts<=?"
            args.append(until)
        return self.q(sql + " ORDER BY ts, rowid", args)

    def reading_count(self, cook_id: int) -> int:
        return self.q("SELECT COUNT(*) c FROM readings WHERE cook_id=?", (cook_id,))[0]["c"]

    def add_events(self, cook_id: int, events: list[dict]) -> None:
        if not events:
            return
        with self.lock:
            self.conn.execute("BEGIN")
            self.conn.executemany("INSERT INTO events(cook_id, ts, kind, data_json) VALUES(?,?,?,?)",
                                  [(cook_id, e["ts"], e["kind"], json.dumps(e.get("data", {}))) for e in events])
            self.conn.execute("COMMIT")

    def events(self, cook_id: int, kinds: Optional[list[str]] = None, since: Optional[float] = None) -> list[dict]:
        sql = "SELECT id, ts, kind, data_json FROM events WHERE cook_id=?"
        args: list = [cook_id]
        if kinds:
            sql += f" AND kind IN ({','.join('?' * len(kinds))})"
            args += kinds
        if since is not None:
            sql += " AND ts>?"
            args.append(since)
        return [{"id": r["id"], "ts": r["ts"], "kind": r["kind"], "data": json.loads(r["data_json"])}
                for r in self.q(sql + " ORDER BY ts, id", args)]

    # ------------------------------------------------------------------ learning
    def add_learned(self, cook_id: Optional[int], d: dict, ts: float) -> None:
        self.x("INSERT INTO learned(cook_id, ts, bottom_mm, top_pct, steady_c, ambient_c, meat_on) "
               "VALUES(?,?,?,?,?,?,?)", (cook_id, ts, d["bottom_mm"], d["top_pct"], d["steady_c"],
                                         d.get("ambient_c"), int(bool(d.get("meat_on")))))

    def learned(self, exclude_cook: Optional[int] = None, include_sim: bool = False, limit: int = 200) -> list[dict]:
        rows = self.q("SELECT l.*, c.source FROM learned l LEFT JOIN cooks c ON c.id = l.cook_id "
                      "ORDER BY l.ts DESC LIMIT ?", (limit,))
        out = []
        for r in rows:
            if exclude_cook is not None and r["cook_id"] == exclude_cook:
                continue
            if not include_sim and r["source"] in ("sim", "replay"):
                continue   # never learn the owner's egg from the simulator
            d = dict(r)
            d["label"] = "last time" if not out else "on an earlier cook"
            out.append(d)
        return out


def _cook_dict(r: sqlite3.Row) -> dict:
    d = dict(r)
    d["profile"] = json.loads(d.pop("profile_json"))
    d["probes"] = json.loads(d.pop("probes_json"))
    d["settings"] = json.loads(d.pop("settings_json"))
    d["state"] = json.loads(d["state_json"]) if d.get("state_json") else None
    d["source_state"] = json.loads(d["source_state_json"]) if d.get("source_state_json") else None
    d.pop("state_json", None)
    d.pop("source_state_json", None)
    return d
