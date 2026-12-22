"""Export every real swing, one CSV per player, for building swing profiles.

Reads the projected tables only (read-only); no parsing of its own. Each row is
one shot from `shots` (the launch monitor's ball data as GSPro logged it), with:
  - the player's name (round_players, else GSPro's own records),
  - club data from the Open Connect link (club_readings, matched by flight numbers),
  - GSPro's own record of the shot (gspro_shots): lie before and after, distance
    to the pin before and after, total distance.

Left out: rounds that overlap a swing-bot session (synthetic.py) unless
--include-synthetic; shots with no launch data (remote players' score-only rows);
mouse-mode shots (ball speed under 2 mph: GSPro's 0-1 power value).
A database without bot-session records (the pre-v4 archive) is filtered by name
instead: --players with a roster file, since bot personas never use a league name.

    python mcp/export_player_shots.py --out local/profiles
    GSPRO_SIM_CONFIG=other.toml python mcp/export_player_shots.py ...   (another DB)
"""
import argparse
import csv
import math
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import sim_config  # noqa: E402
import synthetic  # noqa: E402

M_TO_YD = 1.0936133
SURFACES = {1: "Rough", 2: "Fairway", 3: "Deep Rough", 5: "Green", 11: "Sand", 12: "Semi Rough", 18: "Tee"}
SHORT_YD = 50   # a non-putt played from inside this is 'short' (chip / pitch)

FIELDS = [
    "player", "round_id", "course", "date_utc", "fired_at", "hole", "par", "shot_in_hole",
    "shot_type", "club", "club_source",
    "ball_speed_mph", "vla_deg", "hla_deg", "total_spin_rpm", "spin_axis_deg",
    "back_spin_rpm", "side_spin_rpm", "carry_yd", "roll_ft",
    "club_speed_mph", "club_path_deg", "smash",
    "lie_before", "lie_after", "first_bounce", "to_pin_before_yd", "to_pin_after_yd",
    "total_distance_yd", "putt", "holed", "mulligan", "hazard", "shot_id",
    "lie_up_deg", "lie_right_deg", "lie_status", "lie_age_s",
    "wind_speed", "wind_unit", "wind_dir_deg", "wind_status", "wind_age_s",
]


def r(v, n=2):
    return None if v is None else round(v, n)


