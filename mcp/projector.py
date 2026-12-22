"""Reads raw_events and raw_events_beta from gspro.sqlite and projects them
into structured tables (rounds, shots, holes, etc.).

On each poll cycle the projector checks both raw tables for new rows and
processes whichever one has activity. In practice only one collector runs at
a time, so only one table grows — the other stays quiet and is ignored.
Auto-detection requires no flag; "both tables stale" just means nothing is
happening, which is the correct no-op state.

Runs in two modes:
  Normal startup  — reconstruct in-memory state from current DB, resume from
                    stored cursors (last_release_event_id / last_beta_event_id).
  --replay        — clear all structured tables and rebuild from id=1 in both
                    raw tables.
Either can add --once: exit when caught up instead of polling (tests, demo DB).
--replay-hud    -- clear only the HUD projections (hud_readings,
                    shot_conditions) and re-read every stored strip: after new
                    glyph templates (mcp/hud_glyphs) or a reader fix.
Either can add --skip-range: leave driving-range snapshots (GSPro RoundID <= 0)
out of gspro_shots, for catching up or replaying a DB full of swing-bot range
sessions. Nothing else reads them; a run without the flag puts them back.

Three processes run concurrently:
  collector.py       — release build log → raw_events
  collector_beta.py  — Public Beta log   → raw_events_beta
  projector.py       — both raw tables   → structured tables
  wire_collector.py  — Open Connect wire data (independent)
"""
import hashlib
import itertools
import json
import math
import re
import sqlite3
import sys
import time
import zlib
from pathlib import Path
from datetime import datetime, timedelta, timezone

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # project root, for sim_config
import host_names  # noqa: E402
import identity  # noqa: E402
import live_state  # noqa: E402
import sim_config  # noqa: E402
from hud_lookup import hud_value_at  # noqa: E402  (shared with dashboard/api.py)

DB_PATH = sim_config.path("paths.db")
COURSES_DIR = sim_config.path("paths.gspro_courses")

RAW_EVENTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS raw_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    line TEXT NOT NULL,
    source TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS raw_events_beta (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    line TEXT NOT NULL,
    source TEXT,
    created_at TEXT NOT NULL
);
"""

STRUCTURED_SCHEMA = """
CREATE TABLE IF NOT EXISTS rounds (
    round_id INTEGER PRIMARY KEY,
    course TEXT,
    started_at TEXT,
    ended_at TEXT,
    gspro_version TEXT,  -- the build running when the round started; NULL if its launch line was not captured
    course_version TEXT  -- which captured version of the course's files it was played on (see course_version()); NULL if none captured
);

CREATE TABLE IF NOT EXISTS round_holes (
    round_id INTEGER,
    hole INTEGER,
    par INTEGER,
    handicap_index INTEGER,
    pin_x REAL, pin_y REAL, pin_z REAL,
    tee_x REAL, tee_y REAL, tee_z REAL,
    -- 'holes_array' (GSPro's end-of-round list) or 'shots' (fill_hole_geometry)
    geo_source TEXT,
    PRIMARY KEY (round_id, hole)
);

CREATE TABLE IF NOT EXISTS shots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    round_id INTEGER,
    player INTEGER,
    hole INTEGER,
    distance_to_pin REAL,
    surface TEXT,
    launch_speed REAL,
    vla REAL,
    hla REAL,
    total_spin REAL,
    spin_axis REAL,
    ball_speed REAL,
    carry REAL,
    roll_ft REAL,
    x REAL, y REAL, z REAL,
    strokes INTEGER,
    score INTEGER,
    hazard INTEGER,
    hazard_number INTEGER,
    hazard_water INTEGER,
    mulligan INTEGER,
    putt INTEGER,
    cup_distance_mm INTEGER,
    holed INTEGER,
    on_green INTEGER,
    team INTEGER,
    scramble_chosen INTEGER,
    cup_hit_off_center REAL,
    putt_vector_x REAL,
    putt_vector_z REAL,
    putt_vector_magnitude REAL,
    club_speed REAL,
    club_path REAL,
    club_name TEXT,
    corrected_error_angle REAL,
    holeout_message TEXT,
    fired_at TEXT,
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS hole_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    round_id INTEGER,
    hole INTEGER,
    player INTEGER,
    created_at TEXT,
    conceded INTEGER NOT NULL DEFAULT 0,
    concede_score INTEGER
);

CREATE TABLE IF NOT EXISTS putt_reads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    round_id INTEGER,
    hole INTEGER,
    player INTEGER,
    vector_x REAL,
    vector_z REAL,
    magnitude REAL,
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS shot_waypoints (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    round_id INTEGER,
    wp0_x REAL, wp0_y REAL, wp0_z REAL,
    wp1_x REAL, wp1_y REAL, wp1_z REAL,
    pin_x REAL, pin_y REAL, pin_z REAL,
    created_at TEXT
);

-- A GSPro dialog waiting on a tap: "hazard" (penalty options after a ball comes
-- to rest in a hazard or OB) or "team_select" (a scramble team picking its ball).
-- closed_at is NULL while it is on screen.
CREATE TABLE IF NOT EXISTS screen_prompts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    round_id INTEGER,
    kind TEXT,
    player INTEGER,
    hole INTEGER,
    opened_at TEXT,
    closed_at TEXT
);

CREATE TABLE IF NOT EXISTS round_players (
    round_id INTEGER,
    player_index INTEGER,
    name TEXT,
    PRIMARY KEY (round_id, player_index)
);

-- Scramble teams, from GSPro copying a picked ball to the picker's teammates.
-- team = the team's lowest player index.
CREATE TABLE IF NOT EXISTS round_teams (
    round_id INTEGER,
    player INTEGER,
    team INTEGER,
    PRIMARY KEY (round_id, player)
);

CREATE TABLE IF NOT EXISTS hole_putts (
    round_id INTEGER,
    player  INTEGER,
    hole    INTEGER,
    putts   INTEGER,
    PRIMARY KEY (round_id, player, hole)
);

CREATE TABLE IF NOT EXISTS projection_cursor (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    last_release_event_id INTEGER NOT NULL DEFAULT 0,
    last_beta_event_id    INTEGER NOT NULL DEFAULT 0
);

-- Raw capture table written by round_file_collector.py; created here too so the
-- projector runs before that collector ever has.
CREATE TABLE IF NOT EXISTS raw_round_files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    sha1 TEXT NOT NULL,
    file_mtime TEXT,
    content BLOB NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS projection_cursor_files (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    last_round_file_id INTEGER NOT NULL DEFAULT 0
);

-- GSPro's own per-shot records, from currentRound.dat snapshots. gspro_round_id is
-- GSPro.db's Round.ID, not always our rounds.round_id; link to our shots
-- by course + hole + ball_speed (= shots.launch_speed). Positions/distances are metres.
CREATE TABLE IF NOT EXISTS gspro_shots (
    shot_id TEXT PRIMARY KEY,
    gspro_round_id INTEGER,
    course_key TEXT,
    player_name TEXT,
    user_guid TEXT,
    hole INTEGER,
    hole_par INTEGER,
    hole_shot INTEGER,
    hole_result INTEGER,
    shot_result INTEGER,
    global_shot_number INTEGER,
    ball_speed REAL,
    distance_to_pin REAL,
    total_distance REAL,
    starting_surface INTEGER,
    ending_surface INTEGER,
    start_x REAL, start_y REAL, start_z REAL,
    end_x REAL, end_y REAL, end_z REAL,
    club_index INTEGER,
    is_putt INTEGER,
    is_gimme INTEGER,
    is_holed INTEGER,
    captured_at TEXT
);

-- Raw capture table written by hud_collector.py; created here too.
CREATE TABLE IF NOT EXISTS raw_hud_frames (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    region TEXT NOT NULL,
    captured_epoch REAL NOT NULL,
    created_at TEXT NOT NULL,
    screen_w INTEGER, screen_h INTEGER,
    x INTEGER, y INTEGER, w INTEGER, h INTEGER,
    sha1 TEXT,
    png BLOB    -- NULL: started changing (sha1 NULL) or a repeat of the picture with that sha1
);
CREATE INDEX IF NOT EXISTS raw_hud_frames_sha1 ON raw_hud_frames (sha1);

CREATE TABLE IF NOT EXISTS projection_cursor_hud (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    last_hud_frame_id INTEGER NOT NULL DEFAULT 0
);

-- One row per raw_hud_frames row: what the strip said (mcp/hud_read.py).
-- status: ok | moving (the strip stopped holding still: panel hidden, scene
-- behind it, an animation) | no_panel | blank | fading | unknown_glyph |
-- unparsed | no_templates (none for this screen size yet) | no_reader.
-- up_deg: + = UP, - = DOWN; right_deg: + = RIGHT, - = LEFT, as GSPro shows.
-- wind_dir_deg: where the arrow points, clockwise from straight up (0 = toward
-- the target, 180 = toward the golfer), relative to the aim line. Checked
-- 2026-11-09 against GSPro's Direction slider at 16:9: its four quarter points
-- read 181 / 272 / 2 / 91, each within 2 degrees; in-between angles unchecked.
-- Region ob (GSPro's centre dialog): status ok means a dialog is up; text is
-- its title, ob_visible = it is "You have hit OB!", mulligan = its Mulligan
-- button is offered (NULL: could not tell). status no_panel = no dialog. The
-- newest ob row is the dialog's current state (a controller reads it).
CREATE TABLE IF NOT EXISTS hud_readings (
    frame_id INTEGER PRIMARY KEY,
    region TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    status TEXT NOT NULL,
    text TEXT,
    match REAL,
    up_deg REAL,
    right_deg REAL,
    wind_speed REAL,
    wind_unit TEXT,
    wind_dir_deg REAL,
    ob_visible INTEGER,
    mulligan INTEGER
);
CREATE INDEX IF NOT EXISTS hud_readings_region_time ON hud_readings (region, captured_at);

-- The HUD in effect when each shot was fired: the latest reading of each
-- region at or before shots.fired_at. *_status says why a value is missing
-- (moving = the panel was not showing a still value at the strike).
-- A value can be recovered: when the newest reading at the strike was moving or
-- fading, the last ok reading before it is used if nothing but moving / fading
-- rows followed it (and it is not older than HUD_RECOVER_MAX_AGE_S). *_status
-- stays that of the newest reading, so a recovered value reads status moving
-- or fading with a value present; *_age_s is how old the value was at the strike.
CREATE TABLE IF NOT EXISTS shot_conditions (
    shot_id INTEGER PRIMARY KEY,
    fired_at TEXT,
    lie_frame_id INTEGER,
    lie_status TEXT,
    up_deg REAL,
    right_deg REAL,
    wind_frame_id INTEGER,
    wind_status TEXT,
    wind_speed REAL,
    wind_unit TEXT,
    wind_dir_deg REAL,
    lie_age_s REAL,
    wind_age_s REAL
);

-- A course's parsed files, one set per course_version (see course_version()). Parsed once, from the
-- copies mcp/course_collector.py stored, so history never reads a newer course. Positions are
-- GSPro world coordinates (metres). status: ok | no_gkd (no .GKD captured) | unreadable.
CREATE TABLE IF NOT EXISTS course_versions (
    course_version TEXT PRIMARY KEY,
    course TEXT,
    status TEXT NOT NULL,
    gkd_sha1 TEXT,
    gkd_format REAL,          -- the .GKD's own "gkversion"
    course_name TEXT,         -- the .GKD's CourseName
    course_par INTEGER,
    hole_count INTEGER,
    display_name TEXT         -- the name GSPro shows: the .gspcrse.csv's CourseName row, else coursedetails.txt's first field
);

-- par_source: 'gspcrse.csv', 'coursedetails' or 'gkd' (the same order load_course_par reads them).
CREATE TABLE IF NOT EXISTS course_holes (
    course_version TEXT NOT NULL,
    hole INTEGER NOT NULL,
    par INTEGER,
    handicap_index INTEGER,
    par_source TEXT,
    PRIMARY KEY (course_version, hole)
);

-- Every tee box of a hole, and the points a tee shot is measured along. kind: tee | aim1 | aim2 |
-- green_center (the GKD stores the last three among the tees).
CREATE TABLE IF NOT EXISTS course_tees (
    course_version TEXT NOT NULL,
    hole INTEGER NOT NULL,
    tee_type TEXT NOT NULL,
    kind TEXT NOT NULL,
    enabled INTEGER,
    distance REAL,
    x REAL, y REAL, z REAL,
    PRIMARY KEY (course_version, hole, tee_type)
);

-- The hazard outlines of a course (water, bunkers...) as the .GKD lists them: one polygon per hazard,
-- its points in order. island_green marks a green surrounded by water.
CREATE TABLE IF NOT EXISTS course_hazards (
    course_version TEXT NOT NULL,
    hazard INTEGER NOT NULL,
    island_green INTEGER NOT NULL,
    point INTEGER NOT NULL,
    x REAL, z REAL,
    PRIMARY KEY (course_version, hazard, point)
);

-- The pin positions of a hole, one per day GSPro offers (GSPro uses one setting for every hole).
CREATE TABLE IF NOT EXISTS course_pins (
    course_version TEXT NOT NULL,
    hole INTEGER NOT NULL,
    day TEXT NOT NULL,
    x REAL, y REAL, z REAL,
    PRIMARY KEY (course_version, hole, day)
);

-- Where GSPro set a ball down, per round, in order (the log's "Placement height adjust" line).
-- Positions are GSPro world coordinates (metres).
CREATE TABLE IF NOT EXISTS ball_placements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    round_id INTEGER NOT NULL,
    x REAL, y REAL, z REAL,
    created_at TEXT
);

-- GSPro game settings from each Settings.vgs snapshot (rewritten at round setup).
-- A round's settings = the latest row with file_mtime before its first shot.
-- rotation_style: 0 = Classic (confirmed); other values not yet confirmed.
CREATE TABLE IF NOT EXISTS gspro_settings (
    file_id INTEGER PRIMARY KEY,   -- raw_round_files.id
    file_mtime TEXT,
    rotation_style INTEGER,
    play_mode INTEGER,
    captured_at TEXT
);

-- Each saved player profile's name and handicap, from every Settings.vgs snapshot (nothing else of the
-- profile is read). hcp is GSPro's own number: a golfer receiving 8 strokes is -8, a plus handicap 3 is 3.
-- A round's handicaps = the latest snapshot at or before its first shot, matched by name.
CREATE TABLE IF NOT EXISTS gspro_profiles (
    file_id INTEGER NOT NULL,      -- raw_round_files.id
    file_mtime TEXT,
    name TEXT NOT NULL,
    hcp INTEGER NOT NULL,
    use_gsphc INTEGER NOT NULL,
    use_cloud INTEGER NOT NULL,
    captured_at TEXT,
    PRIMARY KEY (file_id, name)
);

