"""The dashboard pages' scoring and course data, read from bay-rules's and the projector's tables.

The rules (scores, skins, GIR and the rest, whose turn it is, pace of play) live in bay-rules, which
writes finished answers to `context_*` tables beside the projections. This puts those answers into the
shapes the pages have always read from /api/scoreboard and /api/live, so the pages did not change and the
dashboard no longer computes any of it. Reading only; no rule is applied here.

If bay-rules has not run (or not yet on a round), the answer says so (`"context": "not_ready"`) and
carries what is known without it, rather than a scoreboard that looks empty by accident.
"""


def _has(cur, name):
    return cur.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def round_uid(cur, rid):
    """The round's UUID (bay-capture's mcp/identity.py), the key the context tables use."""
    if not _has(cur, "uid_index"):
        return None
    row = cur.execute("SELECT uid FROM uid_index WHERE kind='round' AND row_id=?", (rid,)).fetchone()
    return row[0] if row else None


def ready(cur, uid):
    return bool(uid) and _has(cur, "context_rounds") and \
        cur.execute("SELECT 1 FROM context_rounds WHERE round_uid=?", (uid,)).fetchone() is not None


def _entry(r):
    return {"score": r["strokes"], "to_par": r["to_par"], "conceded": bool(r["conceded"]),
            "in_progress": bool(r["in_progress"])}


def scoreboard(cur, rid, meta):
    """The /api/scoreboard body for a round. `meta` supplies what is not scoring: round_started_at,
    round_ended_at, course, course_name and player_names."""
    uid = round_uid(cur, rid)
    base = {"round_id": rid, **meta}
    if not ready(cur, uid):
        return {**base, "context": "not_ready", "players": [], "holes": [], "completed_holes": [], "pars": {},
                "scores": {}, "skins_won": {}, "hole_winner": {}, "skins_pending": 0, "teams": None, "ctp": {},
                "gir": {}, "fir": {}, "fir_eligible": 0, "putts": {}, "longest_drive": {}, "sand_save": {},
                "proximity": {}, "timers": {}}

    q = lambda sql: cur.execute(sql, (uid,)).fetchall()  # noqa: E731
    players = [r["player"] for r in q("SELECT player FROM context_totals WHERE round_uid=? ORDER BY player")]
    pars = {r["hole"]: r["par"] for r in q("SELECT hole, par FROM context_holes WHERE round_uid=? ORDER BY hole")}

    scores = {p: {} for p in players}
    for r in q("SELECT * FROM context_scorecard WHERE round_uid=? ORDER BY player, hole"):
        scores[r["player"]][r["hole"]] = _entry(r)

    head = q("SELECT * FROM context_round_stats WHERE round_uid=?")[0]
    skins = {r["player"]: r["skins_won"] for r in q("SELECT player, skins_won FROM context_skins WHERE round_uid=?")}
    winners = {r["hole"]: (str(r["winner"]) if r["winner"] is not None else None)
               for r in q("SELECT hole, winner FROM context_hole_winners WHERE round_uid=?")}
    stats = {r["player"]: r for r in q("SELECT * FROM context_player_stats WHERE round_uid=?")}
    ctp = {}
    for r in q("SELECT * FROM context_ctp WHERE round_uid=? ORDER BY hole, rank"):
        ctp.setdefault(r["hole"], []).append({"player": r["player"], "dist": r["distance_to_pin_m"]})
    prox = {}
    for r in q("SELECT * FROM context_proximity WHERE round_uid=? ORDER BY player, band_from_yd"):
        prox.setdefault(r["player"], {})["%d-%d" % (r["band_from_yd"], r["band_to_yd"])] = r["average_left_m"]
    pace = {r["player"]: r for r in q("SELECT * FROM context_pace WHERE round_uid=?")}

    return {
        **base,
        "players": players,
        "holes": sorted(pars),
        "completed_holes": sorted(r["hole"] for r in cur.execute(
            "SELECT DISTINCT hole FROM hole_events WHERE round_id=?", (rid,))),
        "pars": pars,
        "scores": {str(p): v for p, v in scores.items()},
        "skins_won": {str(p): skins.get(p, 0) for p in players},
        "hole_winner": {str(h): w for h, w in winners.items()},
        "skins_pending": head["skins_pending"],
        "teams": _teams(cur, uid, players, skins),
        "ctp": {str(h): v for h, v in ctp.items()},
        "gir": {str(p): stats[p]["gir"] if p in stats else 0 for p in players},
        "fir": {str(p): stats[p]["fir"] if p in stats else 0 for p in players},
        "fir_eligible": head["fir_eligible"],
        "putts": {str(p): stats[p]["putts"] if p in stats else 0 for p in players},
        "longest_drive": {str(p): stats[p]["longest_drive_yd"] if p in stats else None for p in players},
        "sand_save": {str(p): {"saves": stats[p]["sand_saves"] if p in stats else 0,
                               "opp": stats[p]["sand_opportunities"] if p in stats else 0} for p in players},
        "proximity": {str(p): prox.get(p, {}) for p in players},
        "timers": {str(p): _timer(pace.get(p)) for p in players},
    }


