"""Finding GSPro's course folder in its log (mcp/course_folder.py).

    python tests/test_course_folder.py
"""
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "mcp"), str(ROOT)]
import course_collector  # noqa: E402
import course_folder  # noqa: E402


class CourseFolder(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.default, self.other = self.tmp / "Default Courses", self.tmp / "My Golf"
        self.default.mkdir()
        self.other.mkdir()
        self.finder = course_folder.Finder(self.tmp, self.default)

    def log(self, *lines, name="Player.log", age=0, mode="ab"):
        path = self.tmp / name
        with path.open(mode) as f:
            f.write("".join(line + "\r\n" for line in lines).encode())
        at = 1_900_000_000 - age
        os.utime(path, (at, at))

    def load(self, folder, course="alpha_hd", ext="gkd"):
        return "Loading Course file %s/%s/%s.%s" % (folder, course, course, ext)

    def test_the_setting_stands_until_a_log_names_a_folder(self):
        self.assertEqual(self.finder.find(), {"folder": self.default, "source": "config", "found": True, "named": None})
        self.log("GSPro Version: 4.2.4")
        self.assertEqual(self.finder.find()["source"], "config")

    def test_the_log_wins_when_both_folders_exist(self):
        self.log(self.load(self.other))
        found = self.finder.find()
        self.assertEqual((found["folder"], found["source"], found["found"]), (self.other, "log", True))

    def test_the_latest_load_counts_and_new_lines_are_picked_up(self):
        self.log(self.load(self.other), "something else")
        self.assertEqual(self.finder.find()["folder"], self.other)
        self.log("Shot Fired!")
        self.assertEqual(self.finder.find()["folder"], self.other)       # kept while nothing new names one
        self.log(self.load(self.default, ext="unity3d"))
        self.assertEqual(self.finder.find()["folder"], self.default)

    def test_a_fresh_log_falls_back_to_the_previous_run(self):
        self.log(self.load(self.other), name="Player-prev.log", age=600)
        self.log("GSPro Version: 4.2.4")
        self.assertEqual(self.finder.find()["folder"], self.other)

    def test_a_rewritten_log_is_read_from_its_start(self):
        self.log(self.load(self.other), "x" * 500)
        self.finder.find()
        self.log(self.load(self.default), mode="wb")
        self.assertEqual(self.finder.find()["folder"], self.default)

    def test_a_load_far_back_in_a_long_log_is_found_across_a_chunk_edge(self):
        real, course_folder.CHUNK = course_folder.CHUNK, 6000
        self.addCleanup(setattr, course_folder, "CHUNK", real)
        for filler in range(0, 9000, 37):
            (self.tmp / "Player.log").unlink(missing_ok=True)
            self.log("y" * 50, self.load(self.other), "z" * filler, "last")
            self.assertEqual(course_folder.Finder(self.tmp, self.default).named(), str(self.other), filler)

    def test_a_named_folder_that_is_gone_uses_the_setting_and_says_so(self):
        self.log(self.load(self.tmp / "unplugged"))
        found = self.finder.find()
        self.assertEqual((found["folder"], found["source"]), (self.default, "config"))
        self.assertEqual(found["named"], str(self.tmp / "unplugged"))

    def test_windows_paths_as_gspro_writes_them(self):
        for line, folder in ((r"Loading Course file C:\GSProV1\Core\GSP\Courses/a/a.gkd", r"C:\GSProV1\Core\GSP\Courses"),
                             (r"Loading Course file D:\My Golf\a\a.gspcrse", r"D:\My Golf"),
                             ("Loading Course file E:/a/a.gkd", "E:\\")):
            self.log(line, mode="wb")
            self.assertEqual(course_folder.Finder(self.tmp, self.default).named(), folder)

    def test_the_collector_keeps_the_answer_for_the_health_panel(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.executescript(course_collector.SCHEMA)
        self.log(self.load(self.other))
        self.assertTrue(course_collector.note_folder(conn, self.finder.find(), self.default))
        self.assertFalse(course_collector.note_folder(conn, self.finder.find(), self.default))     # nothing changed
        self.assertEqual(conn.execute("SELECT folder, source, found, configured FROM course_folder").fetchall(),
                         [(str(self.other), "log", 1, str(self.default))])


if __name__ == "__main__":
    unittest.main()
