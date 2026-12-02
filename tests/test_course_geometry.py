"""Course geometry projected from the stored course files (projector.project_course).

    python tests/test_course_geometry.py
"""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "mcp"), str(ROOT), str(ROOT / "tests"), str(ROOT / "dashboard")]
import api  # noqa: E402
import course_collector  # noqa: E402
import projector  # noqa: E402
import run_fixtures  # noqa: E402

BEFORE, AFTER = "2026-09-20T00:00:00+00:00", "2026-09-23T00:00:00+00:00"
SLUG = "3s_greenville"          # the real_putts fixture's course; round started 2026-09-22T15:51:40


def gkd_pins(hole):
    """The pins of a hole as the course file lists them (what the tables must hold)."""
    return [{"day": p["Day"], "x": p["Position"]["x"], "y": p["Position"]["y"], "z": p["Position"]["z"]}
            for p in (hole or {}).get("Pins", [])]


def gkd_doc(par1=4, pin_x=10.0, extra_hole=False, hazards=True):
    holes = [{
        "Enabled": True, "HoleNumber": 1, "Par": par1, "Index": 9,
        "Tees": [
            {"TeeType": "Black", "Enabled": True, "Distance": 320.5, "Position": {"x": 1.0, "y": 2.0, "z": 3.0}},
            {"TeeType": "Red", "Enabled": False, "Distance": 280.0, "Position": {"x": 4.0, "y": 5.0, "z": 6.0}},
            {"TeeType": "AimPoint1", "Enabled": True, "Position": {"x": 7.0, "y": 8.0, "z": 9.0}},
            {"TeeType": "GreenCenterPoint", "Enabled": True, "Position": {"x": 11.0, "y": 12.0, "z": 13.0}},
            {"TeeType": "NoPosition", "Enabled": True},
        ],
        "Pins": [{"Day": "Thursday", "Position": {"x": pin_x, "y": 0.5, "z": 20.0}},
                 {"Day": "Friday", "Position": {"x": pin_x + 1, "y": 0.5, "z": 21.0}}],
    }, {
        "Enabled": True, "HoleNumber": 2, "Par": 3, "Index": 17,
        "Tees": [{"TeeType": "Black", "Enabled": True, "Distance": 150.0, "Position": {"x": 0, "y": 0, "z": 0}}],
        "Pins": [{"Day": "Thursday", "Position": {"x": 5.0, "y": 0.0, "z": 5.0}}],
    }]
    if extra_hole:
        holes.append({"Enabled": True, "HoleNumber": 3, "Par": 5, "Index": 1, "Tees": [], "Pins": []})
    doc = {"gkversion": 4.09, "CourseName": "Test Course", "CoursePar": 12, "Holes": holes}
    if hazards:
        doc["Hazards"] = [
            {"islandGreen": True, "coords": [{"x": 1.0, "y": 0, "z": 2.0}, {"x": 3.0, "y": 0, "z": 4.0},
                                              {"x": 5.0, "y": 0, "z": 6.0}]},
            {"coords": [{"x": 50.0, "z": 60.0}, {"x": 70.0, "z": 80.0}]},          # no islandGreen key
        ]
    return doc


CSV = "HOLE\t1\t2\nPar\t5\t4\nIndex\t3\t7\n"
DETAILS = "a|b|c|d|e|f|g|h|3|5|4|4|4|4|4|4|4|4|4|4|4|4|4|4|4|4|"


def make_db(files):
    """A real_putts fixture database with raw_course_files rows: (name, bytes|None, mtime, created, size)."""
    tmp = Path(tempfile.mkdtemp())
    db = tmp / "t.sqlite"
    run_fixtures.load(ROOT / "tests" / "fixtures" / "real_putts", db)
    conn = sqlite3.connect(db)
    conn.executescript(course_collector.SCHEMA)
    for name, data, mtime, created in files:
        conn.execute("INSERT INTO raw_course_files (course, name, size, file_mtime, sha1, content, created_at) "
                     "VALUES (?,?,?,?,?,?,?)",
                     (SLUG, name, len(data) if data else 0, mtime, str(hash(data)) if data else None,
                      zlib.compress(data) if data else None, created))
    conn.commit()
    conn.close()
    return tmp, db


