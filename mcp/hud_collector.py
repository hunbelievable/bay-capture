"""Captures strips of GSPro's screen that no log, file or wire carries -- the
ball-lie slope (UP/RIGHT) and the wind banner -- into raw_hud_frames.

Raw capture only, no meaning: each region of [hud.regions."WxH"] (one set per
GSPro screen size; this sim plays at 2880x2160 and records at 3840x2160) is
grabbed `hud.fps` times a second and stored as a lossless PNG whenever it shows
something new *and has held still for one grab*. projector.py reads them
(mcp/hud_read.py) into hud_readings and shot_conditions.

GSPro is found by its window (mcp/gspro_window.py), never by monitor size: two
monitors can share a size, and GSPro changes size between sessions. A size with
no regions in config is waited out, not guessed at.

Why "held still": a HUD value sits unchanged for seconds, while anything behind
a hidden panel (the 3D scene, a flyover) changes every frame. Storing every
changed grab would fill the database with scenery; storing only still ones keeps
every value GSPro showed and almost nothing else. When a strip starts changing,
one row with png and sha1 NULL marks it: "not still from here on". That is what
lets the projection tell "the panel showed 0.0 / 0.0 when the shot was fired"
from "the last still picture was of 0.0 / 0.0, a minute ago". A strip that
settles again on a picture already stored gets a row with that sha1 and no png:
the time is kept, the picture is not stored twice (a wind banner flickering
back to the same 30 MPH stored ~600 copies in 45 minutes, 2026-11-09).

Each row keeps captured_epoch (time.time() at the grab, for lining up with
video like club_readings.captured_epoch) and created_at (UTC ISO, the same clock
as every other raw table).

Usage:
  python mcp/hud_collector.py
  python mcp/hud_collector.py --once            # read each region once, store nothing
  python mcp/hud_collector.py --snapshot LABEL  # save GSPro's whole screen to
        local/hud_snapshots/<WxH>/<time>_<LABEL>.png, for measuring regions and
        learning templates (a controller runs this after setting up each scene).
        Prints one JSON line; exit 2 when GSPro's window is not found.
"""
import argparse
import hashlib
import io
import json
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

try:
    import mss
except ImportError:
    sys.exit("mss not installed -- run: pip install mss")
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # project root, for sim_config
sys.path.insert(0, str(Path(__file__).resolve().parent))
import sim_config  # noqa: E402
import gspro_window  # noqa: E402

DB_PATH = sim_config.path("paths.db")
REGIONS = {size: {k: dict(v) for k, v in regs.items() if v}
           for size, regs in sim_config.get("hud.regions", {}).items()}
FPS = float(sim_config.get("hud.fps", 4))
SNAPSHOT_DIR = sim_config.ROOT / "local" / "hud_snapshots"
CHECK_WINDOW_S = 3.0  # how often to re-find GSPro's window while capturing

SCHEMA = """
CREATE TABLE IF NOT EXISTS raw_hud_frames (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    region TEXT NOT NULL,          -- [hud.regions] key: lie, wind, ...
    captured_epoch REAL NOT NULL,  -- time.time() at the grab
    created_at TEXT NOT NULL,      -- UTC ISO, same clock as raw_events
    screen_w INTEGER, screen_h INTEGER,           -- GSPro's client area size
    x INTEGER, y INTEGER, w INTEGER, h INTEGER,   -- the strip, in its pixels
    sha1 TEXT,                     -- of the RGB pixels (of the region's still_box, if it has one)
    png BLOB                       -- lossless strip, or NULL: with sha1 NULL, the
                                   -- strip started changing; with sha1 set, it
                                   -- settled on a picture already stored (that sha1)
);
CREATE INDEX IF NOT EXISTS raw_hud_frames_sha1 ON raw_hud_frames (sha1);
"""
# png is the last column on purpose: an aggregate over a column after a blob
# reads every blob (raw_round_files, 2026-10-27). Query this table by id.


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def connect_db(path=DB_PATH):
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=30000;")
    conn.executescript(SCHEMA)
    conn.commit()
    return conn


def same_place(a, b):
    return a and b and all(a[k] == b[k] for k in ("left", "top", "width", "height", "pid"))


class Strip:
    """One region's still/moving state."""

    def __init__(self, name, reg):
        self.name, self.reg = name, reg
        self.still = reg.get("still_box")  # [x, y, w, h] inside the strip that decides "still"
        self.prev = None        # hash of the previous grab
        self.stored = None      # hash last stored while still; None = moving
        self.moving_marked = True  # no marker at start: nothing stored yet
        self.saved = {}         # sha1 -> True for pictures stored (png) this run

    def fingerprint(self, rgb, size):
        """Hash of what decides stillness: the whole strip, or only still_box. The wind
        panel's rounded corner shows the scenery behind it, which never holds still, so
        the strip as a whole almost never did."""
        if not self.still:
            return hashlib.sha1(rgb).hexdigest()
        x, y, w, h = self.still
        stride = size[0] * 3
        return hashlib.sha1(b"".join(
            rgb[r * stride + x * 3: r * stride + (x + w) * 3] for r in range(y, min(y + h, size[1])))).hexdigest()

    def step(self, rgb, size, win, cur):
        h = self.fingerprint(rgb, size)
        wrote = False
        if h == self.prev:
            if self.stored != h:
                if h in self.saved:
                    self._insert(cur, win, h, None)   # seen before: time only
                else:
                    buf = io.BytesIO()
                    Image.frombytes("RGB", size, rgb).save(buf, "PNG", optimize=True)
                    self._insert(cur, win, h, buf.getvalue())
                    if len(self.saved) > 4096:
                        self.saved.clear()
                    self.saved[h] = True
                self.stored, self.moving_marked, wrote = h, False, True
        elif self.prev is not None:
            if not self.moving_marked:
                self._insert(cur, win, None, None)
                wrote = True
            self.stored, self.moving_marked = None, True
        self.prev = h
        return wrote

    def _insert(self, cur, win, sha1, png):
        r = self.reg
        cur.execute(
            "INSERT INTO raw_hud_frames (region, captured_epoch, created_at, screen_w, screen_h, "
            "x, y, w, h, sha1, png) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (self.name, time.time(), now_iso(), win["width"], win["height"],
             r["left"], r["top"], r["width"], r["height"], sha1, png))


