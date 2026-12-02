"""
Lightweight dashboard API server.
Serves the dashboard HTML and JSON endpoints from gspro.sqlite.

Run from the project root:
    python dashboard/api.py
Then open http://localhost:7480
"""

import json
import math
import re
import sqlite3
import sys
import time
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse, parse_qs


sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # project root, for sim_config
import sim_config  # noqa: E402
import context_view  # noqa: E402  (scores, skins, stats and the turn: bay-rules's tables, in the pages' shapes)
import synthetic  # noqa: E402  (swing-bot sessions; shared with mcp/server.py)
from hud_lookup import hud_now, shot_conditions as hud_shot_conditions  # noqa: E402  (the lie and wind on GSPro's screen)
import recordings  # noqa: E402  (OBS recording times, for lining video up with shots)
import relief_menu  # noqa: E402  (4.1.9 relief menu, inferred from the log; served to the iPad)
import webguard  # noqa: E402  (refuses web pages that are not part of this suite)
sys.path.append(str(Path(__file__).resolve().parent.parent / "mcp"))
from live_state import club_display  # noqa: E402  (GSPro's club codes, one home)

# The GSPro screen feed (the TV tab's picture) is its own service now: bay-tv, a sibling
# repo, on its own port ([ports] tv). The dashboard page fetches /video from it directly.

DB_PATH = sim_config.path("paths.db")
GSPRO_DB = sim_config.path("paths.gspro_data") / "GSPro.db"
PORT = sim_config.get("ports.api")


M_TO_YD = 1.0936133
M_TO_FT = 3.2808399


def hole_fit_points(rows):
    """(x, z, distance_to_pin) for shots whose logged distance can locate the pin.
    Holed shots are skipped: their distance is 0 and their position isn't the ball's."""
    return [(r["x"], r["z"], r["distance_to_pin"]) for r in rows
            if r["x"] is not None and r["distance_to_pin"] is not None and not r["holed"]]


def find_active_pin(pins, pts, tol=0.5):
    """Pick which GKD pin (Thursday-Sunday) GSPro is using: the one the most shots
    sit exactly distance_to_pin away from. It's a GSPro setting, not the calendar
    day. None until at least one shot fits within tol metres."""
    best = None
    for p in pins:
        fits = sum(1 for x, z, d in pts if abs(math.hypot(x - p["x"], z - p["z"]) - d) <= tol)
        if fits and (best is None or fits > best[0]):
            best = (fits, p)
    if best is None:
        return None
    fits, p = best
    return {**p, "fits": fits, "shots": len(pts)}


def api_hole_map(cur, rid, hole_num):
    if rid is None:
        rid = current_round_id(cur)
    if rid is None:
        return {"error": "no round"}
    if hole_num is None:
        return {"error": "hole required"}

    course_row = cur.execute(
        "SELECT course FROM rounds WHERE round_id = ?", (rid,)
    ).fetchone()
    course_slug = course_row["course"] if course_row else None

    # The course as it was captured when the round was played (never the disk): tees, aim points, green
    # centre, pins and the hazard outlines near the green.
    geo = context_view.hole_geometry(cur, rid, hole_num)

    shot_rows = cur.execute(
        """
        SELECT player, x, z, surface, distance_to_pin, carry, holed, putt, on_green,
               ROW_NUMBER() OVER (PARTITION BY player ORDER BY id) AS shot_num
        FROM shots
        WHERE round_id = ? AND hole = ?
        ORDER BY player, id
        """,
        (rid, hole_num),
    ).fetchall()

    shots: dict = {}
    for r in shot_rows:
        p = str(r["player"])
        shots.setdefault(p, []).append({
            "n": r["shot_num"],
            "x": r["x"],
            "z": r["z"],
            "surface": r["surface"],
            "dtp": r["distance_to_pin"],
            "carry": r["carry"],
            "holed": bool(r["holed"]),
            "putt": bool(r["putt"]),
            "on_green": bool(r["on_green"]),
        })
    if geo:
        geo["active_pin"] = find_active_pin(geo.get("pins", []), hole_fit_points(shot_rows))

    par_row = cur.execute(
        "SELECT par FROM round_holes WHERE round_id = ? AND hole = ?", (rid, hole_num)
    ).fetchone()
    par = par_row["par"] if par_row else None

    player_names = round_player_names(cur, rid, course_slug)

    return {
        "hole": hole_num,
        "par": par,
        "geo": geo,
        "shots": shots,
        "player_names": {str(k): v for k, v in player_names.items()},
    }


