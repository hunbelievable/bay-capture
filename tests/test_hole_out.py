"""Every way GSPro says a ball is in the hole marks the shot holed (mcp/projector.py).

    python tests/test_hole_out.py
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

# line as logged -> the message kept on the shot
MESSAGES = {
    "Hole out !!!": "Hole out !!!",
    "Hole out after Pin Hit !!!, time:1983.739": "Hole out after Pin Hit !!!",
    "Dead Center pin hit Hole out, time:1764.319": "Dead Center pin hit Hole out",
}


class HoleOut(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.db_path, projector.DB_PATH = projector.DB_PATH, self.tmp / "t.sqlite"
        with contextlib.redirect_stdout(io.StringIO()):
            self.conn = projector.connect_db()
        self.cur = self.conn.cursor()

    def tearDown(self):
        self.conn.close()
        projector.DB_PATH = self.db_path
        shutil.rmtree(self.tmp, ignore_errors=True)

    def play(self, line, round_id):
        state = projector.reconstruct_state_from_db(self.cur)
        state["round_id"] = round_id
        lines = [
            " * ------- Shot Fired! ------- *",
            "LaunchExt Vars: sp 5.40, el 1.00, az 0.00, ts 100.00, sa 0.00, cy 0.00, id 1",
            line,
            "ActivePlayer: 0  currentHole: 0  strokes: 1  Previous Score: 2",
        ]
        with contextlib.redirect_stdout(io.StringIO()):
            for i, text in enumerate(lines):
                projector.process_line(text, state, self.cur, self.conn, "2026-01-01T00:00:%02d+00:00" % i)

    def test_each_message_marks_the_shot_holed(self):
        for round_id, (line, message) in enumerate(MESSAGES.items(), 1):
            with self.subTest(line=line):
                self.play(line, round_id)
                rows = self.cur.execute(
                    "SELECT holed, holeout_message, distance_to_pin FROM shots WHERE round_id = ?",
                    (round_id,)).fetchall()
                self.assertEqual([tuple(r) for r in rows], [(1, message, 0.0)])


if __name__ == "__main__":
    unittest.main()
