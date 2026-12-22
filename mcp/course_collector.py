"""Snapshots each course's small data files into raw_course_files whenever they change.

A course's par, handicaps and hole geometry live in its folder under GSPro's Courses
directory, and a course update overwrites them (GSPro leaves a timestamped .GKD_BAK beside the
file it replaced, so updates do happen). Like the log, they must be captured as they are, or
every round already played would later be measured against a newer course.

The folder is the one GSPro's log says it loads courses from; [paths] gspro_courses stands until a log names
one (course_folder.py). It is looked up again on every scan and kept in `course_folder` for the health panel.

  * Small files (`*.gkd`, `*.gspcrse.csv`, `coursedetails.txt`; up to `max_file_mb`): stored
    whole, zlib-compressed, once per distinct content (sha1).
  * Large course bundles (`*.gspcrse`, `*.unity3d`: hundreds of MB): never read or stored. Only
    their size and modified time are recorded, as the version signal for courses that ship
    that way.

Raw capture only, no parsing. projector.py links each round to the files in effect when it
started (`rounds.course_version`) and reads their content.

Usage:
  python course_collector.py            # watch (rescans every [course_capture] poll_seconds)
  python course_collector.py --once     # one scan, then exit
"""
import hashlib
import sqlite3
import sys
import time
import zlib
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # project root, for sim_config
sys.path.insert(0, str(Path(__file__).resolve().parent))
import course_folder  # noqa: E402
import sim_config  # noqa: E402

SMALL_SUFFIXES = (".gkd", ".gspcrse.csv")
SMALL_NAMES = ("coursedetails.txt",)
LARGE_SUFFIXES = (".gspcrse", ".unity3d")

SCHEMA = """
CREATE TABLE IF NOT EXISTS raw_course_files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    course TEXT NOT NULL,      -- the course's folder name
    name TEXT NOT NULL,        -- file name inside it
    size INTEGER NOT NULL,
    file_mtime TEXT NOT NULL,  -- UTC ISO, the file's modified time
    sha1 TEXT,                 -- of the uncompressed bytes; NULL for a large bundle (not read)
    content BLOB,              -- zlib-compressed bytes as read; NULL for a large bundle
    created_at TEXT NOT NULL   -- when it was captured
);
CREATE TABLE IF NOT EXISTS course_folder (   -- one row: where the courses are being read from
    id INTEGER PRIMARY KEY CHECK (id = 1),
    folder TEXT NOT NULL,      -- the folder in use
    source TEXT NOT NULL,      -- 'log' (GSPro's log names it) or 'config' ([paths] gspro_courses)
    found INTEGER NOT NULL,    -- 1 when it exists
    named TEXT,                -- what GSPro's log names; NULL when no log does
    configured TEXT NOT NULL,  -- [paths] gspro_courses
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS raw_course_files_course ON raw_course_files (course COLLATE NOCASE, name, id);
"""


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def connect_db(path=None):
    conn = sqlite3.connect(path or sim_config.path("paths.db"))
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=30000;")
    conn.executescript(SCHEMA)
    conn.commit()
    return conn


def kind_of(name):
    """'small' (store it), 'large' (record size and time only) or None (ignore)."""
    low = name.lower()
    if low in SMALL_NAMES or low.endswith(SMALL_SUFFIXES):
        return "small"
    if low.endswith(LARGE_SUFFIXES):
        return "large"
    return None


def scan(conn, root, max_bytes, seen):
    """One pass over every course folder under `root`. `seen` maps (course, name) to the
    (size, mtime_ns) last handled, so a file is only read again when it changed. Returns the
    number of rows added."""
    root = Path(root)
    if not root.is_dir():
        return 0
    added = 0
    last = {(c, n): (size, sha, mt) for c, n, size, sha, mt in conn.execute(
        "SELECT course, name, size, sha1, file_mtime FROM raw_course_files WHERE id IN "
        "(SELECT MAX(id) FROM raw_course_files GROUP BY course, name)")}
    for folder in sorted(p for p in root.iterdir() if p.is_dir()):
        for f in folder.iterdir():
            kind = kind_of(f.name) if f.is_file() else None
            if kind is None:
                continue
            try:
                st = f.stat()
            except OSError:
                continue
            key = (folder.name, f.name)
            if seen.get(key) == (st.st_size, st.st_mtime_ns):
                continue
            mtime = datetime.fromtimestamp(st.st_mtime_ns / 1e9, timezone.utc).isoformat()
            prev = last.get(key)
            if kind == "large" or st.st_size > max_bytes:
                if prev is None or prev[0] != st.st_size or prev[2] != mtime:
                    conn.execute("INSERT INTO raw_course_files (course, name, size, file_mtime, created_at) "
                                 "VALUES (?,?,?,?,?)", (key[0], key[1], st.st_size, mtime, now_iso()))
                    added += 1
            else:
                try:
                    data = f.read_bytes()
                except OSError:
                    continue       # being written: look again next scan
                sha1 = hashlib.sha1(data).hexdigest()
                if prev is None or prev[1] != sha1:
                    conn.execute("INSERT INTO raw_course_files (course, name, size, file_mtime, sha1, "
                                 "content, created_at) VALUES (?,?,?,?,?,?,?)",
                                 (key[0], key[1], len(data), mtime, sha1, zlib.compress(data), now_iso()))
                    added += 1
            seen[key] = (st.st_size, st.st_mtime_ns)
    conn.commit()
    return added


def note_folder(conn, where, configured):
    """Keep the folder in use for the health panel; written only when something about it changed."""
    row = (str(where["folder"]), where["source"], int(where["found"]), where["named"], str(configured))
    if conn.execute("SELECT folder, source, found, named, configured FROM course_folder").fetchone() == row:
        return False
    conn.execute("INSERT OR REPLACE INTO course_folder (id, folder, source, found, named, configured, updated_at) "
                 "VALUES (1,?,?,?,?,?,?)", (*row, now_iso()))
    conn.commit()
    return True


def main():
    once = "--once" in sys.argv
    configured = sim_config.path("paths.gspro_courses")
    finder = course_folder.Finder(sim_config.path("paths.gspro_data"), configured)
    max_bytes = int(float(sim_config.get("course_capture.max_file_mb")) * 1024 * 1024)
    poll = float(sim_config.get("course_capture.poll_seconds"))
    conn = connect_db()
    print("Course collector -> raw_course_files in %s" % sim_config.path("paths.db"))
    seen = {}
    while True:
        try:
            where = finder.find()
            if note_folder(conn, where, configured):
                print("%s  watching %s (%s)%s" % (
                    now_iso(), where["folder"], "from GSPro's log" if where["source"] == "log" else "from the settings",
                    "" if where["found"] else ": NOT FOUND"))
            n = scan(conn, where["folder"], max_bytes, seen)
            if n:
                print("%s  captured %d course file version(s)" % (now_iso(), n))
        except sqlite3.OperationalError as e:      # locked while the projector catches up
            print("[course_collector] %s -- trying again" % e)
            conn.rollback()
        if once:
            return
        time.sleep(poll)


if __name__ == "__main__":
    main()