-- GSPro's own handicap strokes for a player on a hole: the log's "HCP: N stroke(s) adjusted" line, written
-- as the player holes out when the round counts handicaps (no line when it does not, and none seen for a
-- scratch player or the first player). hole is 1-based, player is GSPro's player index.
CREATE TABLE IF NOT EXISTS hole_pops (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    round_id INTEGER,
    hole INTEGER,
    player INTEGER,
    pops INTEGER,
    created_at TEXT
);
"""

# --- Regex patterns ---
# A course load names its .gkd, or (v4, 2026-11-08: replaying a course after End
# Round) only its .gspcrse; reading .gkd alone filed that round under the ended one.
# A course that ships as a Unity bundle (dpc_scottsdale_gsp, 2026-11-17) names only its
# .unity3d: its online round was filed under the round before it.
# The course is the folder the file is in: GSPro's courses can be kept anywhere (D:\Golf), not only in "Courses".
RE_COURSE = re.compile(r"Loading Course file .*[/\\]([^/\\]+)[/\\][^/\\]+\.(?:gkd|gspcrse|unity3d)\s*$")
RE_ROUND_ID = re.compile(r"DB Round Found:\s*(\d+)")
RE_LAUNCH = re.compile(
    r"LaunchExt Vars: sp ([\d.\-]+), el ([\d.\-]+), az ([\d.\-]+), "
    r"ts ([\d.\-]+), sa ([\d.\-]+), cy ([\d.\-]+), id (\d+)"
)
RE_BALLSPEED = re.compile(r"BallSpeed ([\d.\-]+)")
RE_MATERIAL = re.compile(r"Using Material (\w+)")
# Public Beta drops the standalone "Using Material X" line; surface is still
# recoverable from the magnitude line that's always present.
RE_MATERIAL_FALLBACK = re.compile(r"magnitude:.*?\|\s*material (\w+)\s*\|")
RE_ROLL = re.compile(r"Roll dist ft([\d.\-]+)")
RE_HAZARD = re.compile(r"Haz entry Point|Role in to Hazard")
RE_HAZARD_NUMBER = re.compile(r"Single Hazard Hit detected at point .*? Hazard Number (\d+)")
RE_HIT_WATER = re.compile(r"^Hit_water\s*$")
RE_ERROR_ANGLE = re.compile(r"CORRECTED\s*,\s*ErrorAngle = ([\d.\-]+)")
RE_POS = re.compile(r"Data for selected player: X ([\d.\-]+) Y ([\d.\-]+) Z ([\d.\-]+)")
# "Selecting shot for player" precedes RE_POS/RE_TDIST and names whose ball they
# describe — the player hitting NEXT, which is not always the one who just hit.
RE_SELECT_PLAYER = re.compile(r"Selecting shot for player:\s*(\d+)")
# Ball at rest on the green. "Using Material" is the first-bounce surface, so it
# misses roll-ons and counts roll-offs. Only logged in auto-putt rounds; real-putt
# rounds are covered in insert_shot (a putt means the previous shot was on the green).
RE_BALL_PIN_SAME = re.compile(r"Ball and Pin on the same surface")
# Scramble: after a pick, GSPro copies the chosen ball to each of the picker's
# teammates with this line — the only place team membership shows up in the log.
RE_TEAMMATE = re.compile(r"SelectShot Updating teammate score: player (\d+)")
RE_PUTTING_MODE = re.compile(r"LaunchExt - Putting Mode")
RE_CUP_DIST = re.compile(r"Distance to cup = (\d+)mm")
RE_HOLE_OUT = re.compile(r"^Hole out !!!\s*$")
RE_HOLE_OUT_VARIANT = re.compile(r"(Hole out .+!!!|Dead Center pin hit Hole out)")  # the second has no "!!!"
RE_ACTIVE_PLAYER = re.compile(
    r"ActivePlayer:\s*(\d+)\s+currentHole:\s*(\d+)\s+strokes:\s*(-?\d+)\s+Previous Score:\s*(-?\d+)"
)
# "HCP: 2 strokes adjusted" (singular for 1): GSPro's handicap strokes for the ActivePlayer line just before it.
RE_HCP_ADJUST = re.compile(r"^HCP:\s*(-?\d+)\s+strokes?\s+adjusted")
RE_HAZ_ENTRY = re.compile(r"^Haz entry Point")
RE_LANDED = re.compile(r"Using Material |magnitude:.*\| material |Roll dist ft|^Hit_water")
RE_TEAM_SELECT_SHOWN = re.compile(r"DoNotShowTeamSelectShotCheck: False")
RE_QUICK_SELECT = re.compile(r"Quick Selecting Shot For:")
RE_TDIST = re.compile(r"Logging tdist:\s*([\d.\-]+)\s+and ActiveGameGimmieDistance:\s*([\d.\-]+)")
RE_HOLES_ARRAY = re.compile(r'^\[\{"active"')
RE_ROUND_COMPLETE = re.compile(r"Round Is Complete")
# Logged once at launch. Every round started after it is from that build.
RE_GSPRO_VERSION = re.compile(r"^GSPro Version: (\S+)")
# GSPro sets a ball down: "Placement height adjust: Ball V3 (x, y, z) Player XYZ x,y,z". The first one
# sitting on a tee box names the tee box the round is played from (context layer).
RE_PLACEMENT = re.compile(r"Placement height adjust: .*Player XYZ ([\d.\-]+),([\d.\-]+),([\d.\-]+)")
RE_END_ROUND_BUTTON = re.compile(r"End Round Button Click")
# v4 / Public Beta: another round on the same course, with no course load. Logged
# only after "Round Is Complete" (the bot's next round; GSPro's own spelling).
# Not "ResetCriticalRoundVaraibles", which fires on every round end and range load.
RE_RESET_ROUND = re.compile(r"^\s*ResetRoundVaraibles\s*$")
RE_ALL_HOLED = re.compile(r"AllPlayersHoledOut")
RE_CONCEDE = re.compile(r"Concede New Active Player")
RE_AUTO_PUTT = re.compile(r"(\S+) Auto putt with (\d+) putt")
RE_CUP_HIT = re.compile(r"Cup hit off Center ([\d.\-]+)")
RE_PUTT_VECTOR_LIVE = re.compile(
    r"opt- puttVector \(([\d.\-]+), ([\d.\-]+), ([\d.\-]+)\)\s*,\s*([\d.\-]+)"
)
RE_PUTT_VECTOR_READ = re.compile(
    r"TestPuttVector \(([\d.\-]+), ([\d.\-]+), ([\d.\-]+)\)\s*,\s*([\d.\-]+)"
)
RE_SHOT_WAYPOINTS = re.compile(
    r"SCM_ShotWPPos0: \(([\d.\-]+), ([\d.\-]+), ([\d.\-]+)\)"
    r"(?: ShotWPPos1: \(([\d.\-]+), ([\d.\-]+), ([\d.\-]+)\))?"
    r" pinPos: \(([\d.\-]+), ([\d.\-]+), ([\d.\-]+)\)"
)


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def connect_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode=WAL;")
    # GSPro can spam the log (a Unity grass-shader exception loop hit ~900
    # lines/second on 2026-09-15), and the writers then collide: the projector
    # died with "database is locked" mid-league. Wait instead of failing.
    conn.execute("PRAGMA busy_timeout=30000;")
    conn.executescript(RAW_EVENTS_SCHEMA)
    conn.executescript(STRUCTURED_SCHEMA)
    identity.ensure_schema(conn)
    conn.executescript(live_state.SCHEMA)
    conn.executescript(host_names.SCHEMA)
    # Migrate old single-cursor schema to the two-cursor schema
    for col in ("last_release_event_id", "last_beta_event_id"):
        try:
            conn.execute(
                f"ALTER TABLE projection_cursor ADD COLUMN {col} INTEGER NOT NULL DEFAULT 0"
            )
        except sqlite3.OperationalError:
            pass
    # wire_collector adds these via ALTER TABLE; define them here too so they're
    # present even before wire_collector has run.
    for col, coltype in (("club_speed", "REAL"), ("club_path", "REAL"), ("club_name", "TEXT"),
                         ("fired_at", "TEXT"), ("on_green", "INTEGER"),
                         ("team", "INTEGER"), ("scramble_chosen", "INTEGER")):
        try:
            conn.execute(f"ALTER TABLE shots ADD COLUMN {col} {coltype}")
        except sqlite3.OperationalError:
            pass
    for col, coltype in (("conceded", "INTEGER NOT NULL DEFAULT 0"), ("concede_score", "INTEGER")):
        try:
            conn.execute(f"ALTER TABLE hole_events ADD COLUMN {col} {coltype}")
        except sqlite3.OperationalError:
            pass
    for col in ("gspro_version", "course_version"):
        try:
            conn.execute(f"ALTER TABLE rounds ADD COLUMN {col} TEXT")
        except sqlite3.OperationalError:
            pass
    try:
        conn.execute("ALTER TABLE round_holes ADD COLUMN geo_source TEXT")
    except sqlite3.OperationalError:
        pass
    try:
        conn.execute("ALTER TABLE course_versions ADD COLUMN display_name TEXT")
    except sqlite3.OperationalError:
        pass
    for col in ("lie_age_s", "wind_age_s"):  # shot_conditions from before recovery
        try:
            conn.execute(f"ALTER TABLE shot_conditions ADD COLUMN {col} REAL")
        except sqlite3.OperationalError:
            pass
    for col in ("ob_visible", "mulligan"):  # hud_readings from before the ob region
        try:
            conn.execute(f"ALTER TABLE hud_readings ADD COLUMN {col} INTEGER")
        except sqlite3.OperationalError:
            pass
    conn.commit()
    return conn


def par_from_csv_text(text: str) -> dict:
    """{hole: (par, handicap_index)} from a .gspcrse.csv's text (tab separated: a HOLE row of
    hole numbers, then Par and Index rows)."""
    rows = [line.rstrip("\n").split("\t") for line in text.splitlines()]
    hole_columns = {}
    par_row = index_row = None
    for row in rows:
        label = row[0].strip() if row else ""
        if label == "HOLE":
            for i, cell in enumerate(row):
                cell = cell.strip()
                if cell.isdigit():
                    hole_columns[i] = int(cell)
        elif label == "Par":
            par_row = row
        elif label == "Index":
            index_row = row
    result = {}
    for col, hole in hole_columns.items():
        try:
            par = int(par_row[col].strip())
        except (IndexError, ValueError, TypeError):
            continue
        handicap_index = None
        if index_row:
            try:
                handicap_index = int(index_row[col].strip())
            except (IndexError, ValueError, TypeError):
                pass
        result[hole] = (par, handicap_index)
    return result


def par_from_details_text(text: str) -> dict:
    """{hole: (par, None)} from coursedetails.txt's text (pipe separated, pars in fields 8-25)."""
    result = {}
    for i, val in enumerate(text.split("|")[8:26], start=1):
        try:
            result[i] = (int(val.strip()), None)
        except ValueError:
            pass
    return result


def name_from_csv_text(text: str) -> str:
    """The course's own name, with its spaces and capitals ("Johnny Goodman", not the folder slug
    "johnnygoodman_gsp"): the CourseName row of a .gspcrse.csv. "" if it has none."""
    for line in text.splitlines():
        parts = line.split("\t")
        if parts[0].strip() == "CourseName" and len(parts) > 1 and parts[1].strip():
            return parts[1].strip()
    return ""


def name_from_details_text(text: str) -> str:
    """The first pipe-separated field of coursedetails.txt."""
    return text.split("|")[0].strip()


def load_course_par(course_slug: str) -> dict:
    """Read {hole: (par, handicap_index)} from the course's .gspcrse.csv,
    falling back to coursedetails.txt when no CSV is present."""
    course_dir = COURSES_DIR / course_slug
    matches = list(course_dir.glob("*.gspcrse.csv")) if course_dir.is_dir() else []

    if matches:
        result = par_from_csv_text(matches[0].read_text(errors="replace"))
        if result:
            return result

    details = course_dir / "coursedetails.txt"
    if details.exists():
        result = par_from_details_text(details.read_text(errors="replace"))
        if result:
            return result

    return {}


def synthetic_round_id(base_round_id: int, course_slug: str) -> int:
    suffix = zlib.crc32(f"{base_round_id}:{course_slug}".encode()) % 1_000_000
    # Back-to-back synthetic rounds chain off each other; anchor on the original
    # DB round number so the ID doesn't grow 10^6x per round and overflow int64.
    root = abs(base_round_id)
    while root >= 1_000_000:
        root //= 1_000_000
    return -(root * 1_000_000 + suffix)


