# 隐藏验收：取自 addict PR #130 新增的 4 个 freeze 测试（MIT，见 real5 SOURCE.md）
import os, sys, unittest
sys.path.insert(0, os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 else ".")
from addict import Dict

TEST_VAL = [1, 2, 3]


class TestFreeze(unittest.TestCase):
    dict_class = Dict
    def test_top_freeze_against_top_key(self):
        "Test that d.freeze() produces KeyError on d.missing."
        d = self.dict_class()
        self.assertEqual(d.missing, {})
        d.freeze()
        with self.assertRaises(KeyError):
            d.missing
        d.unfreeze()
        self.assertEqual(d.missing, {})

    def test_top_freeze_against_nested_key(self):
        "Test that d.freeze() produces KeyError on d.inner.missing."
        d = self.dict_class()
        d.inner.present = TEST_VAL
        self.assertIn("inner", d)
        self.assertEqual(d.inner.missing, {})
        d.freeze()
        with self.assertRaises(KeyError):
            d.inner.missing
        with self.assertRaises(KeyError):
            d.missing
        d.unfreeze()
        self.assertEqual(d.inner.missing, {})
        self.assertEqual(d.missing, {})

    def test_nested_freeze_against_top_level(self):
        "Test that d.inner.freeze() leaves top-level `d` unfrozen."
        d = self.dict_class()
        d.inner.present = TEST_VAL
        self.assertEqual(d.inner.present, TEST_VAL)
        self.assertEqual(d.inner.missing, {})
        self.assertEqual(d.missing, {})
        d.inner.freeze()
        with self.assertRaises(KeyError):
            d.inner.missing             # d.inner is frozen
        self.assertEqual(d.missing, {}) # but not `d` itself
        d.inner.unfreeze()
        self.assertEqual(d.inner.missing, {})

    def test_top_freeze_disallows_new_key_addition(self):
        "Test that d.freeze() disallows adding new keys in d."
        d = self.dict_class({"oldKey": None})
        d.freeze()
        d.oldKey = TEST_VAL         # Can set pre-existing key.
        self.assertEqual(d.oldKey, TEST_VAL)
        with self.assertRaises(KeyError):
            d.newKey = TEST_VAL     # But can't add a new key.
        self.assertNotIn("newKey", d)
        d.unfreeze()
        d.newKey = TEST_VAL
        self.assertEqual(d.newKey, TEST_VAL)



if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]], verbosity=2)
