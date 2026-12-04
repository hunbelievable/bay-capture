"""Replay each fixture through the projector and compare with what it produced before.

    python tests/run_fixtures.py                 # check every fixture
    python tests/run_fixtures.py two_player_nine # check one
    python tests/run_fixtures.py --update NAME   # record the current output as expected
    python tests/run_fixtures.py --demo          # build local/demo/: every fixture in one
                                                 # DB, to look at the dashboard without GSPro

Each fixture is loaded into a fresh database exactly as the collectors would have
written it (raw_events + raw_round_files), then `projector.py --once` runs over it
in its own process, pointed there by GSPRO_SIM_CONFIG -- your config.toml and
your real database are never touched. The structured tables it writes are
compared with tests/fixtures/<name>/expected.json.

A difference is not automatically a bug: a parser fix SHOULD change the output.
Read the diff, and if the new output is right, --update it.

Course files are deliberately not used (paths.gspro_courses points nowhere), so
the result is the same on every machine whatever courses are installed. Par then
comes only from the log's end-of-round hole list.
"""
import base64
import gzip
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import zlib
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
FIXTURES = HERE / "fixtures"
PROJECTOR = ROOT / "mcp" / "projector.py"

# Everything projector.py writes, i.e. everything a parser change can move.
TABLES = ["rounds", "round_holes", "round_players", "round_teams", "shots", "hole_events",
          "hole_putts", "putt_reads", "shot_waypoints", "screen_prompts", "gspro_shots",
          "gspro_settings", "gspro_profiles", "hole_pops", "ball_placements"]

RAW_SCHEMA = """
CREATE TABLE IF NOT EXISTS raw_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, line TEXT NOT NULL, source TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS raw_events_beta (
    id INTEGER PRIMARY KEY AUTOINCREMENT, line TEXT NOT NULL, source TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS raw_round_files (
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, sha1 TEXT NOT NULL,
    file_mtime TEXT, content BLOB NOT NULL, created_at TEXT NOT NULL);
"""


def _jsonl(path):
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def load(fixture, db):
    """Write a fixture's raw data into db the way the collectors would have."""
    meta = json.loads((fixture / "meta.json").read_text(encoding="utf-8"))
    table = meta.get("raw_table", "raw_events")
    source = "Player.log" if table == "raw_events_beta" else "output_log.txt"
    conn = sqlite3.connect(db)
    conn.executescript(RAW_SCHEMA)
    conn.executemany("INSERT INTO %s (line, source, created_at) VALUES (?,?,?)" % table,
                     [(e["line"], source, e["t"]) for e in _jsonl(fixture / "raw_events.jsonl.gz")])
    for f in _jsonl(fixture / "round_files.jsonl.gz"):
        raw = base64.b64decode(f["b64"])
        conn.execute("INSERT INTO raw_round_files (name, sha1, file_mtime, content, created_at) VALUES (?,?,?,?,?)",
                     (f["name"], hashlib.sha1(raw).hexdigest(), f["mtime"], zlib.compress(raw), f["t"]))
    conn.commit()
    conn.close()


def write_config(tmp, db):
    cfg = tmp / "config.toml"
    cfg.write_text("[paths]\ndb = '%s'\ngspro_courses = '%s'\n"
                   % (db.as_posix(), (tmp / "no-courses").as_posix()), encoding="utf-8")
    return cfg