def course_files_at(cur, course_slug, started_at):
    """The captured course files in effect when a round started: per file, the latest capture made
    at or before `started_at`; failing that the earliest capture, when the file's own modified time
    shows it was already in place (the collector started after the round, but the file had not
    changed). A file changed after the start, and never captured before it, is left out rather than
    guessed. [(name, sha1, size, mtime, row_id)], by name."""
    if not course_slug or not started_at:
        return []
    try:
        rows = cur.execute(
            "SELECT name, sha1, size, file_mtime, created_at, id FROM raw_course_files "
            "WHERE course = ? COLLATE NOCASE ORDER BY name, id", (course_slug,)).fetchall()
    except sqlite3.OperationalError:
        return []       # no course collector has ever run
    by_name = {}
    for name, sha1, size, mtime, created, rid in rows:
        by_name.setdefault(name.lower(), []).append((name, sha1, size, mtime, created, rid))
    picked = []
    for key in sorted(by_name):
        versions = by_name[key]
        before = [v for v in versions if v[4] <= started_at]
        pick = before[-1] if before else (versions[0] if versions[0][3] <= started_at else None)
        if pick:
            picked.append((pick[0], pick[1], pick[2], pick[3], pick[5]))
    return picked


def course_version(cur, course_slug, started_at):
    """Which version of a course's files a round started on: a short hash over the files from
    course_files_at, or None when none were captured. Only content and size/time go into the hash,
    never when it was captured, so the same files are the same version wherever and whenever they
    were seen."""
    picked = course_files_at(cur, course_slug, started_at)
    if not picked:
        return None
    parts = ["%s|%s" % (n.lower(), sha1 if sha1 else "%d@%s" % (size, mtime))
             for n, sha1, size, mtime, _ in picked]
    return hashlib.sha1(chr(10).join(parts).encode()).hexdigest()[:16]


def _tee_kind(tee_type):
    return {"AimPoint1": "aim1", "AimPoint2": "aim2", "GreenCenterPoint": "green_center"}.get(tee_type, "tee")


def project_course(cur, version, course_slug, picked):
    """Parse the captured copies of a course's files into the course_* tables, once per version.
    Reads stored bytes only, never the disk. Which par source wins: .gspcrse.csv, then
    coursedetails.txt, then the .GKD's own Par/Index, the order load_course_par uses."""
    if not version or cur.execute("SELECT 1 FROM course_versions WHERE course_version=?", (version,)).fetchone():
        return

    def text(row_id):
        blob = cur.execute("SELECT content FROM raw_course_files WHERE id=?", (row_id,)).fetchone()
        return zlib.decompress(blob[0]).decode("utf-8", errors="replace") if blob and blob[0] else None

    csv_text = details_text = gkd_text = gkd_sha1 = None
    for name, sha1, size, mtime, row_id in picked:
        low = name.lower()
        if low.endswith(".gspcrse.csv") and csv_text is None:
            csv_text = text(row_id)
        elif low == "coursedetails.txt":
            details_text = text(row_id)
        elif low.endswith(".gkd") and gkd_text is None:
            gkd_text, gkd_sha1 = text(row_id), sha1

    gkd, status = None, "no_gkd"
    if gkd_text is not None:
        try:
            gkd = json.loads(gkd_text)
            status = "ok" if isinstance(gkd, dict) else "unreadable"
        except ValueError:
            status = "unreadable"
        if status != "ok":
            gkd = None
    holes = (gkd or {}).get("Holes", [])
    gkd_pars = {h["HoleNumber"]: (h.get("Par"), h.get("Index")) for h in holes if "HoleNumber" in h}
    par_source, pars = None, {}
    for source, parsed in (("gspcrse.csv", par_from_csv_text(csv_text) if csv_text else {}),
                           ("coursedetails", par_from_details_text(details_text) if details_text else {}),
                           ("gkd", {h: v for h, v in gkd_pars.items() if v[0] is not None})):
        if parsed:
            par_source, pars = source, parsed
            break

    display = (name_from_csv_text(csv_text) if csv_text else "") or (
        name_from_details_text(details_text) if details_text else "")
    cur.execute("INSERT INTO course_versions (course_version, course, status, gkd_sha1, gkd_format, "
                "course_name, course_par, hole_count, display_name) VALUES (?,?,?,?,?,?,?,?,?)",
                (version, course_slug, status, gkd_sha1, (gkd or {}).get("gkversion"),
                 (gkd or {}).get("CourseName"), (gkd or {}).get("CoursePar"), len(holes) if gkd else None,
                 display or None))
    for i, hz in enumerate((gkd or {}).get("Hazards", [])):
        for j, c in enumerate(hz.get("coords", [])):
            cur.execute("INSERT OR REPLACE INTO course_hazards (course_version, hazard, island_green, point, x, z) "
                        "VALUES (?,?,?,?,?,?)", (version, i, int(bool(hz.get("islandGreen", False))), j,
                                                 c.get("x"), c.get("z")))
    for hole, (par, index) in sorted(pars.items()):
        cur.execute("INSERT INTO course_holes (course_version, hole, par, handicap_index, par_source) "
                    "VALUES (?,?,?,?,?)", (version, hole, par, index, par_source))
    for h in holes:
        n = h.get("HoleNumber")
        if n is None:
            continue
        for t in h.get("Tees", []):
            pos = t.get("Position")
            if not pos or not t.get("TeeType"):
                continue
            cur.execute("INSERT OR REPLACE INTO course_tees (course_version, hole, tee_type, kind, enabled, "
                        "distance, x, y, z) VALUES (?,?,?,?,?,?,?,?,?)",
                        (version, n, t["TeeType"], _tee_kind(t["TeeType"]), int(bool(t.get("Enabled", True))),
                         t.get("Distance"), pos.get("x"), pos.get("y"), pos.get("z")))
        for pin in h.get("Pins", []):
            pos = pin.get("Position")
            if pos and pin.get("Day"):
                cur.execute("INSERT OR REPLACE INTO course_pins (course_version, hole, day, x, y, z) "
                            "VALUES (?,?,?,?,?,?)", (version, n, pin["Day"], pos.get("x"), pos.get("y"), pos.get("z")))


def start_round(cur, conn, round_id, course_slug, started_at=None, gspro_version=None):
    # started_at is the raw log time, so --replay keeps real round times (the
    # dashboard picks the current round by recency).
    picked = course_files_at(cur, course_slug, started_at or now_iso())
    version = course_version(cur, course_slug, started_at or now_iso())
    cur.execute(
        "INSERT OR REPLACE INTO rounds (round_id, course, started_at, ended_at, gspro_version, "
        "course_version) "
        "VALUES (?, ?, COALESCE((SELECT started_at FROM rounds WHERE round_id=?), ?), NULL, "
        "COALESCE(?, (SELECT gspro_version FROM rounds WHERE round_id=?)), "
        "COALESCE(?, (SELECT course_version FROM rounds WHERE round_id=?)))",
        (round_id, course_slug, round_id, started_at or now_iso(), gspro_version, round_id,
         version, round_id),
    )
    project_course(cur, version, course_slug, picked)
    apply_course_par(cur, round_id)
    conn.commit()


def apply_course_par(cur, round_id):
    """Give the round's holes the par and handicap index of the course version it is played on,
    where it has none of its own."""
    cur.execute(
        "INSERT INTO round_holes (round_id, hole, par, handicap_index) "
        "SELECT r.round_id, h.hole, h.par, h.handicap_index FROM rounds r "
        "JOIN course_holes h ON h.course_version = r.course_version WHERE r.round_id = ? "
        "ON CONFLICT (round_id, hole) DO UPDATE SET par = COALESCE(par, excluded.par), "
        "handicap_index = COALESCE(handicap_index, excluded.handicap_index)", (round_id,))
    if cur.rowcount > 0:
        print(f"[course] round={round_id} par from the course files for {cur.rowcount} holes")


_course_files_seen = None     # the newest raw_course_files row already considered


def link_late_courses(cur, conn):
    """Tie rounds that started before their course's files were stored to the version captured
    since (course_files_at decides whether a later capture counts), and give them its par."""
    global _course_files_seen
    try:
        newest = cur.execute("SELECT MAX(id) FROM raw_course_files").fetchone()[0]
    except sqlite3.OperationalError:
        return      # no course collector has ever run
    if newest is None or newest == _course_files_seen:
        return
    waiting = cur.execute("SELECT round_id, course, started_at FROM rounds "
                          "WHERE course_version IS NULL AND course IS NOT NULL").fetchall()
    for round_id, course, started_at in waiting:
        version = course_version(cur, course, started_at)
        if version:
            project_course(cur, version, course, course_files_at(cur, course, started_at))
            cur.execute("UPDATE rounds SET course_version = ? WHERE round_id = ?", (version, round_id))
            apply_course_par(cur, round_id)
    conn.commit()
    _course_files_seen = newest


def apply_holes_array(cur, conn, round_id, line):
    """Write GSPro's end-of-round holes array (par, pin, tee per hole) to round_holes.
    The array always has 18 entries, one per hole in order, so the hole number is
    the position + 1; inactive holes (the nine not played) are skipped. strokeIdx is
    the stroke index among the holes played, not a hole number: inactive holes all
    carry 18, and keying on it put holes' pars and tees under other holes."""
    try:
        holes = json.loads(line)
        for hole, h in enumerate(holes, 1):
            if h.get("active"):
                cur.execute(
                    """INSERT INTO round_holes
                    (round_id, hole, par, pin_x, pin_y, pin_z, tee_x, tee_y, tee_z, geo_source)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'holes_array')
                    ON CONFLICT(round_id, hole) DO UPDATE SET
                        par=excluded.par,
                        pin_x=excluded.pin_x, pin_y=excluded.pin_y, pin_z=excluded.pin_z,
                        tee_x=excluded.tee_x, tee_y=excluded.tee_y, tee_z=excluded.tee_z,
                        geo_source='holes_array'""",
                    (
                        round_id, hole, h["par"],
                        h["pinPos"]["x"], h["pinPos"]["y"], h["pinPos"]["z"],
                        h["teePos"]["x"], h["teePos"]["y"], h["teePos"]["z"],
                    ),
                )
        conn.commit()
    except Exception as e:
        print(f"[warn] failed to parse holes array: {e}")


def solve_pin(pts):
    """The pin from shots at rest: (x, y, z, distance_to_pin metres) each. The log's
    distance is 3D, so take out the height difference to the shot nearest the pin
    and solve the circles in the ground plane by least squares. None unless the
    answer fits every shot to within 0.3 m (checked against GSPro's own pins on
    41 holes: within 0.05 m)."""
    pts = [p for p in pts if p[3] is not None and p[3] > 0.3 and p[0] is not None]
    if len(pts) < 3:
        return None  # two circles cross twice
    yc = min(pts, key=lambda p: p[3])[1]
    q = [(x, z, math.sqrt(max(d * d - (y - yc) ** 2, 0.0))) for x, y, z, d in pts]
    x0, z0, d0 = q[0]
    rows = [(2 * (x - x0), 2 * (z - z0), x * x - x0 * x0 + z * z - z0 * z0 - (d * d - d0 * d0))
            for x, z, d in q[1:]]
    a11 = sum(r[0] * r[0] for r in rows)
    a12 = sum(r[0] * r[1] for r in rows)
    a22 = sum(r[1] * r[1] for r in rows)
    b1 = sum(r[0] * r[2] for r in rows)
    b2 = sum(r[1] * r[2] for r in rows)
    det = a11 * a22 - a12 * a12
    if abs(det) < 1e-9 * (a11 + a22) ** 2:
        return None  # shots in a line: the pin could be either side
    pin = ((b1 * a22 - b2 * a12) / det, yc, (a11 * b2 - a12 * b1) / det)
    if max(abs(math.dist(p[:3], pin) - p[3]) for p in pts) > 0.3:
        return None
    return pin


def fill_hole_geometry(cur, conn, round_id):
    """Tee and pin for holes the holes array did not give: v4 / Public Beta rounds
    never log the array, and a release round ended by the End Round button or a
    crash gets none. Tee = where GSPro's own record of the hole's first shot starts
    (currentRound.dat: 0.0 m from the array's tee wherever both exist). Pin = the
    `SCM_ShotWPPos` pin that fits the hole's shots exactly, else solved from them.
    Only fills what is empty; an array arriving later overwrites it all."""
    rnd = cur.execute("SELECT course, started_at FROM rounds WHERE round_id=?", (round_id,)).fetchone()
    if not rnd or not rnd[0]:
        return
    course, started = rnd
    waypoint_pins = cur.execute(
        "SELECT DISTINCT pin_x, pin_y, pin_z FROM shot_waypoints WHERE round_id=?", (round_id,)
    ).fetchall()
    holes = [h for (h,) in cur.execute(
        "SELECT DISTINCT hole FROM shots WHERE round_id=? AND hole IS NOT NULL ORDER BY hole", (round_id,))]
    filled = 0
    for hole in holes:
        tee = cur.execute(
            "SELECT start_x, start_y, start_z FROM gspro_shots WHERE lower(course_key)=lower(?) "
            "AND captured_at>=? AND hole=? AND hole_shot=1 AND start_x IS NOT NULL "
            "AND COALESCE(shot_result, 0)<>1 ORDER BY global_shot_number LIMIT 1",
            (course, started, hole),
        ).fetchone()
        pts = cur.execute(
            "SELECT x, y, z, distance_to_pin FROM shots WHERE round_id=? AND hole=? "
            "AND x IS NOT NULL AND distance_to_pin > 0.3 AND COALESCE(mulligan, 0)=0",
            (round_id, hole),
        ).fetchall()
        pin = next((p for p in waypoint_pins if pts
                    and max(abs(math.dist(s[:3], p) - s[3]) for s in pts) < 0.3), None)
        pin = pin or solve_pin(pts)
        if not tee and not pin:
            continue
        tee, pin = tee or (None, None, None), pin or (None, None, None)
        cur.execute(
            """INSERT INTO round_holes (round_id, hole, pin_x, pin_y, pin_z, tee_x, tee_y, tee_z, geo_source)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'shots')
            ON CONFLICT(round_id, hole) DO UPDATE SET
                pin_x=COALESCE(pin_x, excluded.pin_x), pin_y=COALESCE(pin_y, excluded.pin_y),
                pin_z=COALESCE(pin_z, excluded.pin_z),
                tee_x=COALESCE(tee_x, excluded.tee_x), tee_y=COALESCE(tee_y, excluded.tee_y),
                tee_z=COALESCE(tee_z, excluded.tee_z),
                geo_source=COALESCE(geo_source, 'shots')""",
            (round_id, hole, *pin, *tee),
        )
        filled += 1
    conn.commit()
    if filled:
        print(f"[round_end] tee/pin from shots for {filled} holes (no holes array)")


