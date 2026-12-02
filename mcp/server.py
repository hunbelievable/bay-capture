"""MCP server over the GSPro SQLite DB written by collector.py / wire_collector.py.

Tools: get_live_state, get_round_summary, get_shot_history, get_match_state,
get_course_info, get_putt_read, get_club_stats.
"""
import math
import sqlite3
import sys
from pathlib import Path

from mcp.server.mcpserver import MCPServer

import projector  # load_course_par -- all log/course parsing lives in projector.py

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # project root, for sim_config
import sim_config  # noqa: E402
import synthetic  # noqa: E402  (swing-bot sessions, shared with dashboard/api.py)
from hud_lookup import shot_conditions  # noqa: E402  (lie slope and wind at each strike)

DB_PATH = sim_config.path("paths.db")

mcp = MCPServer("gspro")


def db():
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _resolve_round(cur, round_id):
    """Returns (effective_round_id, round_filter_sql, round_params).

    round_id can be legitimately NULL in the DB -- the collector only learns
    the real round_id from "DB Round Found", which fires once at course load,
    before a live (non-backfill) tail picks up. SQL's "=" never matches NULL,
    so the filter has to switch to "IS" in that case or every query silently
    returns nothing. When round_id isn't given, anchor on the most recent shot
    rather than the rounds table -- GSPro logs "DB Round Found" once per
    course-load session, not once per played round, so round_id recency alone
    is not reliable (see stray zero-shot rounds from 2026-08-03 testing)."""
    if round_id is None:
        row = cur.execute("SELECT round_id FROM shots ORDER BY id DESC LIMIT 1").fetchone()
        round_id = row["round_id"] if row else None
    round_filter = "round_id IS NULL" if round_id is None else "round_id = ?"
    round_params = () if round_id is None else (round_id,)
    return round_id, round_filter, round_params


@mcp.tool()
def get_live_state() -> dict:
    """Current round, hole, and each player's last shot / running score."""
    conn = db()
    cur = conn.cursor()

    round_id, rf, rp = _resolve_round(cur, None)
    if round_id is None and not cur.execute(f"SELECT 1 FROM shots WHERE {rf} LIMIT 1", rp).fetchone():
        return {"status": "no_shots_found"}

    round_row = cur.execute(f"SELECT * FROM rounds WHERE {rf}", rp).fetchone()
    current_hole_row = cur.execute(
        f"SELECT hole FROM shots WHERE {rf} ORDER BY id DESC LIMIT 1", rp
    ).fetchone()
    current_hole = current_hole_row["hole"] if current_hole_row else None

    players = []
    player_ids = cur.execute(f"SELECT DISTINCT player FROM shots WHERE {rf} ORDER BY player", rp).fetchall()
    for p in player_ids:
        last_shot = cur.execute(
            f"SELECT * FROM shots WHERE {rf} AND player=? ORDER BY id DESC LIMIT 1",
            rp + (p["player"],),
        ).fetchone()
        players.append({
            "player": p["player"],
            "strokes": last_shot["strokes"],
            "score": last_shot["score"],
            "last_shot": {
                "hole": last_shot["hole"],
                "distance_to_pin": last_shot["distance_to_pin"],
                "surface": last_shot["surface"],
                "launch_speed": last_shot["launch_speed"],
                "vla": last_shot["vla"],
                "hla": last_shot["hla"],
                "total_spin": last_shot["total_spin"],
                "spin_axis": last_shot["spin_axis"],
                "ball_speed": last_shot["ball_speed"],
                "carry": last_shot["carry"],
                "roll_ft": last_shot["roll_ft"],
                "club_speed": last_shot["club_speed"],
                "club_path": last_shot["club_path"],
                "club_name": last_shot["club_name"],
                "hazard": bool(last_shot["hazard"]),
                "mulligan": bool(last_shot["mulligan"]),
                "putt": bool(last_shot["putt"]),
                "holed": bool(last_shot["holed"]),
                "cup_hit_off_center": last_shot["cup_hit_off_center"],
                "putt_vector_x": last_shot["putt_vector_x"],
                "putt_vector_z": last_shot["putt_vector_z"],
                "putt_vector_magnitude": last_shot["putt_vector_magnitude"],
                "created_at": last_shot["created_at"],
            },
        })

    return {
        "status": "ok",
        "round_id": round_id,
        "course": round_row["course"] if round_row else None,
        "round_active": (round_row["ended_at"] is None) if round_row else True,
        "current_hole": current_hole,
        "players": players,
    }


