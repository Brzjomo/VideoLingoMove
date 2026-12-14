"""Qwen3-ASR 批处理 / CUDA Graph / 会话复用 / 边缘 VAD 单元测试（纯 mock，不加载真实权重）。"""

import contextlib
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import qwen_asr, speech_edges  # noqa: E402
from core.all_whisper_methods import transcription_cache as tc  # noqa: E402


class TestRunBatchAndProbes(unittest.TestCase):
    def test_run_batch_prefers_batch_method_and_falls_back_to_scalar(self):
        calls = []

        def scalar_run(clip, lang, max_tokens=None):
            calls.append(("scalar", len(clip), lang, max_tokens))
            return ("English", f"ok-{len(clip)}")

        out_scalar = qwen_asr._run_batch(scalar_run, [np.zeros(10), np.zeros(20)], ["English", None], max_tokens=48)
        self.assertEqual(out_scalar, [("English", "ok-10"), ("English", "ok-20")])
        self.assertEqual(len(calls), 2)

        def batch_run(clips, langs, max_tokens=None):
            calls.append(("batch", len(clips), list(langs), max_tokens))
            return [("English", f"b-{len(c)}") for c in clips]

        scalar_run.batch = batch_run
        out_batch = qwen_asr._run_batch(scalar_run, [np.zeros(10), np.zeros(20)], ["English", None], max_tokens=64)
        self.assertEqual(out_batch, [("English", "b-10"), ("English", "b-20")])
        self.assertEqual(calls[-1], ("batch", 2, ["English", None], 64))

    def test_plan_languages_batches_all_windows_in_one_call(self):
        batch_sizes = []

        def run(clip, lang, max_tokens=None):
            raise AssertionError("scalar run should not be called when .batch exists")

        def run_batch(clips, langs, max_tokens=None):
            batch_sizes.append(len(clips))
            return [("English", "This is a normal probe transcript sentence.")] * len(clips)

        run.batch = run_batch
        raw = np.zeros(qwen_asr.SAMPLE_RATE * 300, dtype=np.float32)
        windows = [(0, qwen_asr.SAMPLE_RATE * 150), (qwen_asr.SAMPLE_RATE * 150, qwen_asr.SAMPLE_RATE * 300)]
        plan = qwen_asr.plan_languages(run, raw, windows)
        self.assertEqual(batch_sizes, [6])
        self.assertEqual([lang for lang, _ in plan], ["English", "English"])

    def test_plan_languages_reprobes_in_batch_when_first_round_loops(self):
        calls = []
        loop_text = " ".join(["yeah"] * 30)

        def run(clip, lang, max_tokens=None):
            raise AssertionError("scalar run should not be called")

        def run_batch(clips, langs, max_tokens=None):
            calls.append(len(clips))
            if len(calls) == 1:
                return [("English", loop_text)] * len(clips)
            return [("Chinese", "这是正常的中文探测文本输出。")] * len(clips)

        run.batch = run_batch
        raw = np.zeros(qwen_asr.SAMPLE_RATE * 120, dtype=np.float32)
        plan = qwen_asr.plan_languages(run, raw, [(0, len(raw))])
        self.assertEqual(calls, [3, 6])
        self.assertEqual(plan[0][0], "Chinese")