def hud_columns(c):
    """The lie slope (+ = UP, + = RIGHT) and wind (dir clockwise from the aim line) at the
    strike; empty when the shot has no row. *_age_s: how old the value was (0 = fresh)."""
    if c is None:
        return {}
    k = c.keys()
    age = lambda name: r(c[name], 1) if name in k else None  # noqa: E731  (older databases lack it)
    return {"lie_up_deg": c["up_deg"], "lie_right_deg": c["right_deg"], "lie_status": c["lie_status"],
            "lie_age_s": age("lie_age_s"), "wind_speed": c["wind_speed"], "wind_unit": c["wind_unit"],
            "wind_dir_deg": c["wind_dir_deg"], "wind_status": c["wind_status"],
            "wind_age_s": age("wind_age_s")}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default=str(ROOT / "local" / "profiles"), help="output folder")
    ap.add_argument("--db", default=None, help="database (default: paths.db from the config)")
    ap.add_argument("--include-synthetic", action="store_true", help="keep swing-bot rounds")
    ap.add_argument("--min-shots", type=int, default=1, help="skip players with fewer shots")
    ap.add_argument("--players", help="file of player names, one per line: export only these "
                    "(a league roster; swing-bot personas never use a league name)")
    a = ap.parse_args()

    db = a.db or sim_config.path("paths.db")
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

    roster = None
    if a.players:
        roster = {ln.strip().lower() for ln in open(a.players, encoding="utf-8") if ln.strip() and not ln.startswith("#")}
    bot = set() if a.include_synthetic else synthetic.synthetic_round_ids(cur)
    rounds = {x["round_id"]: x for x in cur.execute("SELECT * FROM rounds")}
    names = {(x["round_id"], x["player_index"]): x["name"]
             for x in cur.execute("SELECT round_id, player_index, name FROM round_players")}
    holes = {(x["round_id"], x["hole"]): x for x in cur.execute("SELECT * FROM round_holes")}
    # Club data: the matched reading nearest the shot in time, within a day. A shot can
    # collect several: the bot re-sends a real shot's exact flight numbers days later,
    # and the matcher (flight numbers only) attaches those too, overwriting
    # shots.club_name. A day still covers a collector catching up an old log.
    shot_time = {x[0]: x[1] for x in cur.execute("SELECT id, created_at FROM shots")}
    club_rows, far = {}, 0
    for x in cur.execute("SELECT matched_shot_id, club_name, club_speed, club_path, created_at "
                         "FROM club_readings WHERE matched_shot_id IS NOT NULL"):
        st = shot_time.get(x["matched_shot_id"])
        if not st:
            continue
        gap = abs((synthetic._t(x["created_at"]) - synthetic._t(st)).total_seconds())
        if gap > 86400:
            far += 1
            continue
        best = club_rows.get(x["matched_shot_id"])
        if best is None or gap < best[0]:
            club_rows[x["matched_shot_id"]] = (gap, x)
    club_rows = {k: v[1] for k, v in club_rows.items()}
    wire_shots = {x[0] for x in cur.execute(
        "SELECT DISTINCT matched_shot_id FROM club_readings WHERE matched_shot_id IS NOT NULL")}

    # GSPro's own records by (course, hole, ball speed). One shot can have several:
    # GSPro copies the ball speed onto a penalty / re-tee / auto-putt record, so the
    # real one is the record whose distance to the pin matches our log's.
    gs = defaultdict(list)
    for g in cur.execute("SELECT * FROM gspro_shots WHERE COALESCE(shot_result,0) <> 1 "
                         "AND ball_speed IS NOT NULL"):
        gs[((g["course_key"] or "").lower(), g["hole"], round(g["ball_speed"], 1))].append(g)

    def gspro_for(s, course):
        best = None
        for g in gs.get(((course or "").lower(), s["hole"], round(s["launch_speed"], 1)), ()):
            if abs(g["ball_speed"] - s["launch_speed"]) > 0.05:
                continue
            if s["distance_to_pin"] is not None and g["distance_to_pin"] is not None \
                    and abs(g["distance_to_pin"] - s["distance_to_pin"]) > 0.05:
                continue
            if g["captured_at"] < (rounds[s["round_id"]]["started_at"] or ""):
                continue
            if best is None or g["hole_shot"] < best["hole_shot"]:
                best = g
        return best

    shots = cur.execute("SELECT * FROM shots WHERE launch_speed IS NOT NULL ORDER BY round_id, player, hole, id").fetchall()
    try:  # the HUD at the strike; a database from before the HUD readings has none
        conditions = {c["shot_id"]: c for c in cur.execute("SELECT * FROM shot_conditions")}
    except sqlite3.OperationalError:
        conditions = {}

    # Club codes for GSPro's club index, learned from shots that have both.
    by_index = defaultdict(Counter)
    matched = {}
    for s in shots:
        rd = rounds.get(s["round_id"])
        g = gspro_for(s, rd["course"]) if rd else None
        matched[s["id"]] = g
        club = club_rows[s["id"]]["club_name"] if s["id"] in club_rows else             (None if s["id"] in wire_shots else s["club_name"])
        if g is not None and g["club_index"] is not None and club:
            by_index[g["club_index"]][club] += 1
    index_club = {i: c.most_common(1)[0][0] for i, c in by_index.items()
                  if c.most_common(1)[0][1] >= 0.9 * sum(c.values())}

    out = defaultdict(list)
    prev_pin = {}
    skipped = Counter()
    for s in shots:
        rid = s["round_id"]
        rd = rounds.get(rid)
        if rd is None:
            skipped["no round"] += 1
            continue
        if rid in bot:
            skipped["swing-bot round"] += 1
            continue
        if s["launch_speed"] < 2:
            skipped["mouse mode"] += 1
            continue
        g = matched[s["id"]]
        name = names.get((rid, s["player"])) or (g["player_name"] if g else None)
        if not name:
            skipped["no player name"] += 1
            continue
        if roster is not None and name.lower() not in roster:
            skipped["not on the --players list"] += 1
            continue

        cr = club_rows.get(s["id"])
        club = cr["club_name"] if cr else (None if s["id"] in wire_shots else s["club_name"])
        src = "wire" if club else None
        if not club and g is not None and g["club_index"] in index_club:
            club, src = index_club[g["club_index"]], "gspro_index"

        key = (rid, s["player"], s["hole"])
        before = prev_pin.get(key)
        if before is None:
            h = holes.get((rid, s["hole"]))
            if g is not None and h and h["pin_x"] is not None and g["start_x"] is not None:
                before = math.hypot(g["start_x"] - h["pin_x"], g["start_z"] - h["pin_z"])
        prev_pin[key] = s["distance_to_pin"]

        lie_before = SURFACES.get(g["starting_surface"]) if g is not None else None
        if s["putt"] or lie_before == "Green":
            kind = "putt"
        elif before is not None and before * M_TO_YD < SHORT_YD:
            kind = "short"
        elif before is None and not (g is not None and g["hole_shot"] == 1):
            kind = None
        else:
            kind = "full"

        tspin, axis = s["total_spin"], s["spin_axis"]
        bs = ss = None
        if tspin is not None and axis is not None:
            bs = tspin * math.cos(math.radians(axis))
            ss = tspin * math.sin(math.radians(axis))
        if cr is not None or s["id"] in wire_shots:
            cs, cp = (cr["club_speed"], cr["club_path"]) if cr else (None, None)
        else:
            cs, cp = s["club_speed"], s["club_path"]
        out[name].append({
            "player": name, "round_id": rid, "course": rd["course"],
            "date_utc": (s["fired_at"] or s["created_at"] or "")[:10], "fired_at": s["fired_at"] or s["created_at"],
            "hole": s["hole"], "par": holes[(rid, s["hole"])]["par"] if (rid, s["hole"]) in holes else None,
            "shot_in_hole": g["hole_shot"] if g is not None else None,
            "shot_type": kind, "club": club, "club_source": src,
            "ball_speed_mph": r(s["launch_speed"]), "vla_deg": r(s["vla"]), "hla_deg": r(s["hla"]),
            "total_spin_rpm": r(tspin, 0), "spin_axis_deg": r(axis),
            "back_spin_rpm": r(bs, 0), "side_spin_rpm": r(ss, 0),
            "carry_yd": r(s["carry"]), "roll_ft": r(s["roll_ft"]),
            "club_speed_mph": r(cs), "club_path_deg": r(cp),
            "smash": r(s["launch_speed"] / cs, 3) if cs else None,
            "lie_before": lie_before,
            "lie_after": SURFACES.get(g["ending_surface"]) if g is not None else None,
            "first_bounce": s["surface"],
            "to_pin_before_yd": r(before * M_TO_YD if before is not None else None, 1),
            "to_pin_after_yd": r(s["distance_to_pin"] * M_TO_YD if s["distance_to_pin"] is not None else None, 1),
            "total_distance_yd": r(g["total_distance"] * M_TO_YD, 1) if g is not None and g["total_distance"] is not None else None,
            "putt": s["putt"], "holed": s["holed"], "mulligan": s["mulligan"], "hazard": s["hazard"],
            "shot_id": s["id"],
            **hud_columns(conditions.get(s["id"])),
        })

    outdir = Path(a.out)
    outdir.mkdir(parents=True, exist_ok=True)
    allrows = []
    summary = []
    for name, rows in sorted(out.items(), key=lambda kv: -len(kv[1])):
        rows.sort(key=lambda x: x["fired_at"] or "")
        allrows += rows
        if len(rows) < a.min_shots:
            continue
        fn = outdir / (re.sub(r"[^A-Za-z0-9_-]+", "_", name) + ".csv")
        with open(fn, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=FIELDS)
            w.writeheader()
            w.writerows(rows)
        kinds = Counter(x["shot_type"] for x in rows)
        summary.append((name, len(rows), kinds["full"], kinds["short"], kinds["putt"],
                        sum(1 for x in rows if x["club"]), sum(1 for x in rows if x["club_speed_mph"]),
                        min(x["date_utc"] for x in rows), max(x["date_utc"] for x in rows)))
    allrows.sort(key=lambda x: x["fired_at"] or "")
    with open(outdir / "_all_players.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(allrows)

    print(f"{'player':16} {'shots':>5} {'full':>5} {'short':>5} {'putt':>5} {'club':>5} {'clubspd':>7}  dates")
    for x in summary:
        print(f"{x[0]:16} {x[1]:5} {x[2]:5} {x[3]:5} {x[4]:5} {x[5]:5} {x[6]:7}  {x[7]}..{x[8]}")
    print(f"\n{len(allrows)} shots, {len(out)} players -> {outdir}")
    print("skipped:", dict(skipped) or "none")
    print(f"club readings ignored (matched a shot over a day away; swing-bot replays): {far}")
    print("club codes learned from GSPro's club index:", dict(sorted(index_club.items())))


if __name__ == "__main__":
    main()