def selected_is_shooter(shot) -> bool:
    """False when GSPro selected a different player's ball, so the following
    position/tdist lines describe that player, not this shot."""
    sel, player = shot.get("selected_player"), shot.get("player")
    return sel is None or player is None or sel == player


def insert_shot(cur, conn, round_id, shot, event_ts=None):
    # Same running score, or identical shot data: GSPro sometimes re-logs a hole's
    # shots (duplicate-nine replay), and a gimme may already have raised the
    # original row's score, so the score alone no longer catches the copy.
    exists = cur.execute(
        "SELECT id, launch_speed, score, COALESCE(mulligan, 0), vla, total_spin FROM shots "
        "WHERE round_id=? AND player=? AND hole=? AND (score=? "
        "OR (launch_speed IS NOT NULL AND launch_speed=? AND distance_to_pin IS ?)) "
        "ORDER BY id DESC",
        (round_id, shot.get("player"), shot.get("hole"), shot.get("score"),
         shot.get("launch_speed"), shot.get("distance_to_pin")),
    ).fetchone()
    if exists:
        latest = cur.execute(
            "SELECT MAX(id) FROM shots WHERE round_id=? AND player=? AND hole=?",
            (round_id, shot.get("player"), shot.get("hole")),
        ).fetchone()[0]
        # An online round (SGT league) logs a JSON summary per shot, and that path keeps
        # one score-only row per player and hole. It lands before this shot's own tdist
        # line, so the real shot used to be dropped as a duplicate and the round had no
        # surface / on_green data at all -- GIR, FIR, CTP and proximity all came out empty
        # (2026-09-15). Replace the placeholder with the real thing instead.
        if shot.get("launch_speed") is not None and exists[1] is None:
            cur.execute("DELETE FROM shots WHERE id=?", (exists[0],))
        # A mulligan on v4 / the Public Beta: no "strokes: -1" line, the retake just
        # comes in at the same running score as the shot it replaces. A different
        # swing (launch data), straight after that player's last shot on the hole,
        # so not a re-logged copy. The replaced shot stays, flagged, as the release
        # build's mulligan rows do; the retake is the shot that counts (2026-11-05:
        # it used to be dropped as a duplicate, keeping the mulliganed ball instead).
        elif (exists[0] == latest and not exists[3] and exists[2] == shot.get("score")
              and shot.get("strokes", 0) >= 0 and exists[1] is not None
              and shot.get("launch_speed") is not None
              and (exists[1], exists[4], exists[5])
              != (shot.get("launch_speed"), shot.get("vla"), shot.get("total_spin"))):
            cur.execute("UPDATE shots SET mulligan=1 WHERE id=?", (exists[0],))
            print(f"[mulligan] player={shot.get('player')} hole={shot.get('hole')} "
                  f"shot {exists[0]} replaced by a retake")
        else:
            return
    cur.execute(
        """INSERT INTO shots
        (round_id, player, hole, distance_to_pin, surface, launch_speed, vla, hla,
         total_spin, spin_axis, ball_speed, carry, roll_ft,
         x, y, z, strokes, score, hazard, hazard_number, hazard_water, mulligan, putt,
         cup_distance_mm, holed, on_green, team, scramble_chosen,
         cup_hit_off_center, putt_vector_x, putt_vector_z, putt_vector_magnitude,
         corrected_error_angle, holeout_message, fired_at, created_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            round_id, shot.get("player"), shot.get("hole"), shot.get("distance_to_pin"),
            shot.get("surface"), shot.get("launch_speed"), shot.get("vla"), shot.get("hla"),
            shot.get("total_spin"), shot.get("spin_axis"),
            shot.get("ball_speed"), shot.get("carry"), shot.get("roll_ft"),
            shot.get("x"), shot.get("y"), shot.get("z"), shot.get("strokes"), shot.get("score"),
            int(bool(shot.get("hazard"))), shot.get("hazard_number"),
            int(bool(shot.get("hazard_water"))), int(shot.get("strokes", 0) < 0),
            int(bool(shot.get("putt"))), shot.get("cup_distance_mm"),
            int(bool(shot.get("holed"))),
            int(bool(shot.get("on_green") or shot.get("holed"))),
            shot.get("team"),
            None if "scramble_chosen" not in shot else int(bool(shot["scramble_chosen"])),
            shot.get("cup_hit_off_center"),
            shot.get("putt_vector_x"), shot.get("putt_vector_z"),
            shot.get("putt_vector_magnitude"), shot.get("corrected_error_angle"),
            shot.get("holeout_message"), shot.get("fired_at"), event_ts or now_iso(),
        ),
    )
    new_id = cur.lastrowid
    if shot.get("launch_speed") is not None:
        # Drop any leftover online-round placeholder for this player and hole: once a real
        # shot exists the log is the record, and a stale placeholder skews proximity/GIR.
        cur.execute(
            "DELETE FROM shots WHERE round_id=? AND player=? AND hole=? AND id<>? "
            "AND launch_speed IS NULL AND surface IS NULL",
            (round_id, shot.get("player"), shot.get("hole"), new_id),
        )
    if shot.get("putt"):
        # Real-putt rounds never log "Ball and Pin on the same surface"; a putt
        # means this player's previous shot on the hole finished on the green.
        cur.execute(
            "UPDATE shots SET on_green=1 WHERE id=(SELECT MAX(id) FROM shots "
            "WHERE round_id=? AND player=? AND hole=? AND id<?)",
            (round_id, shot.get("player"), shot.get("hole"), new_id),
        )
    conn.commit()
    print(f"[shot] player={shot.get('player')} hole={shot.get('hole')} "
          f"dist={shot.get('distance_to_pin')} score={shot.get('score')}")
    return new_id


def new_scramble_state() -> dict:
    return {
        "pending": [],       # shot blocks that ended without their own tdist line
        "team_pick": None,   # {"chosen": player, "mates": set()} while a pick is being copied
        "scramble": False,   # round is a team format (GSPro picks one ball per rotation)
        "teams": {},         # player -> team key
        "last_insert": None, # (shot id, player) of the last shot saved at its tdist line
        "gimme_row": None,   # that shot, when GSPro then conceded the putt (gimme)
    }


def new_prompt_state() -> dict:
    return {
        "prompt": None,         # {"id", "kind", "skip_ap"} while a dialog is open
        "prompt_landed": False, # the ball has landed since the last launch
        "prompt_counted": False,  # ... and GSPro has logged that shot's ActivePlayer line
        "prompt_ap": (None, None),  # (player, hole) of the latest ActivePlayer line
    }


def _close_prompt(state, cur, conn, event_ts):
    p = state["prompt"]
    if p:
        cur.execute("UPDATE screen_prompts SET closed_at=? WHERE id=?", (event_ts or now_iso(), p["id"]))
        conn.commit()
        state["prompt"] = None


def _open_prompt(state, cur, conn, event_ts, kind):
    _close_prompt(state, cur, conn, event_ts)
    # A hazard found before its shot's ActivePlayer line names the player when it comes.
    player, hole = (None, None) if kind == "hazard" and not state["prompt_counted"] else state["prompt_ap"]
    cur.execute(
        "INSERT INTO screen_prompts (round_id, kind, player, hole, opened_at) VALUES (?,?,?,?,?)",
        (state["round_id"], kind, player, hole, event_ts or now_iso()),
    )
    conn.commit()
    state["prompt"] = {"id": cur.lastrowid, "kind": kind, "skip_ap": player is None and kind == "hazard"}


def track_prompt(line: str, state: dict, cur, conn, event_ts: str = None):
    """Follow GSPro's on-screen dialogs that wait for a tap (the iPad switches to its
    UI tab for them). Watches lines only; never changes the shot state machine.

    Hazard / OB: "Haz entry Point" lines once the ball is down (GSPro also logs them
    in flight, right after launch, which is no dialog). The choice is logged as the
    next ActivePlayer line (the penalty stroke), or the next shot. GSPro writes the
    shot's own ActivePlayer line either just before or just after the hazard lines;
    when after, it is skipped. Every at-rest hazard in history (142) closed this way.
    Scramble: "SelectShotToUse" then "DoNotShowTeamSelectShotCheck: False" shows the
    team's pick; "Selecting shot for player" is the pick."""
    if "Shot Fired!" in line or RE_LAUNCH.search(line):
        _close_prompt(state, cur, conn, event_ts)
        state["prompt_landed"] = state["prompt_counted"] = False
    elif (RE_COURSE.search(line) or RE_ROUND_ID.search(line)
          or RE_ROUND_COMPLETE.search(line) or RE_END_ROUND_BUTTON.search(line)):
        _close_prompt(state, cur, conn, event_ts)
    elif RE_LANDED.search(line):
        state["prompt_landed"] = True
    elif RE_HAZ_ENTRY.match(line):
        if state["prompt"] is None and (state["prompt_landed"] or state["prompt_counted"]):
            _open_prompt(state, cur, conn, event_ts, "hazard")
    elif RE_TEAM_SELECT_SHOWN.search(line):
        _open_prompt(state, cur, conn, event_ts, "team_select")
    elif RE_SELECT_PLAYER.search(line) or RE_QUICK_SELECT.search(line):
        _close_prompt(state, cur, conn, event_ts)
    elif m := RE_ACTIVE_PLAYER.search(line):
        state["prompt_ap"] = (int(m.group(1)), int(m.group(2)) + 1)
        p = state["prompt"]
        if p and p["kind"] == "hazard":
            if p["skip_ap"]:
                p["skip_ap"] = False
                cur.execute("UPDATE screen_prompts SET player=?, hole=? WHERE id=?",
                            (*state["prompt_ap"], p["id"]))
                conn.commit()
            else:
                _close_prompt(state, cur, conn, event_ts)
        state["prompt_counted"] = True


def park_open_shot(state):
    """Hold on to a shot block that ended without its own tdist line instead of
    dropping it. Only scramble produces these: GSPro logs position and distance
    for the chosen ball alone, so the others are saved once the pick resolves."""
    shot = state["shot"]
    if shot and shot.get("player") is not None and "launch_speed" in shot:
        state["pending"].append(shot)
    state["shot"] = None


def finalize_team_pick(state, cur, conn):
    """Once GSPro has copied a scramble pick to the chosen player's teammates, save
    that team's shots from the rotation (the chosen ball and the ones not chosen)
    in the order they were hit, and record who is on the team. Another team's
    parked shots wait for their own pick."""
    pick = state["team_pick"]
    if not pick:
        return
    state["team_pick"] = None
    team = {pick["chosen"], *pick["mates"]}
    key = min(team)  # a team is keyed by its lowest player index
    for p in team:
        state["teams"][p] = key
        cur.execute(
            "INSERT OR REPLACE INTO round_teams (round_id, player, team) VALUES (?,?,?)",
            (state["round_id"], p, key),
        )
    mine = [s for s in state["pending"] if s.get("player") in team]
    state["pending"] = [s for s in state["pending"] if s.get("player") not in team]
    for s in sorted(mine, key=lambda s: s.get("fired_at") or ""):
        s.setdefault("scramble_chosen", False)
        s["team"] = key
        insert_shot(cur, conn, state["round_id"], s, s.get("last_ts"))
    conn.commit()


def flush_pending(state, cur, conn):
    """Save any parked shots before the round moves on, so none are dropped."""
    finalize_team_pick(state, cur, conn)
    if state["round_id"] is not None:
        for s in sorted(state["pending"], key=lambda s: s.get("fired_at") or ""):
            s["team"] = state["teams"].get(s.get("player"))
            insert_shot(cur, conn, state["round_id"], s, s.get("last_ts"))
    state["pending"] = []


def get_cursors(cur) -> tuple[int, int]:
    row = cur.execute(
        "SELECT last_release_event_id, last_beta_event_id FROM projection_cursor WHERE id=1"
    ).fetchone()
    return (row[0], row[1]) if row else (0, 0)


def set_cursors(cur, conn, release_id: int, beta_id: int):
    cur.execute(
        "INSERT OR REPLACE INTO projection_cursor (id, last_release_event_id, last_beta_event_id) "
        "VALUES (1, ?, ?)",
        (release_id, beta_id),
    )
    conn.commit()