def _timer(r):
    return {"avg_prep_s": r["avg_prep_s"] if r else None, "max_prep_s": r["max_prep_s"] if r else None,
            "total_prep_s": r["total_prep_s"] if r else None, "shots_timed": r["shots_timed"] if r else 0,
            "last_fired_at": r["last_fired_at"] if r else None}


def _teams(cur, uid, players, skins):
    """Scramble only: one entry per team, as the pages read it. None otherwise."""
    members = {}
    for r in cur.execute("SELECT player, team FROM context_teams WHERE round_uid=? ORDER BY player", (uid,)):
        members.setdefault(r["team"], []).append(r["player"])
    if not members:
        return None
    team_scores = {k: {} for k in members}
    for r in cur.execute("SELECT * FROM context_team_scores WHERE round_uid=? ORDER BY team, hole", (uid,)):
        team_scores[r["team"]][r["hole"]] = _entry(r)
    team_skins = {r["team"]: r["skins_won"] for r in cur.execute(
        "SELECT team, skins_won FROM context_team_skins WHERE round_uid=?", (uid,))}
    used = {}
    for r in cur.execute("SELECT player, hole, balls FROM context_balls_used WHERE round_uid=?", (uid,)):
        used.setdefault(r["player"], {})[r["hole"]] = r["balls"]
    out = []
    for i, k in enumerate(sorted(members)):
        out.append({
            "team": k, "label": "Team %d" % (i + 1), "players": members[k],
            "scores": {str(h): e for h, e in team_scores[k].items()},
            "skins": team_skins.get(k, 0),
            "balls_used": {str(p): {str(h): n for h, n in used.get(p, {}).items()} for p in members[k]},
        })
    return out


def live_turn(cur, rid, names):
    """The turn in play (the /api/live `up_next`): whose ball is next and from how far, who is after
    them. None when nobody is up (the round has ended, or has no shot yet). `names` is {player: name}.
    The club GSPro has selected is not here: it is live pre-shot state the caller adds."""
    uid = round_uid(cur, rid)
    if not ready(cur, uid) or not _has(cur, "context_turn"):
        return None
    t = cur.execute("SELECT * FROM context_turn WHERE round_uid=?", (uid,)).fetchone()
    if t is None:
        return None
    n = {
        "hole": t["hole"], "par": t["par"], "rotation": t["rotation"],
        "player": {"player": t["player"], "name": names.get(t["player"])},
        "order": [{"player": o["player"], "name": names.get(o["player"]), "done": bool(o["done"])}
                  for o in cur.execute("SELECT * FROM context_turn_order WHERE round_uid=? ORDER BY position", (uid,))],
        "on_tee": bool(t["on_tee"]), "on_green": bool(t["on_green"]),
        "tee_box": t["tee_box"], "pin_day": t["pin_day"],
        "distance_m": t["distance_m"], "distance_yd": t["distance_yd"],
        "flat_yd": t["flat_yd"], "elevation_yd": t["elevation_yd"],
        "lie": t["lie"], "shot_number": t["shot_number"], "to_par": t["to_par"],
        "next_up": ({"player": t["next_up_player"], "name": names.get(t["next_up_player"]),
                     "hole": t["next_up_hole"]} if t["next_up_player"] is not None else None),
    }
    return n