def _context_round(cur, round_id):
    """(the round's UUID, None) when bay-rules has worked the round out, else (None, an answer saying
    so). The scores these tools give are bay-rules's, so without it there is nothing to give."""
    try:
        row = cur.execute("SELECT u.uid FROM uid_index u JOIN context_rounds c ON c.round_uid = u.uid "
                          "WHERE u.kind = 'round' AND u.row_id = ?", (round_id,)).fetchone()
    except sqlite3.OperationalError:
        row = None      # a database that has not been through the projector or bay-rules yet
    if row is None:
        return None, {"status": "context_not_ready",
                      "reason": "bay-rules has not worked this round out yet: start its service "
                                "(context_service.py) and try again."}
    return row["uid"], None


def _scorecard_entries(cur, uid):
    """{(player, hole): row} from bay-rules's scorecard: strokes, conceded, in_progress."""
    return {(r["player"], r["hole"]): r for r in cur.execute(
        "SELECT * FROM context_scorecard WHERE round_uid = ?", (uid,))}


@mcp.tool()
def get_round_summary(round_id: int | None = None) -> dict:
    """Scorecard: round metadata, per-hole par/handicap-index, and each player's strokes per hole, as
    worked out by bay-rules (a conceded hole counts its conceded score; scramble teammates share the
    team's). player_N_in_progress is true for a hole the player has started but not finished: its strokes
    are the count so far, not a hole score. Needs bay-rules to have processed the round."""
    conn = db()
    cur = conn.cursor()
    round_id, rf, rp = _resolve_round(cur, round_id)
    if round_id is None and not cur.execute(f"SELECT 1 FROM shots WHERE {rf} LIMIT 1", rp).fetchone():
        return {"status": "no_shots_found"}
    uid, not_ready = _context_round(cur, round_id)
    if not_ready:
        return not_ready

    round_row = cur.execute(f"SELECT * FROM rounds WHERE {rf}", rp).fetchone()
    hole_par = {
        h["hole"]: {"par": h["par"], "handicap_index": h["handicap_index"]}
        for h in cur.execute(f"SELECT hole, par, handicap_index FROM round_holes WHERE {rf} ORDER BY hole", rp).fetchall()
    }
    players = [r["player"] for r in cur.execute(f"SELECT DISTINCT player FROM shots WHERE {rf} ORDER BY player", rp).fetchall()]
    shot_holes = {r["hole"] for r in cur.execute(f"SELECT DISTINCT hole FROM shots WHERE {rf}", rp).fetchall()}
    entries = _scorecard_entries(cur, uid)

    scorecard = []
    for hole in sorted(set(hole_par) | shot_holes):
        row = {"hole": hole, **hole_par.get(hole, {"par": None, "handicap_index": None})}
        for p in players:
            e = entries.get((p, hole))
            row[f"player_{p}_strokes"] = e["strokes"] if e else None
            row[f"player_{p}_in_progress"] = bool(e and e["in_progress"])
        scorecard.append(row)

    return {
        "status": "ok",
        "round_id": round_id,
        "course": round_row["course"] if round_row else None,
        "round_active": (round_row["ended_at"] is None) if round_row else True,
        "players": players,
        "scorecard": scorecard,
    }


@mcp.tool()
def get_shot_history(
    round_id: int | None = None,
    hole: int | None = None,
    player: int | None = None,
    limit: int = 50,
) -> dict:
    """Filtered shot list, most recent first."""
    conn = db()
    cur = conn.cursor()
    round_id, rf, rp = _resolve_round(cur, round_id)

    query = f"SELECT * FROM shots WHERE {rf}"
    params = list(rp)
    if hole is not None:
        query += " AND hole=?"
        params.append(hole)
    if player is not None:
        query += " AND player=?"
        params.append(player)
    query += " ORDER BY id DESC LIMIT ?"
    params.append(limit)

    shots = [dict(r) for r in cur.execute(query, params).fetchall()]
    # The lie slope (up_deg + = UP, right_deg + = RIGHT) and wind (dir_deg clockwise from
    # the aim line) on GSPro's screen at the strike, read from its HUD; null when unread.
    conditions = shot_conditions(cur, [s["id"] for s in shots])
    for s in shots:
        s["conditions"] = conditions.get(s["id"])
    return {"status": "ok", "round_id": round_id, "count": len(shots), "shots": shots}


