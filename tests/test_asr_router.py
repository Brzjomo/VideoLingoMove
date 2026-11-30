"""ASR 后端路由：语言归一化、auto 分流、强制后端与回退。

分流依据是 2026-11-30 的 CER 实测（见 devdocs/05-guides/10-v4原生重构方案.md 6.4）：
中文 Qwen 略优、日语 whisper 明显优、韩语 whisper 略优，因此 ja/ko → whisper。
"""

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import asr_router  # noqa: E402


BOTH = {"qwen": True, "whisper": True}
QWEN_ONLY = {"qwen": True, "whisper": False}
WHISPER_ONLY = {"qwen": False, "whisper": True}
NONE = {"qwen": False, "whisper": False}


def route(language=None, forced=None, state=BOTH, config=None):
    with mock.patch.object(asr_router, "available", return_value=dict(state)):
        with mock.patch.object(
            asr_router, "load_key_or", side_effect=lambda key, default=None: config
        ):
            return asr_router.resolve_backend(language, forced=forced)


class TestNormalize(unittest.TestCase):
    def test_variants(self):
        for raw, expected in (
            ("zh-CN", "zh"),
            ("zh_CN", "zh"),
            ("ZH", "zh"),
            ("ja-JP", "ja"),
            ("ko-KR", "ko"),
            ("en-US", "en"),
        ):
            self.assertEqual(asr_router.normalize_language(raw), expected)

    def test_auto_and_empty(self):
        for raw in (None, "", "auto", "AUTO", "none", "null", "  "):
            self.assertIsNone(asr_router.normalize_language(raw))


class TestPreferred(unittest.TestCase):
    def test_languages(self):
        self.assertEqual(asr_router.preferred_for("ja"), "whisper")
        self.assertEqual(asr_router.preferred_for("ko-KR"), "whisper")
        self.assertEqual(asr_router.preferred_for("zh"), "qwen")
        self.assertEqual(asr_router.preferred_for("en"), "qwen")
        self.assertEqual(asr_router.preferred_for(None), "qwen")

    def test_unknown_language_defaults_to_qwen(self):
        self.assertEqual(asr_router.preferred_for("xx"), "qwen")


class TestResolveAuto(unittest.TestCase):
    def test_japanese_uses_whisper(self):
        self.assertEqual(route("ja", config="auto"), "whisper")

    def test_korean_uses_whisper(self):
        self.assertEqual(route("ko", config="auto"), "whisper")

    def test_chinese_uses_qwen(self):
        self.assertEqual(route("zh-CN", config="auto"), "qwen")

    def test_auto_language_uses_qwen(self):
        self.assertEqual(route(None, config="auto"), "qwen")

    def test_missing_config_treated_as_auto(self):
        self.assertEqual(route("ja"), "whisper")
        self.assertEqual(route("zh"), "qwen")


class TestForced(unittest.TestCase):
    def test_forced_qwen_even_for_japanese(self):
        self.assertEqual(route("ja", forced="qwen", config="auto"), "qwen")

    def test_forced_whisper_even_for_chinese(self):
        self.assertEqual(route("zh", forced="whisper", config="auto"), "whisper")

    def test_config_backend_respected(self):
        self.assertEqual(route("zh", config="whisper"), "whisper")
        self.assertEqual(route("ja", config="qwen"), "qwen")

    def test_forced_qwen_without_qwen_falls_back(self):
        self.assertEqual(route("zh", forced="qwen", state=WHISPER_ONLY), "whisper")

    def test_forced_whisper_without_whisper_falls_back(self):
        self.assertEqual(route("ja", forced="whisper", state=QWEN_ONLY), "qwen")

    def test_nothing_installed_raises(self):
        with self.assertRaises(ImportError):
            route("zh", forced="qwen", state=NONE)

    def test_auto_with_only_whisper_uses_whisper(self):
        self.assertEqual(route("zh", state=WHISPER_ONLY), "whisper")

    def test_auto_with_only_qwen_uses_qwen(self):
        self.assertEqual(route("ja", state=QWEN_ONLY), "qwen")


class TestConfigBackend(unittest.TestCase):
    def test_new_key_wins(self):
        values = {"asr.backend": "qwen", "asr_engine": "whisper"}
        with mock.patch.object(
            asr_router, "load_key_or", side_effect=lambda key, default=None: values.get(key, default)
        ):
            self.assertEqual(asr_router.configured_backend(), "qwen")

    def test_legacy_volcano_maps_to_whisper(self):
        values = {"asr_engine": "volcano"}
        with mock.patch.object(
            asr_router, "load_key_or", side_effect=lambda key, default=None: values.get(key, default)
        ):
            self.assertEqual(asr_router.configured_backend(), "whisper")

    def test_invalid_value_is_auto(self):
        values = {"asr.backend": "something"}
        with mock.patch.object(
            asr_router, "load_key_or", side_effect=lambda key, default=None: values.get(key, default)
        ):
            self.assertEqual(asr_router.configured_backend(), "auto")


if __name__ == "__main__":
    unittest.main()
