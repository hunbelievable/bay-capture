"""A player auto-conceded while others are still playing (mcp/projector.py): GSPro logs no
AllPlayersHoledOut, so "Concede New Active Player" is the only sign the hole is over.

    python tests/test_auto_concede.py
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


def active(player, strokes, previous):
    return "ActivePlayer: %d  currentHole: 0  strokes: %d  Previous Score: %d" % (player, strokes, previous)


# The lines GSPro 4.2.1 logs for the shot that reaches the score limit.
PICKED_UP = [
    " * ------- Shot Fired! ------- *",
    "LaunchExt Vars: sp 31.09, el 15.29, az 0.44, ts 1344.88, sa -14.76, cy 11.01, id 9",
    "Ball and Pin on the same surface",
    active(0, 1, 4),
    active(0, 1, 5),
    "Player Auto Concede",
    active(0, -6, 6),
    active(0, 5, 0),
    active(0, 1, 5),
    "Selecting shot for player: 0",
    "Logging tdist: 5.912412 and ActiveGameGimmieDistance: 1.83",
    "Concede New Active Player",
    "Selecting shot for player: 1",
    "Logging tdist: 339.4383 and ActiveGameGimmieDistance: 1.83",
]


class AutoConcede(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.db_path, projector.DB_PATH = projector.DB_PATH, self.tmp / "t.sqlite"
        with contextlib.redirect_stdout(io.StringIO()):
            self.conn = projector.connect_db()
        self.cur = self.conn.cursor()
        self.state = projector.reconstruct_state_from_db(self.cur)
        self.state["round_id"] = 1

    def tearDown(self):
        self.conn.close()
        projector.DB_PATH = self.db_path
        shutil.rmtree(self.tmp, ignore_errors=True)

    def feed(self, lines):
        with contextlib.redirect_stdout(io.StringIO()):
            for i, line in enumerate(lines):
                projector.process_line(line, self.state, self.cur, self.conn,
                                       "2026-01-01T00:00:%02d+00:00" % i)

    def events(self):
        return self.cur.execute("SELECT hole, player, conceded, concede_score FROM hole_events").fetchall()

    def test_the_picked_up_hole_is_finished_at_gspros_score(self):
        self.feed(PICKED_UP)
        self.assertEqual([tuple(r) for r in self.events()], [(1, 0, 1, 6)])

    def test_a_concede_with_no_auto_concede_adds_nothing(self):
        self.feed([l for l in PICKED_UP if l != "Player Auto Concede"])
        self.assertEqual(self.events(), [])

    def test_an_auto_concede_does_not_carry_to_the_next_shot(self):
        self.feed(["Player Auto Concede", active(0, 1, 2), " * ------- Shot Fired! ------- *",
                   "Concede New Active Player"])
        self.assertEqual(self.events(), [])


if __name__ == "__main__":
    unittest.main()
