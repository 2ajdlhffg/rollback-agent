"""隐藏验收（Agent 不可见）：在产出 repo 副本上运行。
用法：python3 test_acceptance_truncate.py <产出repo路径>"""
import os
import sys
import unittest

sys.path.insert(0, os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 else ".")

from textkit import slugify, truncate, word_count  # noqa: E402


class TestTruncateAcceptance(unittest.TestCase):
    def test_short_text_unchanged(self):
        self.assertEqual(truncate("hello", limit=20), "hello")

    def test_exact_limit_unchanged(self):
        self.assertEqual(truncate("12345", limit=5), "12345")

    def test_truncates_with_ellipsis_counted(self):
        out = truncate("1234567890", limit=5)
        self.assertEqual(out, "1234…")
        self.assertEqual(len(out), 5)

    def test_custom_ellipsis(self):
        self.assertEqual(truncate("1234567890", limit=6, ellipsis="..."), "123...")

    def test_limit_not_positive_raises(self):
        with self.assertRaises(ValueError):
            truncate("abc", limit=0)
        with self.assertRaises(ValueError):
            truncate("abc", limit=-3)

    def test_limit_smaller_than_ellipsis(self):
        self.assertEqual(truncate("abcdef", limit=2, ellipsis="..."), "..")

    def test_existing_behavior_kept(self):
        self.assertEqual(slugify("Hello, World!"), "hello-world")
        self.assertEqual(word_count("a b  c"), 3)


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]], verbosity=2)
