"""Consistent database snapshot for Home Assistant backups.

The add-on uses ``backup: hot`` (a backup never stops a running cook). Copying a live
SQLite database file can catch it mid-write, so the Supervisor first runs this
(``backup_pre: python3 -m bbq.backup``) inside the container: it checkpoints the WAL and
writes a consistent copy with SQLite's online backup API to ``/data/bbq.db.snapshot``.
The backup then contains both. On start-up, if ``bbq.db`` fails SQLite's quick check (a
torn copy after a restore), the app moves it aside and restores the snapshot
(see :func:`ensure_healthy`).
"""
from __future__ import annotations

import logging
import os
import sqlite3
import sys
import time
from pathlib import Path

log = logging.getLogger(__name__)


def snapshot(db_path: Path) -> Path:
    dst = db_path.with_name(db_path.name + ".snapshot")
    tmp = dst.with_name(dst.name + ".tmp")
    src = sqlite3.connect(str(db_path), timeout=10)
    try:
        src.execute("PRAGMA wal_checkpoint(PASSIVE)")
        out = sqlite3.connect(str(tmp))
        try:
            src.backup(out)
        finally:
            out.close()
    finally:
        src.close()
    os.replace(tmp, dst)
    return dst


def _ok(path: Path) -> bool:
    try:
        c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            return c.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        finally:
            c.close()
    except sqlite3.DatabaseError:
        return False


def ensure_healthy(db_path: Path) -> None:
    """Restore the last snapshot if the database is damaged (never touches a healthy one)."""
    snap = db_path.with_name(db_path.name + ".snapshot")
    if not db_path.exists() or _ok(db_path):
        return
    if not snap.exists() or not _ok(snap):
        log.error("database %s fails its integrity check and there is no good snapshot", db_path)
        return
    stamp = time.strftime("%Y%m%d-%H%M%S")
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(db_path) + suffix)
        if p.exists():
            p.rename(p.with_name(p.name + f".damaged-{stamp}"))
    snap_copy = sqlite3.connect(str(snap))
    try:
        dst = sqlite3.connect(str(db_path))
        try:
            snap_copy.backup(dst)
        finally:
            dst.close()
    finally:
        snap_copy.close()
    log.warning("database was damaged; restored it from the backup snapshot (%s kept as .damaged-%s)",
                db_path.name, stamp)


def main() -> int:
    data = Path(os.environ.get("BBQ_DATA", "/data"))
    db = data / "bbq.db"
    if not db.exists():
        print("no database yet, nothing to snapshot")
        return 0
    dst = snapshot(db)
    print(f"snapshot written: {dst} ({dst.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
