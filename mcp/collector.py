"""Tails GSPro's output_log.txt and writes every line verbatim to raw_events.

Starts from the beginning of the current log file on first run. On restart,
resumes from the last committed byte offset — no duplicate lines, no missed
lines. If the log was reset by a new GSPro launch (file smaller than stored
offset), automatically restarts from the beginning.

Usage:
  python collector.py           # normal operation (always from start or resume)
  python collector.py --reset   # discard stored offset, re-read from start
"""
import sqlite3
import sys
import time
from pathlib import Path
from datetime import datetime, timezone

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # project root, for sim_config
import sim_config  # noqa: E402

DEFAULT_LOG_PATH = sim_config.path("paths.gspro_data") / "output_log.txt"
DB_PATH = sim_config.path("paths.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS raw_events (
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


def now_iso():
    return datetime.now(timezone.utc).isoformat()


# Debug-log caps. Each file rolls one deep, so at most 2x these on disk.
MAX_LOG_BYTES = 8 * 1024 * 1024
MAX_ERR_LOG_BYTES = 2 * 1024 * 1024


class RotatingWriter:
    """Append-only debug log: one open handle, periodic flush, size cap.

    GSPro can write ~900 lines/second (a Unity grass-shader exception loop did
    this on 2026-09-15). Reopening the file for every line cost ~900 opens a
    second on a PC whose CPU is the bottleneck, and nothing capped the result:
    collector_live.log had reached 180 MB. The handle now stays open and the
    file rolls one deep at max_bytes.

    These files are only a debug mirror of raw_events -- nothing reads them and
    the DB is the durable record -- so every operation is best-effort: a failed
    write or rotation must never interrupt capture. Buffered lines can be lost
    if the process is force-killed; that is separate from the raw_events write
    discipline, which is untouched.
    """

    def __init__(self, path: Path, max_bytes: int = MAX_LOG_BYTES,
                 flush_interval: float = 1.0):
        self.path = path
        self.backup = path.with_name(path.name + ".1")
        self.max_bytes = max_bytes
        self.flush_interval = flush_interval
        self.fh = None
        self.size = 0
        self.last_flush = 0.0
        # Set when a rotation cannot rename the file, so every later line does
        # not retry it -- that would be its own syscall storm.
        self.rotate_blocked_until = 0.0
        self._open()

    def _open(self):
        try:
            self.fh = self.path.open("a", encoding="utf-8", errors="replace")
            self.size = self.path.stat().st_size
            self.last_flush = time.monotonic()
        except OSError:
            self.fh = None
            return
        # A file left oversized by an earlier run (or from before this cap
        # existed) is rolled at startup rather than allowed to grow further.
        if self.size >= self.max_bytes:
            self._rotate()

    def _rotate(self):
        try:
            self.fh.flush()
            self.fh.close()
        except OSError:
            pass
        self.fh = None
        try:
            self.path.replace(self.backup)
        except OSError:
            # Windows refuses the rename while another process holds the file
            # open (a tail, an editor). Keep appending instead of stopping.
            self.rotate_blocked_until = time.monotonic() + 60.0
        try:
            self.fh = self.path.open("a", encoding="utf-8", errors="replace")
            self.size = self.path.stat().st_size
            self.last_flush = time.monotonic()
        except OSError:
            self.fh = None

    def write(self, msg: str):
        if self.fh is None:
            return
        try:
            self.fh.write(msg)
            # Approximate: character count, not encoded bytes. These lines are
            # ASCII GSPro output truncated to 80 chars, so the cap holds.
            self.size += len(msg)
            now = time.monotonic()
            if now - self.last_flush >= self.flush_interval:
                self.fh.flush()
                self.last_flush = now
            if self.size >= self.max_bytes and now >= self.rotate_blocked_until:
                self._rotate()
        except OSError:
            try:
                self.fh.close()
            except OSError:
                pass
            self.fh = None

    def close(self):
        if self.fh is None:
            return
        try:
            self.fh.flush()
            self.fh.close()
        except OSError:
            pass
        self.fh = None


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
            print(f"[collector] waiting for {path.name} — start GSPro")
            while not path.exists():
                time.sleep(1)
            print(f"[collector] {path.name} appeared, tailing")
        with open(path, "rb") as f:
            f.seek(start_offset)
            while True:
                line = f.readline()
                if line:
                    yield line.decode("utf-8", errors="replace").rstrip("\r\n"), f.tell()
                    continue

                # EOF. Before sleeping, check whether GSPro has relaunched and
                # rewritten the log underneath us. The startup reset check
                # cannot catch this: it runs once, and the handle we hold stays
                # open at a position past the new (much shorter) file, where
                # readline returns nothing for the rest of the session. This is
                # the normal boot order -- the session starts before GSPro --
                # so without this the collector silently captures no shots at
                # all. Verified 2026-09-22: 0 of 5 lines captured before this.
                time.sleep(0.2)
                pos = f.tell()
                try:
                    size = path.stat().st_size
                except OSError:
                    size = 0
                if size < pos:
                    print(f"[collector] {path.name} was rewritten by a new GSPro launch "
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
        print(f"[collector] --reset: cleared stored offset for {source}")

    stored_offset = get_offset(cur, source)

    # If the log was reset by a new GSPro launch, the file is smaller than
    # our stored offset — restart from the beginning.
    try:
        file_size = LOG_PATH.stat().st_size
    except FileNotFoundError:
        file_size = 0

    if file_size < stored_offset:
        print(f"[collector] log reset detected (file={file_size}B < offset={stored_offset}B), "
              f"reading from start")
        stored_offset = 0
        set_offset(cur, conn, source, 0)

    print(f"Collector watching {LOG_PATH}")
    print(f"Resuming from byte offset {stored_offset} "
          f"({'start of log' if stored_offset == 0 else 'mid-log resume'})")
    print(f"Writing raw_events to {DB_PATH}")

    import traceback
    log = RotatingWriter(Path(__file__).parent / "collector_live.log",
                         max_bytes=MAX_LOG_BYTES)
    err = RotatingWriter(Path(__file__).parent / "collector_live_err.log",
                         max_bytes=MAX_ERR_LOG_BYTES)

    try:
        while True:
            try:
                for line, new_offset in tail(LOG_PATH, start_offset=stored_offset):
                    # One timestamp for both, so the debug line and the stored
                    # row carry the same capture time.
                    captured_at = now_iso()
                    log.write(f"{captured_at}  {line[:80]}\n")
                    cur.execute(
                        "INSERT INTO raw_events (line, source, created_at) VALUES (?,?,?)",
                        (line, source, captured_at),
                    )
                    set_offset(cur, conn, source, new_offset)
                    conn.commit()
                    stored_offset = new_offset
            except Exception as e:
                tb = traceback.format_exc()
                print(f"[collector] error: {e}\n{tb}")
                err.write(f"{now_iso()} ERROR: {tb}\n")
                time.sleep(1)
                # Re-check for log reset before retrying
                try:
                    file_size = LOG_PATH.stat().st_size
                except FileNotFoundError:
                    file_size = 0
                if file_size < stored_offset:
                    print(f"[collector] log reset after error, restarting from byte 0")
                    stored_offset = 0
                    set_offset(cur, conn, source, 0)
    finally:
        log.close()
        err.close()


if __name__ == "__main__":
    main()
