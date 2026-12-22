"""`DB Round Found: N` names a saved round when its course is picked; whether it is then resumed or a new
round is started shows in GSPro.db's Round table (mcp/projector.py).

    python tests/test_saved_round.py
"""
import contextlib
import io
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "mcp"), str(ROOT)]
import projector  # noqa: E402

LOAD = r"Loading Course file C:\GSProV1\Core\GSP\Courses/%s/%s.gkd"
PLAY = "ActivePlayer: 0  currentHole: 0  strokes: 1  Previous Score: 0"
PLACED = "Placement height adjust: 0.1 Player XYZ 1.0,2.0,3.0"
SAVED, NEW = 840, 858
OLD_START, OLD_END = "2026-01-01T10:00:00+00:00", "2026-01-01T10:30:00+00:00"
PICKED, STARTED, PLAYED = "2026-01-02T10:00:00.100000+00:00", "2026-01-02T10:01:30+00:00", \
    "2026-01-02T10:02:00.500000+00:00"


class SavedRound(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.db_path, projector.DB_PATH = projector.DB_PATH, self.tmp / "t.sqlite"
        with contextlib.redirect_stdout(io.StringIO()):
            self.conn = projector.connect_db()
        self.cur = self.conn.cursor()
        self.cur.execute("INSERT INTO rounds (round_id, course, started_at, ended_at) VALUES (?,?,?,?)",
                         (SAVED, "alpha_hd", OLD_START, OLD_END))

    def tearDown(self):
        self.conn.close()
        projector.DB_PATH = self.db_path
        shutil.rmtree(self.tmp, ignore_errors=True)

    def gspro_row(self, round_id, created, course="Alpha_HD"):
        self.cur.execute("INSERT INTO raw_gspro_rounds (gspro_id, course, created_utc, created_at) VALUES (?,?,?,?)",
                         (round_id, course, created, created))

    def feed(self, *events):
        self.state = getattr(self, "state", None) or projector.reconstruct_state_from_db(self.cur)
        with contextlib.redirect_stdout(io.StringIO()):
            for line, at in events:
                projector.process_line(line, self.state, self.cur, self.conn, at)

    def pick(self, course="alpha_hd"):
        self.feed((LOAD % (course, course), PICKED), ("DB Round Found: %d" % SAVED, PICKED))

    def rounds(self):
        return {r[0]: (r[1], r[2]) for r in self.cur.execute("SELECT round_id, started_at, ended_at FROM rounds")}

    def test_a_new_round_takes_the_new_row_and_leaves_the_saved_one_alone(self):
        self.gspro_row(SAVED, "2026-01-01T10:00:00+00:00")
        self.pick()
        self.gspro_row(NEW, STARTED)
        self.feed((LOAD % ("alpha_hd", "alpha_hd"), STARTED), (PLACED, PLAYED), (PLAY, PLAYED))
        self.assertEqual(self.state["round_id"], NEW)
        self.assertEqual(self.rounds(), {SAVED: (OLD_START, OLD_END), NEW: (PICKED, None)})
        self.assertEqual([r[0] for r in self.cur.execute("SELECT round_id FROM ball_placements")], [NEW])

    def test_play_with_no_new_row_resumes_the_saved_round(self):
        self.gspro_row(SAVED, "2026-01-01T10:00:00+00:00")
        self.pick()
        self.feed((LOAD % ("alpha_hd", "alpha_hd"), STARTED), (PLACED, PLAYED))
        self.assertEqual(self.state["round_id"], SAVED)
        self.assertEqual(self.rounds(), {SAVED: (OLD_START, None)})
        self.assertEqual([r[0] for r in self.cur.execute("SELECT round_id FROM ball_placements")], [SAVED])

    def test_a_row_from_the_replays_future_is_not_seen_early(self):
        self.gspro_row(SAVED, "2026-01-01T10:00:00+00:00")
        self.gspro_row(NEW, "2026-01-05T10:00:00+00:00")
        self.pick()
        self.feed((PLAY, PLAYED))
        self.assertEqual(self.state["round_id"], SAVED)

    def test_picking_another_course_leaves_the_saved_round_alone(self):
        self.gspro_row(SAVED, "2026-01-01T10:00:00+00:00")
        self.pick()
        self.feed((LOAD % ("beta_hd", "beta_hd"), STARTED), (PLAY, PLAYED))
        self.assertEqual(self.rounds()[SAVED], (OLD_START, OLD_END))
        self.assertLess(self.state["round_id"], 0)

    def test_without_gspros_table_the_named_round_is_taken_at_once(self):
        self.pick()
        self.assertEqual(self.state["round_id"], SAVED)


class CourseFolder(unittest.TestCase):
    def course(self, path):
        m = projector.RE_COURSE.search("Loading Course file " + path)
        return m and m.group(1)

    def test_a_course_is_known_wherever_the_courses_are_kept(self):
        for path in (r"C:\GSProV1\Core\GSP\Courses/alpha_hd/alpha_hd.gkd", r"D:\GSpro_Courses/alpha_hd/alpha_hd.gspcrse",
                     r"D:\Golf/alpha_hd/alpha_hd.gkd", r"D:\courses\alpha_hd\alpha_hd.unity3d",
                     r"E:\My Golf Files/alpha_hd/alpha_hd.gkd", r"E:/alpha_hd/alpha_hd.gkd"):
            self.assertEqual(self.course(path), "alpha_hd", path)

    def test_other_files_name_no_course(self):
        self.assertIsNone(self.course(r"D:\Golf/alpha_hd/readme.txt"))
        self.assertIsNone(self.course("x"))


if __name__ == "__main__":
    unittest.main()