def course_display_name(cur, course_slug):
    """The course's own name ("Johnny Goodman", not the folder slug "johnnygoodman_gsp"), from the newest
    version of its files the course collector captured (context_view.course_display_name)."""
    return context_view.course_display_name(cur, course_slug)


def get_db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def current_round_id(cur):
    # Prefer the round with the most recent shot activity; fall back to most
    # recently started round when no shots exist yet (e.g. very start of session).
    row = cur.execute("""
        SELECT r.round_id
        FROM rounds r
        LEFT JOIN shots s ON s.round_id = r.round_id
        GROUP BY r.round_id
        ORDER BY COALESCE(MAX(s.created_at), r.started_at) DESC
        LIMIT 1
    """).fetchone()
    return row["round_id"] if row else None


def get_player_names_from_db(cur, round_id):
    """Read names from the round_players table populated by the collector."""
    rows = cur.execute(
        "SELECT player_index, name FROM round_players WHERE round_id = ? ORDER BY player_index",
        (round_id,),
    ).fetchall()
    return {r["player_index"]: r["name"] for r in rows}


_file_names_cache = {}


def gspro_file_names(cur, rid):
    """{player: name} from GSPro's own shot records (currentRound.dat snapshots),
    matched to our shots on the same course and hole by ball speed (GSPro's
    BallSpeed is our launch_speed). The name matched most often wins.

    The match joins every shot of the round against every GSPro record (no index
    fits it) and /api/live asks several times per request, every 1.5 s from the
    floor cast. It can only change when a shot or a GSPro record lands -- nothing
    rewrites a shot's player, hole or speed, and INSERT OR REPLACE gives a
    replaced record a new rowid -- so it is cached on those two high-water marks."""
    try:
        key = (rid,
               cur.execute("SELECT MAX(id) FROM shots").fetchone()[0],
               cur.execute("SELECT MAX(rowid) FROM gspro_shots").fetchone()[0])
    except sqlite3.OperationalError:
        return {}  # gspro_shots doesn't exist until the projector has run once
    hit = _file_names_cache.get(rid)
    if hit and hit[0] == key:
        return dict(hit[1])
    try:
        rows = cur.execute(
            """
            SELECT s.player, g.player_name, COUNT(*) AS n
            FROM shots s
            JOIN rounds r ON r.round_id = s.round_id
            JOIN gspro_shots g
              ON g.hole = s.hole AND ABS(g.ball_speed - s.launch_speed) < 0.01
             AND lower(g.course_key) = lower(r.course)
            WHERE s.round_id = ? AND s.launch_speed IS NOT NULL AND g.player_name IS NOT NULL
            GROUP BY s.player, g.player_name
            ORDER BY n
            """,
            (rid,),
        ).fetchall()
    except sqlite3.OperationalError:
        return {}  # gspro_shots doesn't exist until the projector has run once
    names = {r[0]: r[1] for r in rows}
    _file_names_cache[rid] = (key, names)
    return dict(names)


def round_player_names(cur, rid, course_slug):
    """Names by player index, weakest source first so better ones overwrite: the
    projected names (round_players: the log's, or failing that GSPro.db's one stored
    name for player 1), then GSPro's own shot records. Anyone still unnamed is "Player
    N" (the log alone rarely names players)."""
    players = sorted(r[0] for r in cur.execute(
        "SELECT DISTINCT player FROM shots WHERE round_id = ?", (rid,)))
    names = {}
    names.update(get_player_names_from_db(cur, rid))
    names.update(gspro_file_names(cur, rid))
    for p in players:
        names.setdefault(p, f"Player {p + 1}")
    return names


def get_course_friendly_name(round_id):
    """Look up the friendly course name from GSPro.db."""
    if not GSPRO_DB.exists():
        return None
    try:
        # Read-only, always: GSPro.db is GSPro's own database, never ours to write.
        gdb = sqlite3.connect(f"file:{GSPRO_DB}?mode=ro", uri=True, check_same_thread=False)
        base_id = abs(round_id) if round_id < 0 else round_id
        row = gdb.execute(
            "SELECT CourseName FROM Round WHERE ID = ?", (base_id,)
        ).fetchone()
        gdb.close()
        if row:
            return row[0]
    except Exception:
        pass
    return None


