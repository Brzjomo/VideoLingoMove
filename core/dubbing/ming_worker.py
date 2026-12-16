"""Ming-3.0-tts worker.

Runs in the Ming Python environment (not the app environment) and keeps the
model loaded between jobs. Protocol: one JSON object per stdin line, one JSON
response per stdout line.

Input:
  {"id": "1", "text": "...", "reference_wav": "...", "reference_text": "...",
   "output": "...", "language": "Chinese"}

Output:
  {"id": "1", "duration": 2.34, "output": "..."}
  {"id": "1", "error": "..."}
"""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import random
import re
import sys
import traceback
from pathlib import Path
from typing import Any, Dict, Optional, Tuple


_EPSS_PREDEFINED = {
    5: [0, 2, 4, 8, 16, 32],
    6: [0, 2, 4, 6, 8, 16, 32],
    7: [0, 2, 4, 6, 8, 16, 24, 32],
    10: [0, 2, 4, 6, 8, 12, 16, 20, 24, 28, 32],
    12: [0, 2, 4, 6, 8, 10, 12, 14, 16, 20, 24, 28, 32],
    16: [0, 1, 2, 3, 4, 5, 6, 7, 8, 10, 12, 14, 16, 20, 24, 28, 32],
}


_OOM_MARKERS = (
    "out of memory",
    "cudaerrormemoryallocation",
    "cublas_status_alloc_failed",
)

_FATAL_CUDA_MARKERS = (
    "illegal memory access",
    "device-side assert",
    "unspecified launch failure",
    "an illegal instruction was encountered",
    "misaligned address",
    "hardware stack error",
    "launch timeout",
    "ecc uncorrectable",
    "cuda error:",
    "cudaerrorillegaladdress",
    "cudaerrordeviceassert",
    "cudaerrorlaunchfailure",
    "cudaerrorillegalinstruction",
    "cudaerrorlaunchtimeout",
    "cudaerrorunknown",
    "cudnn_status_internal_error",
    "cudnn_status_execution_failed",
    "cublas_status_execution_failed",
    "cublas_status_internal_error",
    "driver shutting down",
)


def _is_cuda_oom_error(message: str) -> bool:
    lower = str(message or "").lower()
    return any(marker in lower for marker in _OOM_MARKERS)


def _is_fatal_cuda_error(message: str) -> bool:
    lower = str(message or "").lower()
    if _is_cuda_oom_error(lower):
        return False
    return any(marker in lower for marker in _FATAL_CUDA_MARKERS)


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--device", default="cuda:0")
    parser.add_argument("--worker-id", default="local")
    parser.add_argument("--no-cuda-graph", dest="cuda_graph", action="store_false", default=True)
    return parser


def _compute_cfm_timesteps(
    steps: int,
    *,
    device: Any,
    dtype: Any,
    use_epss: bool = True,
    sway_sampling_coef: Optional[float] = -1.0,
):
    """Precompute CFM integration timesteps on target device without H2D inside graph capture."""
    import torch

    if use_epss and int(steps) in _EPSS_PREDEFINED:
        t = (1.0 / 32.0) * torch.tensor(_EPSS_PREDEFINED[int(steps)], device=device, dtype=dtype)
    else:
        t = torch.linspace(0, 1, int(steps) + 1, device=device, dtype=dtype)
    if sway_sampling_coef is not None:
        pi_half = float(getattr(torch, "pi", math.pi)) / 2.0
        t = t + sway_sampling_coef * (torch.cos(pi_half * t) - 1.0 + t)
    return t


def _autocast_cuda_dtype(torch_mod: Any) -> Any:
    if hasattr(torch_mod, "get_autocast_dtype"):
        try:
            return torch_mod.get_autocast_dtype("cuda")
        except Exception:
            pass
    if hasattr(torch_mod, "get_autocast_gpu_dtype"):
        try:
            return torch_mod.get_autocast_gpu_dtype()
        except Exception:
            pass
    return torch_mod.bfloat16


