# 隐藏验收：取自 croniter PR #202 新增的 test_match_precision /
# test_match_range_precision（MIT，见 real3 SOURCE.md）
import os, sys, unittest
from datetime import datetime
_repo = os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 else "."
sys.path.insert(0, os.path.join(_repo, "src"))
from croniter import croniter


class TestMatchPrecision(unittest.TestCase):
    def test_match_precision(self):
        # Default precision for 5-field cron is 60 seconds
        # so 59 seconds off still matches
        self.assertTrue(croniter.match("0 0 * * *", datetime(2019, 1, 14, 0, 0, 59, 0)))
        # but 61 seconds off does not
        self.assertFalse(croniter.match("0 0 * * *", datetime(2019, 1, 14, 0, 1, 1, 0)))

        # With explicit precision_in_seconds=1, only exact second matches
        self.assertTrue(
            croniter.match("0 0 * * *", datetime(2019, 1, 14, 0, 0, 0, 0), precision_in_seconds=1)
        )
        self.assertFalse(
            croniter.match("0 0 * * *", datetime(2019, 1, 14, 0, 0, 59, 0), precision_in_seconds=1)
        )

        # Default precision for 6-field cron is 1 second
        self.assertTrue(croniter.match("0 0 * * * 0", datetime(2019, 1, 14, 0, 0, 0, 0)))
        self.assertFalse(croniter.match("0 0 * * * 0", datetime(2019, 1, 14, 0, 0, 1, 0)))

        # With explicit precision_in_seconds=60 on a 6-field cron, 59 seconds off matches
        self.assertTrue(
            croniter.match(
                "0 0 * * * 0", datetime(2019, 1, 14, 0, 0, 59, 0), precision_in_seconds=60
            )
        )

    def test_match_range_precision(self):
        # With precision_in_seconds=1, match_range is strict
        self.assertFalse(
            croniter.match_range(
                "0 0 * * *",
                datetime(2019, 1, 14, 0, 0, 30, 0),
                datetime(2019, 1, 14, 0, 0, 40, 0),
                precision_in_seconds=1,
            )
        )
        # With default precision (60s), same range matches
        self.assertTrue(
            croniter.match_range(
                "0 0 * * *",
                datetime(2019, 1, 14, 0, 0, 30, 0),
                datetime(2019, 1, 14, 0, 0, 40, 0),
            )
        )


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]], verbosity=2)
