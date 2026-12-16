"""Unit tests for local GPU TTS worker pool, autoscaling, and CUDA Graph helpers."""

from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.dubbing import colab_pool, local_pool, ming_worker, scheduler, timeline  # noqa: E402


def _make_snapshot(
    *,
    vram_total_mb: float = 20480.0,
    vram_used_mb: float = 2048.0,
    vram_free_mb: float = 18432.0,
    gpu_util_pct: float = 38.0,
    mem_util_pct: float = 5.0,
    power_draw_w: float = 87.0,
    power_limit_w: float = 320.0,
    temp_c: float = 31.0,
    clock_mhz: float = 800.0,
    max_clock_mhz: float = 2100.0,
    ram_total_mb: float = 65536.0,
    ram_avail_mb: float = 40960.0,
) -> local_pool.ResourceSnapshot:
    return local_pool.ResourceSnapshot(
        gpu_index=0,
        gpu_name="NVIDIA GeForce RTX 3080",
        vram_total_mb=vram_total_mb,
        vram_used_mb=vram_used_mb,
        vram_free_mb=vram_free_mb,
        gpu_util_pct=gpu_util_pct,
        mem_util_pct=mem_util_pct,
        power_draw_w=power_draw_w,
        power_limit_w=power_limit_w,
        temp_c=temp_c,
        clock_mhz=clock_mhz,
        max_clock_mhz=max_clock_mhz,
        ram_total_mb=ram_total_mb,
        ram_avail_mb=ram_avail_mb,
        timestamp=time.monotonic(),
    )


class TestLocalPoolHelpers(unittest.TestCase):
    def test_parse_local_workers(self):
        self.assertEqual(local_pool.parse_local_workers(None), ("auto", 0))
        self.assertEqual(local_pool.parse_local_workers(""), ("auto", 0))
        self.assertEqual(local_pool.parse_local_workers("auto"), ("auto", 0))
        self.assertEqual(local_pool.parse_local_workers("AUTO"), ("auto", 0))
        self.assertEqual(local_pool.parse_local_workers(0), ("auto", 0))
        self.assertEqual(local_pool.parse_local_workers("0"), ("auto", 0))
        self.assertEqual(local_pool.parse_local_workers("bad"), ("auto", 0))
        self.assertEqual(local_pool.parse_local_workers(1), ("fixed", 1))
        self.assertEqual(local_pool.parse_local_workers("3"), ("fixed", 3))
        self.assertEqual(local_pool.parse_local_workers(99), ("fixed", local_pool.MAX_FIXED_LOCAL_WORKERS))

    def test_parse_cuda_device_index(self):
        self.assertEqual(local_pool.parse_cuda_device_index("cuda"), 0)
        self.assertEqual(local_pool.parse_cuda_device_index("cuda:0"), 0)
        self.assertEqual(local_pool.parse_cuda_device_index("cuda:2"), 2)
        self.assertIsNone(local_pool.parse_cuda_device_index("cpu"))
        self.assertIsNone(local_pool.parse_cuda_device_index("cuda:abc"))

    def test_estimate_worker_vram_mb_and_oom_detection(self):
        with tempfile.TemporaryDirectory() as tmp:
            weights = Path(tmp) / "model.safetensors"
            weights.write_bytes(b"\x00" * (1024 * 1024))
            est = local_pool.estimate_worker_vram_mb(tmp, "0.5b")
            self.assertGreaterEqual(est, 3200.0)
        self.assertEqual(local_pool.estimate_worker_vram_mb("", "0.5b"), 3800.0)
        self.assertEqual(local_pool.estimate_worker_vram_mb("", "tiny"), 6500.0)
        self.assertEqual(local_pool.compute_vram_reserve_mb(8192.0), 1536.0)
        self.assertEqual(local_pool.compute_vram_reserve_mb(12288.0), 1536.0)
        self.assertAlmostEqual(local_pool.compute_vram_reserve_mb(16384.0), 1638.4)
        self.assertEqual(local_pool.compute_vram_reserve_mb(20480.0), 2048.0)
        self.assertEqual(local_pool.compute_vram_reserve_mb(24576.0), 2048.0)
        self.assertEqual(local_pool.compute_vram_reserve_mb(20480.0, low_reserve=True), 256.0)
        self.assertEqual(local_pool.compute_vram_reserve_mb(8192.0, low_reserve=True), 256.0)
        self.assertTrue(local_pool.is_cuda_oom_error("CUDA out of memory. Tried to allocate 200 MiB"))
        self.assertTrue(local_pool.is_cuda_oom_error("cudaErrorMemoryAllocation"))
        self.assertTrue(local_pool.is_cuda_oom_error("CUBLAS_STATUS_ALLOC_FAILED"))
        self.assertFalse(local_pool.is_cuda_oom_error("RuntimeError: bad text"))

    def test_probe_gpu_metrics_parsing_and_missing(self):
        fake_proc = mock.MagicMock()
        fake_proc.returncode = 0
        fake_proc.stdout = (
            "0, NVIDIA GeForce RTX 3080, 20480, 9820, 10660, 37, 4, 86.47, 320.00, 30.62, 690, 2100\n"
        )
        with (
            mock.patch.object(local_pool, "run_hidden", return_value=fake_proc),
            mock.patch.object(local_pool, "probe_system_ram_mb", return_value=(65536.0, 32768.0)),
        ):
            snap = local_pool.probe_gpu_metrics("cuda:0")
        assert snap is not None
        self.assertEqual(snap.gpu_index, 0)
        self.assertEqual(snap.gpu_name, "NVIDIA GeForce RTX 3080")
        self.assertAlmostEqual(snap.vram_free_mb, 10660.0)
        self.assertAlmostEqual(snap.power_draw_w, 86.47)
        self.assertAlmostEqual(snap.ram_avail_mb, 32768.0)

        # [N/A] power field should degrade cleanly to 0.0
        fake_proc.stdout = "0, NVIDIA GeForce GTX 1660, 6144, 1000, 5144, 50, 10, [N/A], [N/A], 55, 1500, 1800\n"
        with (
            mock.patch.object(local_pool, "run_hidden", return_value=fake_proc),
            mock.patch.object(local_pool, "probe_system_ram_mb", return_value=(16384.0, 8192.0)),
        ):
            snap_na = local_pool.probe_gpu_metrics("cuda:0")
        assert snap_na is not None
        self.assertEqual(snap_na.power_draw_w, 0.0)
        self.assertEqual(snap_na.power_limit_w, 0.0)

        self.assertIsNone(local_pool.probe_gpu_metrics("cpu"))
        with mock.patch.object(local_pool, "run_hidden", side_effect=FileNotFoundError("no nvidia-smi")):
            self.assertIsNone(local_pool.probe_gpu_metrics("cuda:0"))

    def test_recommend_local_workers_profiles(self):
        # 20GB RTX 3080 with 16.8 GB free and 0.5b realistic estimate (3.6 GB) -> 4 workers directly
        snap_3080 = _make_snapshot(vram_total_mb=20480.0, vram_free_mb=17203.0)
        count_3080, reason_3080 = local_pool.recommend_local_workers(
            snap_3080, pending_jobs=200, per_worker_vram_mb=3695.0
        )
        self.assertEqual(count_3080, 4)  # (17203 - 2048) // 3695 = 4
        self.assertIn("RTX 3080", reason_3080)

        # 24GB GPU with plenty of free VRAM -> scales up to 5 (no longer capped at 4)
        snap_24g = _make_snapshot(vram_total_mb=24576.0, vram_free_mb=22000.0)
        count_24g, _ = local_pool.recommend_local_workers(
            snap_24g, pending_jobs=200, per_worker_vram_mb=3695.0
        )
        self.assertEqual(count_24g, 5)  # (22000 - 2048) // 3695 = 5

        # Explicit 4500 MB cost keeps expected math (18000 - 2048) // 4500 = 3
        snap_20g = _make_snapshot(vram_total_mb=20480.0, vram_free_mb=18000.0)
        count_20g, reason_20g = local_pool.recommend_local_workers(
            snap_20g, pending_jobs=40, per_worker_vram_mb=4500.0
        )
        self.assertEqual(count_20g, 3)
        self.assertIn("RTX 3080", reason_20g)

        # 8GB GPU -> 1 worker
        snap_8g = _make_snapshot(vram_total_mb=8192.0, vram_free_mb=6500.0)
        count_8g, _ = local_pool.recommend_local_workers(
            snap_8g, pending_jobs=40, per_worker_vram_mb=4500.0
        )
        self.assertEqual(count_8g, 1)

        # Low host RAM -> clamped to 1
        snap_low_ram = _make_snapshot(vram_total_mb=20480.0, vram_free_mb=18000.0, ram_avail_mb=4500.0)
        count_low_ram, _ = local_pool.recommend_local_workers(
            snap_low_ram, pending_jobs=40, per_worker_vram_mb=4500.0
        )
        self.assertEqual(count_low_ram, 1)

        # High GPU temp -> capped
        snap_hot = _make_snapshot(vram_total_mb=20480.0, vram_free_mb=18000.0, temp_c=81.0)
        count_hot, _ = local_pool.recommend_local_workers(
            snap_hot, pending_jobs=40, per_worker_vram_mb=4500.0
        )
        self.assertEqual(count_hot, 1)

        # Tiny queue -> capped to 1
        count_small_q, _ = local_pool.recommend_local_workers(
            snap_20g, pending_jobs=2, per_worker_vram_mb=4500.0
        )
        self.assertEqual(count_small_q, 1)

        # Low VRAM reserve allows starting an extra worker when saved ~1.75 GB crosses threshold
        snap_edge = _make_snapshot(vram_total_mb=20480.0, vram_free_mb=15500.0)
        count_normal, _ = local_pool.recommend_local_workers(
            snap_edge, pending_jobs=40, per_worker_vram_mb=3695.0, low_vram_reserve=False
        )
        count_low, reason_low = local_pool.recommend_local_workers(
            snap_edge, pending_jobs=40, per_worker_vram_mb=3695.0, low_vram_reserve=True
        )
        self.assertEqual(count_normal, 3)  # (15500 - 2048) // 3695 = 3
        self.assertEqual(count_low, 4)     # (15500 - 256) // 3695 = 4
        self.assertIn("0.25 GB", reason_low)