# GSPro's surface codes in currentRound.dat, decoded by cross-checking its
# StartingSurface against the log's "Penalty Surface TVGxxx" lines, putts and
# hole-outs (round 358, 2026-09-11). Unknown codes deliberately show nothing.
SURFACE_CODES = {1: "Rough", 2: "Fairway", 3: "Deep Rough", 5: "Green",
                 11: "Sand", 12: "Fringe", 18: "Tee"}


def gspro_lie(cur, rid, course_slug, shot):
    """Where a ball actually came to rest, from GSPro's own record of the shot
    (EndingSurface) — our log line only says what it first bounced on. Matched on
    the player's name, hole and ball speed. Not on the shot count: GSPro adds a
    record carrying the same ball speed for a penalty, re-tee or auto-putt, so its
    HoleShot runs ahead of our shot rows after the first one. Of those copies the
    last says where the next shot is played from (an OB drive's is the tee)."""
    if not shot or shot["launch_speed"] is None or not course_slug:
        return None
    name = gspro_file_names(cur, rid).get(shot["player"])
    if not name:
        return None
    try:
        row = cur.execute(
            "SELECT ending_surface FROM gspro_shots WHERE lower(course_key) = lower(?) "
            "AND hole = ? AND player_name = ? AND abs(ball_speed - ?) <= 0.05 "
            # a conceded putt is recorded as a gimme; prefer a normal record if both exist
            "ORDER BY is_gimme, captured_at DESC, hole_shot DESC LIMIT 1",
            (course_slug, shot["hole"], name, shot["launch_speed"])).fetchone()
    except sqlite3.OperationalError:
        return None
    return SURFACE_CODES.get(row["ending_surface"]) if row else None


def wire_player_info(cur):
    """GSPro's latest pre-shot player message off the wire (wire_collector.py):
    it's re-sent whenever the club, lie or distance changes, so the newest row is
    the shot about to be hit. None if the table doesn't exist yet."""
    try:
        return cur.execute(
            "SELECT club, surface, distance_to_target, created_at FROM wire_player_info "
            "ORDER BY id DESC LIMIT 1").fetchone()
    except sqlite3.OperationalError:
        return None


def live_up_next(cur, rid, course_slug, last):
    """The turn in play for the HUDs: whose ball is next, from how far, who plays after them. Worked out
    by bay-rules after every shot and read from its tables; the club GSPro has selected is live
    launcher state, so it is added here from the wire."""
    if not last:
        return None
    n = context_view.live_turn(cur, rid, round_player_names(cur, rid, course_slug))
    if n is None:
        return None
    # Club only: the wire's Surface is "Fairway" in every message ever captured, whatever the lie,
    # so it must never stand in for a missing lie.
    wire = wire_player_info(cur)
    n["club"] = club_display(wire["club"]) if wire else None
    return n


def api_live_state(cur):
    rid = current_round_id(cur)
    if rid is None:
        return {"round_id": None, "course": None, "holes_complete": 0, "players": [],
                "hud": hud_now(cur)}

    round_row = cur.execute(
        "SELECT * FROM rounds WHERE round_id = ?", (rid,)
    ).fetchone()

    players_raw = cur.execute(
        "SELECT DISTINCT player FROM shots WHERE round_id = ? ORDER BY player", (rid,)
    ).fetchall()
    players = [r["player"] for r in players_raw]

    last = cur.execute(
        """SELECT id, player, hole, score, distance_to_pin,
                  carry, surface, club_name, strokes, vla, hla,
                  on_green, holed, launch_speed
           FROM shots WHERE round_id = ? ORDER BY id DESC LIMIT 1""",
        (rid,),
    ).fetchone()

    course_slug = round_row["course"] if round_row else None
    player_names = round_player_names(cur, rid, course_slug)
    ended_at = round_row["ended_at"] if round_row else None

    return {
        "round_id": rid,
        "course": course_slug,
        "course_name": course_display_name(cur, course_slug),
        "players": players,
        "player_names": player_names,
        "ended_at": ended_at,
        # The lie slope and wind on GSPro's screen now (read from the HUD strips by
        # hud_collector); status says whether the reading is current.
        "hud": hud_now(cur),
        "last_shot": {**dict(last), "lie": gspro_lie(cur, rid, course_slug, last)} if last else None,
        # The turn in play: who's at the ball, who's next. None once the round has
        # ended (GSPro's round-complete / End Round, or replaced by a new round) —
        # the floor HUD and the TV's "On the ball" card hide on None (user, 2026-09-14).
        "up_next": None if ended_at else live_up_next(cur, rid, course_slug, last),
    }


