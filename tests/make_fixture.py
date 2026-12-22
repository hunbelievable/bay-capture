"""Build a test fixture from one round (or consecutive rounds) in your database, with
personal data removed.

    python tests/make_fixture.py --round -364262779 --name two_player_nine \\
        --describe "Two players, nine holes, auto-putt."

    # a round buried in log spam: drop the noise, and the fixture records what went
    python tests/make_fixture.py --round 368 --name gimmes_mulligans \\
        --drop "GrassShader|_Displacement|texture-adder" --describe "..."

    # consecutive rounds in one fixture, for state carried from one round to the next
    python tests/make_fixture.py --round -361249247 --round -361912693 --name back_to_back

Writes tests/fixtures/<name>/:
    raw_events.jsonl.gz   the round's log lines, in order, with capture times
    round_files.jsonl.gz  currentRound.dat / Settings.vgs snapshots taken during it
                          (plus the last Settings.vgs before it, for the rotation style)
    meta.json             what the fixture covers and how it was made

then run `python tests/run_fixtures.py --update <name>` to record what the
projector makes of it. Everything is scrubbed by tests/scrub.py, and the fixture
is refused if anything personal survives (see Scrubber.leaks).
"""
import argparse
import base64
import gzip
import json
import re
import sqlite3
import sys
import zlib
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
import scrub  # noqa: E402
import sim_config  # noqa: E402

FIXTURES = HERE / "fixtures"

# Lines that are pure noise and can be dropped when --drop is given a pattern
# that matches them: Unity follows each exception with a "(Filename: ...)"
# line and a blank line, which belong to the dropped block too.
_TRAILER = re.compile(r"^\s*$|^\(Filename: .* Line: \d+\)$")
# GSPro logs the holes array (par, tee and pin per hole) just after "Round Is
# Complete", and repeats the pair several times.
_CLOSING = re.compile(r'^\[\{"active"|Round Is Complete')
_AUTO_PUTT = re.compile(r"(\S+) Auto putt with \d+ putt")
_JSON_NAME = re.compile(r'"playerName"\s*:\s*"([^"]+)"')


def window(c, round_id):
    row = c.execute("SELECT course, started_at, ended_at FROM rounds WHERE round_id=?", (round_id,)).fetchone()
    if not row:
        sys.exit("No round %s in the database." % round_id)
    course, started, ended = row
    if not ended:
        sys.exit("Round %s has no end yet -- finish or abandon it first." % round_id)
    return course, started, ended


def players(c, round_id, lines, started, ended):
    """Every name that appears in the round, in order of first appearance."""
    seen = []
    for line in lines:
        for rx in (_AUTO_PUTT, _JSON_NAME):
            for m in rx.finditer(line):
                seen.append(m.group(1))
    seen += [r[0] for r in c.execute(
        "SELECT name FROM round_players WHERE round_id=? ORDER BY player_index", (round_id,))]
    seen += [r[0] for r in c.execute(
        "SELECT DISTINCT player_name FROM gspro_shots WHERE captured_at BETWEEN ? AND ?", (started, ended))]
    return [n for n in dict.fromkeys(seen) if n]


THIN_STEP = 8
THIN_NOTE = ("flight data thinned: GhostData.ActiveShotsArray dropped where it is an exact copy "
             "of activeShot, point lists in activeShot/GhostData keep the first, last and every %dth "
             "point (posListCount still gives the full length)" % THIN_STEP)