@mcp.tool()
def get_match_state(round_id: int | None = None) -> dict:
    """Derived match-play state: holes won/lost/halved between exactly two players, gross strokes only --
    no handicap net-scoring yet (that decision, A12 in assumptions.md, is still open). Only counts holes
    both players have actually finished, not holes merely started. Scores come from bay-rules, so a
    conceded hole counts its conceded score. Needs bay-rules to have processed the round."""
    conn = db()
    cur = conn.cursor()
    round_id, rf, rp = _resolve_round(cur, round_id)

    players = [r["player"] for r in cur.execute(f"SELECT DISTINCT player FROM shots WHERE {rf} ORDER BY player", rp).fetchall()]
    if len(players) != 2:
        return {"status": "unsupported", "reason": f"match state needs exactly 2 players, found {len(players)}"}
    uid, not_ready = _context_round(cur, round_id)
    if not_ready:
        return not_ready

    entries = _scorecard_entries(cur, uid)
    holes_won = {players[0]: 0, players[1]: 0}
    halved = 0
    hole_results = []
    for hole in sorted({h for (_, h) in entries}):
        both = [entries.get((p, hole)) for p in players]
        if any(e is None or e["in_progress"] for e in both):
            continue        # a hole counts once both players have finished it
        s0, s1 = both[0]["strokes"], both[1]["strokes"]
        if s0 < s1:
            holes_won[players[0]] += 1
            result = f"player {players[0]} wins"
        elif s1 < s0:
            holes_won[players[1]] += 1
            result = f"player {players[1]} wins"
        else:
            halved += 1
            result = "halved"
        hole_results.append({
            "hole": hole,
            f"player_{players[0]}_strokes": s0,
            f"player_{players[1]}_strokes": s1,
            "result": result,
        })

    diff = holes_won[players[0]] - holes_won[players[1]]
    holes_played = len(hole_results)
    if diff > 0:
        match_status = f"player {players[0]} {diff} up thru {holes_played}"
    elif diff < 0:
        match_status = f"player {players[1]} {-diff} up thru {holes_played}"
    else:
        match_status = f"all square thru {holes_played}"

    return {
        "status": "ok",
        "round_id": round_id,
        "holes_played": holes_played,
        "holes_won": holes_won,
        "halved": halved,
        "match_status": match_status,
        "hole_results": hole_results,
    }


@mcp.tool()
def get_course_info(course_slug: str | None = None) -> dict:
    """Course par/handicap-index table (from the course's own .gspcrse.csv,
    available regardless of round progress), enriched with pin/tee geometry
    from any round that's logged it for this course. Defaults to the most
    recently played course if course_slug is omitted."""
    conn = db()
    cur = conn.cursor()
    if course_slug is None:
        row = cur.execute("SELECT course FROM rounds ORDER BY rowid DESC LIMIT 1").fetchone()
        course_slug = row["course"] if row else None
    if course_slug is None:
        return {"status": "no_course_found"}

    par_by_hole = projector.load_course_par(course_slug)
    if not par_by_hole:
        return {"status": "course_csv_not_found", "course": course_slug}

    geo_by_hole = {}
    for g in cur.execute(
        "SELECT rh.hole, rh.pin_x, rh.pin_y, rh.pin_z, rh.tee_x, rh.tee_y, rh.tee_z "
        "FROM round_holes rh JOIN rounds r ON rh.round_id = r.round_id "
        "WHERE r.course = ? AND rh.pin_x IS NOT NULL ORDER BY r.round_id DESC, rh.hole",
        (course_slug,),
    ).fetchall():
        geo_by_hole.setdefault(g["hole"], dict(g))

    holes = []
    for hole in sorted(par_by_hole):
        par, handicap_index = par_by_hole[hole]
        entry = {"hole": hole, "par": par, "handicap_index": handicap_index}
        entry.update(geo_by_hole.get(hole, {}))
        holes.append(entry)

    return {"status": "ok", "course": course_slug, "holes": holes}


