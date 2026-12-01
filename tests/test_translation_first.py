"""C 方案：日/韩→中文时先按译文标点切，再按比例映射原文。"""

import os
import sys
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.step5_splitforsub import (  # noqa: E402
    calc_len,
    row_needs_split,
    split_translation_first_pair,
)


class TestTranslationFirst(unittest.TestCase):
    def setUp(self):
        self.limits = types.SimpleNamespace(tr_limit=15.0, src_limit=34.0, src_unit="width")

    def test_target_parts_follow_punctuation_and_source_is_complete(self):
        src = "これは最初の文です。これは二番目の文です。これは三番目の文です。"
        tr = "这是第一句。这是第二句。这是第三句。"
        parts = split_translation_first_pair(src, tr, self.limits, num_parts=2)
        self.assertIsNotNone(parts)
        src_parts, tr_parts = parts
        self.assertEqual("".join(src_parts), src)
        self.assertEqual("".join(tr_parts), tr)
        self.assertTrue(tr_parts[0].endswith("。"))
        self.assertTrue(all(calc_len(part) > 0 for part in tr_parts))

    def test_target_only_width_check(self):
        src = "長" * 200
        tr = "短译文"
        self.assertFalse(row_needs_split(src, tr, self.limits, True))
        self.assertTrue(row_needs_split(src, tr, self.limits, False))


if __name__ == "__main__":
    unittest.main()
