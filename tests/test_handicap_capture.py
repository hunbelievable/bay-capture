"""GSPro's handicap strokes, as the projector captures them:

* the log's `HCP: N stroke(s) adjusted` line, which names no player or hole (it belongs to the
  ActivePlayer line just before it);
* each saved profile's name and handicap from Settings.vgs, and nothing else of the profile.

    python tests/test_handicap_capture.py
"""
import base64
import gzip
import json
import sqlite3
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "mcp"))
import gspro_nrbf  # noqa: E402
import projector  # noqa: E402


def _state(round_id=7):
    return {"round_id": round_id}


def _db():
    conn = sqlite3.connect(":memory:")
    conn.executescript(projector.STRUCTURED_SCHEMA)
    return conn


class HoleStrokesLine(unittest.TestCase):
    def feed(self, lines, round_id=7):
        conn = _db()
        cur, st = conn.cursor(), _state(round_id)
        for i, ln in enumerate(lines):
            projector.track_pops(ln, st, cur, conn, f"2026-12-03T10:00:0{i}+00:00")
        return cur.execute("SELECT round_id, hole, player, pops FROM hole_pops ORDER BY id").fetchall()

    def test_player_and_hole_come_from_the_active_player_line(self):
        rows = self.feed(["ActivePlayer: 2  currentHole: 4  strokes: 1  Previous Score: 4",
                          "HCP: 1 stroke adjusted"])
        self.assertEqual(rows, [(7, 5, 2, 1)])           # the hole is 1-based, GSPro's line is 0-based

    def test_plural_zero_and_negative(self):
        rows = self.feed(["ActivePlayer: 3  currentHole: 0  strokes: 1  Previous Score: 8",
                          "HCP: 2 strokes adjusted",
                          "ActivePlayer: 1  currentHole: 0  strokes: 1  Previous Score: 3",
                          "HCP: 0 stroke adjusted",
                          "ActivePlayer: 0  currentHole: 7  strokes: 1  Previous Score: 4",
                          "HCP: -1 stroke adjusted"])
        self.assertEqual(rows, [(7, 1, 3, 2), (7, 1, 1, 0), (7, 8, 0, -1)])

    def test_nothing_without_a_round_or_an_active_player_line(self):
        self.assertEqual(self.feed(["HCP: 1 stroke adjusted"]), [])
        self.assertEqual(self.feed(["ActivePlayer: 1  currentHole: 0  strokes: 1  Previous Score: 3",
                                    "HCP: 1 stroke adjusted"], round_id=None), [])

    def test_other_lines_are_not_a_handicap_line(self):
        self.assertEqual(self.feed(["ActivePlayer: 1  currentHole: 0  strokes: 1  Previous Score: 3",
                                    "Placement HCP: 1 stroke adjusted", "HCP total: 3"]), [])


class ProfileHandicaps(unittest.TestCase):
    def snapshot(self):
        rows = [json.loads(ln) for ln in gzip.open(ROOT / "tests/fixtures/handicap_pops/round_files.jsonl.gz", "rt")
                if ln.strip()]
        return base64.b64decode(next(r["b64"] for r in rows if r["name"] == "Settings.vgs"))

    def test_only_name_handicap_and_flags_are_returned(self):
        profiles = gspro_nrbf.read_player_handicaps(self.snapshot())
        self.assertTrue(profiles)
        for p in profiles:
            self.assertEqual(set(p), {"name", "hcp", "use_gsphc", "use_cloud"})
        # the fixture's three distinctly-named scrubbed profiles keep GSPro's own numbers: 3, 0 and -25
        self.assertTrue({3, -25} <= {p["hcp"] for p in profiles})

    def test_game_settings_still_read(self):
        self.assertIn("RotationStyle", gspro_nrbf.read_game_settings(self.snapshot()))


if __name__ == "__main__":
    unittest.main()
