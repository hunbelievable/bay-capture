"""Projects raw_streamer_events into turns, shots, holes, penalties and course conditions.

Run by projector.py. These tables sit beside the log's (`shots`, `screen_prompts`...) and change
none of them: bay-rules reads the live turn and penalties from them. The Streamer API's habits are dealt with here and
nowhere else (first observed on 4.2.2):

- `course_start` and `state` are replayed to a client that connects late, with their old `ts`.
- A `player_up` at distance 0 comes before an auto-putted `hole_out`, and another, one stroke
  past the score, just after it. Neither is a turn.
- `lie` can repeat before a shot: the last one counts.
- A putt sends no `ball_landed`.
- `player_up` carries the wind from 4.2.4; on 4.2.2 it is left empty.

Times are the message's own `ts` (the game PC's clock), as Unix seconds. All state is read back
from these tables, so a restart or a replay continues exactly.

The lie slope is the one value taken from the feed into what apps read (attach_lie, current_lie); the
screen's reading stands wherever the feed has none.
"""
import json
from datetime import datetime, timezone

SCHEMA = """
CREATE TABLE IF NOT EXISTS streamer_turns (
    raw_id INTEGER PRIMARY KEY, at REAL NOT NULL, player TEXT, seat INTEGER, hole INTEGER, stroke INTEGER,
    surface TEXT, distance_m REAL, elevation_m REAL, lie_angle REAL, lie_roll REAL,
    wind_mph REAL, wind_azimuth REAL
);
CREATE TABLE IF NOT EXISTS streamer_shots (
    raw_id INTEGER PRIMARY KEY, sent_at REAL NOT NULL, landed_at REAL, complete_at REAL,
    player TEXT, seat INTEGER, hole INTEGER, stroke INTEGER, putt INTEGER NOT NULL,
    start_surface TEXT, start_distance_m REAL, lie_angle REAL, lie_roll REAL,
    end_surface TEXT, holed INTEGER NOT NULL DEFAULT 0,
    spin_back INTEGER NOT NULL DEFAULT 0, lip_out INTEGER NOT NULL DEFAULT 0,
    wind_mph REAL, wind_azimuth REAL
);
CREATE TABLE IF NOT EXISTS streamer_holes (
    raw_id INTEGER PRIMARY KEY, at REAL NOT NULL, player TEXT, seat INTEGER, hole INTEGER,
    strokes INTEGER, par INTEGER, to_par INTEGER, result TEXT
);
CREATE TABLE IF NOT EXISTS streamer_penalties (
    raw_id INTEGER PRIMARY KEY, kind TEXT NOT NULL, opened_at REAL NOT NULL, cleared_at REAL,
    player TEXT, seat INTEGER, hole INTEGER, stroke INTEGER, cleared_stroke INTEGER
);
CREATE TABLE IF NOT EXISTS streamer_courses (
    raw_id INTEGER PRIMARY KEY, at REAL NOT NULL, course TEXT, course_type TEXT, stimp REAL,
    fairway_firmness TEXT, green_firmness TEXT, elevation_m REAL
);
CREATE TABLE IF NOT EXISTS streamer_cursor (id INTEGER PRIMARY KEY CHECK (id = 1), last_id INTEGER NOT NULL);
"""

TABLES = ("streamer_turns", "streamer_shots", "streamer_holes", "streamer_penalties", "streamer_courses",
          "streamer_cursor")


def ensure_schema(conn):
    conn.executescript(SCHEMA)
    columns = {r[1] for r in conn.execute("PRAGMA table_info(streamer_turns)")}
    if "wind_mph" not in columns:           # an older shape: all of it is derived, so make it again from raw
        for table in TABLES:
            conn.execute("DROP TABLE %s" % table)
        conn.executescript(SCHEMA)
    conn.execute("CREATE INDEX IF NOT EXISTS streamer_shots_sent ON streamer_shots (sent_at)")


def clear(conn):
    ensure_schema(conn)
    for table in TABLES:
        conn.execute("DELETE FROM %s" % table)
    conn.commit()


def _one(cur, sql, args):
    row = cur.execute(sql, args).fetchone()
    return row[0] if row else None


def _open_shot(cur, who):
    return _one(cur, "SELECT raw_id FROM streamer_shots WHERE player IS ? AND complete_at IS NULL "
                     "ORDER BY sent_at DESC LIMIT 1", (who,))


