# 隐藏验收：取自 parse PR #230 新增的 12 条 y() 断言（MIT，见 real4 SOURCE.md）
import os, sys, unittest
sys.path.insert(0, os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 else ".")
import parse


class TestUppercaseTypes(unittest.TestCase):
    def y(self, fmt, s, e):
        r = parse.parse(fmt, s)
        self.assertIsNotNone(r, (fmt, s))
        self.assertEqual(r.fixed[0], e)

    def test_uppercase_e(self):
        self.y("a {:E} b", "a 1.0E10 b", 1.0e10)
        self.y("a {:E} b", "a 1.0e10 b", 1.0e10)
        self.y("a {:E} b", "a 1.10000E10 b", 1.1e10)
        self.y("a {:E} b", "a 1.0E-10 b", 1.0e-10)
        self.y("a {:E} b", "a -1.0E10 b", -1.0e10)
        self.y("a {:E} b", "a INF b", float("inf"))

    def test_uppercase_g(self):
        self.y("a {:G} b", "a 1 b", 1)
        self.y("a {:G} b", "a 1E10 b", 1e10)
        self.y("a {:G} b", "a 1.0E10 b", 1.0e10)

    def test_uppercase_x(self):
        self.y("a {:X} b", "a 1234567890ABCDEF b", 0x1234567890ABCDEF)
        self.y("a {:X} b", "a 1234567890abcdef b", 0x1234567890ABCDEF)
        self.y("a {:X} b", "a 0X1234567890ABCDEF b", 0x1234567890ABCDEF)


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]], verbosity=2)