def api_ipad_state(cur):
    """What the iPad service needs once a second: the round, names, the last shot, and the
    GSPro dialog waiting on a tap (hazard options, a scramble pick, or a 4.1.9 relief menu).
    The iPad service has no database access of its own; this is its whole view of it."""
    row = cur.execute(
        "SELECT round_id, course, ended_at FROM rounds ORDER BY started_at DESC LIMIT 1"
    ).fetchone()
    if not row:
        return {"round_id": None}
    rid = row["round_id"]
    players = cur.execute(
        "SELECT player_index, name FROM round_players WHERE round_id=?", (rid,)
    ).fetchall()
    last = cur.execute("""
        SELECT player, hole, surface, distance_to_pin, carry, holed, on_green
        FROM shots WHERE round_id=? ORDER BY id DESC LIMIT 1
    """, (rid,)).fetchone()
    try:
        prompt = cur.execute(
            "SELECT id, kind FROM screen_prompts WHERE round_id=? AND closed_at IS NULL "
            "ORDER BY id DESC LIMIT 1", (rid,)
        ).fetchone()
    except sqlite3.OperationalError:
        prompt = None  # projector not yet updated
    menu = None
    if not prompt and not row["ended_at"]:
        try:
            menu = relief_menu.stalled_menu(cur)
        except Exception as e:
            print(f"[api] relief menu check failed: {e!r}", flush=True)
    state = {
        "round_id": rid,
        "course": row["course"] or "",
        "ended": row["ended_at"] is not None,
        "player_names": {str(p["player_index"]): p["name"] for p in players},
        "last_shot": None,
        "prompt": ({"id": prompt["id"], "kind": prompt["kind"]} if prompt else menu),
    }
    if last:
        state["last_shot"] = {
            "player": last["player"], "hole": last["hole"],
            "surface": last["surface"], "dtp": last["distance_to_pin"],
            "carry": last["carry"], "holed": bool(last["holed"]),
            "on_green": bool(last["on_green"]),
        }
    return state


def api_rounds(cur):
    rows = cur.execute(
        """
        SELECT r.round_id, r.course, r.started_at,
               COUNT(DISTINCT s.player) AS player_count,
               COUNT(DISTINCT s.hole)   AS holes_played
        FROM rounds r
        LEFT JOIN shots s ON s.round_id = r.round_id
        GROUP BY r.round_id
        ORDER BY r.started_at DESC
        """
    ).fetchall()
    bot_rounds = synthetic.synthetic_round_ids(cur)
    # Fetch all player names in one query
    name_rows = cur.execute(
        "SELECT round_id, player_index, name FROM round_players ORDER BY round_id, player_index"
    ).fetchall()
    names_by_round = {}
    for nr in name_rows:
        names_by_round.setdefault(nr["round_id"], {})[nr["player_index"]] = nr["name"]
    return [
        {
            "round_id":    r["round_id"],
            "course":      r["course"],
            "course_name": course_display_name(cur, r["course"]),
            "started_at":  r["started_at"],
            "player_count": r["player_count"],
            "holes_played": r["holes_played"],
            "player_names": names_by_round.get(r["round_id"], {}),
            "synthetic":   r["round_id"] in bot_rounds,
        }
        for r in rows
    ]


def api_scoreboard(cur, rid=None):
    """The scoreboard page's data: scores, skins and statistics. Scored by bay-rules and read from its
    tables (context_view): nothing is computed here, so a rule has one home and the page cannot disagree
    with /v1 or the MCP server."""
    if rid is None:
        rid = current_round_id(cur)
    if rid is None:
        return {"round_id": None, "players": [], "holes": [], "scores": {}}
    row = cur.execute("SELECT course, started_at, ended_at FROM rounds WHERE round_id = ?", (rid,)).fetchone()
    course_slug = row["course"] if row else None
    return context_view.scoreboard(cur, rid, {
        "round_started_at": row["started_at"] if row else None,
        "round_ended_at": row["ended_at"] if row else None,
        "course": course_slug,
        "course_name": course_display_name(cur, course_slug),
        "player_names": round_player_names(cur, rid, course_slug),
    })


