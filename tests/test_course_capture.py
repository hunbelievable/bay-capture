"""Course file capture (mcp/course_collector.py) and the round -> course version link.

    python tests/test_course_capture.py
"""
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "mcp"), str(ROOT), str(ROOT / "tests")]
import course_collector  # noqa: E402
import projector  # noqa: E402
import run_fixtures  # noqa: E402

SMALL = 1024


def db_with_table():
    conn = sqlite3.connect(":memory:")
    conn.executescript(course_collector.SCHEMA)
    return conn


class Collect(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.course = self.tmp / "Some_Course"
        self.course.mkdir()
        (self.course / "Some_Course.GKD").write_bytes(b"gkd v1")
        (self.course / "coursedetails.txt").write_bytes(b"par|4|4")
        (self.course / "Some_Course.gspcrse").write_bytes(b"x" * 5000)     # large: not read
        (self.course / "splash.jpg").write_bytes(b"ignore me")
        self.conn = db_with_table()
        self.seen = {}

    def scan(self):
        return course_collector.scan(self.conn, self.tmp, SMALL, self.seen)

    def rows(self):
        return self.conn.execute("SELECT course, name, size, sha1, content FROM raw_course_files").fetchall()

    def test_first_scan_stores_small_files_and_only_stats_large_ones(self):
        self.assertEqual(self.scan(), 3)
        names = {r[1]: r for r in self.rows()}
        self.assertEqual(set(names), {"Some_Course.GKD", "coursedetails.txt", "Some_Course.gspcrse"})
        self.assertEqual(zlib.decompress(names["Some_Course.GKD"][4]), b"gkd v1")
        large = names["Some_Course.gspcrse"]
        self.assertEqual((large[2], large[3], large[4]), (5000, None, None))   # size only, never read

    def test_unchanged_files_are_not_stored_again(self):
        self.scan()
        self.assertEqual(self.scan(), 0)
        # A new process knows nothing in memory: the table alone must stop duplicates.
        self.assertEqual(course_collector.scan(self.conn, self.tmp, SMALL, {}), 0)

    def test_a_changed_file_is_a_new_version_and_the_old_one_is_kept(self):
        self.scan()
        (self.course / "Some_Course.GKD").write_bytes(b"gkd v2 -- updated")
        self.assertEqual(self.scan(), 1)
        gkd = [r for r in self.rows() if r[1] == "Some_Course.GKD"]
        self.assertEqual(sorted(zlib.decompress(r[4]) for r in gkd), [b"gkd v1", b"gkd v2 -- updated"])

    def test_touching_a_file_without_changing_it_adds_nothing(self):
        self.scan()
        p = self.course / "coursedetails.txt"
        os.utime(p, (1_900_000_000, 1_900_000_000))
        self.assertEqual(self.scan(), 0)

    def test_a_resized_large_bundle_is_noticed(self):
        self.scan()
        (self.course / "Some_Course.gspcrse").write_bytes(b"x" * 6000)
        self.assertEqual(self.scan(), 1)

    def test_a_small_file_over_the_limit_is_treated_as_large(self):
        (self.course / "big.gkd").write_bytes(b"y" * (SMALL + 1))
        self.scan()
        big = [r for r in self.rows() if r[1] == "big.gkd"][0]
        self.assertIsNone(big[4])

    def test_missing_folder_is_not_an_error(self):
        self.assertEqual(course_collector.scan(self.conn, self.tmp / "nowhere", SMALL, {}), 0)


STARTED = "2026-09-22T15:51:40.794937+00:00"
BEFORE, AFTER = "2026-09-20T00:00:00+00:00", "2026-09-23T00:00:00+00:00"


class Link(unittest.TestCase):
    def version(self, rows, slug="3s_greenville"):
        conn = db_with_table()
        for name, sha1, size, mtime, created in rows:
            conn.execute("INSERT INTO raw_course_files (course, name, size, file_mtime, sha1, created_at) "
                         "VALUES (?,?,?,?,?,?)", (slug, name, size, mtime, sha1, created))
        return projector.course_version(conn.cursor(), slug, STARTED)

    def test_none_when_nothing_was_captured(self):
        self.assertIsNone(self.version([]))
        self.assertIsNone(projector.course_version(sqlite3.connect(":memory:").cursor(), "x", STARTED))

    def test_uses_the_capture_in_effect_when_the_round_started(self):
        v1 = self.version([("a.gkd", "aaa", 10, BEFORE, BEFORE)])
        later = self.version([("a.gkd", "aaa", 10, BEFORE, BEFORE), ("a.gkd", "bbb", 11, AFTER, AFTER)])
        self.assertIsNotNone(v1)
        self.assertEqual(v1, later)        # an update after the round does not change its version

    def test_a_different_file_content_is_a_different_version(self):
        a = self.version([("a.gkd", "aaa", 10, BEFORE, BEFORE)])
        b = self.version([("a.gkd", "bbb", 10, BEFORE, BEFORE)])
        self.assertNotEqual(a, b)

    def test_a_late_first_capture_of_an_old_file_still_counts(self):
        # The collector started after the round, but the file's own time predates it.
        self.assertIsNotNone(self.version([("a.gkd", "aaa", 10, BEFORE, AFTER)]))

    def test_a_file_changed_after_the_start_and_never_seen_before_is_left_out(self):
        self.assertIsNone(self.version([("a.gkd", "aaa", 10, AFTER, AFTER)]))

    def test_capture_time_is_not_part_of_the_version(self):
        a = self.version([("a.gkd", "aaa", 10, BEFORE, BEFORE)])
        b = self.version([("a.gkd", "aaa", 10, BEFORE, "2026-09-21T00:00:00+00:00")])
        self.assertEqual(a, b)

    def test_large_bundles_version_by_size_and_time(self):
        a = self.version([("c.gspcrse", None, 900, BEFORE, BEFORE)])
        b = self.version([("c.gspcrse", None, 901, BEFORE, BEFORE)])
        self.assertIsNotNone(a)
        self.assertNotEqual(a, b)

    def test_course_name_case_does_not_matter(self):
        conn = db_with_table()
        conn.execute("INSERT INTO raw_course_files (course, name, size, file_mtime, sha1, created_at) "
                     "VALUES ('3S_Greenville','a.gkd',10,?,'aaa',?)", (BEFORE, BEFORE))
        self.assertIsNotNone(projector.course_version(conn.cursor(), "3s_greenville", STARTED))


class EndToEnd(unittest.TestCase):
    def test_a_round_gets_its_course_version_and_keeps_it_through_a_replay(self):
        tmp = Path(tempfile.mkdtemp())
        db = tmp / "t.sqlite"
        run_fixtures.load(ROOT / "tests" / "fixtures" / "real_putts", db)
        conn = sqlite3.connect(db)
        conn.executescript(course_collector.SCHEMA)
        conn.execute("INSERT INTO raw_course_files (course, name, size, file_mtime, sha1, created_at) "
                     "VALUES ('3s_greenville','3s_greenville.GKD',10,?,'aaa',?)", (BEFORE, BEFORE))
        conn.commit()
        conn.close()
        cfg = run_fixtures.write_config(tmp, db)
        run_fixtures.project(cfg)
        get = lambda: sqlite3.connect(db).execute("SELECT course_version FROM rounds").fetchall()  # noqa: E731
        first = get()
        self.assertEqual(len(first), 1)
        self.assertIsNotNone(first[0][0])
        env = dict(os.environ, GSPRO_SIM_CONFIG=str(cfg), PYTHONIOENCODING="utf-8")
        r = subprocess.run([sys.executable, str(ROOT / "mcp" / "projector.py"), "--replay", "--once"],
                           cwd=str(ROOT), env=env, capture_output=True, text=True, encoding="utf-8",
                           errors="replace")
        self.assertEqual(r.returncode, 0, r.stderr[-1500:])
        self.assertEqual(get(), first)


if __name__ == "__main__":
    unittest.main()
