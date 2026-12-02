"""What the projector takes from captured copies of GSPro's files rather than from GSPro itself:
player 1's name (GSPro.db) and the course's par.

    python tests/test_captured_sources.py
"""
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "mcp"))
sys.path.insert(0, str(ROOT / "tests"))
import course_collector  # noqa: E402
import host_names  # noqa: E402
import projector  # noqa: E402
import round_file_collector  # noqa: E402
import run_fixtures  # noqa: E402

START = datetime(2027, 1, 1, 18, 0, tzinfo=timezone.utc)


def at(minutes):
    return (START + timedelta(minutes=minutes)).isoformat()


class CaptureFromGsproDb(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.gdb = self.dir / "GSPro.db"
        g = sqlite3.connect(self.gdb)
        g.execute("CREATE TABLE Round (ID INTEGER, PlayerName TEXT, PlayerID TEXT, DateCreated TEXT, "
                  "CourseName TEXT, RoundData TEXT)")
        g.execute("INSERT INTO Round VALUES (1, 'Player A', 'secret-id', '1/2/2027 3:04:05 PM', 'links', 'blob')")
        g.commit()
        g.close()
        self.conn = sqlite3.connect(":memory:")
        self.conn.executescript(host_names.SCHEMA)

    def test_only_the_four_columns_and_only_once(self):
        self.assertEqual(round_file_collector.capture_gspro_rounds(self.conn, self.gdb), 1)
        self.assertEqual(round_file_collector.capture_gspro_rounds(self.conn, self.gdb), 0)
        cur = self.conn.execute("SELECT * FROM raw_gspro_rounds")
        row = dict(zip([d[0] for d in cur.description], cur.fetchone()))
        self.assertEqual((row["gspro_id"], row["course"], row["player_name"]), (1, "links", "Player A"))
        self.assertNotIn("secret-id", map(str, row.values()))
        local = datetime(2027, 1, 2, 15, 4, 5).astimezone(timezone.utc).isoformat()
        self.assertEqual(row["created_utc"], local)

    def test_a_changed_name_is_captured_again_and_the_file_is_not_written(self):
        round_file_collector.capture_gspro_rounds(self.conn, self.gdb)
        g = sqlite3.connect(self.gdb)
        g.execute("UPDATE Round SET PlayerName = 'Player B'")
        g.commit()
        g.close()
        before = self.gdb.read_bytes()
        self.assertEqual(round_file_collector.capture_gspro_rounds(self.conn, self.gdb), 1)
        self.assertEqual(self.gdb.read_bytes(), before)


class HostName(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.executescript(projector.STRUCTURED_SCHEMA + host_names.SCHEMA)
        self.cur = self.conn.cursor()
        self.cur.execute("INSERT INTO rounds (round_id, course, started_at) VALUES (1, 'Links', ?)", (at(0),))
        self.cur.execute("INSERT INTO shots (round_id, player, hole, score, fired_at, created_at) "
                         "VALUES (1, 0, 1, 0, ?, ?)", (at(2), at(2)))

    def row(self, name, minutes, course="links"):
        self.cur.execute("INSERT INTO raw_gspro_rounds (gspro_id, course, player_name, created_utc, created_at) "
                         "VALUES (1, ?, ?, ?, ?)", (course, name, at(minutes), at(minutes)))

    def names(self):
        return self.cur.execute("SELECT player_index, name FROM round_players ORDER BY 1").fetchall()

    def test_the_latest_row_before_the_first_shot_on_that_course(self):
        self.row("Too Old", -200)
        self.row("Earlier", -60)
        self.row("Right", 0)
        self.row("Next Round", 30)
        self.row("Other Course", 1, "elsewhere")
        self.assertEqual(host_names.fill(self.cur, self.conn), 1)
        self.assertEqual(self.names(), [(0, "Right")])
        self.assertEqual(host_names.fill(self.cur, self.conn), 0)

    def test_a_row_captured_later_corrects_the_fallback(self):
        self.row("Earlier", -60)
        host_names.fill(self.cur, self.conn)
        self.row("Right", 0)
        host_names.fill(self.cur, self.conn)
        self.assertEqual(self.names(), [(0, "Right")])

    def test_a_better_name_replaces_it_and_stays(self):
        self.row("Fallback", 0)
        host_names.fill(self.cur, self.conn)
        host_names.name_player(self.cur, 1, 0, "From The Log")
        host_names.name_player(self.cur, 1, 0, "A Later One")
        host_names.fill(self.cur, self.conn)
        self.assertEqual(self.names(), [(0, "From The Log")])

    def test_a_name_already_there_is_left_alone(self):
        host_names.name_player(self.cur, 1, 0, "From The Log")
        self.row("Fallback", 0)
        self.assertEqual(host_names.fill(self.cur, self.conn), 0)


CSV = "CourseName\tTest Links\nHOLE\t1\t2\t3\nPar\t4\t3\t5\nIndex\t1\t3\t2\n"


class ParFromCapturedFiles(unittest.TestCase):
    """The fixture round's course, whose files were stored before it, or only after it started."""

    def project(self, captured, file_time="2000-01-01T00:00:00+00:00"):
        tmp = Path(tempfile.mkdtemp())
        self.db = tmp / "t.sqlite"
        run_fixtures.load(ROOT / "tests" / "fixtures" / "real_putts", self.db)
        self.cfg = run_fixtures.write_config(tmp, self.db)
        if captured == "before":
            self.store(file_time, "2000-01-01T00:00:00+00:00")
        run_fixtures.project(self.cfg)

    def store(self, file_time, captured_at):
        conn = sqlite3.connect(self.db)
        conn.executescript(course_collector.SCHEMA)
        data = CSV.encode()
        conn.execute("INSERT INTO raw_course_files (course, name, size, file_mtime, sha1, content, created_at) "
                     "VALUES ('3s_greenville','c.gspcrse.csv',?,?,'abc',?,?)",
                     (len(data), file_time, zlib.compress(data), captured_at))
        conn.commit()
        conn.close()

    def pars(self):
        conn = sqlite3.connect(self.db)
        try:
            return (conn.execute("SELECT course_version IS NOT NULL FROM rounds").fetchone()[0],
                    conn.execute("SELECT hole, par FROM round_holes WHERE par IS NOT NULL ORDER BY hole").fetchall())
        finally:
            conn.close()

    def parsed(self):
        want = projector.par_from_csv_text(CSV)
        self.assertTrue(want, "the test's course file must be readable")
        return sorted((h, p[0]) for h, p in want.items())

    def test_stored_before_the_round(self):
        self.project("before")
        self.assertEqual(self.pars(), (1, self.parsed()))

    def test_stored_after_the_round_started_for_a_file_already_in_place(self):
        self.project("never")
        self.assertEqual(self.pars(), (0, []))
        self.store("2000-01-01T00:00:00+00:00", "2099-01-01T00:00:00+00:00")
        env = dict(os.environ, GSPRO_SIM_CONFIG=str(self.cfg), PYTHONIOENCODING="utf-8")
        r = subprocess.run([sys.executable, str(ROOT / "mcp" / "projector.py"), "--once"], cwd=str(ROOT), env=env,
                           capture_output=True, text=True, encoding="utf-8", errors="replace")
        self.assertEqual(r.returncode, 0, r.stderr[-1500:])
        self.assertEqual(self.pars(), (1, self.parsed()))

    def test_a_file_changed_after_the_round_gives_it_no_par(self):
        self.project("before", file_time="2000-01-01T00:00:00+00:00")
        self.project("never")
        self.store("2099-01-01T00:00:00+00:00", "2099-01-01T00:00:00+00:00")
        run_fixtures.project(self.cfg)
        self.assertEqual(self.pars(), (0, []))


if __name__ == "__main__":
    unittest.main()