def apply(cur, raw_id, m):
    event, ts = m.get("event"), m.get("ts")
    if not isinstance(ts, (int, float)):
        return
    at = ts / 1000.0
    who, seat, hole, stroke = m.get("player"), m.get("player_number"), m.get("hole"), m.get("stroke")

    if event == "course_start":
        if _one(cur, "SELECT 1 FROM streamer_courses WHERE at=? AND course IS ?", (at, m.get("course"))) is None:
            cur.execute("INSERT INTO streamer_courses VALUES (?,?,?,?,?,?,?,?)",
                        (raw_id, at, m.get("course"), m.get("course_type"), m.get("stimp"),
                         m.get("fairway_firmness"), m.get("green_firmness"), m.get("elevation_m")))
    elif event == "player_up":
        if m.get("distance_m") == 0:
            return
        if _one(cur, "SELECT 1 FROM streamer_holes WHERE player IS ? AND hole IS ? AND strokes=? "
                     "AND at BETWEEN ? AND ?", (who, hole, (stroke or 0) - 1, at - 60, at)) is not None:
            return
        cur.execute("INSERT INTO streamer_turns (raw_id, at, player, seat, hole, stroke, surface, distance_m, "
                    "elevation_m, wind_mph, wind_azimuth) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (raw_id, at, who, seat, hole, stroke, m.get("surface"), m.get("distance_m"),
                     m.get("elevation_m"), m.get("wind_mph"), m.get("wind_azimuth")))
    elif event == "lie":
        cur.execute("UPDATE streamer_turns SET lie_angle=?, lie_roll=? WHERE raw_id=("
                    "SELECT raw_id FROM streamer_turns WHERE player IS ? AND hole IS ? AND stroke IS ? "
                    "AND at BETWEEN ? AND ? ORDER BY at DESC, raw_id DESC LIMIT 1)",
                    (m.get("lie_angle"), m.get("lie_roll"), who, hole, stroke, at - 600, at))
    elif event == "shot_sent":
        turn = cur.execute("SELECT surface, distance_m, lie_angle, lie_roll, wind_mph, wind_azimuth "
                           "FROM streamer_turns WHERE player IS ? AND hole IS ? AND stroke IS ? "
                           "AND at BETWEEN ? AND ? ORDER BY at DESC, raw_id DESC LIMIT 1",
                           (who, hole, stroke, at - 1800, at)).fetchone() or (None,) * 6
        cur.execute("INSERT INTO streamer_shots (raw_id, sent_at, player, seat, hole, stroke, putt, start_surface, "
                    "start_distance_m, lie_angle, lie_roll, wind_mph, wind_azimuth) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (raw_id, at, who, seat, hole, stroke, 1 if m.get("putt") else 0, *turn))
    elif event in ("ball_landed", "spin_back", "lip_out", "shot_complete"):
        shot = _open_shot(cur, who)
        if shot is None:                    # connected mid-shot
            return
        if event == "ball_landed":
            cur.execute("UPDATE streamer_shots SET landed_at=? WHERE raw_id=?", (at, shot))
        elif event == "shot_complete":
            cur.execute("UPDATE streamer_shots SET complete_at=?, end_surface=?, holed=? WHERE raw_id=?",
                        (at, m.get("surface"), 1 if m.get("stop") == "holed" else 0, shot))
        else:
            cur.execute("UPDATE streamer_shots SET %s=1 WHERE raw_id=?" % event, (shot,))
    elif event == "penalty":
        if m.get("state") == "clear":
            cur.execute("UPDATE streamer_penalties SET cleared_at=?, cleared_stroke=? WHERE raw_id=("
                        "SELECT raw_id FROM streamer_penalties WHERE player IS ? AND cleared_at IS NULL "
                        "ORDER BY opened_at DESC LIMIT 1)", (at, stroke, who))
        else:
            cur.execute("INSERT INTO streamer_penalties (raw_id, kind, opened_at, player, seat, hole, stroke) "
                        "VALUES (?,?,?,?,?,?,?)", (raw_id, str(m.get("state")), at, who, seat, hole, stroke))
    elif event == "hole_out":
        cur.execute("INSERT INTO streamer_holes VALUES (?,?,?,?,?,?,?,?,?)",
                    (raw_id, at, who, seat, hole, m.get("score"), m.get("par"), m.get("to_par"), m.get("result")))


def process(cur, conn, batch=1000) -> bool:
    """Project the next messages. Returns whether there were any."""
    if cur.execute("SELECT 1 FROM sqlite_master WHERE name='raw_streamer_events'").fetchone() is None:
        return False                        # the collector has never run here
    last = _one(cur, "SELECT last_id FROM streamer_cursor WHERE id=1", ()) or 0
    rows = cur.execute("SELECT id, kind, payload FROM raw_streamer_events WHERE id>? ORDER BY id LIMIT ?",
                       (last, batch)).fetchall()
    if not rows:
        return False
    for raw_id, kind, payload in (tuple(r) for r in rows):
        if kind == "msg":
            try:
                message = json.loads(payload)
            except ValueError:
                message = None
            if isinstance(message, dict):
                apply(cur, raw_id, message)
        last = raw_id
    cur.execute("INSERT OR REPLACE INTO streamer_cursor VALUES (1, ?)", (last,))
    conn.commit()
    return True


# --- the lie slope apps read -------------------------------------------------

FIRED_GAP_S = 5.0      # the log's strike against shot_sent: about 0.1 s apart
STORED_GAP_S = 15.0    # a mouse shot has no strike: its row against shot_complete
_no_feed = set()       # (shot id, time) the feed has gone past without a slope: not looked at again


def _epoch(text):
    if not text:
        return None
    when = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return (when if when.tzinfo else when.replace(tzinfo=timezone.utc)).timestamp()


def _has(cur, table):
    return cur.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone() is not None


def _feed_slope(cur, shot_id, round_id, player, hole, fired, stored):
    """(lie_angle, lie_roll) of the feed's shot that is this one, or None."""
    if fired is not None:
        at, column, limit = fired, "sent_at", FIRED_GAP_S
    elif stored is not None:
        at, column, limit = stored, "complete_at", STORED_GAP_S
    else:
        return None
    rows = cur.execute(
        "SELECT player, seat, lie_angle, lie_roll, %s FROM streamer_shots WHERE sent_at BETWEEN ? AND ? "
        "AND hole IS ?" % column, (at - 120, at + 30, hole)).fetchall()
    rows = sorted((r for r in rows if r[4] is not None and abs(r[4] - at) <= limit), key=lambda r: abs(r[4] - at))
    for name, seat, angle, roll, _ in rows:
        known = cur.execute("SELECT player_index FROM round_players WHERE round_id IS ? AND lower(name)=lower(?)",
                            (round_id, name)).fetchone()
        if (known[0] if known else (seat or 1) - 1) == player:
            return None if angle is None or roll is None else (angle, roll)
    return None


def attach_lie(cur, conn) -> int:
    """Give each shot the feed saw its slope in shot_conditions, over the screen's reading.

    lie_frame_id still points at the screen's reading in hud_readings, so the two can be compared. A
    shot the screen will cover is left until attach_shot_conditions has made its row."""
    if not _has(cur, "streamer_shots"):
        return 0
    first = cur.execute("SELECT MIN(sent_at) FROM streamer_shots WHERE lie_angle IS NOT NULL").fetchone()[0]
    if first is None:
        return 0
    newest = cur.execute("SELECT MAX(sent_at) FROM streamer_shots").fetchone()[0]
    frame = cur.execute("SELECT created_at FROM raw_hud_frames ORDER BY id LIMIT 1").fetchone() \
        if _has(cur, "raw_hud_frames") else None
    since = datetime.fromtimestamp(first - 60, timezone.utc).isoformat()
    shots = cur.execute(
        "SELECT s.id, s.round_id, s.player, s.hole, s.fired_at, s.created_at, c.shot_id FROM shots s "
        "LEFT JOIN shot_conditions c ON c.shot_id = s.id "
        "WHERE c.lie_source IS NOT 'streamer' AND COALESCE(s.fired_at, s.created_at) >= ?", (since,)).fetchall()
    done = 0
    for sid, rid, player, hole, fired_at, created_at, row in (tuple(s) for s in shots):
        key = (sid, fired_at or created_at)
        if key in _no_feed:
            continue
        if row is None and fired_at and frame and fired_at >= frame[0]:
            continue                        # the screen's row is still to come
        fired, stored = _epoch(fired_at), _epoch(created_at)
        slope = _feed_slope(cur, sid, rid, player, hole, fired, stored)
        if slope is None:
            if newest > (fired or stored or 0) + 60:
                _no_feed.add(key)
            continue
        if row is None:
            cur.execute("INSERT INTO shot_conditions (shot_id, fired_at) VALUES (?,?)", (sid, fired_at))
        cur.execute("UPDATE shot_conditions SET up_deg=?, right_deg=?, lie_status='ok', lie_age_s=NULL, "
                    "lie_source='streamer' WHERE shot_id=?", (*slope, sid))
        done += 1
    if done:
        conn.commit()
    return done


def current_lie(cur, now, max_age_s):
    """(at, up_deg, right_deg) of the turn in play, or None when the feed cannot be relied on for it:
    no slope yet, older than max_age_s, or the connection has dropped or restarted since."""
    if not (_has(cur, "streamer_turns") and _has(cur, "raw_streamer_events")):
        return None
    turn = cur.execute("SELECT raw_id, at, lie_angle, lie_roll FROM streamer_turns "
                       "ORDER BY raw_id DESC LIMIT 1").fetchone()
    if turn is None:
        return None
    raw_id, at, angle, roll = tuple(turn)
    if angle is None or roll is None or now - at > max_age_s:
        return None
    if cur.execute("SELECT 1 FROM raw_streamer_events WHERE id > ? AND kind IN ('open', 'closed') LIMIT 1",
                   (raw_id,)).fetchone():
        return None
    return at, angle, roll

