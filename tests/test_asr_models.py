"""Qwen 模型管理：完整性判定、目录优先级、状态与切换。

这里不联网：用临时目录伪造 config.json / index.json / 分片，验证"半截下载不会被
当成可用模型"（2026-11-30 实测踩过：只有 config.json 时加载才报 FileNotFoundError）。
"""

import json
import os
import sys
import tempfile
import time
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

class TestWhisperAndAlign(unittest.TestCase):
    """Whisper 权重（faster-whisper）与 wav2vec2 对齐模型的发现/完整性。"""

    def _whisper_dir(self, root: Path, name="whisper-large-v3"):
        folder = root / name
        folder.mkdir(parents=True)
        for filename in ("config.json", "model.bin", "tokenizer.json"):
            (folder / filename).write_bytes(b"x" * 16)
        return folder

    def _align_dir(self, base: Path, lang="ja"):
        folder = base / "align" / lang
        folder.mkdir(parents=True)
        for filename in ("config.json", "preprocessor_config.json"):
            (folder / filename).write_bytes(b"{}")
        (folder / "pytorch_model.bin").write_bytes(b"w" * 16)
        return folder

    def test_whisper_local_folder_complete(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "models"
            folder = self._whisper_dir(root)
            values = {"asr.model_dir": str(root), "model_dir": str(Path(tmp) / "base"), "asr.offline_dir": ""}
            with TempConfig(values), \
                    mock.patch.object(asr_models, "hf_cache_roots", return_value=[Path(tmp) / "hf"]):
                self.assertEqual(asr_models.model_path(asr_models.MODELS["whisper-large-v3"]), folder)
                self.assertTrue(asr_models.whisper_ready("ja"))

    def test_whisper_hf_snapshot_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            hf = Path(tmp) / "hf"
            snap = hf / "models--Systran--faster-whisper-large-v3" / "snapshots" / "abc"
            snap.mkdir(parents=True)
            for filename in ("config.json", "model.bin", "tokenizer.json"):
                (snap / filename).write_bytes(b"x")
            values = {"asr.model_dir": str(Path(tmp) / "models"), "model_dir": "", "asr.offline_dir": ""}
            with TempConfig(values), \
                    mock.patch.object(asr_models, "hf_cache_roots", return_value=[hf]):
                self.assertEqual(asr_models.model_path(asr_models.MODELS["whisper-large-v3"]), snap)

    def test_whisper_incomplete_is_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "models"
            folder = root / "whisper-large-v3"
            folder.mkdir(parents=True)
            (folder / "config.json").write_bytes(b"{}")
            values = {"asr.model_dir": str(root), "model_dir": "", "asr.offline_dir": ""}
            with TempConfig(values), \
                    mock.patch.object(asr_models, "hf_cache_roots", return_value=[Path(tmp) / "hf"]):
                self.assertIsNone(asr_models.model_path(asr_models.MODELS["whisper-large-v3"]))

    def test_align_uses_model_dir_align_language(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "base"
            folder = self._align_dir(base, "ja")
            values = {"asr.model_dir": str(Path(tmp) / "qwen"), "model_dir": str(base), "asr.offline_dir": ""}
            with TempConfig(values), \
                    mock.patch.object(asr_models, "hf_cache_roots", return_value=[Path(tmp) / "hf"]):
                spec = asr_models.MODELS["align-ja"]
                self.assertEqual(asr_models.candidate_dirs(spec)[0], folder)
                self.assertEqual(asr_models.model_path(spec), folder)
                self.assertTrue(asr_models.align_ready("ja"))
                self.assertFalse(asr_models.align_ready("ko"))

    def test_local_whisper_path_aliases(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "models"
            folder = self._whisper_dir(root)
            values = {"asr.model_dir": str(root), "model_dir": "", "asr.offline_dir": ""}
            with TempConfig(values), \
                    mock.patch.object(asr_models, "hf_cache_roots", return_value=[Path(tmp) / "hf"]):
                for alias in ("large-v3", "whisper-large-v3", "Systran/faster-whisper-large-v3"):
                    self.assertEqual(asr_models.local_whisper_path(alias), folder)
                self.assertIsNone(asr_models.local_whisper_path("medium"))

    def test_download_target_for_align(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "base"
            values = {"asr.model_dir": str(Path(tmp) / "qwen"), "model_dir": str(base), "asr.offline_dir": ""}
            with TempConfig(values):
                self.assertEqual(
                    asr_models.download_target(asr_models.MODELS["align-ko"]),
                    base / "align" / "ko",
                )

class TestWhisperDownloads(unittest.TestCase):
    def test_download_align_writes_expected_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "base"
            values = {"asr.model_dir": str(Path(tmp) / "qwen"), "model_dir": str(base),
                      "asr.offline_dir": ""}

            def fake_modelscope(spec, target, log, cancel=None, state=None):
                target.mkdir(parents=True, exist_ok=True)
                for name in ("config.json", "preprocessor_config.json"):
                    (target / name).write_bytes(b"{}")
                (target / "pytorch_model.bin").write_bytes(b"w")
                if state is not None:
                    state["total"] = 100
                    state["file"] = "pytorch_model.bin"

            with TempConfig(values), \
                    mock.patch.object(asr_models, "hf_cache_roots", return_value=[Path(tmp) / "hf"]), \
                    mock.patch.object(asr_models, "_download_modelscope", side_effect=fake_modelscope):
                path = asr_models.download("align-ja", source="modelscope")
            self.assertEqual(path, base / "align" / "ja")
            self.assertTrue(asr_models.align_ready("ja"))

    def test_download_reports_progress_and_heartbeat(self):
        with tempfile.TemporaryDirectory() as tmp:
            values = {"asr.model_dir": str(Path(tmp) / "qwen"), "model_dir": str(Path(tmp) / "base"),
                      "asr.offline_dir": ""}
            events, logs = [], []

            def fake_modelscope(spec, target, log, cancel=None, state=None):
                state["total"] = 1000
                state["file"] = "model.bin"
                (target / "config.json").write_bytes(b"{}")
                (target / "preprocessor_config.json").write_bytes(b"{}")
                time.sleep(1.2)
                (target / "pytorch_model.bin").write_bytes(b"x" * 1000)

            with TempConfig(values), \
                    mock.patch.object(asr_models, "hf_cache_roots", return_value=[Path(tmp) / "hf"]), \
                    mock.patch.object(asr_models, "_download_modelscope", side_effect=fake_modelscope):
                asr_models.download("align-ja", source="modelscope",
                                    log=logs.append,
                                    progress=lambda d, t, n, s: events.append((d, t, n, s)))
            self.assertTrue(events)
            self.assertTrue(any(total == 1000 for _, total, _, _ in events))
            self.assertTrue(any(line.startswith("[download]") for line in logs), logs)
    def test_download_skips_when_hf_snapshot_complete(self):
        with tempfile.TemporaryDirectory() as tmp:
            hf = Path(tmp) / "hf"
            snap = hf / "models--Systran--faster-whisper-large-v3" / "snapshots" / "abc"
            snap.mkdir(parents=True)
            for name in ("config.json", "model.bin", "tokenizer.json"):
                (snap / name).write_bytes(b"x")
            values = {"asr.model_dir": str(Path(tmp) / "models"), "model_dir": "",
                      "asr.offline_dir": ""}
            with TempConfig(values), \
                    mock.patch.object(asr_models, "hf_cache_roots", return_value=[hf]), \
                    mock.patch.object(asr_models, "_download_modelscope") as ms, \
                    mock.patch.object(asr_models, "_download_huggingface") as hf_dl:
                path = asr_models.download("whisper-large-v3")
            self.assertEqual(path, snap)
            ms.assert_not_called()
            hf_dl.assert_not_called()

    def test_download_cancel_raises_before_network(self):
        with tempfile.TemporaryDirectory() as tmp:
            values = {"asr.model_dir": str(Path(tmp) / "models"), "model_dir": "",
                      "asr.offline_dir": ""}
            with TempConfig(values), \
                    mock.patch.object(asr_models, "hf_cache_roots", return_value=[Path(tmp) / "hf"]), \
                    mock.patch.object(asr_models, "_download_modelscope") as downloader:
                with self.assertRaises(asr_models.DownloadCancelled):
                    asr_models.download("align-ja", cancel=lambda: True)
            downloader.assert_not_called()
    def test_remove_whisper_cleans_hf_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            hf = Path(tmp) / "hf"
            cache = hf / "models--Systran--faster-whisper-large-v3"
            (cache / "snapshots" / "abc").mkdir(parents=True)
            (cache / "snapshots" / "abc" / "model.bin").write_bytes(b"x")
            values = {"asr.model_dir": str(Path(tmp) / "models"), "model_dir": "",
                      "asr.offline_dir": ""}
            with TempConfig(values), \
                    mock.patch.object(asr_models, "hf_cache_roots", return_value=[hf]):
                self.assertTrue(asr_models.remove("whisper-large-v3"))
            self.assertFalse(cache.exists())


class TestStatusIncludesWhisper(unittest.TestCase):
    def test_registry_has_all_kinds(self):
        kinds = {spec.kind for spec in asr_models.MODELS.values()}
        self.assertEqual(kinds, {"qwen", "whisper", "align"})
        self.assertIn("whisper-large-v3", asr_models.MODELS)
        self.assertIn("align-ja", asr_models.MODELS)