def shot_conditions_for(cur, ids):
    """{shot_id: the lie and wind GSPro showed at the strike} (hud_lookup.shot_conditions)."""
    return hud_shot_conditions(cur, ids)


def api_shots(cur, limit=100, hole=None, player=None, rid=None):
    if rid is None:
        rid = current_round_id(cur)
    if rid is None:
        return []

    clauses = ["round_id = ?"]
    params = [rid]
    if hole is not None:
        clauses.append("hole = ?")
        params.append(int(hole))
    if player is not None:
        clauses.append("player = ?")
        params.append(int(player))

    where = " AND ".join(clauses)
    rows = cur.execute(
        f"""
        SELECT id, player, hole, score, distance_to_pin, surface,
               launch_speed, vla, hla, total_spin, spin_axis, ball_speed,
               carry, roll_ft, club_speed, club_path, club_name,
               hazard, hazard_water, mulligan, putt, holed, on_green, holeout_message,
               created_at, fired_at,
               ROW_NUMBER() OVER (PARTITION BY player, hole ORDER BY id) AS shot_seq
        FROM shots
        WHERE {where}
        ORDER BY id DESC
        LIMIT ?
        """,
        params + [int(limit)],
    ).fetchall()
    shots = [dict(r) for r in rows]
    conditions = shot_conditions_for(cur, [s["id"] for s in shots])
    for s in shots:
        add_shot_times(s)
        s["conditions"] = conditions.get(s["id"])
    return shots


def _epoch(iso):
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso).timestamp()
    except ValueError:
        return None


def add_shot_times(shot):
    """fired_at: GSPro's "Shot Fired!" line. ended_at: the line where GSPro, the ball at
    rest, picks the next shot ("Selecting shot for player" / "Logging tdist"), which is
    when the shot row is written (created_at). GSPro sends no Code 202 "ready" on the wire
    in a round (only on the range and in practice), so its log is the end. Both are when
    bay-capture read the log line (polled every 0.2 s); *_epoch are Unix seconds, the
    same clock as /api/recordings, for placing shots on a video."""
    shot["ended_at"] = shot.get("created_at")
    shot["fired_epoch"] = _epoch(shot.get("fired_at"))
    shot["ended_epoch"] = _epoch(shot["ended_at"])
    return shot


SHOT_CHECKS_SCHEMA = """
CREATE TABLE IF NOT EXISTS shot_checks (
    fired_at TEXT PRIMARY KEY,  -- raw timestamp of the shot: stable across projector --replay, unlike shots.id
    round_id INTEGER,
    player INTEGER,
    hole INTEGER,
    shot_seq INTEGER,
    status TEXT,                -- 'match' | 'mismatch'
    note TEXT,
    updated_at TEXT
)
"""

# Log lines with no bearing on a shot, hidden from the verify page's raw view.
RAW_NOISE = re.compile(
    r"^\(Filename|^\s*$|referenced script|^Unloading |^Total: |^SGT Sync Success|^LM Type|^Loading Deferred"
)


def ensure_shot_checks():
    conn = get_db()
    conn.execute(SHOT_CHECKS_SCHEMA)
    conn.commit()
    conn.close()


def raw_id_at(cur, ts):
    """First raw_events id at or after timestamp ts. created_at rises with id, so
    binary-search the primary key instead of scanning the unindexed column."""
    lo = 1
    hi = (cur.execute("SELECT MAX(id) FROM raw_events").fetchone()[0] or 0) + 1
    while lo < hi:
        mid = (lo + hi) // 2
        row = cur.execute(
            "SELECT created_at FROM raw_events WHERE id >= ? ORDER BY id LIMIT 1", (mid,)
        ).fetchone()
        if row is None or row[0] >= ts:
            hi = mid
        else:
            lo = mid + 1
    return lo


_CONTEXT_DIR = Path(__file__).resolve().parent.parent.parent / "bay-rules"


