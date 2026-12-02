"""The lie / wind lookup behind shot_conditions and /api/live `hud`.

    python -m unittest discover -s tests -t .
"""
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "mcp"))
import hud_lookup  # noqa: E402
import projector  # noqa: E402

T0 = 1_800_000_000.0


def iso(sec):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(T0 + sec, timezone.utc).isoformat()


class Lookup(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.execute(
            "CREATE TABLE hud_readings (frame_id INTEGER PRIMARY KEY, region TEXT, captured_at TEXT, "
            "status TEXT, up_deg REAL, right_deg REAL, wind_speed REAL, wind_unit TEXT, wind_dir_deg REAL)")
        self.n = 0

    def add(self, region, t, status, up=None, right=None, speed=None, unit=None, d=None):
        self.n += 1
        self.conn.execute("INSERT INTO hud_readings VALUES (?,?,?,?,?,?,?,?,?)",
                          (self.n, region, iso(t), status, up, right, speed, unit, d))

    def at(self, region, t):
        return hud_lookup.hud_value_at(self.conn.cursor(), region, iso(t))

    def test_ok_is_used_as_is(self):
        self.add("lie", 0, "ok", 2.4, -0.6)
        fid, status, age, v = self.at("lie", 10)
        self.assertEqual((status, age, v["up_deg"], v["right_deg"]), ("ok", 10.0, 2.4, -0.6))

    def test_moving_after_ok_recovers_the_ok_value(self):
        self.add("lie", 0, "ok", 2.4, -0.6)
        self.add("lie", 5, "moving")
        self.add("lie", 6, "fading")
        fid, status, age, v = self.at("lie", 20)
        self.assertEqual((fid, status, age, v["up_deg"]), (1, "fading", 20.0, 2.4))

    def test_blank_between_blocks_recovery(self):
        self.add("lie", 0, "ok", 2.4, -0.6)
        self.add("lie", 3, "blank")
        self.add("lie", 5, "moving")
        _, status, age, v = self.at("lie", 20)
        self.assertEqual((status, age, v), ("moving", None, {}))

    def test_too_old_is_not_recovered(self):
        self.add("wind", 0, "ok", speed=4.0, unit="mph", d=90.0)
        self.add("wind", 10, "moving")
        _, status, age, v = self.at("wind", hud_lookup.HUD_RECOVER_MAX_AGE_S + 60)
        self.assertEqual((status, v), ("moving", {}))

    def test_nothing_before_the_strike(self):
        self.add("lie", 50, "ok", 1.0, 1.0)
        self.assertEqual(self.at("lie", 10), (None, None, None, {}))

    def test_regions_are_independent(self):
        self.add("lie", 0, "ok", 1.0, 2.0)
        self.add("wind", 0, "moving")
        self.assertEqual(self.at("wind", 5)[3], {})
        self.assertEqual(self.at("lie", 5)[3]["up_deg"], 1.0)

    def test_hud_now_shape(self):
        self.add("lie", 0, "ok", 1.0, 2.0)
        self.add("wind", 0, "ok", speed=3.0, unit="mph", d=270.0)
        h = hud_lookup.hud_now(self.conn.cursor(), iso(2))
        self.assertEqual(h["lie"], {"up_deg": 1.0, "right_deg": 2.0, "status": "ok", "age_s": 2.0})
        self.assertEqual(h["wind"], {"speed": 3.0, "unit": "mph", "dir_deg": 270.0, "status": "ok", "age_s": 2.0})


class Attach(unittest.TestCase):
    """attach_shot_conditions writes the recovered value, its status and its age."""

    def test_attach(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        projector.DB_PATH = str(Path(tmp) / "t.sqlite")
        conn = projector.connect_db()
        self.addCleanup(conn.close)
        cur = conn.cursor()
        cur.execute("INSERT INTO raw_hud_frames (region, captured_epoch, created_at, screen_w, screen_h, sha1, png) "
                    "VALUES ('lie', 0, ?, 3840, 2160, NULL, NULL)", (iso(-100),))
        rows = [("lie", 0, "ok", 2.4, -0.6), ("lie", 5, "moving", None, None)]
        for i, (region, t, status, up, right) in enumerate(rows, 1):
            cur.execute("INSERT INTO hud_readings (frame_id, region, captured_at, status, up_deg, right_deg) "
                        "VALUES (?,?,?,?,?,?)", (i, region, iso(t), status, up, right))
        cur.execute("INSERT INTO projection_cursor_hud (id, last_hud_frame_id) VALUES (1, 99)")
        cur.execute("INSERT INTO shots (id, fired_at) VALUES (1, ?)", (iso(10),))
        conn.commit()
        self.assertEqual(projector.attach_shot_conditions(cur, conn), 1)
        r = cur.execute("SELECT * FROM shot_conditions WHERE shot_id = 1").fetchone()
        d = dict(zip([c[0] for c in cur.description], r))
        self.assertEqual((d["lie_status"], d["up_deg"], d["right_deg"], d["lie_age_s"]), ("moving", 2.4, -0.6, 10.0))
        self.assertIsNone(d["wind_status"])


class StillBox(unittest.TestCase):
    """A strip is still when its still_box holds still, whatever the corner does."""

    def test_corner_ignored(self):
        import hud_collector
        w, h = 20, 10
        base = bytearray(b"" * (w * h * 3))
        strip = hud_collector.Strip("wind", {"left": 0, "top": 0, "width": w, "height": h, "still_box": [0, 0, 16, 8]})
        plain = hud_collector.Strip("wind", {"left": 0, "top": 0, "width": w, "height": h})
        moved = bytearray(base)
        moved[(9 * w + 19) * 3] = 0xFF   # the bottom-right pixel
        self.assertEqual(strip.fingerprint(bytes(base), (w, h)), strip.fingerprint(bytes(moved), (w, h)))
        self.assertNotEqual(plain.fingerprint(bytes(base), (w, h)), plain.fingerprint(bytes(moved), (w, h)))
        moved[(2 * w + 3) * 3] = 0xFF    # inside the box
        self.assertNotEqual(strip.fingerprint(bytes(base), (w, h)), strip.fingerprint(bytes(moved), (w, h)))


if __name__ == "__main__":
    unittest.main()