def project(cfg):
    env = dict(os.environ, GSPRO_SIM_CONFIG=str(cfg), PYTHONIOENCODING="utf-8")
    r = subprocess.run([sys.executable, str(PROJECTOR), "--once"], cwd=str(ROOT), env=env,
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise RuntimeError("projector failed:\n" + r.stdout[-3000:] + r.stderr[-3000:])
    return r.stdout


def dump(db):
    """Every projected table as sorted rows, so the comparison ignores row order
    but nothing else."""
    conn = sqlite3.connect(db)
    out = {}
    for t in TABLES:
        cur = conn.execute("SELECT * FROM %s" % t)
        cols = [d[0] for d in cur.description]
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        rows.sort(key=lambda r: json.dumps(r, sort_keys=True, default=str))
        out[t] = rows
    conn.close()
    return out


def diff(expected, actual, limit=5):
    lines = []
    for t in TABLES:
        e, a = expected.get(t, []), actual.get(t, [])
        if e == a:
            continue
        ek = [json.dumps(r, sort_keys=True, default=str) for r in e]
        ak = [json.dumps(r, sort_keys=True, default=str) for r in a]
        gone = [r for r in ek if r not in set(ak)]
        new = [r for r in ak if r not in set(ek)]
        lines.append("  %s: expected %d rows, got %d (%d missing, %d new)" % (t, len(e), len(a), len(gone), len(new)))
        for r in gone[:limit]:
            lines.append("    - " + r[:300])
        for r in new[:limit]:
            lines.append("    + " + r[:300])
    return lines


def run(fixture, update=False):
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        db = tmp / "fixture.sqlite"
        load(fixture, db)
        project(write_config(tmp, db))
        actual = dump(db)
    exp_path = fixture / "expected.json"
    if update:
        exp_path.write_text(json.dumps(actual, indent=1, sort_keys=True, default=str) + "\n", encoding="utf-8")
        counts = ", ".join("%s %d" % (t, len(actual[t])) for t in TABLES if actual[t])
        return True, ["recorded: " + counts]
    if not exp_path.exists():
        return False, ["no expected.json yet -- run with --update %s" % fixture.name]
    expected = json.loads(exp_path.read_text(encoding="utf-8"))
    # Round-trip actual through JSON so types compare the way they were stored.
    actual = json.loads(json.dumps(actual, sort_keys=True, default=str))
    d = diff(expected, actual)
    return not d, d


def demo():
    out = ROOT / "local" / "demo"
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    db = out / "gspro_demo.sqlite"
    fixtures = sorted((f for f in FIXTURES.iterdir() if (f / "meta.json").exists()),
                      key=lambda f: json.loads((f / "meta.json").read_text())["captured"][0])
    for f in fixtures:
        load(f, db)
    cfg = out / "config.toml"
    # Its own port, so it can run beside (and never be mistaken for) a real session.
    cfg.write_text("# Demo: the test fixtures as one database. Not your sim.\n"
                   "[paths]\ndb = '%s'\n\n[ports]\napi = 7490\nscoreboard = 7495\n" % db.as_posix(), encoding="utf-8")
    # The pages are bay-scoreboard's: its own override, pointed at this demo's API.
    (out / "scoreboard.toml").write_text("# Demo: the dashboard pages against the demo APIs.\n"
                                         "[server]\nport = 7495\n\n[api]\nport = 7496\n\n"
                                         "[datacollect]\nport = 7490\n", encoding="utf-8")
    # The pages read bay-api, which serves what bay-rules works out: both over the demo database.
    (out / "context.toml").write_text("[paths]\ndb = '%s'\n" % db.as_posix(), encoding="utf-8")
    (out / "api.toml").write_text("# Demo: this PC only.\n[server]\nport = 7496\n\n[access]\nnetwork = \"pc\"\n"
                                  "app_ports = [7495]\n\n[paths]\ndb = '%s'\n" % db.as_posix(), encoding="utf-8")
    project(cfg)
    context = ROOT.parent / "bay-rules" / "context_service.py"
    if context.exists():
        subprocess.run([sys.executable, str(context), "--once"], check=True,
                       env=dict(os.environ, GSPRO_CONTEXT_CONFIG=str(out / "context.toml")))
    print("Demo database: %s (%d rounds)" % (db, len(fixtures)))
    print("Serve the API from it, from this folder (PowerShell):")
    print('  $env:GSPRO_API_CONFIG = "%s"' % (out / "api.toml"))
    print("  python ..\\bay-api\\api_server.py")
    print("and the pages from theirs, in a second PowerShell window:")
    print('  $env:GSPRO_SCOREBOARD_CONFIG = "%s"' % (out / "scoreboard.toml"))
    print("  python ..\\bay-scoreboard\\scoreboard_server.py")
    print("then open http://localhost:7495/history")
    print("(Only the Verify page also needs this repo's own API, which is optional: "
          '$env:GSPRO_SIM_CONFIG = "%s", then python dashboard\\api.py)' % cfg)
    print("Stop each server with Ctrl+C when you are done.")


def main():
    args = sys.argv[1:]
    if "--demo" in args:
        demo()
        return
    update = "--update" in args
    names = [a for a in args if not a.startswith("--")]
    fixtures = [FIXTURES / n for n in names] if names else \
        sorted(f for f in FIXTURES.iterdir() if (f / "meta.json").exists())
    failed = 0
    for f in fixtures:
        ok, notes = run(f, update)
        print("%s  %s" % ("ok  " if ok else "FAIL", f.name))
        for n in notes:
            print(n)
        failed += not ok
    if failed:
        sys.exit("%d of %d fixtures differ" % (failed, len(fixtures)))
    print("All %d fixtures match." % len(fixtures))


if __name__ == "__main__":
    main()