class TestBatchSizeEstimation(unittest.TestCase):
    def test_cpu_always_returns_one(self):
        self.assertEqual(qwen_asr._resolve_asr_batch_size("cpu", 45.0, configured="auto", free_mb=20000.0), 1)
        self.assertEqual(qwen_asr._resolve_align_batch_size("cpu", 45.0, configured="auto", free_mb=20000.0), 1)

    def test_explicit_config_override_is_clamped(self):
        self.assertEqual(qwen_asr._resolve_asr_batch_size("cuda:0", 45.0, configured=12), 12)
        self.assertEqual(qwen_asr._resolve_asr_batch_size("cuda:0", 45.0, configured="99"), 32)
        self.assertEqual(qwen_asr._resolve_align_batch_size("cuda:0", 45.0, configured="4"), 4)

    def test_auto_scales_with_free_vram_tier(self):
        with mock.patch.object(qwen_asr, "load_key_or", return_value=False):
            bs_6g = qwen_asr._resolve_asr_batch_size("cuda:0", 45.0, configured="auto", free_mb=2200.0)
            bs_8g = qwen_asr._resolve_asr_batch_size("cuda:0", 45.0, configured="auto", free_mb=3800.0)
            bs_12g = qwen_asr._resolve_asr_batch_size("cuda:0", 45.0, configured="auto", free_mb=7500.0)
            bs_20g = qwen_asr._resolve_asr_batch_size("cuda:0", 45.0, configured="auto", free_mb=15500.0)
            self.assertLessEqual(bs_6g, bs_8g)
            self.assertLess(bs_8g, bs_12g)
            self.assertEqual(bs_20g, 16)
            probe_20g = qwen_asr._resolve_asr_batch_size("cuda:0", 20.0, configured="auto", free_mb=15500.0)
            self.assertEqual(probe_20g, 24)
            align_20g = qwen_asr._resolve_align_batch_size("cuda:0", 45.0, configured="auto", free_mb=15500.0)
            self.assertEqual(align_20g, 8)


class TestOomBackoff(unittest.TestCase):
    def test_decoder_halves_batch_size_on_oom_and_preserves_order(self):
        fake_model = SimpleNamespace(
            model=SimpleNamespace(
                thinker=SimpleNamespace(model=None, device="cuda:0", dtype="bf16")
            )
        )
        decoder = qwen_asr._QwenCudaGraphDecoder(fake_model, graph_enabled=False)
        decoder.device = "cpu"  # avoid touching CUDA in unit test
        attempts = []

        def fake_generate(clips, langs, budget):
            attempts.append(len(clips))
            if len(clips) > 2:
                raise RuntimeError("CUDA out of memory. Tried to allocate 2.00 GiB")
            return [(langs[i], f"len={len(clips[i])}") for i in range(len(clips))]

        decoder.generate_batch = fake_generate
        clips = [np.zeros(100), np.zeros(400), np.zeros(200), np.zeros(300)]
        langs = ["English"] * 4
        with mock.patch("torch.cuda.empty_cache"):
            out = decoder.transcribe_batch(clips, langs, batch_size=4)
        self.assertEqual(attempts, [4, 2, 2])
        self.assertEqual(out, [
            ("English", "len=100"),
            ("English", "len=400"),
            ("English", "len=200"),
            ("English", "len=300"),
        ])