def thin_current_round(data: bytes) -> bytes:
    """Shrink a currentRound.dat for a fixture without changing anything the
    projector reads. Over 95% of the file is per-shot flight data no test uses
    yet: GhostData.ActiveShotsArray repeats activeShot exactly, and the flight
    point lists (activeShot.sd.pos / .path) run ~36 points a shot. The copy goes;
    the lists keep a few real points, so every field still has an example."""
    def thin(v):
        if isinstance(v, dict):
            return {k: thin(x) for k, x in v.items()}
        if isinstance(v, list):
            v = [thin(x) for x in v]
            if len(v) > THIN_STEP:
                v = v[::THIN_STEP] + ([v[-1]] if (len(v) - 1) % THIN_STEP else [])
            return v
        return v

    out = []
    for r in json.loads(data):
        if isinstance(r, dict):
            g = r.get("GhostData")
            if isinstance(g, dict) and "ActiveShotsArray" in g and g["ActiveShotsArray"] == r.get("activeShot"):
                r = dict(r, GhostData={k: x for k, x in g.items() if k != "ActiveShotsArray"})
            r = {k: thin(x) if k in ("activeShot", "GhostData") else x for k, x in r.items()}
        out.append(r)
    return json.dumps(out, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def every_known_name(c):
    names = set()
    for q in ("SELECT name FROM round_players", "SELECT player_name FROM gspro_shots"):
        names |= {r[0] for r in c.execute(q) if r[0]}
    return names


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--round", type=int, action="append", required=True,
                    help="rounds.round_id in your database; repeat for consecutive rounds")
    ap.add_argument("--name", required=True, help="fixture folder name, e.g. two_player_nine")
    ap.add_argument("--describe", default="", help="one line: what this fixture covers")
    ap.add_argument("--drop", action="append", default=[],
                    help="regex; matching lines (and their Unity trailers) are left out")
    ap.add_argument("--allow", action="append", default=[],
                    help="a known player name that is also ordinary GSPro text (e.g. Practice)")
    ap.add_argument("--all-snapshots", action="store_true",
                    help="keep every currentRound.dat snapshot, not just the last (each is ~2 MB)")
    ap.add_argument("--full-flight", action="store_true",
                    help="keep currentRound.dat's flight data whole instead of thinned "
                         "(for testing a parser of it)")
    ap.add_argument("--db", default=str(sim_config.path("paths.db")))
    args = ap.parse_args()

    c = sqlite3.connect("file:%s?mode=ro" % args.db, uri=True)
    windows = [window(c, r) for r in args.round]
    course = ", ".join(dict.fromkeys(w[0] for w in windows))
    started, ended = min(w[1] for w in windows), max(w[2] for w in windows)

    # Which raw table: whichever holds lines for this window (one build per round).
    table = "raw_events"
    if not c.execute("SELECT 1 FROM raw_events WHERE created_at BETWEEN ? AND ? LIMIT 1", (started, ended)).fetchone():
        table = "raw_events_beta"
    first_id, last_id = c.execute(
        "SELECT MIN(id), MAX(id) FROM %s WHERE created_at BETWEEN ? AND ?" % table, (started, ended)).fetchone()
    if first_id is None:
        sys.exit("No log lines captured for round %s." % args.round)
    # ended_at is the first "Round Is Complete", so the window stops short of the
    # holes array logged after it. Take the whole closing block: those lines and
    # their blank / Unity-trailer lines, up to the first line of anything else.
    for line_id, line in c.execute("SELECT id, line FROM %s WHERE id > ? ORDER BY id LIMIT 400" % table,
                                   (last_id,)).fetchall():
        if _CLOSING.search(line):
            last_id = line_id
        elif not _TRAILER.match(line):
            break
    # Start at the course load that opened the round. A fresh round starts on that
    # line, but a resumed one starts at "DB Round Found" a few lines later, and
    # without the load line the projector never learns the course (and so cannot
    # match GSPro's own shot records to it, which is where real-putt names come from).
    load = c.execute("SELECT id, created_at FROM %s WHERE id < ? AND line LIKE '%%Loading Course file%%' "
                     "ORDER BY id DESC LIMIT 1" % table, (first_id,)).fetchone()
    if load and (datetime.fromisoformat(started) - datetime.fromisoformat(load[1])).total_seconds() <= 120:
        first_id = load[0]
    rows = c.execute("SELECT line, created_at FROM %s WHERE id BETWEEN ? AND ? ORDER BY id" % table,
                     (first_id, last_id)).fetchall()

    drop = re.compile("|".join(args.drop)) if args.drop else None
    kept, dropped, in_block = [], 0, False
    for line, ts in rows:
        if drop and drop.search(line):
            dropped, in_block = dropped + 1, True
            continue
        if in_block and _TRAILER.match(line):
            dropped += 1
            continue
        in_block = False
        kept.append((line, ts))

    lines = [l for l, _ in kept]
    names = list(dict.fromkeys(n for r in args.round for n in players(c, r, lines, started, ended)))
    s = scrub.Scrubber(names, watch=every_known_name(c))

    events = [{"t": ts, "line": s.text(line)} for line, ts in kept]

    files = c.execute(
        "SELECT id, name, file_mtime, content, created_at FROM raw_round_files "
        "WHERE created_at BETWEEN ? AND ? "
        "   OR id = (SELECT MAX(id) FROM raw_round_files WHERE name='Settings.vgs' AND created_at <= ?) "
        "ORDER BY id", (started, ended, started)).fetchall()
    if not args.all_snapshots:
        # GSPro rewrites currentRound.dat with the whole round on every shot, so
        # the last snapshot holds every shot's final state; the earlier ones are
        # ~2 MB each of the same data, mostly ball-flight paths. Last per course
        # and GSPro round, not last overall: a window can also hold a later range
        # session (round 351's did), or a second round on the same course, whose
        # snapshots replace the first's in the file.
        last_by_round = {}
        for f in files:
            if f[1] == "currentRound.dat":
                recs = json.loads(zlib.decompress(f[3]))
                keys = {((r.get("CourseKey") or "").lower(), r.get("RoundID"))
                        for r in recs if isinstance(r, dict)}
                last_by_round[frozenset(keys)] = f[0]
        keep = set(last_by_round.values())
        files = [f for f in files if f[1] != "currentRound.dat" or f[0] in keep]
    snaps = []
    for _fid, name, mtime, content, ts in files:
        raw = zlib.decompress(content)
        if name == "Settings.vgs":
            clean = s.settings_vgs(raw)
        else:
            clean = s.current_round(raw)
            if not args.full_flight:
                clean = thin_current_round(clean)
        snaps.append({"t": ts, "name": name, "mtime": mtime, "b64": base64.b64encode(clean).decode()})

    # Refuse to write anything that still carries a name, email, ID or path.
    problems = set()
    for e in events:
        problems |= set(s.leaks(e["line"], allow=args.allow))
    for sn in snaps:
        body = base64.b64decode(sn["b64"]).decode("latin-1")
        problems |= set(s.leaks(body, allow=args.allow))
    if problems:
        sys.exit("Not written -- personal data survived scrubbing:\n  " + "\n  ".join(sorted(problems)) +
                 "\nIf one of these is ordinary GSPro text rather than a person, pass --allow NAME.")

    out = FIXTURES / args.name
    out.mkdir(parents=True, exist_ok=True)
    with gzip.open(out / "raw_events.jsonl.gz", "wt", encoding="utf-8", compresslevel=9) as f:
        for e in events:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")
    with gzip.open(out / "round_files.jsonl.gz", "wt", encoding="utf-8", compresslevel=9) as f:
        for sn in snaps:
            f.write(json.dumps(sn) + "\n")
    meta = {
        "name": args.name,
        "description": args.describe,
        "course": course,
        "players": len(names),
        "raw_table": table,
        "lines": len(events),
        "lines_dropped": dropped,
        "dropped_pattern": "|".join(args.drop) or None,
        "round_files": {n: sum(1 for x in snaps if x["name"] == n) for n in ("currentRound.dat", "Settings.vgs")},
        "snapshots": ("all" if args.all_snapshots else "last currentRound.dat per round")
                     + ("" if args.full_flight else "; " + THIN_NOTE),
        "captured": [started, ended],
        "scrubbed": "tests/scrub.py -- names, SGT IDs, GUIDs, emails, user folders, private addresses",
    }
    (out / "meta.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    print("wrote %s: %d lines (%d dropped), %d round-file snapshots, %d players"
          % (out, len(events), dropped, len(snaps), len(names)))
    print("next: python tests/run_fixtures.py --update %s" % args.name)


if __name__ == "__main__":
    main()
