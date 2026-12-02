"""Snapshots GSPro's round-state files into raw_round_files whenever they change.

- currentRound.dat: GSPro's own JSON record of every shot in the round being
  played (player name and ID, hole, start/end position, surfaces, gimme/putt
  flags...). Rewritten on every shot, replaced when a new round starts.
- Settings.vgs: .NET-serialized GameSettings, rewritten at round setup. Holds the
  round's RotationStyle (0 = Classic) and PlayMode, plus the saved player profiles
  (which include email addresses — only the game settings are ever parsed).
- GSPro.db: only the Round table's ID, course, first player's name and creation time,
  into raw_gspro_rounds (the one place that names player 1 in some rounds). Opened
  read-only; no other column or table is read, and the file is never copied.

Like the log, these exist only until GSPro overwrites them, so they're captured
as they change. Raw capture only, no parsing: each distinct version of a file is
stored exactly as read (zlib-compressed). projector.py parses the snapshots.

Usage:
  python round_file_collector.py
"""
import hashlib
import sqlite3
import sys
import time
import zlib
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # project root, for sim_config
import sim_config  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
import host_names  # noqa: E402  (raw_gspro_rounds' schema)

GSPRO_DIR = sim_config.path("paths.gspro_data")
FILES = [GSPRO_DIR / "currentRound.dat", GSPRO_DIR / "Settings.vgs"]
GSPRO_DB = GSPRO_DIR / "GSPro.db"
DB_PATH = sim_config.path("paths.db")
POLL_S = 1.0
SETTLE_S = 0.3  # a file must be unchanged this long before it's read (GSPro may be mid-write)

SCHEMA = """
CREATE TABLE IF NOT EXISTS raw_round_files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,        -- file name, e.g. currentRound.dat
    sha1 TEXT NOT NULL,        -- of the uncompressed bytes
    file_mtime TEXT,
    content BLOB NOT NULL,     -- zlib-compressed file bytes, exactly as read
    created_at TEXT NOT NULL
);
"""


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def connect_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode=WAL;")
    # GSPro can spam the log (a Unity grass-shader exception loop hit ~900
    # lines/second on 2026-09-15), and the writers then collide: the projector
    # died with "database is locked" mid-league. Wait instead of failing.
    conn.execute("PRAGMA busy_timeout=30000;")
    conn.executescript(SCHEMA)
    conn.commit()
    return conn


def stat_key(path: Path):
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    return (st.st_mtime_ns, st.st_size)


def utc_of(local_text):
    """GSPro.db's local wall-clock time as UTC ISO, or None if it cannot be read."""
    for fmt in ("%m/%d/%Y %I:%M:%S %p", "%m/%d/%Y %H:%M:%S"):
        try:
            return datetime.strptime(local_text, fmt).astimezone(timezone.utc).isoformat()
        except (ValueError, TypeError, OverflowError, OSError):
            continue
    return None


def capture_gspro_rounds(conn, gspro_db) -> int:
    """Copy rows of GSPro.db's Round table not yet stored. Returns how many."""
    source = sqlite3.connect(Path(gspro_db).resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
    try:
        rows = source.execute("SELECT ID, CourseName, PlayerName, DateCreated FROM Round ORDER BY ID").fetchall()
    finally:
        source.close()
    have = set(conn.execute("SELECT gspro_id, course, player_name, date_created FROM raw_gspro_rounds"))
    new = [r for r in rows if tuple(r) not in have]
    conn.executemany(
        "INSERT INTO raw_gspro_rounds (gspro_id, course, player_name, date_created, created_utc, created_at) "
        "VALUES (?,?,?,?,?,?)", [(*r, utc_of(r[3]), now_iso()) for r in new])
    conn.commit()
    return len(new)


def main():
    conn = connect_db()
    conn.executescript(host_names.SCHEMA)
    db_key = None
    cur = conn.cursor()
    last_sha1, last_key = {}, {}
    for f in FILES:
        row = cur.execute(
            "SELECT sha1 FROM raw_round_files WHERE name=? ORDER BY id DESC LIMIT 1", (f.name,)
        ).fetchone()
        last_sha1[f] = row[0] if row else None
        last_key[f] = None
        print(f"Round file collector watching {f}")
    print(f"Writing raw_round_files to {DB_PATH}")

    while True:
        try:
            key = (stat_key(GSPRO_DB), stat_key(GSPRO_DB.with_name(GSPRO_DB.name + "-wal")))
            if key[0] is not None and key != db_key:
                n = capture_gspro_rounds(conn, GSPRO_DB)
                db_key = key
                if n:
                    print(f"{now_iso()}  captured {n} round row(s) from GSPro.db")
        except Exception as e:      # GSPro writing it, or an older layout: try again next poll
            conn.rollback()
            print(f"[round_file_collector] error on GSPro.db: {e}")
        for f in FILES:
            try:
                key = stat_key(f)
                if key is None or key == last_key[f]:
                    continue
                time.sleep(SETTLE_S)
                if stat_key(f) != key:
                    continue  # still being written; look again next poll
                data = f.read_bytes()
                last_key[f] = key
                sha1 = hashlib.sha1(data).hexdigest()
                if sha1 == last_sha1[f]:
                    continue
                mtime = datetime.fromtimestamp(key[0] / 1e9, timezone.utc).isoformat()
                cur.execute(
                    "INSERT INTO raw_round_files (name, sha1, file_mtime, content, created_at) "
                    "VALUES (?,?,?,?,?)",
                    (f.name, sha1, mtime, zlib.compress(data), now_iso()),
                )
                conn.commit()
                last_sha1[f] = sha1
                print(f"{now_iso()}  captured {f.name} ({len(data)} bytes, mtime {mtime})")
            except Exception as e:
                print(f"[round_file_collector] error on {f.name}: {e}")
        time.sleep(POLL_S)


if __name__ == "__main__":
    main()