class TestSubwindowMergeAndForcedFailFast(unittest.TestCase):
    def _run_transcribe_once(self, *, configured, sr_text_map, align_words_map, total_seconds=120):
        raw = np.zeros(qwen_asr.SAMPLE_RATE * total_seconds, dtype=np.float32)
        batch_calls = []

        def fake_run(clip, lang, max_tokens=None):
            raise AssertionError("should use batch")

        def fake_batch(clips, langs, max_tokens=None):
            batch_calls.append(len(clips))
            return [sr_text_map(i, clip, lang) for i, (clip, lang) in enumerate(zip(clips, langs))]

        fake_run.batch = fake_batch
        fake_run.device = "cuda:0"
        fake_run.engine = "transformers"

        @contextlib.contextmanager
        def fake_session(engine, repo_id):
            yield fake_run

        def fake_align(engine, repo_id, jobs):
            res = []
            for clip, text, lang in jobs:
                tokens = align_words_map(clip, text, lang)
                res.append(tokens)
            return res

        with mock.patch.object(qwen_asr, "resolve_engine", return_value="transformers"), \
             mock.patch.object(qwen_asr, "model_size", return_value="1.7b"), \
             mock.patch.object(qwen_asr, "load_audio_segment", return_value=raw), \
             mock.patch.object(qwen_asr, "trim_speech_windows", side_effect=lambda r, w: w), \
             mock.patch.object(qwen_asr, "asr_session", side_effect=fake_session), \
             mock.patch.object(qwen_asr, "_align", side_effect=fake_align), \
             mock.patch.object(qwen_asr, "_subwindow_seconds", return_value=45):
            result = qwen_asr._transcribe_once("raw.mp3", "raw.mp3", 10.0, 10.0 + total_seconds, configured)
        return result, batch_calls

    def test_english_subwindows_merge_back_into_one_logical_segment(self):
        def align_fn(clip, text, lang):
            words = text.split()
            dur = len(clip) / qwen_asr.SAMPLE_RATE
            step = dur / max(1, len(words))
            return [(w.strip("."), i * step, (i + 0.8) * step) for i, w in enumerate(words)]

        seen_texts = []

        def make_en(idx, clip, lang):
            txt = (f"Subwindow {idx} sentence alpha describes part {idx}. "
                   f"Subwindow {idx} sentence beta explains details.")
            seen_texts.append(txt)
            return ("English", txt)

        res, batch_calls = self._run_transcribe_once(
            configured="en",
            sr_text_map=make_en,
            align_words_map=align_fn,
            total_seconds=120,
        )
        self.assertEqual(res["language"], "en")
        # 120s <= 180s -> 1 logical segment, internally split into subwindows in 1 batch
        self.assertEqual(len(batch_calls), 1)
        self.assertGreaterEqual(batch_calls[0], 3)
        self.assertEqual(len(res["segments"]), 1)
        seg = res["segments"][0]
        self.assertEqual(seg["text"], " ".join(seen_texts))
        starts = [w["start"] for w in seg["words"]]
        self.assertEqual(starts, sorted(starts))
        self.assertGreaterEqual(starts[0], 10.0)
        self.assertTrue(tc.valid_result(res))

    def test_chinese_subwindows_merge_without_extra_spaces(self):
        def align_fn(clip, text, lang):
            chars = [ch for ch in text if ch not in "，。"]
            return [(ch, 0.1 * i, 0.1 * i + 0.08) for i, ch in enumerate(chars)]

        zh_texts = [
            f"第{idx}个子窗口的第一句测试文本。第{idx}个子窗口的第二句测试合并。"
            for idx in range(3)
        ]
        res, _ = self._run_transcribe_once(
            configured="zh",
            sr_text_map=lambda i, clip, lang: ("Chinese", zh_texts[i]),
            align_words_map=align_fn,
            total_seconds=100,
        )
        self.assertEqual(res["language"], "zh")
        self.assertEqual(len(res["segments"]), 1)
        self.assertEqual(res["segments"][0]["text"], "".join(zh_texts))
        self.assertTrue(tc.valid_result(res))

    def test_forced_mode_checks_first_logical_window_before_remaining_windows(self):
        # 400s audio -> 3 logical windows (>180s each). First window outputs Chinese while forced to English.
        raw = np.zeros(qwen_asr.SAMPLE_RATE * 400, dtype=np.float32)
        seen_batches = []

        def fake_run(clip, lang, max_tokens=None):
            raise AssertionError("should use batch")

        def fake_batch(clips, langs, max_tokens=None):
            seen_batches.append(len(clips))
            # Non-repetitive Chinese text (>300 weighted) to trigger WINDOW_SCRIPT_LIMITS on window 0
            out = []
            for idx in range(len(clips)):
                text = "".join(
                    f"第{idx}块第{j}句测试强制英文时首窗口立刻检测脚本不匹配。"
                    for j in range(4)
                )
                out.append(("English", text))
            return out

        fake_run.batch = fake_batch
        fake_run.device = "cuda:0"
        fake_run.engine = "transformers"

        @contextlib.contextmanager
        def fake_session(engine, repo_id):
            yield fake_run

        with mock.patch.object(qwen_asr, "resolve_engine", return_value="transformers"), \
             mock.patch.object(qwen_asr, "model_size", return_value="1.7b"), \
             mock.patch.object(qwen_asr, "load_audio_segment", return_value=raw), \
             mock.patch.object(qwen_asr, "trim_speech_windows", side_effect=lambda r, w: w), \
             mock.patch.object(qwen_asr, "asr_session", side_effect=fake_session), \
             mock.patch.object(qwen_asr, "_subwindow_seconds", return_value=45):
            with self.assertRaises(ValueError) as ctx:
                qwen_asr._transcribe_once("raw.mp3", "raw.mp3", 0.0, 400.0, "en")
        self.assertIn("may not match the audio", str(ctx.exception))
        # Only window 0's subwindows ran; windows 1 & 2 were never dispatched!
        self.assertEqual(len(seen_batches), 1)


