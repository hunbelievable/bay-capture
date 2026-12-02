"""The rule itself (webguard.py), and that every sibling repo holds the same copy of it.

    python -m unittest discover -s tests -t .
"""
import os
import socket
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import webguard  # noqa: E402

PORTS = (7480, 7485)


def refused(host, origin=None, ports=PORTS):
    return webguard.refusal([host], [origin] if origin else None, ports) is not None


class Host(unittest.TestCase):
    def test_this_pc(self):
        name = socket.gethostname()
        for host in ("localhost", "LocalHost:7480", "127.0.0.1:7480", "[::1]:7480", "192.168.0.9",
                     "172.16.1.100:7480", "100.101.102.103", name, name.upper() + ".local:7480"):
            self.assertFalse(refused(host), host)

    def test_anything_else(self):
        for host in ("evil.example", "localhost.evil.example", "127.0.0.1.evil.example",
                     "8.8.8.8", "user@localhost", "", "localhost:abc", "[::1"):
            self.assertTrue(refused(host), host)

    def test_exactly_one_host(self):
        for hosts in (None, [], ["localhost", "evil.example"]):
            self.assertIsNotNone(webguard.refusal(hosts, None, PORTS), hosts)

    def test_extra_names_come_from_the_environment(self):
        self.assertTrue(refused("sim.tail1234.ts.net"))
        with mock.patch.dict(os.environ, {"GSPRO_ALLOWED_HOSTS": "other, Sim.Tail1234.ts.net"}):
            self.assertFalse(refused("sim.tail1234.ts.net:7480"))


class Origin(unittest.TestCase):
    def test_same_host_on_a_suite_port(self):
        self.assertFalse(refused("192.168.0.9:7480", "http://192.168.0.9:7485"))
        self.assertFalse(refused("[::1]:7480", "http://[::1]:7485"))
        self.assertFalse(refused("localhost", "http://localhost", ports=(80,)))

    def test_anything_else(self):
        for origin in ("http://evil.example:7485", "http://192.168.0.10:7485", "http://192.168.0.9:3000",
                       "http://192.168.0.9", "file://192.168.0.9:7485", "null",
                       "http://192.168.0.9:7485@evil.example"):
            self.assertTrue(refused("192.168.0.9:7480", origin), origin)

    def test_host_only_when_no_ports_are_given(self):
        self.assertFalse(refused("localhost", "http://evil.example", ports=None))


class Copies(unittest.TestCase):
    def test_every_sibling_has_this_file_unchanged(self):
        mine = (ROOT / "webguard.py").read_text(encoding="utf-8")
        for repo in ("api", "floor", "ipad", "ops", "scoreboard", "tv"):
            other = ROOT.parent / ("gspro-" + repo) / "webguard.py"
            if other.parent.is_dir():
                self.assertEqual(other.read_text(encoding="utf-8"), mine, repo)


if __name__ == "__main__":
    unittest.main()