def clear_projections(conn):
    """Wipe all structured tables so they can be rebuilt from raw_events."""
    cur = conn.cursor()
    for table in ("shots", "rounds", "round_holes", "round_players", "round_teams",
                  "hole_events", "hole_putts", "putt_reads", "shot_waypoints",
                  "screen_prompts", "gspro_shots", "gspro_settings", "gspro_profiles", "hole_pops",
                  "projection_cursor_files",
                  "hud_readings", "shot_conditions", "projection_cursor_hud",
                  "uid_index", "course_versions", "course_holes", "course_tees", "course_pins", "course_hazards",
                  "ball_placements", "live_state", "round_player_fallbacks"):  # entity_uids is permanent: it is what gives a replayed row its old uid
        cur.execute(f"DELETE FROM {table}")
    try:
        cur.execute("UPDATE club_readings SET matched_shot_id = NULL")
    except sqlite3.OperationalError:
        pass  # wire_collector not started yet
    set_cursors(cur, conn, 0, 0)
    print("[projector] cleared all structured tables")


def reconstruct_state_from_db(cur) -> dict:
    """Restore in-memory projection state from current DB contents so the
    projector can resume tailing without replaying from the beginning."""
    state = {
        "round_id": None, "shot": None, "last_hole": None,
        "last_player": None, "course_slug": None,
        "round_ended": False, "holes_raw": None, "holes_applied": False, "concede_burst": None,
        # Open Connect JSON player tracking (online multiplayer rounds)
        "oc_players": {},   # name -> player_index for this round
        "oc_scores": {},    # (player_index, hole) -> max currentHoleShotNum seen
        **new_scramble_state(),
        **new_prompt_state(),
    }
    row = cur.execute(
        "SELECT id, kind FROM screen_prompts WHERE closed_at IS NULL ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if row:
        state["prompt"] = {"id": row[0], "kind": row[1], "skip_ap": False}
    # The build is logged at launch, before the cursor: take the latest round's.
    row = cur.execute("SELECT gspro_version FROM rounds WHERE gspro_version IS NOT NULL "
                      "ORDER BY started_at DESC LIMIT 1").fetchone()
    state["gspro_version"] = row[0] if row else None
    row = cur.execute("""
        SELECT r.round_id, r.course, r.ended_at
        FROM rounds r
        LEFT JOIN shots s ON s.round_id = r.round_id
        GROUP BY r.round_id
        ORDER BY COALESCE(MAX(s.created_at), r.started_at) DESC
        LIMIT 1
    """).fetchone()
    if row:
        state["round_id"] = row[0]
        state["course_slug"] = row[1]
        state["round_ended"] = row[2] is not None
    if state["round_id"] is not None:
        row = cur.execute(
            "SELECT player, hole FROM shots WHERE round_id=? ORDER BY id DESC LIMIT 1",
            (state["round_id"],),
        ).fetchone()
        if row:
            state["last_player"] = row[0]
            state["last_hole"] = row[1]
        # A tee from the holes array means this round's array is in; a restart
        # between "Round Is Complete" and the array still applies it. Tees filled
        # from shots (geo_source 'shots') do not count. Rows from before geo_source
        # existed only ever came from the array.
        state["holes_applied"] = cur.execute(
            "SELECT 1 FROM round_holes WHERE round_id=? AND tee_x IS NOT NULL "
            "AND COALESCE(geo_source, 'holes_array')='holes_array' LIMIT 1",
            (state["round_id"],),
        ).fetchone() is not None
        # Rebuild OC player index map from round_players
        for rp in cur.execute(
            "SELECT player_index, name FROM round_players rp WHERE round_id=? AND NOT EXISTS "
            "(SELECT 1 FROM round_player_fallbacks f WHERE f.round_id = rp.round_id "
            "AND f.player_index = rp.player_index) ORDER BY player_index",
            (state["round_id"],),
        ).fetchall():
            state["oc_players"][rp[1]] = rp[0]
        # Rebuild OC max shot counts from shots
        for s in cur.execute(
            "SELECT player, hole, score FROM shots WHERE round_id=?",
            (state["round_id"],),
        ).fetchall():
            key = (s[0], s[1])
            state["oc_scores"][key] = max(state["oc_scores"].get(key, 0), s[2] + 1)
    return state


def new_round_state(state, round_id):
    """Everything per-round goes back to empty when a round starts."""
    state["round_id"] = round_id
    state["round_ended"] = False
    state["round_from_reset"] = False
    state["shot"] = None
    state["last_hole"] = None
    state["last_player"] = None
    state["concede_burst"] = None
    state["holes_raw"] = None
    state["holes_applied"] = False
    state["oc_players"] = {}
    state["oc_scores"] = {}
    state.update(new_scramble_state())


def track_pops(line: str, state: dict, cur, conn, event_ts: str = None):
    """Record GSPro's handicap strokes. The `HCP:` line names no player or hole: it belongs to the
    ActivePlayer line just before it, which is remembered here and nowhere else."""
    if m := RE_ACTIVE_PLAYER.search(line):
        state["pops_ap"] = (int(m.group(1)), int(m.group(2)) + 1)
    elif (m := RE_HCP_ADJUST.match(line)) and state.get("pops_ap") and state.get("round_id") is not None:
        player, hole = state["pops_ap"]
        cur.execute("INSERT INTO hole_pops (round_id, hole, player, pops, created_at) VALUES (?,?,?,?,?)",
                    (state["round_id"], hole, player, int(m.group(1)), event_ts or now_iso()))
        conn.commit()


def saved_round_known(cur, round_id, course) -> bool:
    """Whether the copy of GSPro.db's Round table holds the saved round the log just named. Without it
    (round_file_collector never ran) a new round cannot be told from a resumed one."""
    return cur.execute("SELECT 1 FROM raw_gspro_rounds WHERE course = ? COLLATE NOCASE AND gspro_id = ? LIMIT 1",
                       (course, round_id)).fetchone() is not None


def _utc_second(ts: str, offset_s: int) -> str:
    """An event time moved by offset_s, written the way raw_gspro_rounds.created_utc is."""
    return (datetime.fromisoformat(ts) + timedelta(seconds=offset_s)).astimezone(timezone.utc).isoformat(
        timespec="seconds")


def open_gspro_round(state, cur, conn, new_round_id: int, started_at: str = None):
    """Make GSPro's round new_round_id the one in play."""
    if state["round_id"] is not None and state["round_id"] < 0:
        leftover = cur.execute(
            "SELECT COUNT(*) FROM shots WHERE round_id=?", (state["round_id"],)
        ).fetchone()[0]
        if leftover == 0:
            cur.execute("DELETE FROM rounds WHERE round_id=?", (state["round_id"],))
            cur.execute("DELETE FROM round_holes WHERE round_id=?", (state["round_id"],))
            # what was set down before the real id was known belongs to the real round
            cur.execute("UPDATE ball_placements SET round_id=? WHERE round_id=?",
                        (new_round_id, state["round_id"]))
            conn.commit()
            print(f"[round_start] cleaned up empty phantom round_id={state['round_id']}")
    elif (
        state["round_id"] is not None
        and state["round_id"] > 0
        and state["round_id"] != new_round_id
        and not state["round_ended"]
    ):
        # A real prior round is still open — close it before switching contexts.
        # This happens when GSPro starts a new DB round without emitting a round-end
        # event for the previous one (e.g. course change mid-session, or the round was
        # abandoned and GSPro was relaunched).
        open_check = cur.execute(
            "SELECT ended_at FROM rounds WHERE round_id=?", (state["round_id"],)
        ).fetchone()
        if open_check and open_check[0] is None:
            last_shot_ts = cur.execute(
                "SELECT MAX(created_at) FROM shots WHERE round_id=?", (state["round_id"],)
            ).fetchone()[0]
            close_ts = last_shot_ts or now_iso()
            cur.execute(
                "UPDATE rounds SET ended_at=? WHERE round_id=?",
                (close_ts, state["round_id"]),
            )
            conn.commit()
            print(
                f"[round_start] auto-closed orphan round_id={state['round_id']} "
                f"ended_at={close_ts} (new round {new_round_id} starting)"
            )
    new_round_state(state, new_round_id)
    start_round(cur, conn, state["round_id"], state["course_slug"], started_at,
                state.get("gspro_version"))
    print(f"[round_start] round_id={state['round_id']} course={state['course_slug']}")


def settle_saved_round(line: str, state: dict, cur, conn, event_ts: str):
    """After "DB Round Found: N": GSPro adds a Round row when a new round is started. A new row for
    the course makes that row's ID the round; play with no new row is taken as the resume of N (no
    resumed round has been captured yet). Picking another course drops the question. (Held in memory: a projector
    restarted in between files the round under the one its course load opened.)"""
    saved = state["saved_round"]
    course = RE_COURSE.search(line)
    if course and course.group(1).lower() != saved["course"].lower():
        state["saved_round"] = None
        return
    if not event_ts:
        return
    # Rows no later than this line, so a replay decides as live play did.
    new_id = cur.execute(
        "SELECT MAX(gspro_id) FROM raw_gspro_rounds WHERE course = ? COLLATE NOCASE "
        "AND created_utc BETWEEN ? AND ? AND gspro_id > ?",
        (saved["course"], _utc_second(saved["at"], -2), _utc_second(event_ts, 2), saved["id"])).fetchone()[0]
    playing = ("Shot Fired!" in line or RE_LAUNCH.search(line) or RE_ACTIVE_PLAYER.search(line)
               or RE_PLACEMENT.search(line) or RE_ROUND_COMPLETE.search(line)
               or RE_END_ROUND_BUTTON.search(line))
    if new_id is None and not playing:
        return
    state["saved_round"] = None
    flush_pending(state, cur, conn)
    open_gspro_round(state, cur, conn, new_id if new_id is not None else saved["id"], saved["at"])


def process_line(line: str, state: dict, cur, conn, event_ts: str = None):
    """Run one raw log line through the GSPro state machine."""
    if state.get("saved_round"):
        settle_saved_round(line, state, cur, conn, event_ts)
    track_prompt(line, state, cur, conn, event_ts)
    track_pops(line, state, cur, conn, event_ts)

    if m := RE_GSPRO_VERSION.match(line):
        state["gspro_version"] = m.group(1)
        # The line is not always ahead of the round (real_putts logs it hours in): a
        # build cannot change under a running GSPro, so it names the open round's too.
        if state.get("round_id") is not None:
            cur.execute("UPDATE rounds SET gspro_version=? WHERE round_id=? AND gspro_version IS NULL",
                        (m.group(1), state["round_id"]))
            conn.commit()
        return

    # An auto-concede (the hole picked up at GSPro's score limit) is followed by the
    # player's final running score; keep it for the "Concede New Active Player" line.
    if "Player Auto Concede" in line:
        state["auto_concede"] = {}
    elif "Shot Fired!" in line:
        state["auto_concede"] = None
    elif (state.get("auto_concede") is not None and (m := RE_ACTIVE_PLAYER.search(line))
            and int(m.group(3)) > 0):
        state["auto_concede"] = {"player": int(m.group(1)), "hole": int(m.group(2)) + 1,
                                 "score": int(m.group(4))}

    if m := RE_PLACEMENT.search(line):
        if state.get("round_id") is not None:
            cur.execute("INSERT INTO ball_placements (round_id, x, y, z, created_at) VALUES (?,?,?,?,?)",
                        (state["round_id"], float(m.group(1)), float(m.group(2)), float(m.group(3)),
                         event_ts or now_iso()))
        return

    if m := RE_COURSE.search(line):
        new_slug = m.group(1)
        if (state["round_id"] is not None and not state["round_ended"]
                and state["course_slug"] and new_slug.lower() != state["course_slug"].lower()):
            # A different course loading while a round is still open means that round
            # was abandoned without a round-end event — e.g. the PC froze mid-round
            # (round 322, 2026-09-14): the next round's shots were filed under it.
            # Close it (at its last shot, else now) so a new round starts below. A
            # resumed saved round logs "DB Round Found" right after its course load,
            # which replaces the synthetic round (empty phantoms are deleted).
            flush_pending(state, cur, conn)
            last_shot_ts = cur.execute(
                "SELECT MAX(created_at) FROM shots WHERE round_id=?", (state["round_id"],)
            ).fetchone()[0]
            if state.get("round_from_reset") and last_shot_ts is None:
                # A ResetRoundVaraibles round nobody played: GSPro went back to the
                # menu and on to another course. Not a round at all.
                cur.execute("DELETE FROM rounds WHERE round_id=?", (state["round_id"],))
                cur.execute("DELETE FROM round_holes WHERE round_id=?", (state["round_id"],))
                conn.commit()
                print(f"[round_start] dropped unplayed reset round_id={state['round_id']}")
            else:
                close_ts = last_shot_ts or event_ts or now_iso()
                cur.execute("UPDATE rounds SET ended_at=? WHERE round_id=? AND ended_at IS NULL",
                            (close_ts, state["round_id"]))
                conn.commit()
                print(f"[round_start] auto-closed abandoned round_id={state['round_id']} "
                      f"course={state['course_slug']} ended_at={close_ts} (course {new_slug} loading)")
            state["round_ended"] = True
        if state["round_id"] is None or state["round_ended"]:
            # Start a new synthetic round. The slug-equality guard has been removed:
            # back-to-back rounds on the same course (e.g. two league groups on
            # the same night) would otherwise be invisible.
            # No round at all yet (an empty database: a new install, or a replay
            # from the first line) used to start nothing, so a fresh round's shots
            # were stored with no round_id and never shown. Found 2026-10-02 by
            # the first test fixture; seeding from 0 gives it an ID like any other.
            new_round_state(state, synthetic_round_id(state["round_id"] or 0, new_slug))
            start_round(cur, conn, state["round_id"], new_slug, event_ts, state.get("gspro_version"))
            print(f"[round_start] (synthetic) round_id={state['round_id']} course={new_slug}")
        state["course_slug"] = new_slug
        return

    if RE_RESET_ROUND.match(line):
        # v4 starts another round on the same course without loading it again (the
        # swing bot's back-to-back rounds, 2026-11-06): until now its shots were
        # filed under the round that had just ended. Only after a round end; one
        # mid-round has never been seen and is left alone.
        if state["round_id"] is not None and state["round_ended"] and state["course_slug"]:
            flush_pending(state, cur, conn)
            new_round_state(state, synthetic_round_id(state["round_id"], state["course_slug"]))
            state["round_from_reset"] = True
            start_round(cur, conn, state["round_id"], state["course_slug"], event_ts,
                    state.get("gspro_version"))
            print(f"[round_start] (reset) round_id={state['round_id']} course={state['course_slug']}")
        return

    if m := RE_ROUND_ID.search(line):
        saved_id = int(m.group(1))
        flush_pending(state, cur, conn)
        state["saved_round"] = None
        if event_ts and state["course_slug"] and saved_round_known(cur, saved_id, state["course_slug"]):
            # GSPro logs this as soon as a course with a saved round is picked, whether that round is
            # then resumed or a new one started: wait to see which (settle_saved_round).
            state["saved_round"] = {"id": saved_id, "at": event_ts, "course": state["course_slug"]}
        else:
            open_gspro_round(state, cur, conn, saved_id, event_ts)
        return

    if RE_HOLES_ARRAY.match(line):
        # GSPro logs the holes array just AFTER "Round Is Complete", then repeats the
        # pair several times. It used to be held here and applied at the next round
        # end, so a round got the previous round's array (or none) and the ones that
        # followed were ignored (found 2026-10-02: 8 of 23 checked rounds had another
        # round's pars). Now it goes to the round that just ended, once. One logged
        # before the round end (never seen) is held until then.
        if state["round_id"] is None or state["holes_applied"]:
            return
        if state["round_ended"]:
            apply_holes_array(cur, conn, state["round_id"], line)
            state["holes_applied"] = True
        else:
            state["holes_raw"] = line
        return

    if RE_ROUND_COMPLETE.search(line) or RE_END_ROUND_BUTTON.search(line):
        if not state["round_ended"]:
            flush_pending(state, cur, conn)
            state["round_ended"] = True
            if state["holes_raw"]:
                apply_holes_array(cur, conn, state["round_id"], state["holes_raw"])
                state["holes_applied"] = True
            else:
                # Snapshots are read after each batch of lines; bring them up to
                # this moment first, or a replay fills from a file 20 minutes old.
                if event_ts:
                    while process_round_files(cur, conn, event_ts):
                        pass
                fill_hole_geometry(cur, conn, state["round_id"])
            cur.execute(
                "UPDATE rounds SET ended_at=? WHERE round_id=?", (event_ts or now_iso(), state["round_id"])
            )
            conn.commit()
            print(f"[round_end] round_id={state['round_id']}")
        return

    if RE_ALL_HOLED.search(line):
        finalize_team_pick(state, cur, conn)
        existing = cur.execute(
            "SELECT id FROM hole_events WHERE round_id=? AND hole=? AND player=?",
            (state["round_id"], state["last_hole"], state["last_player"]),
        ).fetchone()
        if not existing:
            cur.execute(
                "INSERT INTO hole_events (round_id, hole, player, created_at) VALUES (?, ?, ?, ?)",
                (state["round_id"], state["last_hole"], state["last_player"], event_ts or now_iso()),
            )
            conn.commit()
            print(f"[hole_complete] hole={state['last_hole']} player={state['last_player']}")
        return

    if RE_CONCEDE.search(line):
        # Q BOMB concede: burst ActivePlayer events updated state["concede_burst"],
        # AllPlayersHoledOut already wrote the hole_event. Here we:
        #   1. Insert a synthetic shot if no real shots exist (whole-hole skip)
        #   2. Always stamp conceded=1 + concede_score on the hole_event so the
        #      scoring formula can use the GSPro-assigned capped score instead of
        #      MAX(real_shots)+1 (handles MDB concede where real shots < cap).
        burst = state.get("concede_burst")
        if burst and state["round_id"] is not None:
            hole, player = burst["hole"], burst["player"]
            concede_score = burst["score"] + 1

            existing_shots = cur.execute(
                "SELECT COUNT(*) FROM shots WHERE round_id=? AND player=? AND hole=?",
                (state["round_id"], player, hole),
            ).fetchone()[0]
            if existing_shots == 0:
                cur.execute(
                    "INSERT INTO shots (round_id, player, hole, score, strokes, created_at) "
                    "VALUES (?,?,?,?,?,?)",
                    (state["round_id"], player, hole, burst["score"], burst["strokes"],
                     event_ts or now_iso()),  # raw log time, so --replay keeps recency right
                )

            existing_he = cur.execute(
                "SELECT id FROM hole_events WHERE round_id=? AND hole=? AND player=?",
                (state["round_id"], hole, player),
            ).fetchone()
            if existing_he:
                cur.execute(
                    "UPDATE hole_events SET conceded=1, concede_score=? WHERE id=?",
                    (concede_score, existing_he[0]),
                )
            else:
                cur.execute(
                    "INSERT INTO hole_events "
                    "(round_id, hole, player, created_at, conceded, concede_score) "
                    "VALUES (?,?,?,?,1,?)",
                    (state["round_id"], hole, player, event_ts or now_iso(), concede_score),
                )
            conn.commit()
            print(f"[concede] hole={hole} player={player} concede_score={concede_score} "
                  f"had_shots={existing_shots > 0}")
        elif (auto := state.get("auto_concede")) and state["round_id"] is not None:
            # No burst and no AllPlayersHoledOut: the others are still playing, so
            # this is the only sign the player's hole is over.
            if not cur.execute(
                "SELECT 1 FROM hole_events WHERE round_id=? AND hole=? AND player=?",
                (state["round_id"], auto["hole"], auto["player"]),
            ).fetchone():
                cur.execute(
                    "INSERT INTO hole_events "
                    "(round_id, hole, player, created_at, conceded, concede_score) "
                    "VALUES (?,?,?,?,1,?)",
                    (state["round_id"], auto["hole"], auto["player"], event_ts or now_iso(),
                     auto["score"] + 1),
                )
                conn.commit()
                print(f"[concede] hole={auto['hole']} player={auto['player']} "
                      f"concede_score={auto['score'] + 1} (auto)")
        state["concede_burst"] = None
        state["auto_concede"] = None
        return

    if m := RE_SHOT_WAYPOINTS.search(line):
        pin = (float(m.group(7)), float(m.group(8)), float(m.group(9)))
        if not cur.execute(
            "SELECT 1 FROM shot_waypoints WHERE round_id=? AND pin_x=? AND pin_y=? AND pin_z=?",
            (state["round_id"], *pin),
        ).fetchone():
            cur.execute(
                """INSERT INTO shot_waypoints
                (round_id, wp0_x, wp0_y, wp0_z, wp1_x, wp1_y, wp1_z, pin_x, pin_y, pin_z, created_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    state["round_id"],
                    float(m.group(1)), float(m.group(2)), float(m.group(3)),
                    float(m.group(4)) if m.group(4) else None,
                    float(m.group(5)) if m.group(5) else None,
                    float(m.group(6)) if m.group(6) else None,
                    *pin, event_ts or now_iso(),
                ),
            )
            conn.commit()
            print(f"[shot_waypoints] pin={pin} dogleg={m.group(4) is not None}")
        return

    if m := RE_PUTT_VECTOR_READ.search(line):
        cur.execute(
            "INSERT INTO putt_reads (round_id, hole, player, vector_x, vector_z, magnitude, created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (state["round_id"], state["last_hole"], state["last_player"],
             float(m.group(1)), float(m.group(3)), float(m.group(4)), event_ts or now_iso()),
        )
        conn.commit()
        return

    if m := RE_AUTO_PUTT.search(line):
        name = m.group(1)
        putts = int(m.group(2))
        if state["round_id"] is not None and state["last_player"] is not None:
            host_names.name_player(cur, state["round_id"], state["last_player"], name)
            if state["last_hole"] is not None:
                cur.execute(
                    "INSERT OR REPLACE INTO hole_putts (round_id, player, hole, putts) VALUES (?,?,?,?)",
                    (state["round_id"], state["last_player"], state["last_hole"], putts),
                )
            conn.commit()
            print(f"[player_name] player={state['last_player']} name={name} putts={putts}")
        return

    # Open Connect JSON player data: "[{"playerName":"...","ActiveHole":N,"currentHoleShotNum":N,...}]"
    # These are the only shot records for online multiplayer rounds. Register players and
    # maintain one shot row per (player, hole) with score = currentHoleShotNum - 1 so the
    # standard MAX(score)+1 formula in api.py produces the correct final hole score.
    if line.startswith('[{') and '"playerName"' in line and '"ActiveHole"' in line:
        if state["round_id"] is not None:
            try:
                data = json.loads(line)[0]
                pname = data.get("playerName")
                ahole_raw = data.get("ActiveHole")
                shotnum = data.get("currentHoleShotNum", 0)
                dist = float(data.get("startingDistanceToPin") or 0)
                if not pname or ahole_raw is None or shotnum == 0 or dist == 0.0:
                    return  # state-restoration sync event; skip
                # Use 1-indexed hole to match the standard text-format shot schema
                ahole = ahole_raw + 1
                oc_players = state["oc_players"]
                if pname not in oc_players:
                    oc_players[pname] = len(oc_players)
                    host_names.name_player(cur, state["round_id"], oc_players[pname], pname)
                    conn.commit()
                    print(f"[oc_player] {pname} -> index {oc_players[pname]}")
                pidx = oc_players[pname]
                # Players hitting on this sim have full rows from the log; the JSON
                # summary is only the record for the remote players.
                if cur.execute(
                    "SELECT 1 FROM shots WHERE round_id=? AND player=? AND hole=? "
                    "AND launch_speed IS NOT NULL",
                    (state["round_id"], pidx, ahole),
                ).fetchone():
                    return
                key = (pidx, ahole)
                if shotnum > state["oc_scores"].get(key, 0):
                    state["oc_scores"][key] = shotnum
                    score_val = shotnum - 1  # MAX(score)+1 in api.py gives shotnum
                    existing = cur.execute(
                        "SELECT id FROM shots WHERE round_id=? AND player=? AND hole=? "
                        "AND launch_speed IS NULL",
                        (state["round_id"], pidx, ahole),
                    ).fetchone()
                    if existing:
                        cur.execute("UPDATE shots SET score=?, distance_to_pin=? WHERE id=?",
                                    (score_val, dist, existing[0]))
                    else:
                        cur.execute(
                            "INSERT INTO shots (round_id, player, hole, distance_to_pin, score, created_at) "
                            "VALUES (?,?,?,?,?,?)",
                            (state["round_id"], pidx, ahole, dist, score_val, event_ts or now_iso()),
                        )
                    conn.commit()
            except Exception as e:
                print(f"[warn] OC JSON parse: {e}")
        return

    if "SelectShotToUse" in line or "Teammate found that was not the active player" in line:
        state["scramble"] = True  # a team format: GSPro picks one ball per rotation
        return

    if m := RE_TEAMMATE.search(line):
        if state["team_pick"]:
            state["team_pick"]["mates"].add(int(m.group(1)))
        return

    if "active user ball is within Gimmie distance" in line:
        if state["team_pick"]:
            state["team_pick"]["gimme"] = True
        elif state["last_insert"]:
            state["gimme_row"] = state["last_insert"]
        return

    # A shot block normally opens on "Shot Fired!", which GSPro logs right before
    # "LaunchExt Vars" for every launch-monitor swing (205/205 in round 360). Mouse
    # mode logs no "Shot Fired!" at all (2026-09-14), so every mouse shot was ignored:
    # open the block on the LaunchExt line too, unless Shot Fired already opened a
    # fresh one. (Mouse-mode "sp" is not a real ball speed — BallSpeed is.)
    launch_without_fired = (RE_LAUNCH.search(line) is not None
                            and (state["shot"] is None or "launch_speed" in state["shot"]))
    if "Shot Fired!" in line or launch_without_fired:
        finalize_team_pick(state, cur, conn)
        park_open_shot(state)
        state["gimme_row"] = None
        state["shot"] = {"fired_at": event_ts or now_iso()}
        state["concede_burst"] = None  # a real shot starting means no pending concede
        if not launch_without_fired:
            return
        # fall through so the LaunchExt line itself is parsed into the new block

    if state["shot"] is None:
        # Scramble pick inside gimme range: GSPro concedes the putt and logs the
        # team's new running score for the chosen player — carry it onto the
        # chosen ball's row (team max passes it to the teammates).
        pick = state["team_pick"]
        if (pick and pick.get("gimme") and (m := RE_ACTIVE_PLAYER.search(line))
                and int(m.group(1)) == pick["chosen"]):
            for s in state["pending"]:
                if s.get("scramble_chosen") and s.get("player") == pick["chosen"]:
                    s["score"] = max(s.get("score") or 0, int(m.group(4)))
        # Same in individual play: the conceded putt only shows up as GSPro's new
        # running score, logged after the shot was already saved.
        g = state["gimme_row"]
        if g and g[0] and (m := RE_ACTIVE_PLAYER.search(line)) and int(m.group(1)) == g[1]:
            cur.execute("UPDATE shots SET score = MAX(score, ?) WHERE id = ?", (int(m.group(4)), g[0]))
            conn.commit()
            state["gimme_row"] = None
        # Track ActivePlayer burst events that arrive between shots (e.g. during a
        # Q BOMB concede sequence) so we can recover the conceded hole and score.
        if m := RE_ACTIVE_PLAYER.search(line):
            state["last_hole"] = int(m.group(2)) + 1
            state["last_player"] = int(m.group(1))
            state["concede_burst"] = {
                "hole": state["last_hole"],
                "player": state["last_player"],
                "strokes": int(m.group(3)),
                "score": int(m.group(4)),  # Previous Score — MAX+1 gives the conceded total
            }
        return

    shot = state["shot"]
    shot["last_ts"] = event_ts  # when the block ended, for shots saved later (scramble)

    if m := RE_LAUNCH.search(line):
        shot["launch_speed"] = float(m.group(1))
        shot["vla"] = float(m.group(2))
        shot["hla"] = float(m.group(3))
        shot["total_spin"] = float(m.group(4))
        shot["spin_axis"] = float(m.group(5))
        shot["carry"] = float(m.group(6))
    elif m := RE_BALLSPEED.search(line):
        shot["ball_speed"] = float(m.group(1))
    elif m := RE_MATERIAL.search(line):
        shot["surface"] = re.sub(r"^TVG", "", m.group(1))
    elif "surface" not in shot and (m := RE_MATERIAL_FALLBACK.search(line)):
        shot["surface"] = re.sub(r"^TVG", "", m.group(1))
    elif m := RE_ROLL.search(line):
        shot["roll_ft"] = float(m.group(1))
    elif RE_HAZARD.search(line):
        shot["hazard"] = True
    elif m := RE_HAZARD_NUMBER.search(line):
        shot["hazard"] = True
        shot["hazard_number"] = int(m.group(1))
    elif RE_HIT_WATER.match(line):
        shot["hazard"] = True
        shot["hazard_water"] = True
    elif m := RE_ERROR_ANGLE.search(line):
        shot["corrected_error_angle"] = float(m.group(1))
    elif m := RE_CUP_HIT.search(line):
        shot["cup_hit_off_center"] = float(m.group(1))
    elif m := RE_PUTT_VECTOR_LIVE.search(line):
        shot["putt_vector_x"] = float(m.group(1))
        shot["putt_vector_z"] = float(m.group(3))
        shot["putt_vector_magnitude"] = float(m.group(4))
    elif RE_BALL_PIN_SAME.search(line):
        shot["on_green"] = True
    elif m := RE_SELECT_PLAYER.search(line):
        chosen = int(m.group(1))
        if state["pending"] or state["scramble"]:
            # Scramble pick. The position/tdist lines that follow describe the chosen
            # ball, so if it's an earlier player's, make that shot the open one.
            if shot.get("player") != chosen:
                idx = next((i for i in range(len(state["pending"]) - 1, -1, -1)
                            if state["pending"][i].get("player") == chosen), None)
                if idx is not None:
                    park_open_shot(state)
                    shot = state["shot"] = state["pending"].pop(idx)
            shot["scramble_chosen"] = True
            state["team_pick"] = {"chosen": chosen, "mates": set()}
        shot["selected_player"] = chosen
    elif m := RE_POS.search(line):
        if selected_is_shooter(shot):
            shot["x"], shot["y"], shot["z"] = (float(m.group(i)) for i in (1, 2, 3))
    elif RE_PUTTING_MODE.search(line):
        shot["putt"] = True
    elif m := RE_CUP_DIST.search(line):
        shot["cup_distance_mm"] = int(m.group(1))
    elif RE_HOLE_OUT.search(line):
        shot["holed"] = True
        shot["holeout_message"] = line.strip()
        shot["distance_to_pin"] = 0.0
        shot["pending_pin_hit_finalize"] = True
    elif m := RE_HOLE_OUT_VARIANT.search(line):
        shot["holed"] = True
        shot["holeout_message"] = m.group(1)
        shot["distance_to_pin"] = 0.0
        shot["pending_pin_hit_finalize"] = True
    elif m := RE_ACTIVE_PLAYER.search(line):
        shot["player"] = int(m.group(1))
        shot["hole"] = int(m.group(2)) + 1
        shot["strokes"] = int(m.group(3))
        shot["score"] = int(m.group(4))
        state["last_hole"] = shot["hole"]
        state["last_player"] = shot["player"]
        if shot.get("pending_pin_hit_finalize"):
            if state["scramble"]:
                # A holed ball ends the rotation with no pick logged: it's the team's
                # ball, and teammates who hit before it this rotation weren't chosen.
                shot["scramble_chosen"] = True
                key = state["teams"].get(shot["player"])
                mates = {p for p, t in state["teams"].items() if t == key} if key is not None else set()
                state["pending"].append(shot)
                state["team_pick"] = {"chosen": shot["player"], "mates": mates}
                finalize_team_pick(state, cur, conn)
            else:
                insert_shot(cur, conn, state["round_id"], shot, event_ts)
            if shot.get("holed") and state["round_id"] is not None:
                # AllPlayersHoledOut does not fire for real hole-outs, so we
                # write hole_events here to gate the scoreboard correctly.
                cur.execute(
                    "INSERT OR IGNORE INTO hole_events "
                    "(round_id, hole, player, created_at) VALUES (?,?,?,?)",
                    (state["round_id"], shot["hole"], shot["player"], event_ts or now_iso()),
                )
                conn.commit()
            state["shot"] = None
    elif m := RE_TDIST.search(line):
        tdist = float(m.group(1))
        gimme_dist = float(m.group(2))
        if selected_is_shooter(shot):
            shot["distance_to_pin"] = tdist
        if tdist < gimme_dist and state["round_id"] is not None:
            # Ball is within gimme range — GSPro auto-concedes the putt.
            # Record it in hole_putts (1 putt) for the putts stat in api.py.
            # Scoring uses MAX(s.score)+1 and does not touch hole_putts.
            player = shot.get("player", state.get("last_player"))
            hole   = shot.get("hole",   state.get("last_hole"))
            if player is not None and hole is not None:
                cur.execute(
                    "INSERT OR REPLACE INTO hole_putts (round_id, player, hole, putts) "
                    "VALUES (?,?,?,?)",
                    (state["round_id"], player, hole, 1),
                )
                conn.commit()
        if shot.get("scramble_chosen"):
            state["pending"].append(shot)  # saved with its team once the pick is copied
        else:
            state["last_insert"] = (insert_shot(cur, conn, state["round_id"], shot, event_ts),
                                    shot.get("player"))
        state["shot"] = None


def backfill_round_players(cur, conn, courses) -> int:
    """Name players from GSPro's own shot records for rounds the log never named.

    round_players is otherwise written from exactly two places: the auto-putt line
    ("X Auto putt with N putts", where the name is the capture group) and the Open
    Connect JSON of an online round. So a round played in REAL-PUTT mode recorded
    nobody at all -- no auto-putt lines, no names, while every other table filled
    in normally (found 2026-09-22 on round 351: 13 shots, 0 round_players).

    currentRound.dat names every shot whatever the putting mode. Match it to our
    shots on hole + ball speed (GSPro's BallSpeed is our launch_speed), the same
    join api.py's gspro_file_names uses, and let the name that matched most often
    win. Bounded by the round's own window -- start until the next round starts --
    so a replay of the same course cannot lend its names to another round.

    INSERT OR IGNORE: a name the log gave us directly always wins.
    """
    courses = [c.lower() for c in {c for c in courses if c}]
    if not courses:
        return 0
    marks = ",".join("?" * len(courses))
    rids = [r[0] for r in cur.execute(
        f"""SELECT DISTINCT s.round_id FROM shots s
            JOIN rounds r ON r.round_id = s.round_id
            WHERE lower(r.course) IN ({marks})
              AND NOT EXISTS ({host_names.STRONG % ("s.round_id", "s.player")})""",
        courses).fetchall()]

    named = 0
    for rid in rids:
        row = cur.execute(
            "SELECT course, started_at FROM rounds WHERE round_id = ?", (rid,)).fetchone()
        if not row or not row[1]:
            continue
        course, started = row
        nxt = cur.execute(
            "SELECT MIN(started_at) FROM rounds WHERE started_at > ?", (started,)).fetchone()[0]
        rows = cur.execute(
            """SELECT s.player, g.player_name, COUNT(*) AS n
               FROM shots s
               JOIN gspro_shots g
                 ON g.hole = s.hole AND ABS(g.ball_speed - s.launch_speed) < 0.01
                AND lower(g.course_key) = lower(?)
               WHERE s.round_id = ? AND s.launch_speed IS NOT NULL
                 AND g.player_name IS NOT NULL
                 AND g.captured_at >= ? AND (? IS NULL OR g.captured_at < ?)
               GROUP BY s.player, g.player_name
               ORDER BY n""",
            (course, rid, started, nxt, nxt)).fetchall()

        best = {}
        for player, name, _n in rows:
            best[player] = name   # ascending count, so the most frequent lands last
        for player, name in sorted(best.items()):
            host_names.name_player(cur, rid, player, name)
            print(f"[player_name] round={rid} player={player} name={name} (from currentRound.dat)")
            named += 1
    if named:
        conn.commit()
    return named


_next_file = None  # (cursor, capture time of the snapshot after it), see below
SKIP_RANGE = False  # --skip-range
_RE_ROUND_ID = re.compile(rb'"RoundID"\s*:\s*(-?\d+)')


def snapshot_round_id(content):
    """GSPro's RoundID from the start of a compressed currentRound.dat snapshot,
    without parsing it (None if not in the first 256 KB). A range session's
    snapshots grow with every shot -- a long swing-bot session left 3,533 of them,
    26 GB compressed, about 97% of the work of catching up its archive."""
    try:
        m = _RE_ROUND_ID.search(zlib.decompressobj().decompress(content, 262144))
    except zlib.error:
        return None
    return int(m.group(1)) if m else None


def process_round_files(cur, conn, until=None) -> bool:
    """Parse new currentRound.dat snapshots into gspro_shots: GSPro's own record of
    each shot (player name and ID, hole, start/end position and surface, gimme/
    putt/holed flags). Keyed on GSPro's ShotID, so each snapshot of the same round
    just refreshes its rows. Returns True if any snapshot was processed.

    until: only snapshots captured at or before this time -- the capture time of
    the last log line processed, while log lines are still waiting. Live, the two
    arrive together and this changes nothing. Catching up (--replay, or after the
    projector was down) it keeps the inputs in capture order: snapshots used to
    run 20 per 1000 log lines whatever their time: a full --replay used them all up
    in its first ~130k lines, before most rounds existed, so backfill_round_players
    named nobody in any real-putt round (shown 2026-10-02 on the test fixtures).

    Strictly in id order, stopping at the first snapshot from the future -- never
    filtering past it, which would move the cursor beyond it and skip it for good
    whenever capture times are not in id order (a DB assembled from fixtures)."""
    global _next_file
    row = cur.execute("SELECT last_round_file_id FROM projection_cursor_files WHERE id = 1").fetchone()
    last = row[0] if row else 0
    # While catching up, the next snapshot is usually still ahead of the log.
    # Its time is remembered, so it is not re-read on every cycle: each read loaded
    # 20 snapshots (~60 MB), which held a full --replay to ~50 lines/s (2026-11-05).
    if until is not None and _next_file and _next_file[0] == last and _next_file[1] > until:
        return False
    files = cur.execute(
        "SELECT id, name, content, created_at, file_mtime FROM raw_round_files "
        "WHERE id > ? ORDER BY id LIMIT 20", (last,)
    ).fetchall()
    if until is not None:
        taken = list(itertools.takewhile(lambda f: f[3] <= until, files))
        if not taken and files:
            _next_file = (last, files[0][3])
        files = taken
    courses = set()
    for fid, name, content, captured_at, file_mtime in files:
        if name == "Settings.vgs":
            from gspro_nrbf import read_game_settings, read_player_handicaps  # never a profile's email or IDs
            try:
                raw_vgs = zlib.decompress(content)
                gs = read_game_settings(raw_vgs)
                cur.execute("DELETE FROM gspro_profiles WHERE file_id=?", (fid,))
                cur.executemany(
                    "INSERT OR IGNORE INTO gspro_profiles (file_id, file_mtime, name, hcp, use_gsphc, use_cloud, captured_at) "
                    "VALUES (?,?,?,?,?,?,?)",
                    [(fid, file_mtime, p["name"], p["hcp"], int(p["use_gsphc"]), int(p["use_cloud"]), captured_at)
                     for p in read_player_handicaps(raw_vgs)])
                cur.execute(
                    "INSERT OR REPLACE INTO gspro_settings "
                    "(file_id, file_mtime, rotation_style, play_mode, captured_at) VALUES (?,?,?,?,?)",
                    (fid, file_mtime, gs.get("RotationStyle"), gs.get("PlayMode"), captured_at),
                )
            except Exception as e:
                print(f"[warn] Settings.vgs snapshot {fid} unreadable: {e}")
            last = fid
            continue
        if SKIP_RANGE:
            rid = snapshot_round_id(content)
            if rid is not None and rid <= 0:
                last = fid
                continue
        try:
            recs = json.loads(zlib.decompress(content))
        except Exception as e:
            print(f"[warn] round file snapshot {fid} unreadable: {e}")
            recs = []
        for r in recs if isinstance(recs, list) else []:
            if not isinstance(r, dict) or not r.get("ShotID"):
                continue
            sd = (r.get("activeShot") or {}).get("sd") or {}
            sp, ep = r.get("StartingPOS") or {}, r.get("EndingPOS") or {}
            hole = r.get("Hole")
            courses.add(r.get("CourseKey"))
            cur.execute(
                """INSERT OR REPLACE INTO gspro_shots
                (shot_id, gspro_round_id, course_key, player_name, user_guid, hole, hole_par,
                 hole_shot, hole_result, shot_result, global_shot_number, ball_speed,
                 distance_to_pin, total_distance, starting_surface, ending_surface,
                 start_x, start_y, start_z, end_x, end_y, end_z, club_index,
                 is_putt, is_gimme, is_holed, captured_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    r["ShotID"], r.get("RoundID"), r.get("CourseKey"), r.get("PlayerName"),
                    r.get("UserGuid"), hole + 1 if isinstance(hole, int) else None,  # file is 0-based
                    r.get("HolePar"), r.get("HoleShot"), r.get("HoleResult"), r.get("ShotResult"),
                    r.get("GlobalShotNumber"), r.get("BallSpeed"), r.get("DistanceToPin"),
                    r.get("TotalDistance"), r.get("StartingSurface"), r.get("EndingSurface"),
                    sp.get("x"), sp.get("y"), sp.get("z"), ep.get("x"), ep.get("y"), ep.get("z"),
                    r.get("ClubIndex"), int(bool(sd.get("isPutt"))), int(bool(sd.get("isGimme"))),
                    int(bool(sd.get("isHoled"))), captured_at,
                ),
            )
        # A shot GSPro took back (a mulligan: flagged ShotResult 1, then dropped from
        # the file) stayed here as it was last seen, still counting toward GIR, FIR,
        # CTP and longest drive. Each snapshot holds the whole round, so a stored shot
        # of that round missing from it, whose player, hole and shot number now belong
        # to another shot, was replaced: drop it.
        recs = [r for r in recs if isinstance(r, dict) and r.get("ShotID")] if isinstance(recs, list) else []
        by_round = {}
        for r in recs:
            by_round.setdefault(r.get("RoundID"), []).append(r)
        for rnd, rs in by_round.items():
            # The range is RoundID -1 in every session, so its slots repeat across
            # days; only a real round's ID names one round (2614 range shots were
            # lost to this on the first try).
            if not isinstance(rnd, int) or rnd <= 0:
                continue
            ids = {r["ShotID"] for r in rs}
            slots = {(r.get("PlayerName"), (r["Hole"] + 1) if isinstance(r.get("Hole"), int) else None,
                      r.get("HoleShot")) for r in rs}
            for sid, pname, hole, hshot in cur.execute(
                "SELECT shot_id, player_name, hole, hole_shot FROM gspro_shots WHERE gspro_round_id IS ?",
                (rnd,),
            ).fetchall():
                if sid not in ids and (pname, hole, hshot) in slots:
                    cur.execute("DELETE FROM gspro_shots WHERE shot_id=?", (sid,))
        last = fid
    if files:
        cur.execute(
            "INSERT OR REPLACE INTO projection_cursor_files (id, last_round_file_id) VALUES (1, ?)", (last,)
        )
        conn.commit()
        # Only when new snapshots landed, and only for the courses they touched:
        # the join is cheap scoped to a round but not worth running every cycle.
        backfill_round_players(cur, conn, courses)
    return bool(files)


# --- HUD strips (raw_hud_frames -> hud_readings -> shot_conditions) ----------
# The reading itself is in hud_read.py (glyph templates, the wind arrow); this
# is the projection: decode stored strips in id order, then give each shot the
# lie and wind GSPro was showing when it was fired.

HUD_BATCH = 200
_hud_read = None      # the module, or False when Pillow is missing
_hud_templates = {}   # (w, h) -> templates or None
_hud_by_sha1 = {}     # (region, w, h, sha1) -> reading, for repeated pictures


def _hud_reader():
    global _hud_read
    if _hud_read is None:
        try:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            import hud_read
            _hud_read = hud_read
        except ImportError as e:
            print(f"[projector] HUD strips not read: {e}")
            _hud_read = False
    return _hud_read


def clear_hud_projections(conn):
    for table in ("hud_readings", "shot_conditions", "projection_cursor_hud"):
        conn.execute(f"DELETE FROM {table}")
    conn.commit()
    print("[projector] cleared hud_readings and shot_conditions")


def process_hud_frames(cur, conn) -> bool:
    """Decode the next batch of stored strips. True if any were read."""
    hr = _hud_reader()
    if not hr:
        return False
    row = cur.execute("SELECT last_hud_frame_id FROM projection_cursor_hud WHERE id = 1").fetchone()
    last = row[0] if row else 0
    frames = cur.execute(
        "SELECT id, region, created_at, screen_w, screen_h, sha1, png FROM raw_hud_frames "
        "WHERE id > ? ORDER BY id LIMIT ?", (last, HUD_BATCH)).fetchall()
    if not frames:
        return False
    for fid, region, ts, sw, sh, sha1, png in frames:
        key = (region, sw, sh, sha1)
        if png is None and sha1 is None:
            r = {"status": "moving"}
        elif png is None and key in _hud_by_sha1:
            r = _hud_by_sha1[key]
        else:
            if png is None:  # a repeat whose picture this run has not read yet
                row = cur.execute("SELECT png FROM raw_hud_frames WHERE sha1 = ? AND png IS NOT NULL "
                                  "ORDER BY id DESC LIMIT 1", (sha1,)).fetchone()
                png = row[0] if row else None
            if png is None:
                r = {"status": "bad_image"}
            else:
                if (sw, sh) not in _hud_templates:
                    _hud_templates[(sw, sh)] = hr.load_templates(sw, sh)
                r = hr.read_frame(region, png, _hud_templates[(sw, sh)])
                if sha1:
                    if len(_hud_by_sha1) > 20000:
                        _hud_by_sha1.clear()
                    _hud_by_sha1[key] = r
        cur.execute(
            "INSERT OR REPLACE INTO hud_readings (frame_id, region, captured_at, status, text, match, "
            "up_deg, right_deg, wind_speed, wind_unit, wind_dir_deg, ob_visible, mulligan) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (fid, region, ts, r["status"], r.get("text"), r.get("match"), r.get("up_deg"),
             r.get("right_deg"), r.get("wind_speed"), r.get("wind_unit"), r.get("wind_dir_deg"),
             r.get("ob_visible"), r.get("mulligan")))
        last = fid
    cur.execute("INSERT OR REPLACE INTO projection_cursor_hud (id, last_hud_frame_id) VALUES (1, ?)", (last,))
    conn.commit()
    return True


def attach_shot_conditions(cur, conn) -> int:
    """Give each shot not yet done the HUD in effect at its fired_at.

    A strip is stored only when it changes, so the latest reading at or before
    the strike is what the screen showed then -- once the readings have reached
    that time. Live the collector is always ahead of the log (the shot's closing
    lines come seconds after the strike); catching up, a shot waits until every
    frame up to its time is decoded. Shots from before the first stored strip
    are never given a row."""
    first = cur.execute("SELECT created_at FROM raw_hud_frames ORDER BY id LIMIT 1").fetchone()
    if not first:
        return 0
    pending = cur.execute(
        "SELECT 1 FROM raw_hud_frames WHERE id > "
        "(SELECT COALESCE(MAX(last_hud_frame_id), 0) FROM projection_cursor_hud) LIMIT 1").fetchone()
    done_to = cur.execute("SELECT MAX(captured_at) FROM hud_readings").fetchone()[0]
    if pending and done_to is None:
        return 0
    limit_to = done_to if pending else None
    shots = cur.execute(
        "SELECT s.id, s.fired_at FROM shots s LEFT JOIN shot_conditions c ON c.shot_id = s.id "
        "WHERE c.shot_id IS NULL AND s.fired_at IS NOT NULL AND s.fired_at >= ? "
        "AND (? IS NULL OR s.fired_at <= ?) ORDER BY s.id",
        (first[0], limit_to, limit_to)).fetchall()
    for sid, fired in shots:
        vals = {}
        for region in ("lie", "wind"):
            vals[region] = hud_value_at(cur, region, fired)
        lf, ls, la, lv = vals["lie"]
        wf, ws, wa, wv = vals["wind"]
        cur.execute(
            "INSERT OR REPLACE INTO shot_conditions (shot_id, fired_at, lie_frame_id, lie_status, up_deg, "
            "right_deg, wind_frame_id, wind_status, wind_speed, wind_unit, wind_dir_deg, lie_age_s, wind_age_s) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (sid, fired, lf, ls, lv.get("up_deg"), lv.get("right_deg"), wf, ws,
             wv.get("wind_speed"), wv.get("wind_unit"), wv.get("wind_dir_deg"), la, wa))
    if shots:
        # A shot row replaced by insert_shot (a duplicate, a placeholder) leaves
        # its old id behind.
        cur.execute("DELETE FROM shot_conditions WHERE shot_id NOT IN (SELECT id FROM shots)")
        conn.commit()
    return len(shots)


