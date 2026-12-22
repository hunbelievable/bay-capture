"""Private network addresses never survive scrubbing, and what only looks like one is left alone."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import scrub  # noqa: E402


class PrivateAddresses(unittest.TestCase):
    def test_every_private_range_is_replaced_and_reported(self):
        for address, stand_in in (
                ("192.168.1.20", "192.168.0.1"), ("172.16.4.4", "172.16.0.1"), ("172.31.255.9", "172.16.0.1"),
                ("10.0.0.5", "10.0.0.1"), ("10.255.1.2", "10.0.0.1"), ("100.101.102.103", "100.64.0.1"),
                ("169.254.7.8", "169.254.0.1"), ("fd12:3456:789a::5", "fd00::1"), ("FE80::a1b2:c3d4", "fe80::1")):
            for line in ("%s", "http://%s/", "host=%s, up", "at %s."):
                s = scrub.Scrubber([])
                with self.subTest(line % address):
                    self.assertTrue(s.leaks(line % address))
                    self.assertEqual(s.text(line % address), line % stand_in)
                    self.assertEqual(s.leaks(line % stand_in), [])

    def test_a_port_is_kept(self):
        self.assertEqual(scrub.Scrubber([]).text("10.1.2.3:7480"), "10.0.0.1:7480")

    def test_public_addresses_and_other_numbers_are_left_alone(self):
        s = scrub.Scrubber([])
        for line in ("8.8.8.8", "127.0.0.1:59002", "172.32.0.1", "100.128.0.1", "10.0.22631.1", "10.300.1.1",
                     "catalog_2026.10.23.18.49.30.json", "fade: 3", "fd00 fc12"):
            with self.subTest(line):
                self.assertEqual(s.text(line), line)
                self.assertEqual(s.leaks(line), [])


if __name__ == "__main__":
    unittest.main()