class TestDetectLanguageAndModelCache(unittest.TestCase):
    def test_cuda_graph_budget_constants(self):
        self.assertEqual(qwen_asr.MAX_CUDA_GRAPH_ENTRIES, 1)
        self.assertEqual(qwen_asr.MIN_CUDA_GRAPH_TOKENS, 80)

    def test_detect_language_passes_tight_max_tokens_cap(self):
        seen = []

        def fake_run(clip, lang, max_tokens=None):
            seen.append((lang, max_tokens))
            return ("Chinese", "大家好")

        @contextlib.contextmanager
        def fake_session(engine, repo):
            yield fake_run

        with mock.patch.object(qwen_asr, "resolve_engine", return_value="transformers"), \
             mock.patch.object(qwen_asr, "model_size", return_value="1.7b"), \
             mock.patch.object(qwen_asr, "load_audio_segment", return_value=np.zeros(16000, dtype=np.float32)), \
             mock.patch.object(qwen_asr, "asr_session", side_effect=fake_session):
            iso = qwen_asr.detect_language("raw.mp3", seconds=30)
        self.assertEqual(iso, "zh")
        self.assertEqual(seen, [(None, qwen_asr.DETECT_LANGUAGE_MAX_TOKENS)])

    def test_keep_models_loaded_reuses_and_releases_on_exit_even_on_error(self):
        import gc
        import weakref

        class FakeModel:
            def __init__(self):
                self.model = SimpleNamespace(thinker=SimpleNamespace(model=None, device="cpu", dtype="fp32"))

        load_calls = []
        created_refs = []
        fake_model_cls = mock.MagicMock()

        def fake_from_pretrained(source, **kwargs):
            load_calls.append(source)
            inst = FakeModel()
            created_refs.append(weakref.ref(inst))
            return inst

        fake_model_cls.from_pretrained.side_effect = fake_from_pretrained
        fake_pkg = SimpleNamespace(Qwen3ASRModel=fake_model_cls)

        qwen_asr.release_cached_models("all")
        leaked_run_ref = None
        with mock.patch.dict(sys.modules, {"qwen_asr": fake_pkg}), \
             mock.patch.object(qwen_asr, "_model_source", return_value="local/1.7B"), \
             mock.patch.object(qwen_asr, "_torch_device", return_value=("cpu", "fp32")), \
             mock.patch.object(qwen_asr, "_free") as free_mock:
            with qwen_asr.keep_models_loaded():
                with qwen_asr.asr_session("transformers", "Qwen/Qwen3-ASR-1.7B") as r1:
                    leaked_run_ref = r1
                with qwen_asr.asr_session("transformers", "Qwen/Qwen3-ASR-1.7B"):
                    pass
                self.assertEqual(len(load_calls), 1)
                self.assertIsNotNone(qwen_asr._CACHED_ASR)
                self.assertEqual(free_mock.call_count, 0)
            self.assertIsNone(qwen_asr._CACHED_ASR)
            self.assertGreaterEqual(free_mock.call_count, 1)
            gc.collect()
            # Even though `leaked_run_ref` is still in local scope, FakeModel must be collected.
            self.assertIsNone(created_refs[0]())
            with self.assertRaises(RuntimeError):
                leaked_run_ref(np.zeros(160, dtype=np.float32), "English")

            # Exception path still cleans up
            try:
                with qwen_asr.keep_models_loaded():
                    with qwen_asr.asr_session("transformers", "Qwen/Qwen3-ASR-1.7B"):
                        raise RuntimeError("boom")
            except RuntimeError:
                pass
            self.assertIsNone(qwen_asr._CACHED_ASR)
            self.assertEqual(qwen_asr._KEEP_MODELS_DEPTH, 0)

    def test_asr_session_exit_clears_decoder_graphs_even_when_model_kept(self):
        fake_decoder = mock.MagicMock()
        fake_model = SimpleNamespace(model=SimpleNamespace(thinker=SimpleNamespace(model=None, device="cuda:0", dtype="bf16")))
        fake_model_cls = mock.MagicMock()
        fake_model_cls.from_pretrained.return_value = fake_model
        fake_pkg = SimpleNamespace(Qwen3ASRModel=fake_model_cls)

        qwen_asr.release_cached_models("all")
        with mock.patch.dict(sys.modules, {"qwen_asr": fake_pkg}), \
             mock.patch.object(qwen_asr, "_model_source", return_value="local/1.7B"), \
             mock.patch.object(qwen_asr, "_torch_device", return_value=("cuda:0", "bf16")), \
             mock.patch.object(qwen_asr, "_enable_cuda_fast_math"), \
             mock.patch.object(qwen_asr, "_cuda_free_mb", return_value=15000.0), \
             mock.patch.object(qwen_asr, "_QwenCudaGraphDecoder", return_value=fake_decoder), \
             mock.patch.object(qwen_asr, "_free"):
            with qwen_asr.keep_models_loaded():
                with qwen_asr.asr_session("transformers", "Qwen/Qwen3-ASR-1.7B"):
                    pass
                self.assertGreaterEqual(fake_decoder.clear_graphs.call_count, 1)
                self.assertIsNotNone(qwen_asr._CACHED_ASR)
        qwen_asr.release_cached_models("all")

    def test_release_cached_models_drops_all_refs_before_free_and_align_clears_asr_entry(self):
        import gc
        import weakref

        class FakeModel:
            pass

        class FakeAligner:
            def align(self, audio, text, language):
                return [[] for _ in audio]

        asr_obj = FakeModel()
        aligner_obj = FakeAligner()
        asr_ref = weakref.ref(asr_obj)
        aligner_ref = weakref.ref(aligner_obj)
        decoder = mock.MagicMock()

        qwen_asr.release_cached_models("all")
        with qwen_asr._CACHE_LOCK:
            qwen_asr._CACHED_ASR = ("transformers", "local/1.7B", asr_obj, decoder)
            qwen_asr._CACHED_ALIGNER = ("transformers", "local/aligner", aligner_obj)
        del asr_obj, aligner_obj

        observed_inside_free = []

        def check_refs_during_free(engine, *, clear_cublas=False):
            gc.collect()
            observed_inside_free.append((engine, clear_cublas, asr_ref(), aligner_ref()))

        with mock.patch.object(qwen_asr, "_free", side_effect=check_refs_during_free):
            qwen_asr.release_cached_models("all")

        self.assertEqual(observed_inside_free, [("transformers", True, None, None)])
        decoder.clear_graphs.assert_called_once()

        # Verify _align clears local `asr_entry` before calling release_cached_models("asr")
        asr_obj2 = FakeModel()
        asr_ref2 = weakref.ref(asr_obj2)
        decoder2 = mock.MagicMock()
        with qwen_asr._CACHE_LOCK:
            qwen_asr._CACHED_ASR = ("transformers", "local/1.7B", asr_obj2, decoder2)
        del asr_obj2

        fake_aligner_cls = mock.MagicMock()
        fake_aligner_cls.from_pretrained.return_value = FakeAligner()
        fake_pkg = SimpleNamespace(Qwen3ForcedAligner=fake_aligner_cls)
        seen_asr_alive_on_release = []
        orig_release = qwen_asr.release_cached_models

        def spy_release(kind="all"):
            orig_release(kind)
            if kind == "asr":
                gc.collect()
                seen_asr_alive_on_release.append(asr_ref2())

        with mock.patch.dict(sys.modules, {"qwen_asr": fake_pkg}), \
             mock.patch.object(qwen_asr, "_model_source", return_value="local/aligner"), \
             mock.patch.object(qwen_asr, "_torch_device", return_value=("cuda:0", "bf16")), \
             mock.patch.object(qwen_asr, "_enable_cuda_fast_math"), \
             mock.patch.object(qwen_asr, "_cuda_free_mb", return_value=2000.0), \
             mock.patch.object(qwen_asr, "release_cached_models", side_effect=spy_release), \
             mock.patch.object(qwen_asr, "_free"):
            qwen_asr._align("transformers", "Qwen/Qwen3-ForcedAligner-0.6B", [(np.zeros(1600), "hi", "English")])

        self.assertEqual(seen_asr_alive_on_release, [None])
        qwen_asr.release_cached_models("all")

    def test_vram_utils_reclaim_and_detect_main_process_vram(self):
        from core import vram_utils

        mib = 1024 * 1024
        # Uninitialized CUDA is a clean no-op
        uninit_torch = SimpleNamespace(
            cuda=SimpleNamespace(is_available=lambda: True, is_initialized=lambda: False)
        )
        with mock.patch.dict(sys.modules, {"torch": uninit_torch}):
            stats = vram_utils.reclaim_torch_cuda_vram()
            self.assertEqual(stats["reclaimed_mb"], 0.0)
            self.assertEqual(vram_utils.detect_and_reclaim_main_process_vram(), 0.0)

        # Initialized CUDA with reserved segments -> clears cuBLAS workspaces, empties cache, and logs
        calls = []
        reserved_values = iter([3200 * mib, 3200 * mib, 0])
        alloc_values = iter([24 * mib, 0])
        fake_cuda = SimpleNamespace(
            is_available=lambda: True,
            is_initialized=lambda: True,
            memory_allocated=lambda: next(alloc_values, 0),
            memory_reserved=lambda: next(reserved_values, 0),
            synchronize=lambda: calls.append("sync"),
            empty_cache=lambda: calls.append("empty_cache"),
            ipc_collect=lambda: calls.append("ipc_collect"),
        )
        fake_c = SimpleNamespace(_cuda_clearCublasWorkspaces=lambda: calls.append("clear_cublas"))
        fake_torch = SimpleNamespace(cuda=fake_cuda, _C=fake_c)
        fake_qwen = SimpleNamespace(
            _KEEP_MODELS_DEPTH=0,
            _CACHED_ASR=("transformers", "src", object(), None),
            _CACHED_ALIGNER=None,
            release_cached_models=lambda kind="all": calls.append(f"release:{kind}"),
        )
        logs = []
        with mock.patch.dict(sys.modules, {"torch": fake_torch, "core.qwen_asr": fake_qwen}):
            reclaimed = vram_utils.detect_and_reclaim_main_process_vram(
                threshold_mb=256.0, log=logs.append, reason="单元测试"
            )
        self.assertAlmostEqual(reclaimed, 3200.0)
        self.assertEqual(calls, ["release:all", "sync", "clear_cublas", "empty_cache", "ipc_collect"])
        self.assertTrue(any("已回收主进程缓存显存" in m and "单元测试" in m for m in logs))