def up_next(cur, rid, shot):
    """Who plays after `shot`, for the Verify page's banner beside any past shot. The live turn is read from
    bay-rules's tables, but those hold only the latest, so this one route asks its turn library for
    the turn after a given shot. None when that repo is not beside this one (the banner is a diagnostic)."""
    try:
        if str(_CONTEXT_DIR) not in sys.path:
            sys.path.append(str(_CONTEXT_DIR))
        import geometry
        import turn
    except ImportError:
        return None
    return turn.up_next(cur, rid, shot, geometry.load(cur, rid))


def api_current_shot(cur, shot_id=None, rid=None):
    """One shot with everything recorded for it, in GSPro's display units, plus
    the raw log lines it was parsed from — for checking shot by shot against GSPro."""
    if shot_id is not None:
        row = cur.execute("SELECT * FROM shots WHERE id = ?", (shot_id,)).fetchone()
    else:
        if rid is None:
            rid = current_round_id(cur)
        row = cur.execute(
            "SELECT * FROM shots WHERE round_id = ? ORDER BY id DESC LIMIT 1", (rid,)
        ).fetchone()
    if row is None:
        return {"error": "no shots yet", "round_id": rid}
    shot = dict(row)
    rid = shot["round_id"]

    ids = [r["id"] for r in cur.execute(
        "SELECT id FROM shots WHERE round_id = ? ORDER BY id", (rid,))]
    i = ids.index(shot["id"])
    shot["shot_seq"] = cur.execute(
        "SELECT COUNT(*) FROM shots WHERE round_id = ? AND player = ? AND hole = ? AND id <= ?",
        (rid, shot["player"], shot["hole"], shot["id"]),
    ).fetchone()[0]

    course_row = cur.execute("SELECT course FROM rounds WHERE round_id = ?", (rid,)).fetchone()
    course_slug = course_row["course"] if course_row else None
    par_row = cur.execute(
        "SELECT par FROM round_holes WHERE round_id = ? AND hole = ?", (rid, shot["hole"])
    ).fetchone()
    names = round_player_names(cur, rid, course_slug)

    # Which pin is live, and does the stored position agree with the logged distance?
    pins = context_view.hole_pins(cur, rid, shot["hole"])
    hole_rows = cur.execute(
        "SELECT x, z, distance_to_pin, holed FROM shots WHERE round_id = ? AND hole = ?",
        (rid, shot["hole"]),
    ).fetchall()
    pin = find_active_pin(pins, hole_fit_points(hole_rows))
    xyz_to_pin = (math.hypot(shot["x"] - pin["x"], shot["z"] - pin["z"])
                  if pin and shot["x"] is not None else None)

    # GSPro's "Total length" is the straight line from where the ball was struck
    # to where it stopped, and "Carry (game)" is that minus the roll (checked
    # against GSPro's shot panel). The start is the player's previous ball on the
    # hole, or the round's tee box for a tee shot.
    prev = cur.execute(
        "SELECT x, z FROM shots WHERE round_id = ? AND player = ? AND hole = ? AND id < ? "
        "ORDER BY id DESC LIMIT 1",
        (rid, shot["player"], shot["hole"], shot["id"]),
    ).fetchone()
    start, start_from = None, None
    if prev:
        if prev["x"] is not None:
            start, start_from = (prev["x"], prev["z"]), "previous shot"
    else:
        box = context_view.round_course(cur, rid)["tee_box"]
        tee = context_view.tee_position(cur, rid, shot["hole"], box)
        if tee:
            start, start_from = (tee["x"], tee["z"]), f"{box} tee"
    total_yd = (math.hypot(shot["x"] - start[0], shot["z"] - start[1]) * M_TO_YD
                if start and shot["x"] is not None else None)

    # Log units: distance_to_pin metres, carry yards (LaunchExt cy, the launch
    # monitor's carry), roll feet, launch_speed mph (ball_speed is the speed at
    # first bounce, not launch).
    dtp, carry, roll = shot["distance_to_pin"], shot["carry"], shot["roll_ft"]
    display = {
        "dtp_m": dtp,
        "dtp_yd": dtp * M_TO_YD if dtp is not None else None,
        "dtp_ft": dtp * M_TO_FT if dtp is not None else None,
        "carry_raw_yd": carry,
        "carry_game_yd": total_yd - roll / 3 if total_yd is not None and roll is not None else None,
        "total_yd": total_yd,
        "total_from": start_from,
        "roll_ft": roll,
        "roll_yd": roll / 3 if roll is not None else None,
        "xyz_to_pin_m": xyz_to_pin,
    }

    # Raw lines from this shot's "Shot Fired" up to the next shot's.
    raw = []
    if shot["fired_at"]:
        start = raw_id_at(cur, shot["fired_at"])
        next_fired = cur.execute(
            "SELECT fired_at FROM shots WHERE id = ?", (ids[i + 1],)
        ).fetchone()[0] if i + 1 < len(ids) else None
        end = raw_id_at(cur, next_fired) if next_fired else start + 3000
        raw = [{"id": r["id"], "t": r["created_at"], "line": r["line"]}
               for r in cur.execute(
                   "SELECT id, line, created_at FROM raw_events WHERE id >= ? AND id < ? ORDER BY id",
                   (start, min(end, start + 3000)))
               if not RAW_NOISE.search(r["line"])][:250]

    check = cur.execute(
        "SELECT status, note, updated_at FROM shot_checks WHERE fired_at = ?", (shot["fired_at"],)
    ).fetchone() if shot["fired_at"] else None

    return {
        "shot": shot,
        "display": display,
        "player_name": names.get(shot["player"]),
        "course": course_slug,
        "course_name": course_display_name(cur, course_slug),
        "par": par_row["par"] if par_row else None,
        "active_pin": pin,
        "nav": {
            "index": i + 1,
            "count": len(ids),
            "prev_id": ids[i - 1] if i > 0 else None,
            "next_id": ids[i + 1] if i + 1 < len(ids) else None,
            "latest_id": ids[-1],
        },
        "check": dict(check) if check else None,
        "conditions": shot_conditions_for(cur, [shot["id"]]).get(shot["id"]),
        "up_next": up_next(cur, rid, shot),
        "raw_lines": raw,
    }


