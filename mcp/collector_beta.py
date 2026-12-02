"""Tails GSPro Public Beta's Player.log and writes every line verbatim to
raw_events_beta.

Starts from the beginning of the current log file on first run. On restart,
resumes from the last committed byte offset — no duplicate lines, no missed
lines. If the log was reset by a new GSPro launch (file smaller than stored
offset), automatically restarts from the beginning.

The Public Beta writes gameplay events to Player.log instead of output_log.txt,
and its shot blocks differ structurally (no standalone "Using Material X" line,
no "Roll dist ftX" line). Keeping these in a separate table preserves each
build's exact output as a clean, unambiguous raw record.

Usage:
  python collector_beta.py           # normal operation
  python collector_beta.py --reset   # discard stored offset, re-read from start
"""
import sqlite3
import sys
import time
from pathlib import Path
from datetime import datetime, timezone

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # project root, for sim_config
import sim_config  # noqa: E402

DEFAULT_LOG_PATH = sim_config.path("paths.gspro_data") / "Player.log"
DB_PATH = sim_config.path("paths.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS raw_events_beta (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    line TEXT NOT NULL,
    source TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS collector_state (
    source TEXT PRIMARY KEY,
    byte_offset INTEGER NOT NULL DEFAULT 0
);
"""


BATCH_LINES = 500   # most lines in one transaction while catching up


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def connect_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode=WAL;")
    # Wait for the other writers instead of failing: without this the default
    # 5 s ran out at session start (2026-11-03) and the collector died.
    conn.execute("PRAGMA busy_timeout=30000;")
    conn.executescript(SCHEMA)
    conn.commit()
    return conn


def get_offset(cur, source: str) -> int:
    row = cur.execute(
        "SELECT byte_offset FROM collector_state WHERE source=?", (source,)
    ).fetchone()
    return row[0] if row else 0


def set_offset(cur, conn, source: str, offset: int):
    cur.execute(
        "INSERT OR REPLACE INTO collector_state (source, byte_offset) VALUES (?,?)",
        (source, offset),
    )
    conn.commit()


def tail(path: Path, start_offset: int = 0):
    """Yield (line, file_position) from path, starting at start_offset,
    blocking and polling after EOF rather than exiting.
    Opens in binary mode so f.tell() returns a plain byte offset that fits
    in a SQLite INTEGER (text-mode tell() on Windows returns opaque values).
    The log doesn't exist until GSPro starts (e.g. right after a reboot), so
    wait for it quietly instead of erroring every second."""
    while True:
        if not path.exists():
            print(f"[collector_beta] waiting for {path.name} — start GSPro")
            while not path.exists():
                time.sleep(1)
            print(f"[collector_beta] {path.name} appeared, tailing")
        with open(path, "rb") as f:
            f.seek(start_offset)
            while True:
                line = f.readline()
                if line:
                    yield line.decode("utf-8", errors="replace").rstrip("\r\n"), f.tell()
                    continue

                # EOF. Check whether GSPro relaunched and rewrote the log: the
                # startup reset check runs once, and the handle we hold stays
                # open past the new EOF, capturing nothing for the whole
                # session. The session normally starts before GSPro, so this is
                # the common path, not an edge case.
                yield None, f.tell()   # caught up: the caller commits its batch
                time.sleep(0.2)
                pos = f.tell()
                try:
                    size = path.stat().st_size
                except OSError:
                    size = 0
                if size < pos:
                    print(f"[collector_beta] {path.name} was rewritten by a new GSPro launch "
                          f"({size}B < our position {pos}B) — re-reading from the start")
                    start_offset = 0
                    break  # drop the stale handle and reopen the new file


def main():
    import sys
    reset = "--reset" in sys.argv

    LOG_PATH = DEFAULT_LOG_PATH
    for arg in sys.argv:
        if arg.startswith("--log-path="):
            LOG_PATH = Path(arg.split("=", 1)[1])

    source = LOG_PATH.name
    conn = connect_db()
    cur = conn.cursor()

    if reset:
        set_offset(cur, conn, source, 0)
        print(f"[collector_beta] --reset: cleared stored offset for {source}")

    stored_offset = get_offset(cur, source)

    try:
        file_size = LOG_PATH.stat().st_size
    except FileNotFoundError:
        file_size = 0

    if file_size < stored_offset:
        print(f"[collector_beta] log reset detected (file={file_size}B < offset={stored_offset}B), "
              f"reading from start")
        stored_offset = 0
        set_offset(cur, conn, source, 0)

    print(f"Beta collector watching {LOG_PATH}")
    print(f"Resuming from byte offset {stored_offset} "
          f"({'start of log' if stored_offset == 0 else 'mid-log resume'})")
    print(f"Writing raw_events_beta to {DB_PATH}")

    while True:
        try:
            # Lines commit in batches with their offset: one transaction per
            # line made a catch-up of an old Player.log hold the database for
            # hours of session start (2026-11-03), and the projector died on
            # the lock. A batch closes at EOF, so live lines are not held back.
            pending = 0
            for line, new_offset in tail(LOG_PATH, start_offset=stored_offset):
                if line is not None:
                    cur.execute(
                        "INSERT INTO raw_events_beta (line, source, created_at) VALUES (?,?,?)",
                        (line, source, now_iso()),
                    )
                    pending += 1
                if pending and (line is None or pending >= BATCH_LINES):
                    cur.execute(
                        "INSERT OR REPLACE INTO collector_state (source, byte_offset) VALUES (?,?)",
                        (source, new_offset),
                    )
                    conn.commit()
                    stored_offset, pending = new_offset, 0
        except sqlite3.OperationalError as e:
            # A locked database must not end capture. The row and its offset
            # commit together, so roll back and re-read from the stored offset.
            print(f"[collector_beta] error: {e} -- retrying from byte {stored_offset}")
            conn.rollback()
            time.sleep(1)
            try:
                if LOG_PATH.stat().st_size < stored_offset:
                    stored_offset = 0
                    set_offset(cur, conn, source, 0)
            except FileNotFoundError:
                pass


if __name__ == "__main__":
    main()