def main():
    replay = "--replay" in sys.argv
    once = "--once" in sys.argv
    global SKIP_RANGE
    SKIP_RANGE = "--skip-range" in sys.argv

    conn = connect_db()
    cur = conn.cursor()

    if "--replay-hud" in sys.argv and not replay:
        clear_hud_projections(conn)
    if replay:
        clear_projections(conn)
        state = {
            "round_id": None, "shot": None, "last_hole": None,
            "last_player": None, "course_slug": None,
            "round_ended": False, "holes_raw": None, "holes_applied": False, "concede_burst": None,
            "oc_players": {}, "oc_scores": {},
            **new_scramble_state(),
            **new_prompt_state(),  # missing until 2026-11-05: --replay died on its first shot
        }
        last_release_id, last_beta_id = 0, 0
        print("[projector] --replay: rebuilding all projections from raw_events + raw_events_beta")
    else:
        state = reconstruct_state_from_db(cur)
        last_release_id, last_beta_id = get_cursors(cur)
        print(f"[projector] resuming — release cursor={last_release_id} "
              f"beta cursor={last_beta_id} round_id={state['round_id']}")

    print("[projector] entering event loop (polling both raw tables)...")
    while True:
        try:
            done = run_cycle(cur, conn, state, last_release_id, last_beta_id, once)
        except sqlite3.OperationalError as e:
            # "database is locked" at session start, while the collectors catch
            # up (2026-11-03: down 50 minutes). Recover exactly as a restart
            # would: drop the open transaction, rebuild state from the DB and
            # resume from the stored cursors. Nothing is lost or doubled.
            if "locked" not in str(e) or replay:
                raise
            print(f"[projector] {e} -- resuming from the stored cursors")
            conn.rollback()
            time.sleep(1)
            state = reconstruct_state_from_db(cur)
            last_release_id, last_beta_id = get_cursors(cur)
            continue
        if done is None:
            return
        last_release_id, last_beta_id = done


