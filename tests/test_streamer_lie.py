"""The lie slope apps read comes from the Streamer where it has it, and from the screen elsewhere.

    python tests/test_streamer_lie.py
"""
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "mcp")]
import hud_lookup  # noqa: E402
import projector  # noqa: E402
import streamer_collector  # noqa: E402
import streamer_project  # noqa: E402

T0 = 1_800_000_000.0


def iso(sec):
    return datetime.fromtimestamp(T0 + sec, timezone.utc).isoformat()


class Lie(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        projector.DB_PATH = str(Path(tmp) / "t.sqlite")
        self.conn = projector.connect_db()
        self.addCleanup(self.conn.close)
        self.conn.executescript(streamer_collector.SCHEMA)
        streamer_project.ensure_schema(self.conn)
        self.cur = self.conn.cursor()
        streamer_project._no_feed.clear()

    def frame(self, t):
        self.cur.execute("INSERT INTO raw_hud_frames (region, captured_epoch, created_at, screen_w, screen_h, sha1, png) "
                         "VALUES ('lie', 0, ?, 3840, 2160, NULL, NULL)", (iso(t),))

    def shot(self, sid, fired=None, stored=None, hole=1, player=0):
        self.cur.execute("INSERT INTO shots (id, round_id, player, hole, fired_at, created_at) VALUES (?,1,?,?,?,?)",
                         (sid, player, hole, None if fired is None else iso(fired),
                          iso(stored if stored is not None else fired + 8)))

    def feed_shot(self, raw, sent, angle=2.5, roll=-1.0, hole=1, seat=1, complete=None):
        self.cur.execute("INSERT INTO streamer_shots (raw_id, sent_at, complete_at, player, seat, hole, putt, "
                         "lie_angle, lie_roll) VALUES (?,?,?,'Alex',?,?,0,?,?)",
                         (raw, T0 + sent, None if complete is None else T0 + complete, seat, hole, angle, roll))

    def conditions(self, sid):
        return hud_lookup.shot_conditions(self.cur, [sid]).get(sid)

    def test_the_feed_replaces_the_screen_reading_and_keeps_its_frame(self):
        self.frame(-100)
        self.shot(1, fired=10)
        self.cur.execute("INSERT INTO shot_conditions (shot_id, lie_frame_id, lie_status, up_deg, right_deg, "
                         "lie_source) VALUES (1, 7, 'ok', 9.0, 9.0, 'screen')")
        self.feed_shot(1, 10.1)
        self.assertEqual(streamer_project.attach_lie(self.cur, self.conn), 1)
        self.assertEqual(self.conditions(1)["lie"],
                         {"up_deg": 2.5, "right_deg": -1.0, "status": "ok", "age_s": None, "source": "streamer"})
        self.assertEqual(self.cur.execute("SELECT lie_frame_id FROM shot_conditions").fetchone()[0], 7)
        self.assertEqual(streamer_project.attach_lie(self.cur, self.conn), 0)

    def test_a_shot_the_screen_still_has_to_cover_is_left_for_it(self):
        self.frame(-100)
        self.shot(1, fired=10)
        self.feed_shot(1, 10.1)
        self.assertEqual(streamer_project.attach_lie(self.cur, self.conn), 0)
        self.assertIsNone(self.conditions(1))

    def test_with_no_screen_capture_the_feed_makes_the_row(self):
        self.shot(1, fired=10)
        self.shot(2, stored=108)                    # a mouse shot: no strike time
        self.feed_shot(1, 10.1)
        self.feed_shot(2, 100, angle=1.0, roll=0.5, complete=108)
        self.assertEqual(streamer_project.attach_lie(self.cur, self.conn), 2)
        self.assertEqual(self.conditions(2)["lie"]["up_deg"], 1.0)
        self.assertIsNone(self.conditions(2)["wind"]["status"])

    def test_another_players_or_a_distant_shot_is_not_taken(self):
        self.shot(1, fired=10, player=1)            # the feed's is seat 1, player 0
        self.shot(2, fired=40)
        self.feed_shot(1, 10.1)
        self.assertEqual(streamer_project.attach_lie(self.cur, self.conn), 0)

    def turn(self, raw, at, angle=2.5):
        self.cur.execute("INSERT INTO streamer_turns (raw_id, at, lie_angle, lie_roll) VALUES (?,?,?,?)",
                         (raw, T0 + at, angle, -1.0 if angle is not None else None))

    def current(self, now):
        return streamer_project.current_lie(self.cur, T0 + now, 300)

    def test_current_lie_while_the_turn_is_fresh_and_the_connection_whole(self):
        self.turn(1, 0)
        self.assertEqual(self.current(60), (T0, 2.5, -1.0))
        self.assertIsNone(self.current(301))
        self.cur.execute("INSERT INTO raw_streamer_events (id, kind, received_at) VALUES (2, 'closed', ?)", (iso(5),))
        self.assertIsNone(self.current(60))

    def test_a_new_turn_without_a_slope_yet_is_the_screens(self):
        self.turn(1, 0)
        self.turn(2, 30, angle=None)
        self.assertIsNone(self.current(31))


if __name__ == "__main__":
    unittest.main()
