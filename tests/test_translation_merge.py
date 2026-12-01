"""按译文合并碎片：被源文断词切开的相邻行要并回一句。"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.step5_splitforsub import merge_translation_fragments  # noqa: E402


class TestTranslationMerge(unittest.TestCase):
    def test_merges_fragments_split_inside_words(self):
        src = ["最初はこういうグレーの出力", "品のグレーの色だったんですけど",
               "これがどういう風に合体するかというとここに差し込む部分があってこうやって差し",
               "込んですごく簡単にできるようになっているんですけども"]
        tr = ["一开始是这种灰色的 3D 打印", "件，原本是灰色的，不过",
              "它是怎么组合的呢，这里有个插接的部位，就这么插", "进去，装起来非常简单"]
        merged_src, merged_tr = merge_translation_fragments(src, tr)
        self.assertEqual(len(merged_src), 2)
        self.assertIn("出力品", merged_src[0])
        self.assertIn("打印件", merged_tr[0])
        self.assertIn("差し込ん", merged_src[1])
        self.assertIn("插进去", merged_tr[1])

    def test_keeps_normal_sentence_boundaries(self):
        src = ["台座こういうものがこのキットには付いてたんですね",
               "最初はこういうグレーの出力"]
        tr = ["这个套件里附带的就是这样的底座", "一开始是这种灰色的 3D 打印"]
        merged_src, merged_tr = merge_translation_fragments(src, tr)
        self.assertEqual(merged_src, src)
        self.assertEqual(merged_tr, tr)

    def test_clause_end_merges(self):
        src = ["第一段", "第二段"]
        tr = ["这是第一段，", "这是第二段"]
        merged_src, _ = merge_translation_fragments(src, tr)
        self.assertEqual(merged_src, ["第一段第二段"])


if __name__ == "__main__":
    unittest.main()
