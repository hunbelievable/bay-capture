"""relief_menu.stalled_menu: GSPro 4.1.9's relief menu, inferred from a quiet log.

    python -m unittest tests.test_relief_menu
"""
import sqlite3
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import relief_menu  # noqa: E402

T0 = datetime(2026, 11, 17, 22, 59, 0, tzinfo=timezone.utc)

# The OB of 2026-11-17 (hole 17): shot, ball at rest, then nothing until a pick 36 s later.
OB = [("Shot Fired! ", 4.4), ("LaunchExt Vars: sp 85.36", 4.4), ("magnitude: 9.57", 6.2),
      ("ActivePlayer: 0  currentHole: 17  strokes: 1  Previous Score: 0", 8.2),
      ("ActivePlayer: 0  currentHole: 17  strokes: 1  Previous Score: 1", 8.4),
      ("SCM_ShotWPPos0: (1366.88, 15.35, 882.06)", 8.4)]


def cur(lines, table="raw_events_beta"):
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.execute(f"create table {table}(id integer primary key, created_at text, line text)")
    c.execute("create table raw_events(id integer primary key, created_at text, line text)") if table != "raw_events" else None
    for i, (line, sec) in enumerate(lines, 1):
        c.execute(f"insert into {table} values(?,?,?)", (i, (T0 + timedelta(seconds=sec)).isoformat(), line))
    return c.cursor()


class StalledMenu(unittest.TestCase):
    def test_up_once_the_log_has_been_quiet_long_enough(self):
        m = relief_menu.stalled_menu(cur(OB), now=T0 + timedelta(seconds=20))
        self.assertEqual(m, {"id": -4, "kind": "hazard"})          # keyed on the first ActivePlayer row

    def test_not_up_while_a_normal_pick_is_still_expected(self):
        self.assertIsNone(relief_menu.stalled_menu(cur(OB), now=T0 + timedelta(seconds=12)))   # 3.8 s

    def test_closed_by_the_pick(self):
        lines = OB + [("Selecting shot for player: 0", 44.9)]
        self.assertIsNone(relief_menu.stalled_menu(cur(lines), now=T0 + timedelta(seconds=60)))

    def test_a_hole_out_is_not_a_menu(self):
        lines = OB[:5] + [("Hole out !!!", 8.5)]
        self.assertIsNone(relief_menu.stalled_menu(cur(lines), now=T0 + timedelta(seconds=40)))

    def test_a_new_shot_closes_it(self):
        lines = OB + [("Shot Fired! ", 50.0), ("LaunchExt Vars: sp 80", 50.0)]
        self.assertIsNone(relief_menu.stalled_menu(cur(lines), now=T0 + timedelta(seconds=70)))

    def test_no_shot_no_menu(self):
        self.assertIsNone(relief_menu.stalled_menu(cur([("Loading Course file x", 1.0)]), now=T0 + timedelta(seconds=99)))

    def test_missing_tables_are_not_an_error(self):
        c = sqlite3.connect(":memory:")
        c.row_factory = sqlite3.Row
        self.assertIsNone(relief_menu.stalled_menu(c.cursor()))


if __name__ == "__main__":
    unittest.main()