def _install_cfm_cuda_graph(cfm: Any, *, max_graphs: int = 4, warmup_iters: int = 3) -> bool:
    """Wrap ``cfm.sample`` with lazy CUDA Graph capture + transparent fallback."""
    import torch

    if not (hasattr(cfm, "sample") and hasattr(cfm, "model") and hasattr(cfm.model, "forward_with_cfg")):
        return False

    orig_sample = cfm.sample
    graphs: Dict[Tuple[Any, ...], Tuple[Any, Any, Any, Any, Any, Any, Any]] = {}
    state = {"disabled": False, "warned": False}
    cfm._cuda_graph_entries = graphs
    cfm._cuda_graph_state = state

    def sample_with_graph(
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
        if state["disabled"] or not (
            torch.is_tensor(noise)
            and noise.is_cuda
            and torch.is_tensor(c)
            and c.is_cuda
            and torch.is_tensor(latent_history)
            and latent_history.is_cuda
            and torch.is_tensor(sde_noise)
            and sde_noise.is_cuda
        ):
            return orig_sample(
                noise=noise,
                c=c,
                latent_history=latent_history,
                sde_noise=sde_noise,
                cfg_scale=cfg_scale,
                sway_sampling_coef=sway_sampling_coef,
                use_epss=use_epss,
                patch_size=patch_size,
                sigma=sigma,
                temperature=temperature,
            )

        autocast_on = bool(torch.is_autocast_enabled())
        autocast_dtype = _autocast_cuda_dtype(torch) if autocast_on else None
        key = (
            tuple(noise.shape),
            tuple(c.shape),
            tuple(latent_history.shape),
            tuple(sde_noise.shape),
            noise.dtype,
            c.dtype,
            latent_history.dtype,
            sde_noise.dtype,
            float(cfg_scale),
            None if sway_sampling_coef is None else float(sway_sampling_coef),
            bool(use_epss),
            int(patch_size),
            float(sigma),
            float(temperature),
            autocast_on,
            autocast_dtype,
        )

        entry = graphs.get(key)
        if entry is None:
            if len(graphs) >= max_graphs:
                return orig_sample(
                    noise=noise,
                    c=c,
                    latent_history=latent_history,
                    sde_noise=sde_noise,
                    cfg_scale=cfg_scale,
                    sway_sampling_coef=sway_sampling_coef,
                    use_epss=use_epss,
                    patch_size=patch_size,
                    sigma=sigma,
                    temperature=temperature,
                )
            try:
                ref_out = orig_sample(
                    noise=noise,
                    c=c,
                    latent_history=latent_history,
                    sde_noise=sde_noise,
                    cfg_scale=cfg_scale,
                    sway_sampling_coef=sway_sampling_coef,
                    use_epss=use_epss,
                    patch_size=patch_size,
                    sigma=sigma,
                    temperature=temperature,
                )
                steps = int(sde_noise.shape[0])
                buf_noise = noise.detach().clone()
                buf_c = c.detach().clone()
                buf_hist = latent_history.detach().clone()
                buf_sde = sde_noise.detach().clone()
                t_buf = _compute_cfm_timesteps(
                    steps,
                    device=noise.device,
                    dtype=noise.dtype,
                    use_epss=bool(use_epss),
                    sway_sampling_coef=sway_sampling_coef,
                )
                cfg_val = float(cfg_scale)
                patch_val = int(patch_size)
                sde_scale = float(sigma) * (float(temperature) ** 0.5)

                def _run_steps():
                    y = buf_noise
                    for step in range(steps):
                        dt = t_buf[step + 1] - t_buf[step]
                        pred_cfg = cfm.model.forward_with_cfg(
                            x=y,
                            t=t_buf[step],
                            c=buf_c,
                            latent_history=buf_hist,
                            patch_size=patch_val,
                        )
                        pred, null_pred = torch.chunk(pred_cfg, 2, dim=0)
                        flow = pred + (pred - null_pred) * cfg_val
                        y = y + flow * dt
                        y = y + sde_scale * (dt.abs() ** 0.5) * buf_sde[step]
                    return y

                torch.cuda.synchronize(noise.device)
                caller_stream = torch.cuda.current_stream(device=noise.device)
                side_stream = torch.cuda.Stream(device=noise.device)
                side_stream.wait_stream(caller_stream)
                no_grad_ctx = (
                    contextlib.nullcontext()
                    if torch.is_inference_mode_enabled()
                    else torch.no_grad()
                )
                autocast_ctx = (
                    torch.autocast(device_type="cuda", dtype=autocast_dtype)
                    if autocast_on
                    else contextlib.nullcontext()
                )
                with no_grad_ctx, autocast_ctx:
                    with torch.cuda.stream(side_stream):
                        for _ in range(max(1, int(warmup_iters))):
                            _ = _run_steps()
                    caller_stream.wait_stream(side_stream)

                    graph = torch.cuda.CUDAGraph()
                    with torch.cuda.graph(graph, stream=side_stream):
                        buf_out = _run_steps()
                    caller_stream.wait_stream(side_stream)

                buf_noise.copy_(noise)
                buf_c.copy_(c)
                buf_hist.copy_(latent_history)
                buf_sde.copy_(sde_noise)
                graph.replay()
                torch.cuda.synchronize(noise.device)

                is_finite = bool(torch.isfinite(buf_out).all().item())
                max_diff = float((buf_out.float() - ref_out.float()).abs().max().item()) if is_finite else float("inf")
                if (not is_finite) or max_diff > 5e-2:
                    raise RuntimeError(f"parity mismatch (finite={is_finite}, max_diff={max_diff:.4g})")

                entry = (graph, buf_noise, buf_c, buf_hist, buf_sde, t_buf, buf_out)
                graphs[key] = entry
                return buf_out.clone()
            except Exception as error:  # noqa: BLE001
                state["disabled"] = True
                graphs.clear()
                if not state["warned"]:
                    state["warned"] = True
                    print(
                        f"[ming_worker] CFM CUDA Graph capture disabled ({type(error).__name__}: {error})",
                        file=sys.stderr,
                        flush=True,
                    )
                if "ref_out" in locals():
                    return ref_out
                return orig_sample(
                    noise=noise,
                    c=c,
                    latent_history=latent_history,
                    sde_noise=sde_noise,
                    cfg_scale=cfg_scale,
                    sway_sampling_coef=sway_sampling_coef,
                    use_epss=use_epss,
                    patch_size=patch_size,
                    sigma=sigma,
                    temperature=temperature,
                )

        graph, buf_noise, buf_c, buf_hist, buf_sde, _t_buf, buf_out = entry
        buf_noise.copy_(noise)
        buf_c.copy_(c)
        buf_hist.copy_(latent_history)
        buf_sde.copy_(sde_noise)
        graph.replay()
        return buf_out.clone()

    cfm.sample = sample_with_graph
    return True


def _install_aggregator_cuda_graph(
    aggregator: Any,
    *,
    patch_size: int,
    latent_dim: int,
    warmup_iters: int = 3,
) -> bool:
    """Wrap static AR-step ``Aggregator.forward`` calls with CUDA Graph capture."""
    import torch

    if not hasattr(aggregator, "forward"):
        return False

    orig_forward = aggregator.forward
    static_shape = (1, int(patch_size), int(latent_dim))
    graphs: Dict[Tuple[Any, ...], Tuple[Any, Any, Any]] = {}
    state = {"disabled": False, "warned": False}
    aggregator._cuda_graph_entries = graphs
    aggregator._cuda_graph_state = state

    def forward_with_graph(x, mask=None):
        if (
            state["disabled"]
            or mask is not None
            or not (torch.is_tensor(x) and x.is_cuda and tuple(x.shape) == static_shape)
        ):
            return orig_forward(x, mask=mask)

        autocast_on = bool(torch.is_autocast_enabled())
        autocast_dtype = _autocast_cuda_dtype(torch) if autocast_on else None
        key = (x.dtype, autocast_on, autocast_dtype)
        entry = graphs.get(key)
        if entry is None:
            try:
                ref_out = orig_forward(x, mask=None)
                buf_x = x.detach().clone()
                torch.cuda.synchronize(x.device)
                caller_stream = torch.cuda.current_stream(device=x.device)
                side_stream = torch.cuda.Stream(device=x.device)
                side_stream.wait_stream(caller_stream)
                no_grad_ctx = (
                    contextlib.nullcontext()
                    if torch.is_inference_mode_enabled()
                    else torch.no_grad()
                )
                autocast_ctx = (
                    torch.autocast(device_type="cuda", dtype=autocast_dtype)
                    if autocast_on
                    else contextlib.nullcontext()
                )
                with no_grad_ctx, autocast_ctx:
                    with torch.cuda.stream(side_stream):
                        for _ in range(max(1, int(warmup_iters))):
                            _ = orig_forward(buf_x, mask=None)
                    caller_stream.wait_stream(side_stream)

                    graph = torch.cuda.CUDAGraph()
                    with torch.cuda.graph(graph, stream=side_stream):
                        buf_out = orig_forward(buf_x, mask=None)
                    caller_stream.wait_stream(side_stream)

                buf_x.copy_(x)
                graph.replay()
                torch.cuda.synchronize(x.device)

                is_finite = bool(torch.isfinite(buf_out).all().item())
                max_diff = float((buf_out.float() - ref_out.float()).abs().max().item()) if is_finite else float("inf")
                if (not is_finite) or max_diff > 5e-2:
                    raise RuntimeError(f"parity mismatch (finite={is_finite}, max_diff={max_diff:.4g})")

                entry = (graph, buf_x, buf_out)
                graphs[key] = entry
                return buf_out.clone()
            except Exception as error:  # noqa: BLE001
                state["disabled"] = True
                graphs.clear()
                if not state["warned"]:
                    state["warned"] = True
                    print(
                        f"[ming_worker] Aggregator CUDA Graph capture disabled ({type(error).__name__}: {error})",
                        file=sys.stderr,
                        flush=True,
                    )
                if "ref_out" in locals():
                    return ref_out
                return orig_forward(x, mask=mask)

        graph, buf_x, buf_out = entry
        buf_x.copy_(x)
        graph.replay()
        return buf_out.clone()

    aggregator.forward = forward_with_graph
    return True


def _enable_cuda_graphs(model: Any, *, is_tiny: bool, device: str) -> bool:
    """Enable CUDA Graph wrappers on Ming-3.0-tts-0.5b when running on CUDA."""
    import torch

    if is_tiny or not str(device).lower().startswith("cuda") or not torch.cuda.is_available():
        return False
    inner = getattr(model, "model", None)
    if inner is None:
        return False
    flowloss = getattr(inner, "flowloss", None)
    cfm = getattr(flowloss, "cfm", None) if flowloss is not None else None
    if cfm is None:
        return False
    cfm_ok = _install_cfm_cuda_graph(cfm)
    agg = getattr(inner, "linear_proj_audio", None)
    if cfm_ok and agg is not None:
        patch_size = int(getattr(inner, "patch_size", getattr(model, "patch_size", 1)) or 1)
        latent_dim = int(getattr(inner, "latent_dim", 64) or 64)
        _install_aggregator_cuda_graph(agg, patch_size=patch_size, latent_dim=latent_dim)
    return cfm_ok


def main() -> int:
    args = _build_arg_parser().parse_args()

    os.environ.setdefault("TQDM_DISABLE", "1")
    sys.path.insert(0, args.repo)

    try:
        from loguru import logger as _loguru_logger

        _loguru_logger.remove()
        _loguru_logger.add(sys.stderr, level="WARNING")
    except Exception:
        pass

    import numpy as np
    import soundfile as sf
    import torch

    if torch.cuda.is_available():
        torch.backends.cuda.matmul.allow_tf32 = True
        torch.backends.cudnn.allow_tf32 = True
        if hasattr(torch, "set_float32_matmul_precision"):
            torch.set_float32_matmul_precision("high")

    model_path = Path(args.model)
    is_tiny = ("tiny" in model_path.name.lower()
               or (model_path / "model.safetensors.index.json").is_file())
    if is_tiny:
        from ming_tiny import MingTinyTTS

        model = MingTinyTTS.from_pretrained(args.model, device=args.device)
    else:
        from ming_tts import MingTTS

        model = MingTTS(args.model, device=args.device, text_normalization=False)

    cg_enabled = False
    if args.cuda_graph:
        try:
            cg_enabled = _enable_cuda_graphs(model, is_tiny=is_tiny, device=args.device)
        except Exception as error:  # noqa: BLE001
            print(
                f"[ming_worker] CUDA Graph setup skipped ({type(error).__name__}: {error})",
                file=sys.stderr,
                flush=True,
            )

    print(
        json.dumps(
            {
                "ready": True,
                "sample_rate": model.sample_rate,
                "cuda_graph": bool(cg_enabled),
                "pid": os.getpid(),
                "worker_id": args.worker_id,
            }
        ),
        flush=True,
    )

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            job = json.loads(line)
            if job.get("action") == "quit":
                break
            text = str(job.get("text", "")).strip()
            reference_wav = str(job.get("reference_wav", "") or "")
            reference_text = str(job.get("reference_text", "")).strip()
            output = str(job.get("output", ""))
            if not text or not output:
                raise ValueError("text/output required")
            language = str(job.get("language", "Chinese"))
            task = str(job.get("task", "TTS")).upper()
            # 与 Studio 的参数对齐：固定种子；IP 用内置音色；克隆 TTS 使用参考音频。
            random.seed(1895); np.random.seed(1895)
            torch.manual_seed(1895)
            if torch.cuda.is_available():
                torch.cuda.manual_seed_all(1895)
            Path(output).parent.mkdir(parents=True, exist_ok=True)
            if is_tiny:
                if task == "IP":
                    ip = str(job.get("ip", "")).strip()
                    if not ip:
                        raise ValueError("IP task requires ip")
                    res = model.generate(
                        task="ip",
                        text=text,
                        ip=ip,
                        output_path=output,
                        seed=1895,
                    )
                else:
                    if not reference_wav:
                        raise ValueError("TTS task requires reference_wav")
                    res = model.generate(
                        task="seed",
                        text=text,
                        target_language=language,
                        prompt_wav=reference_wav,
                        prompt_text=reference_text,
                        output_path=output,
                        seed=1895,
                    )
                duration = float(res.waveform.shape[-1]) / float(model.sample_rate)
            else:
                if task == "IP":
                    ip = str(job.get("ip", "")).strip()
                    if not ip:
                        raise ValueError("IP task requires ip")
                    wav = model.synthesize(
                        task="IP", text=text, controls={"ip": ip},
                        use_zero_spk_emb=True, max_length=24,
                    )
                else:
                    if not reference_wav:
                        raise ValueError("TTS task requires reference_wav")
                    wav = model.synthesize(
                        task="TTS",
                        text=text,
                        language_id=language,
                        prompt_wav_path=reference_wav,
                        prompt_text=reference_text,
                        use_spk_emb=True, max_length=24,
                    )
                array = wav.squeeze(0).cpu().numpy().astype(np.float32)
                sf.write(output, array, model.sample_rate)
                duration = float(array.shape[-1]) / float(model.sample_rate)
            print(json.dumps({"id": job.get("id"), "duration": duration,
                              "output": output, "sample_rate": model.sample_rate}),
                  flush=True)
        except Exception as error:  # noqa: BLE001
            out_path = str((locals().get("job") or {}).get("output", "") or "")
            if out_path:
                try:
                    Path(out_path).unlink(missing_ok=True)
                except OSError:
                    pass
            err_text = f"{type(error).__name__}: {error}"
            fatal_cuda = _is_fatal_cuda_error(err_text)
            cuda_oom = _is_cuda_oom_error(err_text)
            traceback.print_exc(file=sys.stderr)
            print(
                json.dumps(
                    {
                        "id": (locals().get("job") or {}).get("id"),
                        "error": err_text,
                        "fatal_cuda": fatal_cuda,
                        "cuda_oom": cuda_oom,
                    }
                ),
                flush=True,
            )
            if fatal_cuda:
                print(
                    "[ming_worker] 检测到不可恢复的 CUDA 上下文错误，主动退出进程以释放显存",
                    file=sys.stderr,
                    flush=True,
                )
                return 2
            if cuda_oom:
                try:
                    if torch.cuda.is_available():
                        torch.cuda.empty_cache()
                except Exception:  # noqa: BLE001
                    pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
