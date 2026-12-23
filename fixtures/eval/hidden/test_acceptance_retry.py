import os, sys, unittest
sys.path.insert(0, os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 else ".")
from netkit import backoff_delays, is_retryable_status

class TestRetry(unittest.TestCase):
    def test_sequence(self):
        self.assertEqual(backoff_delays(4), [0.5, 1.0, 2.0, 4.0])
    def test_cap(self):
        self.assertEqual(backoff_delays(3, base=10, cap=15), [10, 15, 15])
    def test_empty(self):
        self.assertEqual(backoff_delays(0), [])
        self.assertEqual(backoff_delays(-2), [])
    def test_invalid(self):
        with self.assertRaises(ValueError):
            backoff_delays(3, base=0)
        with self.assertRaises(ValueError):
            backoff_delays(3, factor=0.5)
    def test_existing(self):
        self.assertTrue(is_retryable_status(503))
        self.assertFalse(is_retryable_status(200))

if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]], verbosity=2)