def box(win, r):
    return {"left": win["left"] + r["left"], "top": win["top"] + r["top"],
            "width": r["width"], "height": r["height"]}


def run(conn):
    if not REGIONS:
        sys.exit("[hud_collector] no [hud.regions] in config -- nothing to capture")
    gspro_window.dpi_aware()
    cur = conn.cursor()
    interval = 1.0 / FPS
    print(f"[hud_collector] regions for {', '.join(REGIONS)} at {FPS:g} fps -> {DB_PATH}")
    said = None
    while True:
        win = gspro_window.find()
        key = win and gspro_window.size_key(win["width"], win["height"])
        if not win or key not in REGIONS:
            # The session starts before GSPro, and GSPro changes size between
            # sessions; wait rather than exit, and say why once.
            msg = ("waiting for GSPro's window" if not win else
                   f"GSPro is {key} ({gspro_window.profile_name(win['width'], win['height'])}): "
                   f"no [hud.regions.\"{key}\"] in config -- not capturing")
            if msg != said:
                print(f"[hud_collector] {msg}")
                said = msg
            time.sleep(5)
            continue
        said = None
        print(f"[hud_collector] GSPro {key} at ({win['left']},{win['top']}): {win['exe']} "
              f"pid {win['pid']}" + (f" -- {win['others']} other GSPro window(s) open" if win["others"] else ""))
        strips = [Strip(k, v) for k, v in REGIONS[key].items()]
        next_check = time.monotonic() + CHECK_WINDOW_S
        try:
            with mss.MSS() as sct:
                while True:
                    t0 = time.perf_counter()
                    wrote = False
                    for s in strips:
                        raw = sct.grab(box(win, s.reg))
                        wrote |= s.step(raw.rgb, raw.size, win, cur)
                    if wrote:
                        conn.commit()
                    if time.monotonic() >= next_check:
                        next_check = time.monotonic() + CHECK_WINDOW_S
                        if not same_place(gspro_window.find(), win):
                            print("[hud_collector] GSPro's window moved, resized or closed")
                            break
                    wait = interval - (time.perf_counter() - t0)
                    if wait > 0:
                        time.sleep(wait)
        except mss.exception.ScreenShotError as e:
            # A grab can fail for a moment (a display or desktop switch).
            print(f"[hud_collector] grab failed ({e}) -- retrying in 2 s")
            time.sleep(2)
        except sqlite3.OperationalError as e:
            print(f"[hud_collector] {e} -- retrying in 2 s")
            conn.rollback()
            time.sleep(2)


def read_regions(win, sct):
    """{region: reading} for the regions configured at GSPro's current size."""
    import hud_read
    key = gspro_window.size_key(win["width"], win["height"])
    tpl = hud_read.load_templates(win["width"], win["height"])
    out = {}
    for k, r in REGIONS.get(key, {}).items():
        raw = sct.grab(box(win, r))
        buf = io.BytesIO()
        Image.frombytes("RGB", raw.size, raw.rgb).save(buf, "PNG")
        out[k] = hud_read.read_frame(k, buf.getvalue(), tpl)
    return out


def once():
    win = gspro_window.find()
    if not win:
        sys.exit("GSPro's window not found")
    with mss.MSS() as sct:
        key = gspro_window.size_key(win["width"], win["height"])
        print(f"GSPro {key} ({gspro_window.profile_name(win['width'], win['height'])})")
        if key not in REGIONS:
            print(f"no [hud.regions.\"{key}\"] in config")
        for k, r in read_regions(win, sct).items():
            print(k, r)


def snapshot(label):
    win = gspro_window.find()
    if not win:
        print(json.dumps({"ok": False, "error": "GSPro's window not found"}))
        sys.exit(2)
    key = gspro_window.size_key(win["width"], win["height"])
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", label).strip("_") or "snapshot"
    out = SNAPSHOT_DIR / key / f"{datetime.now().strftime('%Y%m%d-%H%M%S')}_{safe}.png"
    out.parent.mkdir(parents=True, exist_ok=True)
    with mss.MSS() as sct:
        raw = sct.grab(box(win, {"left": 0, "top": 0, "width": win["width"], "height": win["height"]}))
        Image.frombytes("RGB", raw.size, raw.rgb).save(out, "PNG")
        try:
            readings = read_regions(win, sct)
        except Exception as e:  # a snapshot must not fail on the reader
            readings = {"error": str(e)}
    print(json.dumps({"ok": True, "path": str(out), "size": key,
                      "exe": win["exe"], "pid": win["pid"], "other_gspro_windows": win["others"],
                      "profile": gspro_window.profile_name(win["width"], win["height"]),
                      "label": label, "epoch": time.time(), "readings": readings}, default=str))


def main():
    ap = argparse.ArgumentParser(description="GSPro HUD strips -> raw_hud_frames")
    ap.add_argument("--once", action="store_true", help="grab and read each region once, store nothing")
    ap.add_argument("--snapshot", metavar="LABEL", help="save GSPro's whole screen under local/hud_snapshots")
    args = ap.parse_args()
    if args.snapshot is not None:
        snapshot(args.snapshot)
    elif args.once:
        once()
    else:
        run(connect_db())


if __name__ == "__main__":
    main()
