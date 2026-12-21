"""The Streamer API source: recordings load once, and its habits are dealt with in the projection.

The messages are made up, shaped like 4.2.2's, with 4.2.4's wind. Needs no GSPro.
"""
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "mcp")]
import streamer_collector  # noqa: E402
import streamer_project  # noqa: E402

T0 = 1_000_000_000_000


def msg(event, second, stroke=1, **fields):
    return {"event": event, "player_number": 1, "player": "Alex", "hole": 1, "stroke": stroke,
            "ts": T0 + int(second * 1000), **fields}


ROUND = [
    {"event": "course_start", "course": "Test Links", "stimp": 11, "ts": T0},
    msg("player_up", 1, surface="tee", distance_m=350.0, wind_mph=4.0, wind_azimuth=105),
    msg("lie", 1, lie_angle=0.0, lie_roll=0.0),
    msg("lie", 2, lie_angle=2.5, lie_roll=-1.0),                      # repeats: the last counts
    msg("shot_sent", 10, putt=False),
    msg("ball_landed", 16),
    msg("spin_back", 17),
    msg("shot_complete", 19, stop="rest", surface="water"),
    msg("penalty", 20, state="hazard"),
    msg("penalty", 30, stroke=3, state="clear"),
    msg("player_up", 30, stroke=3, surface="rough", distance_m=100.0),
    msg("shot_sent", 40, stroke=3, putt=False),
    msg("shot_complete", 50, stroke=3, stop="rest", surface="green"),
    msg("player_up", 51, stroke=5, surface="green", distance_m=0.0),   # auto putt: not a turn
    msg("hole_out", 52, stroke=5, score=5, par=4, to_par=1, result="bogey"),
    msg("player_up", 53, stroke=6, surface="green", distance_m=4.7),   # after the hole: not a turn
    {"event": "course_start", "course": "Test Links", "stimp": 11, "ts": T0},   # replayed on reconnect
]


class Streamer(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.conn = streamer_collector.connect_db(Path(self.tmp.name) / "t.sqlite")
        self.addCleanup(self.conn.close)
        streamer_project.ensure_schema(self.conn)
        self.recording = Path(self.tmp.name) / "r.jsonl"
        lines = [{"rx": T0 + i, "conn": "open"} for i in range(1)]
        lines += [{"rx": m["ts"] if i < len(ROUND) - 1 else T0 + 60_000, "msg": m} for i, m in enumerate(ROUND)]
        self.recording.write_text("".join(json.dumps(x) + "\n" for x in lines), encoding="utf-8")

    def project(self):
        while streamer_project.process(self.conn.cursor(), self.conn, batch=3):   # small: state is in the tables
            pass

    def rows(self, sql):
        return self.conn.execute(sql).fetchall()

    def test_importing_twice_adds_nothing(self):
        first = streamer_collector.import_recordings(self.conn, [self.recording])
        self.assertGreater(first, 0)
        self.assertEqual(streamer_collector.import_recordings(self.conn, [self.recording]), 0)

    def test_a_hole_becomes_its_turns_shots_penalty_and_score(self):
        streamer_collector.import_recordings(self.conn, [self.recording])
        self.project()
        self.assertEqual(self.rows("SELECT stroke, surface FROM streamer_turns ORDER BY at"),
                         [(1, "tee"), (3, "rough")])
        self.assertEqual(self.rows("SELECT stroke, start_surface, lie_angle, end_surface, spin_back, "
                                   "landed_at IS NOT NULL FROM streamer_shots ORDER BY sent_at"),
                         [(1, "tee", 2.5, "water", 1, 1), (3, "rough", None, "green", 0, 0)])
        self.assertEqual(self.rows("SELECT kind, stroke, cleared_stroke FROM streamer_penalties"),
                         [("hazard", 1, 3)])
        self.assertEqual(self.rows("SELECT strokes, par, result FROM streamer_holes"), [(5, 4, "bogey")])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM streamer_courses"), [(1,)])

    def test_a_shot_keeps_the_wind_of_its_turn_and_none_without(self):
        streamer_collector.import_recordings(self.conn, [self.recording])
        self.project()
        self.assertEqual(self.rows("SELECT wind_mph, wind_azimuth FROM streamer_shots ORDER BY sent_at"),
                         [(4.0, 105.0), (None, None)])

    def test_tables_from_before_wind_are_made_again(self):
        streamer_collector.import_recordings(self.conn, [self.recording])
        for table in streamer_project.TABLES:
            self.conn.execute("DROP TABLE %s" % table)
        self.conn.execute("CREATE TABLE streamer_turns (raw_id INTEGER PRIMARY KEY)")
        for table in streamer_project.TABLES[1:-1]:
            self.conn.execute("CREATE TABLE %s (raw_id INTEGER PRIMARY KEY)" % table)
        self.conn.execute("CREATE TABLE streamer_cursor (id INTEGER PRIMARY KEY, last_id INTEGER)")
        self.conn.execute("INSERT INTO streamer_cursor VALUES (1, 999999)")
        streamer_project.ensure_schema(self.conn)
        self.project()
        self.assertEqual(self.rows("SELECT COUNT(*) FROM streamer_shots"), [(2,)])

    def test_a_rebuild_gives_the_same_rows(self):
        streamer_collector.import_recordings(self.conn, [self.recording])
        self.project()
        before = self.rows("SELECT * FROM streamer_shots ORDER BY raw_id")
        streamer_project.clear(self.conn)
        self.project()
        self.assertEqual(self.rows("SELECT * FROM streamer_shots ORDER BY raw_id"), before)

    def test_without_the_collector_there_is_nothing_to_do(self):
        conn = sqlite3.connect(":memory:")
        streamer_project.ensure_schema(conn)
        self.assertFalse(streamer_project.process(conn.cursor(), conn))
        conn.close()


if __name__ == "__main__":
    unittest.main()
