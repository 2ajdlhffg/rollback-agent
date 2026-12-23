import unittest
from timekit import format_seconds

class TestCore(unittest.TestCase):
    def test_format(self):
        self.assertEqual(format_seconds(3661), "1:01:01")
        self.assertEqual(format_seconds(45), "0:00:45")

if __name__ == "__main__":
    unittest.main()
