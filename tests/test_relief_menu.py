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


def with_stream(c, *messages):
    """`messages`: (event, second, extra) or "open"/"closed" rows, in arrival order."""
    import json
    c.execute("create table raw_streamer_events(id integer primary key, kind text, payload text)")
    for m in messages:
        if isinstance(m, str):
            c.execute("insert into raw_streamer_events(kind, payload) values(?, NULL)", (m,))
            continue
        event, sec, extra = m
        ts = int((T0 + timedelta(seconds=sec)).timestamp() * 1000)
        c.execute("insert into raw_streamer_events(kind, payload) values('msg', ?)",
                  (json.dumps({"event": event, "player": "Jack", "hole": 17, "stroke": 1, "ts": ts, **extra}),))
    return c


class FromTheStream(unittest.TestCase):
    """4.2.2 and later: GSPro's stream says whether a menu is open; the quiet log is the fallback."""

    def test_an_open_penalty_is_the_menu_at_once(self):
        c = with_stream(cur(OB), ("shot_sent", 4.5, {}), ("penalty", 9.0, {"state": "ob"}))
        m = relief_menu.stalled_menu(c, now=T0 + timedelta(seconds=9.5))
        self.assertEqual(m, {"id": -4, "kind": "hazard", "penalty": "ob", "from": "stream"})

    def test_a_heard_strike_with_no_penalty_is_no_menu_however_quiet_the_log(self):
        c = with_stream(cur(OB), ("shot_sent", 4.5, {}))
        self.assertIsNone(relief_menu.stalled_menu(c, now=T0 + timedelta(seconds=20)))

    def test_the_quiet_rule_returns_when_the_stream_is_quiet_too(self):
        c = with_stream(cur(OB), ("shot_sent", 4.5, {}))
        self.assertEqual(relief_menu.stalled_menu(c, now=T0 + timedelta(seconds=8.2 + relief_menu.FEED_GAP_S + 1)),
                         {"id": -4, "kind": "hazard"})

    def test_a_cleared_penalty_is_no_menu(self):
        c = with_stream(cur(OB), ("shot_sent", 4.5, {}), ("penalty", 9.0, {"state": "ob"}),
                        ("penalty", 30.0, {"state": "clear", "stroke": 3}))
        self.assertIsNone(relief_menu.stalled_menu(c, now=T0 + timedelta(seconds=31)))

    def test_a_stream_that_missed_the_strike_or_reconnected_leaves_the_quiet_rule(self):
        for msgs in ((("shot_sent", -10.0, {}),), (("shot_sent", 4.5, {}), "closed")):
            c = with_stream(cur(OB), *msgs)
            self.assertIsNone(relief_menu.stalled_menu(c, now=T0 + timedelta(seconds=12)))
            self.assertEqual(relief_menu.stalled_menu(c, now=T0 + timedelta(seconds=20)), {"id": -4, "kind": "hazard"})


if __name__ == "__main__":
    unittest.main()