@mcp.tool()
def get_putt_read(
    round_id: int | None = None,
    hole: int | None = None,
    player: int | None = None,
) -> dict:
    """Pre-shot green-read vector (GSPro's TestPuttVector line) for the most
    recent putt situation, alongside the actual line played if the putt has
    been hit -- lets a caller compare suggested read vs. played line."""
    conn = db()
    cur = conn.cursor()
    round_id, rf, rp = _resolve_round(cur, round_id)

    query = f"SELECT * FROM putt_reads WHERE {rf}"
    params = list(rp)
    if hole is not None:
        query += " AND hole=?"
        params.append(hole)
    if player is not None:
        query += " AND player=?"
        params.append(player)
    query += " ORDER BY id DESC LIMIT 1"

    read_row = cur.execute(query, params).fetchone()
    if read_row is None:
        return {"status": "no_putt_read_found"}

    played = cur.execute(
        f"SELECT putt_vector_x, putt_vector_z, putt_vector_magnitude FROM shots "
        f"WHERE {rf} AND hole=? AND player=? AND putt=1 ORDER BY id DESC LIMIT 1",
        rp + (read_row["hole"], read_row["player"]),
    ).fetchone()

    return {
        "status": "ok",
        "round_id": round_id,
        "hole": read_row["hole"],
        "player": read_row["player"],
        "suggested_read": {"x": read_row["vector_x"], "z": read_row["vector_z"], "magnitude": read_row["magnitude"]},
        "played_line": dict(played) if played else None,
    }


@mcp.tool()
def get_club_stats(round_id: int | None = None, player: int | None = None) -> dict:
    """Per-club averages and dispersion: carry, ball speed, club speed/path,
    smash factor, left/right spread (HLA std dev). Unlike the other tools,
    defaults to all rounds combined, not just the most recent -- club
    tendencies need sample size across rounds to mean anything, and a
    single-round default would mostly return near-empty stats. Pass an
    explicit round_id to scope to one round instead.

    Shots with no club identified (club_name IS NULL -- the very first shot
    after a collector restart, before any GSPro player-info message has
    arrived) are excluded. club_speed/club_path sample counts are reported
    separately from shot_count, since the Uneekor EYE MINI doesn't detect
    club data on every swing (~30% miss rate observed) -- an average over
    fewer samples than shot_count is expected, not a bug.

    Swing-bot rounds (synthetic.py) are left out of the all-rounds default; ask
    for one by round_id to see it."""
    conn = db()
    cur = conn.cursor()

    query = """
        SELECT
            club_name,
            COUNT(*) AS shot_count,
            COUNT(club_speed) AS club_speed_sample_count,
            AVG(carry) AS avg_carry,
            AVG(carry * carry) AS avg_carry_sq,
            MIN(carry) AS min_carry,
            MAX(carry) AS max_carry,
            AVG(hla) AS avg_hla,
            AVG(hla * hla) AS avg_hla_sq,
            AVG(launch_speed) AS avg_ball_speed,
            AVG(club_speed) AS avg_club_speed,
            AVG(club_path) AS avg_club_path
        FROM shots
        WHERE club_name IS NOT NULL
    """
    params = []
    if round_id is not None:
        query += " AND round_id = ?"
        params.append(round_id)
    else:
        bot = sorted(synthetic.synthetic_round_ids(cur))
        if bot:
            query += " AND round_id NOT IN (%s)" % ",".join("?" * len(bot))
            params.extend(bot)
    if player is not None:
        query += " AND player = ?"
        params.append(player)
    query += " GROUP BY club_name ORDER BY avg_carry DESC"

    def stdev(avg, avg_sq):
        if avg is None or avg_sq is None:
            return None
        return math.sqrt(max(0.0, avg_sq - avg * avg))

    clubs = []
    for row in cur.execute(query, params).fetchall():
        avg_club_speed = row["avg_club_speed"]
        avg_ball_speed = row["avg_ball_speed"]
        clubs.append({
            "club": row["club_name"],
            "shot_count": row["shot_count"],
            "club_speed_sample_count": row["club_speed_sample_count"],
            "avg_carry": row["avg_carry"],
            "carry_stdev": stdev(row["avg_carry"], row["avg_carry_sq"]),
            "min_carry": row["min_carry"],
            "max_carry": row["max_carry"],
            "avg_hla": row["avg_hla"],
            "hla_stdev": stdev(row["avg_hla"], row["avg_hla_sq"]),
            "avg_ball_speed": avg_ball_speed,
            "avg_club_speed": avg_club_speed,
            "avg_club_path": row["avg_club_path"],
            "smash_factor": (avg_ball_speed / avg_club_speed)
                if avg_club_speed and avg_ball_speed else None,
        })

    return {"status": "ok", "round_id": round_id, "player": player, "clubs": clubs}


if __name__ == "__main__":
    mcp.run()