class TestLocalAutoscaler(unittest.TestCase):
    def test_scale_up_with_hysteresis_and_saturation_cap(self):
        scaler = local_pool.LocalAutoscaler(
            per_worker_vram_mb=4500.0,
            min_workers=1,
            max_workers=4,
            scale_up_cooldown_s=10.0,
            scale_down_cooldown_s=10.0,
            hysteresis=2,
        )
        snap = _make_snapshot(vram_total_mb=20480.0, vram_free_mb=14000.0, power_draw_w=90.0, power_limit_w=320.0)
        d1 = scaler.evaluate(
            snap, active_workers=1, booting_workers=0, pending_local_jobs=20, local_chars_per_sec=2.5, now=100.0
        )
        self.assertEqual(d1.action, "none")  # first tick builds hysteresis
        d2 = scaler.evaluate(
            snap, active_workers=1, booting_workers=0, pending_local_jobs=19, local_chars_per_sec=2.5, now=110.0
        )
        self.assertEqual(d2.action, "scale_up")
        self.assertEqual(d2.delta, 1)

        # After scale-up, if throughput does NOT improve by >= 5% within 25s -> cap drops to prev_workers (1)
        d3 = scaler.evaluate(
            snap, active_workers=2, booting_workers=0, pending_local_jobs=15, local_chars_per_sec=2.5, now=136.0
        )
        self.assertEqual(d3.action, "none")
        self.assertEqual(scaler.effective_max_workers, 1)

    def test_scale_down_on_pressure_critical_and_tail_drain(self):
        scaler = local_pool.LocalAutoscaler(
            per_worker_vram_mb=4500.0,
            min_workers=1,
            max_workers=4,
            scale_up_cooldown_s=10.0,
            scale_down_cooldown_s=15.0,
            critical_down_cooldown_s=5.0,
            hysteresis=2,
        )
        # Critical low VRAM triggers immediately
        crit_snap = _make_snapshot(vram_free_mb=800.0)
        d_crit = scaler.evaluate(
            crit_snap, active_workers=3, booting_workers=0, pending_local_jobs=10, now=100.0
        )
        self.assertEqual(d_crit.action, "scale_down")

        # Sustained high temp triggers after 2 ticks & cooldown
        hot_snap = _make_snapshot(vram_free_mb=6000.0, temp_c=84.0)
        self.assertEqual(
            scaler.evaluate(hot_snap, active_workers=2, booting_workers=0, pending_local_jobs=10, now=120.0).action,
            "none",
        )
        self.assertEqual(
            scaler.evaluate(hot_snap, active_workers=2, booting_workers=0, pending_local_jobs=10, now=130.0).action,
            "scale_down",
        )

        # Default allow_tail_drain=False: queue tail does NOT tear down warm workers
        cool_snap = _make_snapshot(vram_free_mb=8000.0, temp_c=55.0)
        self.assertEqual(
            scaler.evaluate(cool_snap, active_workers=3, booting_workers=0, pending_local_jobs=0, now=160.0).action,
            "none",
        )
        self.assertEqual(
            scaler.evaluate(cool_snap, active_workers=3, booting_workers=0, pending_local_jobs=0, now=170.0).action,
            "none",
        )
        # Never scale below min_workers=1
        d_floor = scaler.evaluate(
            crit_snap, active_workers=1, booting_workers=0, pending_local_jobs=0, now=200.0
        )
        self.assertEqual(d_floor.action, "none")

        # Explicit allow_tail_drain=True still works when requested
        tail_scaler = local_pool.LocalAutoscaler(
            per_worker_vram_mb=4500.0,
            min_workers=1,
            max_workers=4,
            scale_down_cooldown_s=15.0,
            hysteresis=2,
            allow_tail_drain=True,
        )
        self.assertEqual(
            tail_scaler.evaluate(cool_snap, active_workers=3, booting_workers=0, pending_local_jobs=1, now=100.0).action,
            "none",
        )
        self.assertEqual(
            tail_scaler.evaluate(cool_snap, active_workers=3, booting_workers=0, pending_local_jobs=1, now=120.0).action,
            "scale_down",
        )

    def test_record_oom_drops_cap(self):
        scaler = local_pool.LocalAutoscaler(min_workers=1, max_workers=4)
        new_cap = scaler.record_oom(active_workers=3, now=50.0)
        self.assertEqual(new_cap, 2)
        self.assertEqual(scaler.effective_max_workers, 2)

    def test_low_vram_reserve_autoscaler_scales_up_and_avoids_premature_scale_down(self):
        scaler = local_pool.LocalAutoscaler(
            per_worker_vram_mb=3600.0,
            min_workers=1,
            max_workers=4,
            scale_up_cooldown_s=10.0,
            scale_down_cooldown_s=10.0,
            critical_down_cooldown_s=5.0,
            hysteresis=2,
            low_vram_reserve=True,
        )
        # 4000 MB free: (4000 - 256) >= 3600 -> can scale up
        up_snap = _make_snapshot(vram_total_mb=20480.0, vram_free_mb=4000.0, power_draw_w=90.0, power_limit_w=320.0)
        self.assertEqual(
            scaler.evaluate(up_snap, active_workers=2, booting_workers=0, pending_local_jobs=20, now=100.0).action,
            "none",
        )
        self.assertEqual(
            scaler.evaluate(up_snap, active_workers=2, booting_workers=0, pending_local_jobs=20, now=110.0).action,
            "scale_up",
        )
        # 600 MB free would scale down under normal 1536/1024 thresholds, but stays running in low_vram_reserve
        tight_snap = _make_snapshot(vram_total_mb=20480.0, vram_free_mb=600.0)
        self.assertEqual(
            scaler.evaluate(tight_snap, active_workers=3, booting_workers=0, pending_local_jobs=15, now=125.0).action,
            "none",
        )
        self.assertEqual(
            scaler.evaluate(tight_snap, active_workers=3, booting_workers=0, pending_local_jobs=15, now=140.0).action,
            "none",
        )
        # < 128 MB triggers critical immediate scale-down
        crit_snap = _make_snapshot(vram_total_mb=20480.0, vram_free_mb=100.0)
        self.assertEqual(
            scaler.evaluate(crit_snap, active_workers=3, booting_workers=0, pending_local_jobs=15, now=155.0).action,
            "scale_down",
        )


