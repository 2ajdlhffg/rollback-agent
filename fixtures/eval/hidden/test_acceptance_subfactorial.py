# 隐藏验收：取自 more-itertools PR #1166 新增的 TestSubfactorial（MIT，见 real1 SOURCE.md）
import os, sys, unittest
sys.path.insert(0, os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 else ".")
import more_itertools as mi


class TestSubfactorial(unittest.TestCase):
    def test_oeis_baseline(self):
        # https://oeis.org/A000166
        reference_cases = """
        1, 0, 1, 2, 9, 44, 265, 1854, 14833, 133496, 1334961, 14684570,
        176214841, 2290792932, 32071101049, 481066515734, 7697064251745,
        130850092279664, 2355301661033953, 44750731559645106,
        895014631192902121, 18795307255050944540, 413496759611120779881,
        9510425471055777937262
        """.replace(',', ' ').split()
        for n, target_str in enumerate(reference_cases):
            with self.subTest(n=n):
                self.assertEqual(mi.subfactorial(n), int(target_str))

    def test_vs_derangements(self):
        for n in range(10):
            with self.subTest(n=n):
                self.assertEqual(
                    mi.subfactorial(n), mi.ilen(mi.derangements('.' * n))
                )

    def test_error_cases(self):
        with self.assertRaises(TypeError):
            mi.subfactorial(5.0)  # float input
        with self.assertRaises(TypeError):
            mi.subfactorial('5')  # string input
        with self.assertRaises(ValueError):
            mi.subfactorial(-1)  # negative input


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]], verbosity=2)