# -- the course, as it was when the round was played ----------------------------------------------------
# The course files are captured by mcp/course_collector.py and parsed by the projector into course_* tables,
# once per version; a round is tied to the version it started on (rounds.course_version). So nothing here
# reads the disk, and a course update made since cannot move an old round's hole map.

def _version(cur, rid):
    if not _has(cur, "course_tees"):
        return None
    row = cur.execute("SELECT course_version FROM rounds WHERE round_id=?", (rid,)).fetchone()
    return row[0] if row else None


def course_display_name(cur, slug):
    """The course's own name with its spaces and capitals ("Johnny Goodman", not the "johnnygoodman_gsp"
    slug), from the newest version of the course captured. "" when none was."""
    if not slug or not _has(cur, "course_versions"):
        return ""
    row = cur.execute("SELECT display_name FROM course_versions WHERE course = ? COLLATE NOCASE "
                      "AND display_name IS NOT NULL ORDER BY rowid DESC LIMIT 1", (slug,)).fetchone()
    return row[0] if row else ""


def round_course(cur, rid):
    """{"tee_box", "pin_day"} for a round, as bay-rules worked them out; nulls when it has not."""
    uid = round_uid(cur, rid)
    if uid and _has(cur, "context_round_course"):
        row = cur.execute("SELECT tee_box, pin_day FROM context_round_course WHERE round_uid=?", (uid,)).fetchone()
        if row:
            return {"tee_box": row[0], "pin_day": row[1]}
    return {"tee_box": None, "pin_day": None}


def hole_pins(cur, rid, hole):
    """The pin positions of a hole, one per day: [{"day", "x", "z"}]."""
    version = _version(cur, rid)
    if not version:
        return []
    return [{"day": r["day"], "x": r["x"], "z": r["z"]} for r in cur.execute(
        "SELECT day, x, z FROM course_pins WHERE course_version=? AND hole=? ORDER BY rowid", (version, hole))]


def tee_position(cur, rid, hole, tee_type):
    """{"x", "z"} of one tee box on a hole, or None."""
    version = _version(cur, rid)
    if not version or not tee_type:
        return None
    row = cur.execute("SELECT x, z FROM course_tees WHERE course_version=? AND hole=? AND tee_type=?",
                      (version, hole, tee_type)).fetchone()
    return {"x": row["x"], "z": row["z"]} if row and row["x"] is not None else None


def hole_geometry(cur, rid, hole):
    """What the hole map draws for a hole: the tee boxes, the aim points and the green centre, the pins, and
    the outlines of hazards within 80 m of the green. {} when no version of the course was captured, or it has
    nothing for the hole."""
    version = _version(cur, rid)
    if not version:
        return {}
    tees, aim1, aim2, green_center = {}, None, None, None
    rows = cur.execute("SELECT tee_type, kind, x, z FROM course_tees WHERE course_version=? AND hole=? "
                       "AND x IS NOT NULL ORDER BY rowid", (version, hole)).fetchall()
    pins = hole_pins(cur, rid, hole)
    if not rows and not pins:
        return {}
    for r in rows:
        pos = {"x": r["x"], "z": r["z"]}
        if r["kind"] == "green_center":
            green_center = pos
        elif r["kind"] == "aim1":
            aim1 = pos
        elif r["kind"] == "aim2":
            aim2 = pos
        else:
            tees[r["tee_type"]] = pos
    hazards = []
    if green_center:
        outlines = {}
        for h in cur.execute("SELECT hazard, island_green, x, z FROM course_hazards WHERE course_version=? "
                             "ORDER BY hazard, point", (version,)):
            outlines.setdefault((h["hazard"], bool(h["island_green"])), []).append({"x": h["x"], "z": h["z"]})
        for (_, island), coords in sorted(outlines.items()):
            if any(abs(c["x"] - green_center["x"]) <= 80 and abs(c["z"] - green_center["z"]) <= 80 for c in coords):
                hazards.append({"island_green": island, "coords": coords})
    return {"green_center": green_center, "pins": pins, "tees": tees, "aim1": aim1, "aim2": aim2,
            "hazards": hazards}