class TestDistributedLocalPool(unittest.TestCase):
    def test_fixed_multi_local_workers_pure_local_no_colab(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jobs = [
                scheduler.TTSJob(i, f"第{i}句测试文本。", 2.0, f"k{i}", root / f"{i}.wav", prefer_remote=False)
                for i in range(12)
            ]
            created = []
            closed = []
            seen_jobs = []
            lock = threading.Lock()

            class FakeWorker:
                sample_rate = 44100

                def __init__(self, wid: str):
                    self.wid = wid

                def start(self):
                    time.sleep(0.01)

                def synthesize_with_retry(self, text, audio, ref_text, output_path, **kwargs):
                    time.sleep(0.05)
                    Path(output_path).write_bytes(b"RIFF")
                    with lock:
                        seen_jobs.append(Path(output_path).name)
                    return 1.2

                def close(self):
                    with lock:
                        closed.append(self.wid)

            def factory(wid: str):
                w = FakeWorker(wid)
                with lock:
                    created.append(wid)
                return w

            telem = {}
            with mock.patch.object(colab_pool, "get_colab_pool", side_effect=AssertionError("should not touch colab")):
                sr, stats = timeline._synthesize_distributed(  # noqa: SLF001
                    jobs=jobs,
                    voice={"task": "IP", "ip": "灵小川", "text": ""},
                    reference_text="",
                    use_local=True,
                    local_provider=None,
                    colab_count=0,
                    colab_variant="0.5b",
                    colab_accelerator="auto",
                    colab_shape="standard",
                    colab_git_url="https://example.invalid/ming.git",
                    colab_startup_timeout=10.0,
                    colab_request_timeout=10.0,
                    prefer_numeric_remote=False,
                    total_groups=len(jobs),
                    initial_done=0,
                    on_job_done=lambda _job: None,
                    log=lambda _msg: None,
                    telemetry_out=telem,
                    local_worker_factory=factory,
                    local_workers_mode="fixed",
                    local_workers_target=3,
                    local_dynamic_scale=False,
                )

            self.assertEqual(sr, 44100)
            self.assertEqual(sum(stats.values()), 12)
            self.assertEqual(len(seen_jobs), 12)
            self.assertEqual(len(set(seen_jobs)), 12)
            self.assertEqual(set(created), {"local-1", "local-2", "local-3"})
            self.assertEqual(set(closed), {"local-1", "local-2", "local-3"})
            self.assertEqual(telem["local_workers_peak"], 3)
            self.assertGreater(telem["local_worker_seconds"], telem["local_synth_seconds"])

    def test_auto_dynamic_scale_up_and_scale_down(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jobs = [
                scheduler.TTSJob(i, f"自动扩缩容测试句子编号{i}。", 2.0, f"k{i}", root / f"{i}.wav", prefer_remote=False)
                for i in range(18)
            ]
            # Start with only enough VRAM for 1 worker at t=0, then free VRAM arrives -> scales up to 2,
            # then VRAM drops low -> gracefully retires worker 2 without losing jobs.
            probe_calls = {"n": 0}

            def fake_probe():
                probe_calls["n"] += 1
                n = probe_calls["n"]
                if n <= 3:
                    # Initial boot: 7.5 GB free -> recommend_local_workers picks 1
                    return _make_snapshot(vram_total_mb=20480.0, vram_free_mb=7500.0)
                if n <= 7:
                    # Plenty of headroom -> triggers scale-up to 2 after 2 hysteresis ticks
                    return _make_snapshot(
                        vram_total_mb=20480.0, vram_free_mb=15000.0, power_draw_w=85.0, power_limit_w=320.0
                    )
                # Critical low VRAM -> triggers scale-down of worker 2
                return _make_snapshot(vram_total_mb=20480.0, vram_free_mb=900.0, temp_c=60.0)

            created = []
            closed = []
            lock = threading.Lock()

            class FakeWorker:
                sample_rate = 44100

                def __init__(self, wid: str):
                    self.wid = wid

                def start(self):
                    time.sleep(0.01)

                def synthesize_with_retry(self, text, audio, ref_text, output_path, **kwargs):
                    time.sleep(0.06)
                    Path(output_path).write_bytes(b"RIFF")
                    return 1.1

                def close(self):
                    with lock:
                        closed.append(self.wid)

            def factory(wid: str):
                with lock:
                    created.append(wid)
                return FakeWorker(wid)

            logs = []
            telem = {}
            with mock.patch.object(timeline, "LocalAutoscaler", side_effect=_fast_scaler):
                sr, stats = timeline._synthesize_distributed(  # noqa: SLF001
                    jobs=jobs,
                    voice={"task": "IP", "ip": "灵小川", "text": ""},
                    reference_text="",
                    use_local=True,
                    local_provider=None,
                    colab_count=0,
                    colab_variant="0.5b",
                    colab_accelerator="auto",
                    colab_shape="standard",
                    colab_git_url="https://example.invalid/ming.git",
                    colab_startup_timeout=10.0,
                    colab_request_timeout=10.0,
                    prefer_numeric_remote=False,
                    total_groups=len(jobs),
                    initial_done=0,
                    on_job_done=lambda _job: None,
                    log=logs.append,
                    telemetry_out=telem,
                    local_worker_factory=factory,
                    local_workers_mode="auto",
                    local_workers_target=1,
                    local_dynamic_scale=True,
                    resource_probe=fake_probe,
                    autoscale_interval=0.05,
                )

            self.assertEqual(sr, 44100)
            self.assertEqual(sum(stats.values()), 18)
            self.assertIn("local-2", created)
            self.assertEqual(set(closed), set(created))
            self.assertEqual(telem["local_workers_peak"], 2)
            self.assertTrue(any("动态拉起第 2 个本地 worker" in msg for msg in logs))
            self.assertTrue(any("动态缩容" in msg for msg in logs))

    def test_oom_on_second_worker_shrinks_cap_and_first_finishes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jobs = [
                scheduler.TTSJob(i, f"OOM 测试第{i}句。", 2.0, f"k{i}", root / f"{i}.wav", prefer_remote=False)
                for i in range(10)
            ]
            logs = []

            class OomSecondWorker:
                sample_rate = 44100

                def __init__(self, wid: str):
                    self.wid = wid

                def start(self):
                    time.sleep(0.01)

                def synthesize_with_retry(self, text, audio, ref_text, output_path, **kwargs):
                    if self.wid == "local-2":
                        raise timeline.TTSError("CUDA out of memory")
                    time.sleep(0.05)
                    Path(output_path).write_bytes(b"RIFF")
                    return 1.0

                def close(self):
                    return None

            sr, stats = timeline._synthesize_distributed(  # noqa: SLF001
                jobs=jobs,
                voice={"task": "IP", "ip": "灵小川", "text": ""},
                reference_text="",
                use_local=True,
                local_provider=None,
                colab_count=0,
                colab_variant="0.5b",
                colab_accelerator="auto",
                colab_shape="standard",
                colab_git_url="https://example.invalid/ming.git",
                colab_startup_timeout=10.0,
                colab_request_timeout=10.0,
                prefer_numeric_remote=False,
                total_groups=len(jobs),
                initial_done=0,
                on_job_done=lambda _job: None,
                log=logs.append,
                local_worker_factory=lambda wid: OomSecondWorker(wid),
                local_workers_mode="fixed",
                local_workers_target=2,
                local_dynamic_scale=False,
            )

            self.assertEqual(sr, 44100)
            self.assertEqual(stats, {"local-1": 10})
            self.assertTrue(any("OOM" in msg for msg in logs))


def _fast_scaler(**kw):
    scaler = local_pool.LocalAutoscaler(**kw)
    scaler.scale_up_cooldown_s = 0.0
    scaler.scale_down_cooldown_s = 0.0
    scaler.critical_down_cooldown_s = 0.0
    scaler.hysteresis = 2
    return scaler


class TestMingWorkerAccelerationHelpers(unittest.TestCase):
    def test_cli_flags_and_timesteps(self):
        args_default = ming_worker._build_arg_parser().parse_args(  # noqa: SLF001
            ["--repo", "r", "--model", "m"]
        )
        self.assertTrue(args_default.cuda_graph)
        self.assertEqual(args_default.worker_id, "local")

        args_custom = ming_worker._build_arg_parser().parse_args(  # noqa: SLF001
            ["--repo", "r", "--model", "m", "--worker-id", "local-2", "--no-cuda-graph"]
        )
        self.assertFalse(args_custom.cuda_graph)
        self.assertEqual(args_custom.worker_id, "local-2")

        import torch

        t = ming_worker._compute_cfm_timesteps(  # noqa: SLF001
            10, device=torch.device("cpu"), dtype=torch.float32, use_epss=True, sway_sampling_coef=-1.0
        )
        self.assertEqual(tuple(t.shape), (11,))
        self.assertAlmostEqual(float(t[0]), 0.0, places=5)
        self.assertAlmostEqual(float(t[-1]), 1.0, places=5)

    def test_cfm_graph_wrapper_falls_back_cleanly_on_cpu_tensors(self):
        import torch

        class DummyModel:
            def forward_with_cfg(self, x, t, c, latent_history, patch_size):
                return torch.cat([x, x * 0.5], dim=0)

        class DummyCFM:
            def __init__(self):
                self.model = DummyModel()
                self.calls = 0

            def sample(self, noise, c, latent_history, sde_noise, **_kwargs):
                self.calls += 1
                return noise + 1.0

        cfm = DummyCFM()
        self.assertTrue(ming_worker._install_cfm_cuda_graph(cfm))  # noqa: SLF001
        out = cfm.sample(
            noise=torch.zeros(1, 1, 64),
            c=torch.zeros(1, 1, 896),
            latent_history=torch.zeros(1, 1, 64),
            sde_noise=torch.zeros(10, 1, 1, 64),
        )
        self.assertEqual(cfm.calls, 1)
        self.assertTrue(torch.allclose(out, torch.ones(1, 1, 64)))

    def test_cuda_graph_retains_t_buf_and_parity_fallback(self):
        import gc
        import torch

        if not torch.cuda.is_available():
            self.skipTest("CUDA unavailable")

        class DummyModel:
            def forward_with_cfg(self, x, t, c, latent_history, patch_size):
                # Deterministic flow depending on t and x
                scale = (t + 0.5).to(x.dtype)
                cond = x * scale + c[:, :1, : x.shape[-1]] * 0.1
                uncond = x * 0.25
                return torch.cat([cond, uncond], dim=0)

        class DummyCFM:
            def __init__(self):
                self.model = DummyModel()

            def sample(
                self,
                noise,
                c,
                latent_history,
                sde_noise,
                cfg_scale=2.0,
                sway_sampling_coef=-1.0,
                use_epss=True,
                patch_size=1,
                sigma=0.25,
                temperature=0.0,
            ):
                t = ming_worker._compute_cfm_timesteps(  # noqa: SLF001
                    sde_noise.shape[0],
                    device=noise.device,
                    dtype=noise.dtype,
                    use_epss=use_epss,
                    sway_sampling_coef=sway_sampling_coef,
                )
                y = noise
                for step in range(sde_noise.shape[0]):
                    dt = t[step + 1] - t[step]
                    pred_cfg = self.model.forward_with_cfg(y, t[step], c, latent_history, patch_size)
                    pred, null_pred = torch.chunk(pred_cfg, 2, dim=0)
                    flow = pred + (pred - null_pred) * cfg_scale
                    y = y + flow * dt
                    y = y + sigma * (temperature ** 0.5) * (dt.abs() ** 0.5) * sde_noise[step]
                return y

        cfm = DummyCFM()
        self.assertTrue(ming_worker._install_cfm_cuda_graph(cfm, warmup_iters=2))  # noqa: SLF001

        noise = torch.randn(1, 1, 64, device="cuda", dtype=torch.bfloat16)
        c = torch.randn(1, 1, 896, device="cuda", dtype=torch.bfloat16)
        hist = torch.randn(1, 1, 64, device="cuda", dtype=torch.bfloat16)
        sde = torch.zeros(10, 1, 1, 64, device="cuda", dtype=torch.bfloat16)

        with torch.inference_mode():
            out1 = cfm.sample(noise=noise, c=c, latent_history=hist, sde_noise=sde)
            # Verify t_buf is retained in entry (7-tuple)
            self.assertEqual(len(cfm._cuda_graph_entries), 1)  # noqa: SLF001
            entry = next(iter(cfm._cuda_graph_entries.values()))  # noqa: SLF001
            self.assertEqual(len(entry), 7)
            self.assertTrue(torch.is_tensor(entry[5]) and entry[5].is_cuda)

            # Force GC and churn CUDA allocator between calls to verify t_buf isn't freed
            gc.collect()
            _ = [torch.empty(1024, device="cuda") for _ in range(16)]
            noise2 = torch.randn_like(noise)
            c2 = torch.randn_like(c)
            out2 = cfm.sample(noise=noise2, c=c2, latent_history=hist, sde_noise=sde)

            # Compare against eager reference
            ref2 = DummyCFM().sample(noise=noise2, c=c2, latent_history=hist, sde_noise=sde)
            self.assertTrue(torch.isfinite(out2).all())
            self.assertLess(float((out2.float() - ref2.float()).abs().max().item()), 1e-2)
            self.assertFalse(torch.allclose(out1, out2))

        # Now verify parity mismatch triggers automatic disable + fallback
        class MismatchedCFM(DummyCFM):
            def sample(self, noise, c, latent_history, sde_noise, **_kwargs):
                return noise + 5.0

        bad_cfm = MismatchedCFM()
        ming_worker._install_cfm_cuda_graph(bad_cfm, warmup_iters=1)  # noqa: SLF001
        with torch.inference_mode():
            fallback_out = bad_cfm.sample(noise=noise, c=c, latent_history=hist, sde_noise=sde)
        self.assertTrue(bad_cfm._cuda_graph_state["disabled"])  # noqa: SLF001
        self.assertEqual(len(bad_cfm._cuda_graph_entries), 0)  # noqa: SLF001
        self.assertTrue(torch.allclose(fallback_out, noise + 5.0))

        # Aggregator parity fallback test
        class MismatchedAgg:
            def __init__(self):
                self.calls = 0

            def forward(self, x, mask=None):
                self.calls += 1
                # Different output on every call -> graph replay differs from ref_out
                return x + float(self.calls) * 2.0

        agg = MismatchedAgg()
        ming_worker._install_aggregator_cuda_graph(agg, patch_size=1, latent_dim=64, warmup_iters=1)  # noqa: SLF001
        x_in = torch.zeros(1, 1, 64, device="cuda", dtype=torch.bfloat16)
        with torch.inference_mode():
            agg_out = agg.forward(x_in)
        self.assertTrue(agg._cuda_graph_state["disabled"])  # noqa: SLF001
        self.assertTrue(torch.allclose(agg_out, torch.full_like(x_in, 2.0)))


class TestLocalRuntimePool(unittest.TestCase):
    def test_warm_workers_reused_across_two_distributed_videos_without_closing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = local_pool.LocalRuntimePool()
            sig = ("repo", "python", "model-0.5b", "cuda:0", True)
            lock = threading.Lock()
            workers_by_id = {}
            start_calls = []
            close_calls = []

            class WarmWorker:
                sample_rate = 44100

                def __init__(self, wid: str):
                    self.worker_id = wid
                    self.log = print
                    self._alive = False

                def is_alive(self) -> bool:
                    return self._alive

                def start(self):
                    if self._alive:
                        return
                    self._alive = True
                    with lock:
                        start_calls.append(self.worker_id)
                    time.sleep(0.01)

                def synthesize_with_retry(self, text, audio, ref_text, output_path, **kwargs):
                    time.sleep(0.03)
                    Path(output_path).write_bytes(b"RIFF")
                    return 1.0

                def close(self):
                    self._alive = False
                    with lock:
                        close_calls.append(self.worker_id)

            def factory(wid: str):
                w = WarmWorker(wid)
                with lock:
                    workers_by_id[wid] = w
                return w

            # Simulate outer batch queue holding the pool busy across two videos
            pool.mark_busy()
            jobs_v1 = [
                scheduler.TTSJob(i, f"视频一第{i}句。", 2.0, f"v1_{i}", root / f"v1_{i}.wav", prefer_remote=False)
                for i in range(6)
            ]
            logs_v1 = []
            sr1, stats1 = timeline._synthesize_distributed(  # noqa: SLF001
                jobs=jobs_v1,
                voice={"task": "IP", "ip": "灵小川", "text": ""},
                reference_text="",
                use_local=True,
                local_provider=None,
                colab_count=0,
                colab_variant="0.5b",
                colab_accelerator="auto",
                colab_shape="standard",
                colab_git_url="https://example.invalid/ming.git",
                colab_startup_timeout=10.0,
                colab_request_timeout=10.0,
                prefer_numeric_remote=False,
                total_groups=6,
                initial_done=0,
                on_job_done=lambda _j: None,
                log=logs_v1.append,
                local_worker_factory=factory,
                local_workers_mode="fixed",
                local_workers_target=2,
                local_dynamic_scale=False,
                local_pool=pool,
                local_pool_signature=sig,
            )
            self.assertEqual(sr1, 44100)
            self.assertEqual(sum(stats1.values()), 6)
            self.assertEqual(sorted(start_calls), ["local-1", "local-2"])
            self.assertEqual(close_calls, [])
            self.assertEqual(pool.warm_count(), 2)

            jobs_v2 = [
                scheduler.TTSJob(i, f"视频二第{i}句。", 2.0, f"v2_{i}", root / f"v2_{i}.wav", prefer_remote=False)
                for i in range(6)
            ]
            logs_v2 = []
            sr2, stats2 = timeline._synthesize_distributed(  # noqa: SLF001
                jobs=jobs_v2,
                voice={"task": "IP", "ip": "灵小川", "text": ""},
                reference_text="",
                use_local=True,
                local_provider=None,
                colab_count=0,
                colab_variant="0.5b",
                colab_accelerator="auto",
                colab_shape="standard",
                colab_git_url="https://example.invalid/ming.git",
                colab_startup_timeout=10.0,
                colab_request_timeout=10.0,
                prefer_numeric_remote=False,
                total_groups=6,
                initial_done=0,
                on_job_done=lambda _j: None,
                log=logs_v2.append,
                local_worker_factory=lambda _wid: (_ for _ in ()).throw(AssertionError("should reuse warm workers")),
                local_workers_mode="fixed",
                local_workers_target=2,
                local_dynamic_scale=False,
                local_pool=pool,
                local_pool_signature=sig,
            )
            self.assertEqual(sr2, 44100)
            self.assertEqual(sum(stats2.values()), 6)
            self.assertEqual(len(start_calls), 2)
            self.assertEqual(close_calls, [])
            self.assertTrue(any("复用 2 个已预热的本地 worker" in msg for msg in logs_v2))

            # Releasing outer queue busy with idle_minutes=0 closes all warm workers
            pool.mark_idle(idle_minutes=0.0)
            self.assertEqual(sorted(close_calls), ["local-1", "local-2"])
            self.assertEqual(pool.warm_count(), 0)

    def test_ensure_vram_headroom_trims_minimum_workers_for_asr(self):
        pool = local_pool.LocalRuntimePool()
        sig = ("repo", "python", "model", "cuda:0", True)
        closed = []

        class StubWorker:
            def __init__(self, wid: str):
                self.wid = wid
                self.alive = True

            def is_alive(self) -> bool:
                return self.alive

            def close(self) -> None:
                self.alive = False
                closed.append(self.wid)

        workers = [StubWorker(f"local-{i}") for i in range(1, 5)]
        self.assertEqual(pool.checkin(sig, workers), 4)

        probes = iter([
            _make_snapshot(vram_free_mb=4200.0),  # < 6500 -> trims local-4
            _make_snapshot(vram_free_mb=8500.0),  # >= 6500 -> stops trimming
        ])
        logs = []
        with mock.patch.object(local_pool.time, "sleep", return_value=None):
            released = pool.ensure_vram_headroom(
                needed_mb=6500.0,
                probe_fn=lambda: next(probes),
                log=logs.append,
            )
        self.assertEqual(released, 1)
        self.assertEqual(closed, ["local-4"])
        self.assertEqual(pool.warm_count(), 3)
        self.assertTrue(any("释放 1 个空闲 worker" in msg for msg in logs))
        pool.release_all()

    def test_ensure_vram_headroom_reclaims_main_process_vram_before_evicting_workers(self):
        from core import vram_utils

        pool = local_pool.LocalRuntimePool()
        sig = ("repo", "python", "model", "cuda:0", True)
        closed = []

        class StubWorker:
            def __init__(self, wid: str):
                self.wid = wid
                self.alive = True

            def is_alive(self) -> bool:
                return self.alive

            def close(self) -> None:
                self.alive = False
                closed.append(self.wid)

        pool.checkin(sig, [StubWorker("local-1"), StubWorker("local-2")])
        reclaim_calls = []

        def fake_reclaim(*, threshold_mb=256.0, log=None, reason=""):
            reclaim_calls.append((threshold_mb, reason))
            return 3200.0

        with mock.patch.object(vram_utils, "detect_and_reclaim_main_process_vram", side_effect=fake_reclaim):
            released = pool.ensure_vram_headroom(
                needed_mb=6500.0,
                probe_fn=lambda: _make_snapshot(vram_free_mb=9000.0),
                log=lambda _m: None,
            )
        self.assertEqual(len(reclaim_calls), 1)
        self.assertEqual(released, 0)
        self.assertEqual(closed, [])
        pool.release_all()

    def test_signature_change_releases_stale_warm_workers(self):
        pool = local_pool.LocalRuntimePool()
        sig1 = ("repo", "python", "model-0.5b", "cuda:0", True)
        sig2 = ("repo", "python", "model-tiny", "cuda:0", True)
        closed = []

        class StubWorker:
            def __init__(self, wid: str):
                self.wid = wid
                self.alive = True

            def is_alive(self) -> bool:
                return self.alive

            def close(self) -> None:
                self.alive = False
                closed.append(self.wid)

        pool.checkin(sig1, [StubWorker("local-1"), StubWorker("local-2")])
        self.assertEqual(pool.warm_count(), 2)
        reused = pool.checkout(sig2)
        self.assertEqual(reused, [])
        self.assertEqual(closed, ["local-1", "local-2"])
        self.assertEqual(pool.warm_count(), 0)

    def test_warm_pool_remembers_measured_vram_and_scales_back_from_3_to_4(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = local_pool.LocalRuntimePool()
            sig = ("repo", "python", "model-0.5b", "cuda:0", True)
            recorded = pool.record_measured_vram(sig, 3200.0)
            self.assertEqual(recorded, 3500.0)
            self.assertEqual(pool.get_measured_vram(sig), 3500.0)

            lock = threading.Lock()
            created = []

            class WarmWorker:
                sample_rate = 44100

                def __init__(self, wid: str, alive: bool = False):
                    self.worker_id = wid
                    self.log = print
                    self._alive = alive

                def is_alive(self) -> bool:
                    return self._alive

                def start(self):
                    self._alive = True
                    time.sleep(0.01)

                def synthesize_with_retry(self, text, audio, ref_text, output_path, **kwargs):
                    time.sleep(0.05)
                    Path(output_path).write_bytes(b"RIFF")
                    return 1.0

                def close(self):
                    self._alive = False

            # Simulate 3 warm workers remaining after ASR trimmed worker #4, leaving 7014 MiB free
            pool.checkin(sig, [WarmWorker(f"local-{i}", alive=True) for i in range(1, 4)])
            self.assertEqual(pool.warm_count(), 3)

            def factory(wid: str):
                with lock:
                    created.append(wid)
                return WarmWorker(wid, alive=False)

            jobs = [
                scheduler.TTSJob(i, f"第{i}句测试文本。", 2.0, f"k{i}", root / f"j{i}.wav", prefer_remote=False)
                for i in range(20)
            ]
            logs = []
            telem = {}
            probe_snap = _make_snapshot(vram_total_mb=20480.0, vram_free_mb=7014.0, temp_c=35.0)
            pool.mark_busy()
            sr, stats = timeline._synthesize_distributed(  # noqa: SLF001
                jobs=jobs,
                voice={"task": "IP", "ip": "灵小川", "text": ""},
                reference_text="",
                use_local=True,
                local_provider=None,
                colab_count=0,
                colab_variant="0.5b",
                colab_accelerator="auto",
                colab_shape="standard",
                colab_git_url="https://example.invalid/ming.git",
                colab_startup_timeout=10.0,
                colab_request_timeout=10.0,
                prefer_numeric_remote=False,
                total_groups=len(jobs),
                initial_done=0,
                on_job_done=lambda _j: None,
                log=logs.append,
                telemetry_out=telem,
                local_worker_factory=factory,
                local_workers_mode="auto",
                local_workers_target=1,
                local_dynamic_scale=True,
                local_max_workers=6,
                resource_probe=lambda: probe_snap,
                autoscale_interval=10.0,
                local_pool=pool,
                local_pool_signature=sig,
            )
            pool.mark_idle(idle_minutes=0.0)
            self.assertEqual(sr, 44100)
            self.assertEqual(sum(stats.values()), 20)
            self.assertEqual(telem["local_workers_peak"], 4)
            self.assertEqual(created, ["local-4"])
            self.assertTrue(any("补齐至 4 个本地并发 worker" in msg for msg in logs))

    def test_release_all_fast_parallel_and_async_mark_idle(self):
        class SlowFakeProvider:
            def __init__(self, pid: str):
                self.pid = pid
                self.closed_args = None
                self.alive = True

            def is_alive(self) -> bool:
                return self.alive

            def close(self, *, timeout: float = 5.0, force: bool = False) -> None:
                time.sleep(0.25)
                self.alive = False
                self.closed_args = (timeout, force)

        pool = local_pool.LocalRuntimePool()
        idle_p = [SlowFakeProvider(f"idle-{i}") for i in range(2)]
        active_p = SlowFakeProvider("active-0")
        pool.checkin(("sig",), idle_p)
        pool.register_active(active_p)
        self.assertTrue(pool.has_providers())

        t0 = time.perf_counter()
        released = pool.release_all(fast=True, include_active=True)
        elapsed = time.perf_counter() - t0
        self.assertEqual(released, 3)
        self.assertLess(elapsed, 0.5)
        self.assertFalse(pool.has_providers())
        for p in [*idle_p, active_p]:
            self.assertEqual(p.closed_args, (1.0, True))

        # async_release=True returns immediately while closing in background
        async_p = [SlowFakeProvider(f"async-{i}") for i in range(2)]
        pool.mark_busy()
        pool.checkin(("sig",), async_p)
        logs = []
        t0 = time.perf_counter()
        pool.mark_idle(idle_minutes=0.0, log=logs.append, async_release=True)
        self.assertLess(time.perf_counter() - t0, 0.15)
        self.assertEqual(pool.idle_remaining_seconds(), 0.0)
        self.assertTrue(any("正在立即释放 2 个热 worker" in line for line in logs), logs)
        deadline = time.perf_counter() + 2.0
        while any(p.alive for p in async_p) and time.perf_counter() < deadline:
            time.sleep(0.02)
        self.assertTrue(all(not p.alive for p in async_p))
        self.assertTrue(any("已释放 2 个本地配音 worker" in line for line in logs), logs)

        # idle_remaining_seconds reflects scheduled idle timer
        warm_p = SlowFakeProvider("warm-0")
        pool.mark_busy()
        pool.checkin(("sig",), [warm_p])
        pool.mark_idle(idle_minutes=5.0, log=lambda _m: None)
        self.assertGreater(pool.idle_remaining_seconds(), 200.0)
        pool.release_all()
        self.assertEqual(pool.idle_remaining_seconds(), 0.0)


class TestCudaFaultRecoveryAndShedding(unittest.TestCase):
    def test_cuda_error_classification_helpers(self):
        self.assertTrue(local_pool.is_cuda_oom_error("CUDA out of memory. Tried to allocate 200 MiB"))
        self.assertFalse(local_pool.is_cuda_fatal_error("CUDA out of memory. Tried to allocate 200 MiB"))
        self.assertTrue(local_pool.is_gpu_error("CUDA out of memory"))

        for msg in (
            "RuntimeError: CUDA error: an illegal memory access was encountered",
            "CUDA error: device-side assert triggered",
            "RuntimeError: CUDA error: unspecified launch failure",
            "CUDNN_STATUS_EXECUTION_FAILED",
            "CUBLAS_STATUS_INTERNAL_ERROR",
        ):
            self.assertTrue(local_pool.is_cuda_fatal_error(msg), msg)
            self.assertFalse(local_pool.is_cuda_oom_error(msg), msg)
            self.assertTrue(local_pool.is_gpu_error(msg), msg)

        self.assertFalse(local_pool.is_gpu_error("ValueError: text/output required"))

    def test_pool_rejects_poisoned_or_unhealthy_providers(self):
        pool = local_pool.LocalRuntimePool()
        sig = ("repo", "python", "model", "cuda:0", True)

        class HealthAwareProvider:
            def __init__(self, wid: str, *, poisoned: bool = False, healthy: bool = True):
                self.wid = wid
                self._poisoned = poisoned
                self._healthy = healthy
                self.alive = True
                self.closed = False

            def is_alive(self) -> bool:
                return self.alive

            def is_healthy(self) -> bool:
                return self.alive and not self._poisoned and self._healthy

            def close(self, *, timeout: float = 5.0, force: bool = False) -> None:
                self.alive = False
                self.closed = True

        healthy_p = HealthAwareProvider("ok")
        poisoned_p = HealthAwareProvider("poisoned", poisoned=True)
        unhealthy_p = HealthAwareProvider("unhealthy", healthy=False)
        kept = pool.checkin(sig, [poisoned_p, healthy_p, unhealthy_p])
        self.assertEqual(kept, 1)
        self.assertTrue(poisoned_p.closed)
        self.assertTrue(unhealthy_p.closed)
        self.assertFalse(healthy_p.closed)

        # Even if an already-parked provider gets poisoned later, checkout drops and closes it
        healthy_p._poisoned = True  # noqa: SLF001
        self.assertEqual(pool.warm_count(), 0)
        self.assertEqual(pool.checkout(sig), [])
        self.assertTrue(healthy_p.closed)

    def test_autoscaler_multi_drop_shedding_and_cooldown_cap_recovery(self):
        scaler = local_pool.LocalAutoscaler(
            per_worker_vram_mb=3600.0,
            min_workers=1,
            max_workers=5,
            scale_up_cooldown_s=10.0,
            scale_down_cooldown_s=10.0,
            critical_down_cooldown_s=5.0,
            oom_cooldown_s=30.0,
            hysteresis=2,
            low_vram_reserve=False,
        )
        # Critical low VRAM with 5 active workers -> sheds multiple workers at once
        crit = _make_snapshot(vram_total_mb=20480.0, vram_free_mb=100.0)
        d_crit = scaler.evaluate(crit, active_workers=5, booting_workers=0, pending_local_jobs=20, now=100.0)
        self.assertEqual(d_crit.action, "scale_down")
        self.assertEqual(d_crit.delta, 1)  # (2048 - 100) / 3600 = 1
        scaler2 = local_pool.LocalAutoscaler(
            per_worker_vram_mb=2000.0,
            min_workers=1,
            max_workers=5,
            critical_down_cooldown_s=0.0,
            low_vram_reserve=False,
        )
        d_crit2 = scaler2.evaluate(crit, active_workers=5, booting_workers=0, pending_local_jobs=20, now=100.0)
        self.assertEqual(d_crit2.action, "scale_down")
        self.assertEqual(d_crit2.delta, 1)
        # Large reserve deficit (say reserve=2048 vs free=-? no, e.g. 1600 per worker with 8192 total -> reserve 1536, or compute_shed_count)
        self.assertEqual(scaler.compute_shed_count(crit, remaining_workers=4, allow_zero=True), 1)
        tight_many = _make_snapshot(vram_total_mb=20480.0, vram_free_mb=200.0)
        scaler_small_cost = local_pool.LocalAutoscaler(per_worker_vram_mb=1500.0, min_workers=1, max_workers=5)
        self.assertEqual(scaler_small_cost.compute_shed_count(tight_many, remaining_workers=3, allow_zero=True), 2)

        # Record GPU fault drops cap to 2, then after oom_cooldown_s with free VRAM it relaxes back up
        self.assertEqual(scaler.record_gpu_fault(active_workers=3, kind="cuda_fatal", now=200.0), 2)
        self.assertEqual(scaler.effective_max_workers, 2)
        clear_snap = _make_snapshot(vram_total_mb=20480.0, vram_free_mb=10000.0, power_draw_w=80.0, power_limit_w=320.0)
        scaler.evaluate(clear_snap, active_workers=2, booting_workers=0, pending_local_jobs=20, now=235.0)
        self.assertEqual(scaler.effective_max_workers, 3)

        # Standby recovery requires hysteresis consecutive healthy snapshots
        ok1, _ = scaler.evaluate_standby_recovery(tight_many)
        self.assertFalse(ok1)
        ok2, _ = scaler.evaluate_standby_recovery(clear_snap)
        self.assertFalse(ok2)
        ok3, reason = scaler.evaluate_standby_recovery(clear_snap)
        self.assertTrue(ok3)
        self.assertIn("恢复本地配音 worker", reason)

    def test_scheduler_requeue_on_infra_error_preserves_attempts_and_bounds_retries(self):
        jobs = [scheduler.TTSJob(0, "测试句子", 2.0, "k0", Path("0.wav"), prefer_remote=False, max_infra_retries=2)]
        sched = scheduler.TTSScheduler(jobs, prefer_numeric_remote=False)
        sched.register_worker("local-1", "local", "READY")
        job = sched.claim_next("local-1", "local")
        self.assertIsNotNone(job)
        self.assertEqual(job.attempts, 1)

        self.assertTrue(sched.requeue_on_infra_error("local-1", 0, "CUDA illegal memory access"))
        self.assertEqual(job.status, "PENDING")
        self.assertEqual(job.attempts, 0)
        self.assertEqual(job.infra_retries, 1)

        sched.register_worker("local-2", "local", "READY")
        job2 = sched.claim_next("local-2", "local")
        self.assertIs(job2, job)
        self.assertTrue(sched.requeue_on_infra_error("local-2", 0, "CUDA OOM"))
        self.assertEqual(job.infra_retries, 2)

        sched.register_worker("local-3", "local", "READY")
        self.assertIsNotNone(sched.claim_next("local-3", "local"))
        self.assertFalse(sched.requeue_on_infra_error("local-3", 0, "CUDA still broken"))
        self.assertEqual(job.status, "FAILED")
        self.assertIsNotNone(sched.fatal_error)

    def test_poisoned_warm_workers_evicted_and_fresh_workers_finish_all_jobs(self):
        """Simulate the exact incident: 3 warm workers fail with illegal memory access, must be destroyed and replaced."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = local_pool.LocalRuntimePool()
            sig = ("repo", "python", "model-0.5b", "cuda:0", True)
            lock = threading.Lock()
            closed = []
            created = []

            class WarmFaultyOrHealthyWorker:
                sample_rate = 44100

                def __init__(self, wid: str, *, poisoned_boot: bool = False):
                    self.worker_id = wid
                    self.log = print
                    self.cuda_graph = True
                    self.defer_cuda_error_recovery = False
                    self._poisoned = False
                    self._crashed = False
                    self._alive = True
                    self._poisoned_boot = poisoned_boot

                def is_alive(self) -> bool:
                    return self._alive

                def is_healthy(self) -> bool:
                    return self._alive and not self._poisoned and not self._crashed

                def start(self):
                    self._alive = True

                def synthesize_with_retry(self, text, audio, ref_text, output_path, **kwargs):
                    if self._poisoned_boot:
                        self._poisoned = True
                        raise timeline.TTSError("RuntimeError: CUDA error: an illegal memory access was encountered")
                    time.sleep(0.02)
                    Path(output_path).write_bytes(b"RIFF-ok")
                    return 1.2

                def close(self, *, timeout: float = 5.0, force: bool = False):
                    self._alive = False
                    with lock:
                        closed.append(self.worker_id)

            warm_poisoned = [WarmFaultyOrHealthyWorker(f"local-{i}", poisoned_boot=True) for i in (14, 18, 19)]
            self.assertEqual(pool.checkin(sig, warm_poisoned), 3)

            def factory(wid: str):
                with lock:
                    created.append(wid)
                return WarmFaultyOrHealthyWorker(wid, poisoned_boot=False)

            jobs = [
                scheduler.TTSJob(i, f"第{i}句字幕文本。", 2.0, f"k{i}", root / f"j{i}.wav", prefer_remote=False)
                for i in range(12)
            ]
            logs = []
            clear_snap = _make_snapshot(vram_total_mb=20480.0, vram_free_mb=12000.0, temp_c=40.0)
            pool.mark_busy()
            with mock.patch.object(timeline, "LocalAutoscaler", side_effect=_fast_scaler):
                sr, stats = timeline._synthesize_distributed(  # noqa: SLF001
                    jobs=jobs,
                    voice={"task": "IP", "ip": "灵小川", "text": ""},
                    reference_text="",
                    use_local=True,
                    local_provider=None,
                    colab_count=0,
                    colab_variant="0.5b",
                    colab_accelerator="auto",
                    colab_shape="standard",
                    colab_git_url="https://example.invalid/ming.git",
                    colab_startup_timeout=10.0,
                    colab_request_timeout=10.0,
                    prefer_numeric_remote=False,
                    total_groups=len(jobs),
                    initial_done=0,
                    on_job_done=lambda _j: None,
                    log=logs.append,
                    local_worker_factory=factory,
                    local_workers_mode="auto",
                    local_workers_target=1,
                    local_dynamic_scale=True,
                    resource_probe=lambda: clear_snap,
                    autoscale_interval=0.05,
                    local_pool=pool,
                    local_pool_signature=sig,
                )

            self.assertEqual(sr, 44100)
            self.assertEqual(sum(stats.values()), 12)
            for j in jobs:
                self.assertEqual(j.output_path.read_bytes(), b"RIFF-ok")
            for wid in ("local-14", "local-18", "local-19"):
                self.assertIn(wid, closed)
                self.assertNotIn(wid, stats)
            self.assertGreaterEqual(len(created), 1)
            self.assertGreaterEqual(pool.warm_count(), 1)
            # Only healthy fresh workers remain in the warm pool
            checked_out = pool.checkout(sig)
            self.assertTrue(all(not w._poisoned_boot and w.is_healthy() for w in checked_out))  # noqa: SLF001
            pool.release_all()

    def test_gpu_pressure_yields_all_local_workers_then_recovers_when_clear(self):
        """External GPU spike triggers fault -> yields to 0 local workers -> recovers & completes when VRAM frees."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lock = threading.Lock()
            pressure_active = {"on": False}
            cleared_event = threading.Event()
            seen_events = []

            class AdaptiveWorker:
                sample_rate = 44100

                def __init__(self, wid: str):
                    self.worker_id = wid
                    self.cuda_graph = True
                    self.defer_cuda_error_recovery = False
                    self._poisoned = False
                    self._crashed = False
                    self.calls = 0

                def start(self):
                    return None

                def synthesize_with_retry(self, text, audio, ref_text, output_path, **kwargs):
                    self.calls += 1
                    if self.worker_id in ("local", "local-1") and self.calls == 2:
                        # Trigger external GPU contention right before failing
                        pressure_active["on"] = True
                        raise timeline.TTSError("CUDA out of memory")
                    if pressure_active["on"] and not cleared_event.is_set():
                        raise timeline.TTSError("CUDA out of memory")
                    time.sleep(0.02)
                    Path(output_path).write_bytes(b"RIFF-recovered")
                    return 1.0

                def close(self, *, timeout: float = 5.0, force: bool = False):
                    with lock:
                        seen_events.append(f"close:{self.worker_id}")

            probe_state = {"standby_probes": 0}

            def fake_probe():
                if pressure_active["on"] and not cleared_event.is_set():
                    probe_state["standby_probes"] += 1
                    if probe_state["standby_probes"] >= 3:
                        pressure_active["on"] = False
                        cleared_event.set()
                        return _make_snapshot(vram_total_mb=20480.0, vram_free_mb=15000.0, temp_c=42.0)
                    return _make_snapshot(vram_total_mb=20480.0, vram_free_mb=400.0, temp_c=60.0)
                return _make_snapshot(vram_total_mb=20480.0, vram_free_mb=15000.0, temp_c=42.0)

            jobs = [
                scheduler.TTSJob(i, f"资源让出与恢复第{i}句。", 2.0, f"k{i}", root / f"j{i}.wav", prefer_remote=False)
                for i in range(6)
            ]
            logs = []
            with mock.patch.object(timeline, "LocalAutoscaler", side_effect=_fast_scaler):
                sr, stats = timeline._synthesize_distributed(  # noqa: SLF001
                    jobs=jobs,
                    voice={"task": "IP", "ip": "灵小川", "text": ""},
                    reference_text="",
                    use_local=True,
                    local_provider=None,
                    colab_count=0,
                    colab_variant="0.5b",
                    colab_accelerator="auto",
                    colab_shape="standard",
                    colab_git_url="https://example.invalid/ming.git",
                    colab_startup_timeout=10.0,
                    colab_request_timeout=10.0,
                    prefer_numeric_remote=False,
                    total_groups=len(jobs),
                    initial_done=0,
                    on_job_done=lambda _j: None,
                    log=logs.append,
                    local_worker_factory=lambda wid: AdaptiveWorker(wid),
                    local_workers_mode="fixed",
                    local_workers_target=1,
                    local_dynamic_scale=False,
                    resource_probe=fake_probe,
                    autoscale_interval=0.05,
                )

            self.assertEqual(sr, 44100)
            self.assertEqual(sum(stats.values()), 6)
            self.assertTrue(cleared_event.is_set())
            self.assertTrue(any("主动让出全部本地 worker" in m for m in logs), logs)
            self.assertTrue(any("恢复本地配音 worker" in m for m in logs), logs)

    def test_hybrid_mode_local_yields_to_colab_and_recovers_when_vram_frees(self):
        """In hybrid mode, local failure yields GPU while Colab continues, then local resumes when VRAM clears."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            colab_started = threading.Event()
            vram_freed = threading.Event()
            local_created = []

            class HybridLocalWorker:
                sample_rate = 44100

                def __init__(self, wid: str):
                    self.worker_id = wid
                    self.cuda_graph = True
                    self.defer_cuda_error_recovery = False
                    self._poisoned = False

                def start(self):
                    return None

                def synthesize_with_retry(self, text, audio, ref_text, output_path, **kwargs):
                    if self.worker_id in ("local", "local-1"):
                        colab_started.wait(timeout=2.0)
                        raise timeline.TTSError("RuntimeError: CUDA error: an illegal memory access was encountered")
                    time.sleep(0.02)
                    Path(output_path).write_bytes(b"RIFF-local")
                    return 1.0

                def close(self, *, timeout: float = 5.0, force: bool = False):
                    return None

            class FakeColabSlot:
                slot_id = "colab-1"
                sample_rate = 44100
                status = "ready"

                def __init__(self):
                    self.count = 0

                def synthesize(self, text, voice, output_path, cancel_check=None):
                    colab_started.set()
                    time.sleep(0.04)
                    self.count += 1
                    Path(output_path).write_bytes(b"RIFF-colab")
                    if self.count >= 2:
                        vram_freed.set()
                    return 1.0

            class FakePool:
                def mark_busy(self):
                    return None

                def mark_idle(self, log=print):
                    return None

                def acquire_workers(self, **kwargs):
                    on_ready = kwargs.get("on_worker_ready")
                    slot = FakeColabSlot()
                    if on_ready is not None:
                        on_ready(slot)
                    return [slot]

            def fake_probe():
                if not vram_freed.is_set():
                    return _make_snapshot(vram_total_mb=20480.0, vram_free_mb=300.0, temp_c=50.0)
                return _make_snapshot(vram_total_mb=20480.0, vram_free_mb=14000.0, temp_c=40.0)

            jobs = [
                scheduler.TTSJob(i, f"混合恢复第{i}句。", 2.0, f"k{i}", root / f"h{i}.wav", prefer_remote=(i == 0))
                for i in range(6)
            ]
            logs = []
            with (
                mock.patch.object(colab_pool, "get_colab_pool", return_value=FakePool()),
                mock.patch.object(timeline, "LocalAutoscaler", side_effect=_fast_scaler),
            ):
                sr, stats = timeline._synthesize_distributed(  # noqa: SLF001
                    jobs=jobs,
                    voice={"task": "IP", "ip": "灵小川", "text": ""},
                    reference_text="",
                    use_local=True,
                    local_provider=None,
                    colab_count=1,
                    colab_variant="0.5b",
                    colab_accelerator="auto",
                    colab_shape="standard",
                    colab_git_url="https://example.invalid/ming.git",
                    colab_startup_timeout=10.0,
                    colab_request_timeout=10.0,
                    prefer_numeric_remote=True,
                    total_groups=len(jobs),
                    initial_done=0,
                    on_job_done=lambda _j: None,
                    log=logs.append,
                    local_worker_factory=lambda wid: (local_created.append(wid) or HybridLocalWorker(wid)),
                    local_workers_mode="fixed",
                    local_workers_target=1,
                    local_dynamic_scale=False,
                    resource_probe=fake_probe,
                    autoscale_interval=0.05,
                )

            self.assertEqual(sr, 44100)
            self.assertEqual(sum(stats.values()), 6)
            self.assertGreaterEqual(stats.get("colab-1", 0), 2)
            self.assertGreaterEqual(len(local_created), 2)
            self.assertTrue(any("当前由 Colab 继续合成" in m for m in logs), logs)

    def test_persistent_clean_gpu_fault_disables_cuda_graph_then_aborts_cleanly(self):
        """When VRAM is free but CUDA keeps failing, downgrade CUDA Graph after 2 failures and abort cleanly at limit."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cg_history = []

            class AlwaysFatalWorker:
                sample_rate = 44100

                def __init__(self, wid: str):
                    self.worker_id = wid
                    self.cuda_graph = True
                    self.defer_cuda_error_recovery = False
                    self._poisoned = False

                def start(self):
                    cg_history.append(self.cuda_graph)

                def synthesize_with_retry(self, text, audio, ref_text, output_path, **kwargs):
                    raise timeline.TTSError("RuntimeError: CUDA error: an illegal memory access was encountered")

                def close(self, *, timeout: float = 5.0, force: bool = False):
                    return None

            jobs = [
                scheduler.TTSJob(0, "持续故障测试。", 2.0, "k0", root / "f0.wav", prefer_remote=False)
            ]
            logs = []
            clear_snap = _make_snapshot(vram_total_mb=20480.0, vram_free_mb=15000.0, temp_c=40.0)
            with mock.patch.object(timeline, "LocalAutoscaler", side_effect=_fast_scaler):
                with self.assertRaises(RuntimeError) as ctx:
                    timeline._synthesize_distributed(  # noqa: SLF001
                        jobs=jobs,
                        voice={"task": "IP", "ip": "灵小川", "text": ""},
                        reference_text="",
                        use_local=True,
                        local_provider=None,
                        colab_count=0,
                        colab_variant="0.5b",
                        colab_accelerator="auto",
                        colab_shape="standard",
                        colab_git_url="https://example.invalid/ming.git",
                        colab_startup_timeout=10.0,
                        colab_request_timeout=10.0,
                        prefer_numeric_remote=False,
                        total_groups=1,
                        initial_done=0,
                        on_job_done=lambda _j: None,
                        log=logs.append,
                        local_worker_factory=lambda wid: AlwaysFatalWorker(wid),
                        local_workers_mode="fixed",
                        local_workers_target=1,
                        local_dynamic_scale=False,
                        resource_probe=lambda: clear_snap,
                        autoscale_interval=0.05,
                        max_clean_gpu_recovery_attempts=3,
                    )

            self.assertIn("本地 GPU 连续异常且无法恢复", str(ctx.exception))
            self.assertEqual(cg_history, [True, True, False, False])
            self.assertTrue(any("临时关闭 CUDA Graph" in m for m in logs), logs)


if __name__ == "__main__":
    unittest.main()