_live_checked = 0.0


def run_cycle(cur, conn, state, last_release_id, last_beta_id, once):
    """One poll of both raw tables. Returns the new cursors, or None when
    --once has caught up."""
    batch = 1000
    release_rows = cur.execute(
        "SELECT id, line, created_at FROM raw_events WHERE id > ? ORDER BY id LIMIT ?",
        (last_release_id, batch),
    ).fetchall()
    beta_rows = cur.execute(
        "SELECT id, line, created_at FROM raw_events_beta WHERE id > ? ORDER BY id LIMIT ?",
        (last_beta_id, batch),
    ).fetchall()

    # Both logs share one state machine, so they go through it in capture order:
    # merge the two batches by time, each kept in its own id order. Running one
    # table's batch and then the other's let a --replay feed August's release
    # lines into October's beta rounds (2026-11-05: rounds closed before they
    # started, synthetic IDs renumbered). Live only one build plays, so it never
    # showed. A full batch may hide earlier lines of its table, so the merge stops
    # when a full batch runs out; the rest comes next cycle.
    i = j = 0
    last_ts = None
    while True:
        if i == len(release_rows) and len(release_rows) == batch:
            break
        if j == len(beta_rows) and len(beta_rows) == batch:
            break
        if i < len(release_rows) and (j == len(beta_rows) or release_rows[i][2] <= beta_rows[j][2]):
            event_id, line, last_ts = release_rows[i]
            i += 1
            process_line(line, state, cur, conn, last_ts)
            last_release_id = event_id
        elif j < len(beta_rows):
            event_id, line, last_ts = beta_rows[j]
            j += 1
            process_line(line, state, cur, conn, last_ts)
            last_beta_id = event_id
        else:
            break

    # Snapshots only up to the log's own progress while lines are waiting,
    # so a replay sees them in the order they were captured.
    # All of them up to that time, 20 at a time: one batch of 20 per 1000 lines
    # fell behind during play (more than 20 shots per 1000 lines), so a replay
    # reached a round's end with half its snapshots unread and found tees for
    # 4 of 18 holes (2026-11-05). Live it always kept up.
    files_done = process_round_files(cur, conn, last_ts)
    while last_ts is not None and process_round_files(cur, conn, last_ts):
        pass

    hud_done = process_hud_frames(cur, conn)
    if hud_done or release_rows or beta_rows:
        attach_shot_conditions(cur, conn)

    if release_rows or beta_rows:
        identity.assign(cur, conn)
        set_cursors(cur, conn, last_release_id, last_beta_id)
    # What GSPro shows now: at once after a screen reading, else about once a second (a relief
    # menu appears in a quiet log).
    global _live_checked
    idle = not (release_rows or beta_rows or files_done or hud_done)
    if hud_done or (once and idle) or time.monotonic() - _live_checked >= 1.0:
        _live_checked = time.monotonic()
        link_late_courses(cur, conn)
        host_names.fill(cur, conn)
        live_state.refresh(cur, conn)
    if idle:
        if once:
            # Same state a live projector would be in, paused here: a shot
            # still waiting for its closing lines stays pending, not forced in.
            print("[projector] --once: caught up, exiting")
            return None
        time.sleep(0.5)
    return last_release_id, last_beta_id


if __name__ == "__main__":
    main()
