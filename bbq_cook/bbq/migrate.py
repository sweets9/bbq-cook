"""Import a standalone BBQ Cook database (``data/bbq.db``) into this one.

Safe by construction:
* the source is opened read-only (``mode=ro``) and never modified;
* everything is copied inside one transaction: it all lands or nothing does;
* cooks get new ids (readings, events, learned vents follow them); a cook that was still
  active in the source is imported as finished, so it can never take over a live cook here;
* custom profiles are added only if this database doesn't have one with the same id;
* app settings (probe mapping, roles, ...) are copied only if this database has none yet;
  in the add-on the old Home Assistant URL and long-lived token are dropped (the add-on
  talks to HA through the Supervisor);
* the same file imported twice is detected (SHA-256) and skipped.

Settings page: "Import from the standalone app" uploads the file to ``POST /api/migrate``.
CLI (standalone, or ``docker exec`` into the add-on)::

    python -m bbq.migrate /path/to/old/bbq.db --data /data
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
import time
from pathlib import Path

from .db import DB

TABLES = {"cooks", "readings", "events", "learned", "settings", "profiles"}


class MigrationError(ValueError):
    pass


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def migrate_file(src_path: str | Path, dst: DB, addon: bool = False) -> dict:
    src_path = Path(src_path)
    if not src_path.is_file():
        raise MigrationError(f"{src_path} does not exist")
    with open(src_path, "rb") as f:
        if f.read(16) != b"SQLite format 3\x00":
            raise MigrationError("That file is not a BBQ Cook database (expected data/bbq.db).")
    digest = _sha256(src_path)
    done = dst.get_setting("migrated_from", [])
    if digest in done:
        return {"ok": True, "skipped": True, "message": "This database was already imported.", "cooks": 0}
    try:
        src = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True)
        src.row_factory = sqlite3.Row
        have = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    except sqlite3.DatabaseError as exc:
        raise MigrationError(f"Cannot read that database: {exc}") from None
    if not {"cooks", "readings", "events"} <= have:
        src.close()
        raise MigrationError("That file is not a BBQ Cook database (no cooks table).")
    counts = {"cooks": 0, "readings": 0, "events": 0, "learned": 0, "profiles": 0, "settings": False}
    c = dst.conn
    with dst.lock:
        c.execute("BEGIN")
        try:
            idmap: dict[int, int] = {}
            for r in src.execute("SELECT * FROM cooks ORDER BY id"):
                d = dict(r)
                status, ended = d["status"], d.get("ended_at")
                if status == "active":
                    last = src.execute("SELECT MAX(ts) FROM readings WHERE cook_id=?", (d["id"],)).fetchone()[0]
                    status, ended = "finished", last or d["created_at"]
                cur = c.execute(
                    "INSERT INTO cooks(name, profile_id, profile_json, weight_kg, eat_by, source, probes_json,"
                    " settings_json, status, created_at, ended_at, state_json, source_state_json, notes, next_time,"
                    " rating, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (d["name"], d["profile_id"], d["profile_json"], d["weight_kg"], d["eat_by"], d["source"],
                     d["probes_json"], d["settings_json"], status, d["created_at"], ended, d.get("state_json"),
                     d.get("source_state_json"), d.get("notes") or "", d.get("next_time") or "", d.get("rating"),
                     time.time()))
                idmap[d["id"]] = cur.lastrowid
                counts["cooks"] += 1
            for old, new in idmap.items():
                rows = src.execute("SELECT ts, probe, temp_c, quality FROM readings WHERE cook_id=?", (old,)).fetchall()
                c.executemany("INSERT INTO readings(cook_id, ts, probe, temp_c, quality) VALUES(?,?,?,?,?)",
                              [(new, *tuple(r)) for r in rows])
                counts["readings"] += len(rows)
                rows = src.execute("SELECT ts, kind, data_json FROM events WHERE cook_id=? ORDER BY id", (old,)).fetchall()
                c.executemany("INSERT INTO events(cook_id, ts, kind, data_json) VALUES(?,?,?,?)",
                              [(new, *tuple(r)) for r in rows])
                counts["events"] += len(rows)
            if "learned" in have:
                for r in src.execute("SELECT * FROM learned"):
                    c.execute("INSERT INTO learned(cook_id, ts, bottom_mm, top_pct, steady_c, ambient_c, meat_on) "
                              "VALUES(?,?,?,?,?,?,?)", (idmap.get(r["cook_id"]), r["ts"], r["bottom_mm"], r["top_pct"],
                                                        r["steady_c"], r["ambient_c"], r["meat_on"]))
                    counts["learned"] += 1
            if "profiles" in have:
                mine = {r[0] for r in c.execute("SELECT id FROM profiles")}
                for r in src.execute("SELECT id, json, updated_at FROM profiles"):
                    if r["id"] not in mine:
                        c.execute("INSERT INTO profiles(id, json, updated_at) VALUES(?,?,?)", tuple(r))
                        counts["profiles"] += 1
            if "settings" in have and not c.execute("SELECT 1 FROM settings WHERE key='app'").fetchone():
                r = src.execute("SELECT value_json FROM settings WHERE key='app'").fetchone()
                if r:
                    s = json.loads(r[0])
                    if addon and isinstance(s.get("ha"), dict):
                        s["ha"]["url"], s["ha"]["token"] = "", ""
                    c.execute("INSERT INTO settings(key, value_json) VALUES('app', ?)", (json.dumps(s),))
                    counts["settings"] = True
            c.execute("INSERT INTO settings(key, value_json) VALUES('migrated_from', ?) ON CONFLICT(key) DO UPDATE "
                      "SET value_json=excluded.value_json", (json.dumps(done + [digest]),))
            c.execute("COMMIT")
        except Exception:
            c.execute("ROLLBACK")
            raise
        finally:
            src.close()
    counts.update(ok=True, skipped=False,
                  message=f"Imported {counts['cooks']} cook(s), {counts['learned']} learned vent setting(s), "
                          f"{counts['profiles']} profile(s)" + (" and your settings." if counts["settings"] else "."))
    return counts


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m bbq.migrate", description=__doc__.split("\n\n")[0])
    ap.add_argument("source", help="the standalone app's data/bbq.db")
    ap.add_argument("--data", default="/data", help="this app's data directory (default /data)")
    a = ap.parse_args(argv)
    from . import addon
    db = DB(Path(a.data) / "bbq.db")
    try:
        r = migrate_file(a.source, db, addon=addon.is_addon())
    except MigrationError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        db.close()
    print(r["message"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
