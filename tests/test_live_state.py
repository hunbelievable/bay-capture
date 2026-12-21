"""What GSPro shows now, as stored for readers of the database (mcp/live_state.py).

    python tests/test_live_state.py
"""
import json
import sqlite3
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "mcp"))
import live_state  # noqa: E402

T0 = datetime(2027, 1, 1, tzinfo=timezone.utc)


def iso(sec):
    return (T0 + timedelta(seconds=sec)).isoformat()


class LiveState(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.executescript(live_state.SCHEMA)
        self.conn.executescript(
            "CREATE TABLE hud_readings (frame_id INTEGER PRIMARY KEY, region TEXT, captured_at TEXT, status TEXT, "
            "up_deg REAL, right_deg REAL, wind_speed REAL, wind_unit TEXT, wind_dir_deg REAL);"
            "CREATE TABLE raw_events_beta (id INTEGER PRIMARY KEY, line TEXT, created_at TEXT);")
        self.cur = self.conn.cursor()
        self.n = 0

    def reading(self, region, t, status, up=None, right=None, speed=None, unit=None, d=None):
        self.n += 1
        self.cur.execute("INSERT INTO hud_readings VALUES (?,?,?,?,?,?,?,?,?)",
                         (self.n, region, iso(t), status, up, right, speed, unit, d))

    def stored(self, now=100):
        live_state.refresh(self.cur, self.conn, T0 + timedelta(seconds=now))
        return {k: json.loads(v) for k, v in self.cur.execute("SELECT key, value FROM live_state")}

    def test_nothing_captured_is_null_for_every_key(self):
        self.assertEqual(self.stored(), {"lie": None, "wind": None, "club": None, "menu": None})

    def test_a_still_value_has_no_expiry(self):
        self.reading("lie", 0, "ok", 2.4, -0.6)
        self.reading("wind", 1, "ok", speed=12, unit="MPH", d=90)
        got = self.stored()
        self.assertEqual(got["lie"], {"status": "ok", "values": {"up_deg": 2.4, "right_deg": -0.6},
                                      "value_at": iso(0), "expires_at": None, "read_at": iso(0),
                                      "source": "screen"})
        self.assertEqual(got["wind"]["values"], {"wind_speed": 12, "wind_unit": "MPH", "wind_dir_deg": 90})

    def test_a_carried_value_says_until_when(self):
        self.reading("lie", 0, "ok", 2.4, -0.6)
        self.reading("lie", 5, "moving")
        got = self.stored()["lie"]
        self.assertEqual((got["status"], got["value_at"], got["read_at"]), ("moving", iso(0), iso(5)))
        self.assertEqual(got["expires_at"], iso(live_state.HUD_RECOVER_MAX_AGE_S))

    def test_a_panel_that_is_gone_has_no_value(self):
        self.reading("lie", 0, "ok", 2.4, -0.6)
        self.reading("lie", 5, "no_panel")
        got = self.stored()["lie"]
        self.assertEqual((got["status"], got["values"], got["expires_at"]), ("no_panel", None, None))

    def test_the_latest_club_with_gspros_name_for_it(self):
        self.cur.execute("CREATE TABLE wire_player_info (id INTEGER PRIMARY KEY, club TEXT, created_at TEXT)")
        self.cur.executemany("INSERT INTO wire_player_info (club, created_at) VALUES (?,?)",
                             [("DR", iso(1)), ("I7", iso(2))])
        self.assertEqual(self.stored()["club"], {"code": "I7", "name": "7 Iron", "set_at": iso(2)})
        self.assertEqual(live_state.club_display("LW"), "L Wedge")
        self.assertEqual(live_state.club_display("ZZ"), "ZZ")

    def test_a_relief_menu_appears_when_the_log_goes_quiet_and_goes_with_the_pick(self):
        add = lambda t, line: self.cur.execute("INSERT INTO raw_events_beta (line, created_at) VALUES (?,?)",
                                               (line, iso(t)))
        add(0, "Shot Fired!")
        add(1, "ActivePlayer: 0 strokes: 1")
        self.assertIsNone(self.stored(now=3)["menu"])
        got = self.stored(now=20)["menu"]
        self.assertEqual((got["kind"], got["since"]), ("hazard", iso(1)))
        add(25, "Selecting shot for player: 0")
        self.assertIsNone(self.stored(now=26)["menu"])

    def test_only_a_change_is_written(self):
        self.reading("lie", 0, "ok", 2.4, -0.6)
        self.assertTrue(live_state.refresh(self.cur, self.conn, T0))
        self.assertFalse(live_state.refresh(self.cur, self.conn, T0 + timedelta(seconds=1)))
        self.reading("lie", 2, "moving")
        self.assertTrue(live_state.refresh(self.cur, self.conn, T0 + timedelta(seconds=3)))


if __name__ == "__main__":
    unittest.main()