def _int_param(params, key):
    v = params.get(key, [None])[0]
    return int(v) if v is not None else None


ROUTES = {
    "/api/live":       lambda cur, _:      api_live_state(cur),
    "/api/rounds":     lambda cur, _:      api_rounds(cur),
    "/api/ipad_state": lambda cur, _:      api_ipad_state(cur),
    "/api/synthetic":  lambda cur, _:      [w[2] for w in synthetic.windows(cur)][::-1],
    "/api/recordings": lambda cur, params: recordings.listing(cur, limit=_int_param(params, "limit") or 50),
    "/api/scoreboard": lambda cur, params: api_scoreboard(cur, rid=_int_param(params, "round_id")),
    "/api/shots":      lambda cur, params: api_shots(
        cur,
        limit=params.get("limit", [100])[0],
        hole=_int_param(params, "hole"),
        player=_int_param(params, "player"),
        rid=_int_param(params, "round_id"),
    ),
    "/api/current_shot": lambda cur, params: api_current_shot(
        cur,
        shot_id=_int_param(params, "id"),
        rid=_int_param(params, "round_id"),
    ),
    "/api/hole_map":   lambda cur, params: api_hole_map(
        cur,
        rid=_int_param(params, "round_id"),
        hole_num=_int_param(params, "hole"),
    ),
}


# The page addresses that moved to bay-scoreboard (one dashboard page, one URL per tab).
PAGE_PATHS = ("/", "/index.html", "/scoreboard", "/shots", "/history", "/tv", "/ops",
              "/verify", "/verify.html", "/league", "/league.html",
              "/manifest.webmanifest", "/icon-192.png", "/icon-512.png")