class TestSpeechEdgesOptimization(unittest.TestCase):
    def test_edge_scan_trims_outer_silence_and_handles_no_speech_and_short_windows(self):
        sr = 16000
        # 20s audio: speech in [6.0s, 14.0s]
        audio = np.zeros(20 * sr, dtype=np.float32)

        def fake_detect(audio_slice, model, sample_rate, get_ts, check_cancel):
            # Identify slice bounds via id/length or simply return speech when slice overlaps [6s, 14s]
            # Wait: slices are views of `audio`, so we can inspect byte offset via __array_interface__!
            base_ptr = audio.__array_interface__["data"][0]
            slice_ptr = audio_slice.__array_interface__["data"][0]
            offset = (slice_ptr - base_ptr) // audio.strides[0]
            s_start, s_end = offset, offset + len(audio_slice)
            ov_a = max(s_start, 6 * sr)
            ov_b = min(s_end, 14 * sr)
            if ov_a < ov_b:
                return [{"start": ov_a - s_start, "end": ov_b - s_start}]
            return []

        fake_silero = SimpleNamespace(get_speech_timestamps=lambda *a, **kw: [])
        with mock.patch.dict(sys.modules, {"silero_vad": fake_silero}), \
             mock.patch.object(speech_edges, "_load_vad_model", return_value=object()), \
             mock.patch.object(speech_edges, "_detect_regions", side_effect=fake_detect):
            # Window 1: [0, 20s] -> padded [5s, 15s]
            # Window 2: [0, 3s] (short, < 5s block, no speech -> kept intact)
            res = speech_edges.trim_speech_windows(audio, [(0, 20 * sr), (0, 3 * sr)], sample_rate=sr)
        self.assertEqual(res, [(5 * sr, 15 * sr), (0, 3 * sr)])


if __name__ == "__main__":
    unittest.main()
