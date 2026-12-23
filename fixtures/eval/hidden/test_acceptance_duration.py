import os, sys, unittest
sys.path.insert(0, os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 else ".")
from timekit import format_seconds, parse_duration

class TestDuration(unittest.TestCase):
    def test_single(self):
        self.assertEqual(parse_duration("45s"), 45)
        self.assertEqual(parse_duration("2d"), 172800)
    def test_combo(self):
        self.assertEqual(parse_duration("1h30m"), 5400)
        self.assertEqual(parse_duration("1h30m15s"), 5415)
        self.assertEqual(parse_duration("1h 30m"), 5400)
    def test_invalid(self):
        for bad in ("", "abc", "10x", "h30"):
            with self.assertRaises(ValueError):
                parse_duration(bad)
    def test_existing(self):
        self.assertEqual(format_seconds(3661), "1:01:01")

if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]], verbosity=2)
