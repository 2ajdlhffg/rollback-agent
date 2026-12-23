import unittest
from netkit import is_retryable_status

class TestCore(unittest.TestCase):
    def test_status(self):
        self.assertTrue(is_retryable_status(503))
        self.assertTrue(is_retryable_status(429))
        self.assertFalse(is_retryable_status(404))

if __name__ == "__main__":
    unittest.main()