def project(tmp, db, replay=False):
    cfg = run_fixtures.write_config(tmp, db)
    if not replay:
        return run_fixtures.project(cfg)
    env = dict(os.environ, GSPRO_SIM_CONFIG=str(cfg), PYTHONIOENCODING="utf-8")
    r = subprocess.run([sys.executable, str(ROOT / "mcp" / "projector.py"), "--replay", "--once"], cwd=str(ROOT),
                       env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
    assert r.returncode == 0, r.stderr[-1500:]


def q(db, sql, *args):
    conn = sqlite3.connect(db)
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


GKD = lambda **kw: ("3s_greenville.GKD", json.dumps(gkd_doc(**kw)).encode(), BEFORE, BEFORE)  # noqa: E731


class ParParsing(unittest.TestCase):
    """The text helpers must read exactly what the old file-reading code read."""

    @staticmethod
    def old(course_dir):
        matches = list(course_dir.glob("*.gspcrse.csv")) if course_dir.is_dir() else []
        if matches:
            rows = [line.rstrip("\n").split("\t") for line in matches[0].read_text(errors="replace").splitlines()]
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
            if result:
                return result
        details = course_dir / "coursedetails.txt"
        if details.exists():
            fields = details.read_text(errors="replace").split("|")
            result = {}
            for i, val in enumerate(fields[8:26], start=1):
                try:
                    result[i] = (int(val.strip()), None)
                except ValueError:
                    pass
            if result:
                return result
        return {}

    def check(self, folder):
        old_dir = projector.COURSES_DIR
        try:
            projector.COURSES_DIR = folder.parent
            self.assertEqual(projector.load_course_par(folder.name), self.old(folder), folder.name)
        finally:
            projector.COURSES_DIR = old_dir

    def test_synthetic_folders(self):
        root = Path(tempfile.mkdtemp())
        for name, files in {"both": {"c.gspcrse.csv": CSV, "coursedetails.txt": DETAILS},
                            "csv_only": {"c.gspcrse.csv": CSV}, "details_only": {"coursedetails.txt": DETAILS},
                            "broken_csv": {"c.gspcrse.csv": "nonsense", "coursedetails.txt": DETAILS},
                            "empty": {}}.items():
            (root / name).mkdir()
            for f, text in files.items():
                (root / name / f).write_text(text)
            self.check(root / name)

    def test_installed_courses(self):
        courses = projector.COURSES_DIR
        if not courses.is_dir():
            self.skipTest("no GSPro courses folder on this machine")
        folders = [d for d in courses.iterdir() if d.is_dir()]
        for d in folders:
            self.check(d)


class Geometry(unittest.TestCase):
    def test_a_gkd_becomes_tables_that_match_the_api_readers(self):
        tmp, db = make_db([GKD()])
        project(tmp, db)
        (version,) = q(db, "SELECT course_version FROM rounds")[0]
        self.assertIsNotNone(version)
        self.assertEqual(q(db, "SELECT status, gkd_format, course_name, course_par, hole_count FROM course_versions"),
                         [("ok", 4.09, "Test Course", 12, 2)])
        doc = gkd_doc()
        # Pins equal the course file's.
        for hole in (1, 2):
            want = sorted((p["day"], p["x"], p["y"], p["z"]) for p in gkd_pins(next((h for h in doc["Holes"] if h["HoleNumber"] == hole), None)))
            got = sorted(q(db, "SELECT day, x, y, z FROM course_pins WHERE hole=?", hole))
            self.assertEqual(got, want)
        tees = {t[0]: t[1:] for t in q(db, "SELECT tee_type, kind, enabled, distance, x, y, z "
                                           "FROM course_tees WHERE hole=1")}
        self.assertEqual(set(tees), {"Black", "Red", "AimPoint1", "GreenCenterPoint"})   # no position: skipped
        self.assertEqual(tees["Black"], ("tee", 1, 320.5, 1.0, 2.0, 3.0))
        self.assertEqual(tees["Red"][1], 0)                                             # disabled kept, flagged
        self.assertEqual(tees["AimPoint1"][0], "aim1")
        self.assertEqual(tees["GreenCenterPoint"][0], "green_center")

    def test_hazard_outlines_are_kept_point_by_point(self):
        tmp, db = make_db([GKD()])
        project(tmp, db)
        rows = q(db, "SELECT hazard, island_green, point, x, z FROM course_hazards ORDER BY hazard, point")
        self.assertEqual(rows, [(0, 1, 0, 1.0, 2.0), (0, 1, 1, 3.0, 4.0), (0, 1, 2, 5.0, 6.0),
                                (1, 0, 0, 50.0, 60.0), (1, 0, 1, 70.0, 80.0)])

    def test_a_course_without_hazards_has_none(self):
        tmp, db = make_db([("3s_greenville.GKD", json.dumps(gkd_doc(hazards=False)).encode(), BEFORE, BEFORE)])
        project(tmp, db)
        self.assertEqual(q(db, "SELECT COUNT(*) FROM course_hazards"), [(0,)])
        self.assertEqual(q(db, "SELECT status FROM course_versions"), [("ok",)])

    def test_the_display_name_is_the_csv_then_details_not_the_slug(self):
        named = "CourseName\tJohnny Goodman\n" + CSV
        for files, want in (
                ([GKD(), ("c.gspcrse.csv", named.encode(), BEFORE, BEFORE),
                  ("coursedetails.txt", b"Other Name|b|c", BEFORE, BEFORE)], "Johnny Goodman"),
                ([GKD(), ("coursedetails.txt", b" Pine Valley |b|c", BEFORE, BEFORE)], "Pine Valley"),
                ([GKD(), ("c.gspcrse.csv", CSV.encode(), BEFORE, BEFORE)], None)):       # a csv with no name row
            tmp, db = make_db(files)
            project(tmp, db)
            self.assertEqual(q(db, "SELECT display_name FROM course_versions"), [(want,)])

    def test_name_parsers_read_what_the_dashboard_used_to(self):
        self.assertEqual(projector.name_from_csv_text("HOLE\t1\nCourseName\t Oakland GSP \nPar\t4"), "Oakland GSP")
        self.assertEqual(projector.name_from_csv_text("CourseName\t\n"), "")
        self.assertEqual(projector.name_from_csv_text("Par\t4"), "")
        self.assertEqual(projector.name_from_details_text("The Links|x|y"), "The Links")

    def test_par_source_order_is_csv_then_details_then_gkd(self):
        for files, source, pars in (
                ([GKD(), ("c.gspcrse.csv", CSV.encode(), BEFORE, BEFORE),
                  ("coursedetails.txt", DETAILS.encode(), BEFORE, BEFORE)], "gspcrse.csv", {1: 5, 2: 4}),
                ([GKD(), ("coursedetails.txt", DETAILS.encode(), BEFORE, BEFORE)], "coursedetails", {1: 3, 2: 5}),
                ([GKD(par1=4)], "gkd", {1: 4, 2: 3})):
            tmp, db = make_db(files)
            project(tmp, db)
            rows = q(db, "SELECT hole, par, par_source FROM course_holes ORDER BY hole")
            self.assertEqual({h: p for h, p, _ in rows if h in pars}, pars)
            self.assertEqual({s for _, _, s in rows}, {source})

    def test_no_gkd_and_unreadable_gkd_are_recorded_not_guessed(self):
        tmp, db = make_db([("coursedetails.txt", DETAILS.encode(), BEFORE, BEFORE)])
        project(tmp, db)
        self.assertEqual(q(db, "SELECT status, hole_count FROM course_versions"), [("no_gkd", None)])
        self.assertEqual(q(db, "SELECT COUNT(*) FROM course_tees"), [(0,)])
        self.assertGreater(q(db, "SELECT COUNT(*) FROM course_holes")[0][0], 0)       # pars still read
        tmp, db = make_db([("3s_greenville.GKD", b"{not json", BEFORE, BEFORE)])
        project(tmp, db)
        self.assertEqual(q(db, "SELECT status FROM course_versions"), [("unreadable",)])

    def test_nothing_captured_means_no_tables_and_no_version(self):
        tmp, db = make_db([])
        project(tmp, db)
        self.assertEqual(q(db, "SELECT course_version FROM rounds"), [(None,)])
        self.assertEqual(q(db, "SELECT COUNT(*) FROM course_versions"), [(0,)])

    def test_an_update_after_the_round_does_not_change_what_it_reads(self):
        tmp, db = make_db([GKD(par1=4, pin_x=10.0),
                           ("3s_greenville.GKD", json.dumps(gkd_doc(par1=5, pin_x=99.0, extra_hole=True)).encode(),
                            AFTER, AFTER)])
        project(tmp, db)
        self.assertEqual(q(db, "SELECT hole_count FROM course_versions"), [(2,)])       # not the 3-hole update
        self.assertEqual(q(db, "SELECT x FROM course_pins WHERE hole=1 AND day='Thursday'"), [(10.0,)])

    def test_replay_rebuilds_the_same_tables(self):
        tmp, db = make_db([GKD(), ("c.gspcrse.csv", CSV.encode(), BEFORE, BEFORE)])
        project(tmp, db)
        tables = ("course_versions", "course_holes", "course_tees", "course_pins")
        snap = lambda: {t: sorted(q(db, "SELECT * FROM %s" % t)) for t in tables}  # noqa: E731
        before = snap()
        self.assertTrue(all(before.values()))
        project(tmp, db, replay=True)
        self.assertEqual(snap(), before)

    def test_same_files_share_one_parsed_version(self):
        tmp, db = make_db([GKD()])
        project(tmp, db)
        # A second projection pass over the same data must not duplicate rows.
        project(tmp, db, replay=True)
        self.assertEqual(q(db, "SELECT COUNT(*) FROM course_versions"), [(1,)])


class InstalledCourses(unittest.TestCase):
    """Every course on this machine, collected the way the service does and parsed."""

    def test_counts_match_the_files(self):
        courses = projector.COURSES_DIR
        if not courses.is_dir():
            self.skipTest("no GSPro courses folder on this machine")
        conn = sqlite3.connect(":memory:")
        conn.executescript(course_collector.SCHEMA)
        conn.executescript(projector.STRUCTURED_SCHEMA)
        course_collector.scan(conn, courses, 5 * 1024 * 1024, {})
        cur = conn.cursor()
        checked = 0
        for d in sorted(p for p in courses.iterdir() if p.is_dir()):
            gkds = list(d.glob("*.GKD")) + list(d.glob("*.gkd"))
            if not gkds:
                continue
            try:
                doc = json.loads(gkds[0].read_text(encoding="utf-8", errors="replace"))
            except ValueError:
                continue
            picked = projector.course_files_at(cur, d.name, "9999")
            version = projector.course_version(cur, d.name, "9999")
            projector.project_course(cur, version, d.name, picked)
            n = lambda sql: cur.execute(sql, (version,)).fetchone()[0]  # noqa: E731
            self.assertEqual(n("SELECT hole_count FROM course_versions WHERE course_version=?"), len(doc["Holes"]), d.name)
            self.assertEqual(n("SELECT COUNT(*) FROM course_pins WHERE course_version=?"),
                             sum(len(h.get("Pins", [])) for h in doc["Holes"]), d.name)
            self.assertEqual(n("SELECT COUNT(*) FROM course_tees WHERE course_version=?"),
                             sum(1 for h in doc["Holes"] for t in h.get("Tees", []) if t.get("Position")), d.name)
            for h in doc["Holes"]:
                want = sorted((p["day"], p["x"], p["z"]) for p in gkd_pins(h))
                got = sorted(tuple(r) for r in cur.execute(
                    "SELECT day, x, z FROM course_pins WHERE course_version=? AND hole=?",
                    (version, h["HoleNumber"])))
                self.assertEqual(got, want, "%s hole %s" % (d.name, h["HoleNumber"]))
            checked += 1
        self.assertGreater(checked, 0)


if __name__ == "__main__":
    unittest.main()