class Handler(webguard.Guard, BaseHTTPRequestHandler):
    # The pages that call this API: the dashboard, the iPad remote and the floor projection.
    PEER_PORTS = tuple(sim_config.get("ports." + k) for k in ("scoreboard", "ipad", "floor"))

    def log_message(self, fmt, *args):
        pass

    def send_json(self, data, status=200):
        body = json.dumps(data, default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.cors_headers()
        self.send_header("Content-Length", len(body))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        # The dashboard pages (bay-scoreboard, another port) POST JSON here: a preflight.
        self.send_response(204)
        self.cors_headers()
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_POST(self):
        # Swing-bot sessions (see synthetic.py): the bot calls these itself.
        path = urlparse(self.path).path
        if path in ("/api/synthetic/start", "/api/synthetic/ping", "/api/synthetic/stop"):
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
                conn = get_db()
                try:
                    if path.endswith("/start"):
                        sid = synthetic.start(conn, body.get("source") or "unknown", body.get("label"), body.get("detail"))
                        print(f"[synthetic] session {sid} started by {body.get('source')}: {body.get('label')}")
                        self.send_json({"ok": True, "id": sid})
                    elif path.endswith("/ping"):
                        self.send_json({"ok": synthetic.ping(conn, body.get("id"))})
                    else:
                        n = synthetic.stop(conn, body.get("id"))
                        print(f"[synthetic] session {body.get('id', 'all open')} stopped ({n})")
                        self.send_json({"ok": True, "closed": n})
                finally:
                    conn.close()
            except Exception as e:
                self.send_json({"error": str(e)}, 500)
            return
        # Video recordings (see recordings.py): the recorder reports its own times.
        if path in ("/api/recordings/start", "/api/recordings/stop"):
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
                conn = get_db()
                try:
                    if path.endswith("/start"):
                        rid = recordings.start(conn, body, time.time())
                        print(f"[recording] {rid} started by {body.get('source')} at {body.get('start_epoch')}")
                        self.send_json({"ok": True, "id": rid})
                    else:
                        if body.get("id") is None:
                            self.send_json({"error": "id required"}, 400)
                            return
                        ok = recordings.stop(conn, int(body["id"]), body, time.time())
                        print(f"[recording] {body['id']} stopped at {body.get('stop_epoch')}")
                        self.send_json({"ok": ok}, 200 if ok else 404)
                finally:
                    conn.close()
            except ValueError as e:
                self.send_json({"error": str(e)}, 400)
            except Exception as e:
                self.send_json({"error": str(e)}, 500)
            return
        # The other write endpoint: a verify-page verdict on one shot.
        if path != "/api/shot_check":
            self.send_response(404)
            self.end_headers()
            return
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            if not body.get("fired_at"):
                self.send_json({"error": "fired_at required"}, 400)
                return
            conn = get_db()
            conn.execute(
                "INSERT OR REPLACE INTO shot_checks "
                "(fired_at, round_id, player, hole, shot_seq, status, note, updated_at) "
                "VALUES (?,?,?,?,?,?,?,datetime('now'))",
                (body["fired_at"], body.get("round_id"), body.get("player"), body.get("hole"),
                 body.get("shot_seq"), body.get("status"), body.get("note")),
            )
            conn.commit()
            conn.close()
            self.send_json({"ok": True})
        except Exception as e:
            self.send_json({"error": str(e)}, 500)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path

        # The dashboard pages are their own service now (bay-scoreboard, [ports] scoreboard).
        # Every old page address lands there, query string and all.
        if path in PAGE_PATHS:
            host = (self.headers.get("Host") or "localhost").rsplit(":", 1)[0]
            self.send_response(302)
            self.send_header("Location", "http://%s:%d%s" % (host, sim_config.get("ports.scoreboard"),
                                                            self.path))
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        # The iPad remote is its own service now (bay-remote, [ports] ipad). An iPad with the
        # old address saved lands there.
        if path in ("/ipad", "/ipad.html"):
            host = (self.headers.get("Host") or "localhost").rsplit(":", 1)[0]
            self.send_response(302)
            self.send_header("Location", "http://%s:%d/" % (host, sim_config.get("ports.ipad")))
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        # Settings the pages need (ports), from config.toml.
        if path == "/api/config":
            self.send_json(sim_config.client_config())
            return

        if path in ROUTES:
            params = parse_qs(parsed.query)
            try:
                conn = get_db()
                cur = conn.cursor()
                data = ROUTES[path](cur, params)
                conn.close()
                self.send_json(data)
            except Exception as e:
                self.send_json({"error": str(e)}, 500)
            return

        self.send_response(404)
        self.end_headers()


if __name__ == "__main__":
    ensure_shot_checks()
    _c = get_db()
    synthetic.ensure(_c)
    recordings.ensure(_c)
    _c.close()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"Dashboard: http://localhost:{PORT}")
    server.serve_forever()
