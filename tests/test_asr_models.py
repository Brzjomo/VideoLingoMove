"""Qwen 模型管理：完整性判定、目录优先级、状态与切换。

这里不联网：用临时目录伪造 config.json / index.json / 分片，验证"半截下载不会被
当成可用模型"（2026-11-30 实测踩过：只有 config.json 时加载才报 FileNotFoundError）。
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import asr_models  # noqa: E402


def make_model(root: Path, name: str, *, shards=("model-00001.safetensors",), shard_bytes=1024,
               index=True, config=True):
    folder = root / name
    folder.mkdir(parents=True, exist_ok=True)
    if config:
        (folder / "config.json").write_text("{}", encoding="utf-8")
    if index:
        weight_map = {f"layer{i}": shard for i, shard in enumerate(shards)}
        (folder / "model.safetensors.index.json").write_text(
            json.dumps({"weight_map": weight_map}), encoding="utf-8"
        )
    for shard in shards:
        (folder / shard).write_bytes(b"x" * shard_bytes)
    return folder


class TempConfig:
    """把 asr_models._config 换成固定字典，并把旧布局根目录清空（避免读到本机模型）。"""

    def __init__(self, values, legacy=()):
        self.values = values
        self.legacy = list(legacy)

    def __enter__(self):
        self.patches = [
            mock.patch.object(
                asr_models, "_config",
                side_effect=lambda key, default=None: self.values.get(key, default),
            ),
            mock.patch.object(asr_models, "legacy_roots", return_value=self.legacy),
        ]
        for patch in self.patches:
            patch.start()
        return self

    def __exit__(self, *exc):
        for patch in reversed(self.patches):
            patch.stop()
        return False


class TestCompleteness(unittest.TestCase):
    def test_missing_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertFalse(asr_models.is_complete(Path(tmp) / "nope"))

    def test_config_only_is_incomplete(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "m"
            folder.mkdir()
            (folder / "config.json").write_text("{}", encoding="utf-8")
            self.assertFalse(asr_models.is_complete(folder))

    def test_shard_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = make_model(Path(tmp), "m", shards=("a.safetensors", "b.safetensors"))
            (folder / "b.safetensors").unlink()
            self.assertFalse(asr_models.is_complete(folder))

    def test_empty_shard(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = make_model(Path(tmp), "m", shard_bytes=0)
            self.assertFalse(asr_models.is_complete(folder))

    def test_complete(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = make_model(Path(tmp), "m")
            self.assertTrue(asr_models.is_complete(folder))

    def test_single_file_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = make_model(Path(tmp), "m", shards=("model.safetensors",), index=False)
            self.assertTrue(asr_models.is_complete(folder))

    def test_part_leftover_blocks(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = make_model(Path(tmp), "m")
            (folder / "model-00001.safetensors.part").write_bytes(b"x")
            self.assertFalse(asr_models.is_complete(folder))

    def test_hf_incomplete_blocks(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = make_model(Path(tmp), "m")
            cache = folder / ".cache" / "huggingface" / "download"
            cache.mkdir(parents=True)
            (cache / "blob.incomplete").write_bytes(b"x")
            self.assertFalse(asr_models.is_complete(folder))


class TestLayout(unittest.TestCase):
    def test_candidate_order_offline_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            offline = Path(tmp) / "offline"
            root.mkdir()
            offline.mkdir()
            spec = asr_models.MODELS["1.7b"]
            with TempConfig({"asr.model_dir": str(root), "asr.offline_dir": str(offline)}):
                candidates = asr_models.candidate_dirs(spec)
            self.assertEqual(candidates[0], offline / spec.folder)
            self.assertEqual(candidates[1], root / spec.folder)

    def test_model_path_prefers_offline(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            offline = Path(tmp) / "offline"
            spec = asr_models.MODELS["1.7b"]
            make_model(offline, spec.folder)
            make_model(root, spec.folder)
            with TempConfig({"asr.model_dir": str(root), "asr.offline_dir": str(offline)}):
                found = asr_models.model_path(spec)
            self.assertEqual(found, offline / spec.folder)

    def test_model_path_falls_back_to_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            offline = Path(tmp) / "offline"
            offline.mkdir()
            spec = asr_models.MODELS["1.7b"]
            make_model(root, spec.folder)
            with TempConfig({"asr.model_dir": str(root), "asr.offline_dir": str(offline)}):
                found = asr_models.model_path(spec)
            self.assertEqual(found, root / spec.folder)

    def test_partial_state_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            spec = asr_models.MODELS["0.6b"]
            folder = root / spec.folder
            folder.mkdir(parents=True)
            (folder / "config.json").write_text("{}", encoding="utf-8")
            with TempConfig({"asr.model_dir": str(root), "asr.offline_dir": ""}):
                state = asr_models.status()
            self.assertEqual(state["0.6b"]["state"], "partial")
            self.assertEqual(state["1.7b"]["state"], "missing")

    def test_status_ok_and_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            spec = asr_models.MODELS["aligner"]
            make_model(root, spec.folder, shard_bytes=2048)
            with TempConfig({"asr.model_dir": str(root), "asr.offline_dir": ""}):
                state = asr_models.status()
            self.assertEqual(state["aligner"]["state"], "ok")
            self.assertGreaterEqual(state["aligner"]["bytes"], 2048)
            self.assertTrue(state["aligner"]["required"])


class TestActions(unittest.TestCase):
    def test_remove_only_project_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            offline = Path(tmp) / "offline"
            spec = asr_models.MODELS["1.7b"]
            make_model(root, spec.folder)
            make_model(offline, spec.folder)
            with TempConfig({"asr.model_dir": str(root), "asr.offline_dir": str(offline)}):
                self.assertTrue(asr_models.remove("1.7b"))
                self.assertFalse((root / spec.folder).exists())
            self.assertTrue((offline / spec.folder).exists())

    def test_remove_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            with TempConfig({"asr.model_dir": tmp, "asr.offline_dir": ""}):
                self.assertFalse(asr_models.remove("0.6b"))

    def test_set_active_writes_config(self):
        with mock.patch("core.config_utils.update_key") as update:
            asr_models.set_active("0.6b")
        update.assert_called_once_with("asr.qwen_model", "0.6b", add_missing=True)

    def test_set_active_rejects_unknown(self):
        with self.assertRaises(ValueError):
            asr_models.set_active("3b")

    def test_ready_for_requires_aligner(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            make_model(root, asr_models.MODELS["1.7b"].folder)
            with TempConfig({"asr.model_dir": str(root), "asr.offline_dir": ""}):
                self.assertFalse(asr_models.ready_for("1.7b"))
                make_model(root, asr_models.MODELS["aligner"].folder)
                self.assertTrue(asr_models.ready_for("1.7b"))

    def test_download_unknown_key(self):
        with self.assertRaises(KeyError):
            asr_models.download("large")


if __name__ == "__main__":
    unittest.main()
