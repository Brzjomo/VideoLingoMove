"""Remote Colab Ming-3.0-tts runtime deployment, voice sync, and synthesis worker."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import re
import shutil
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .colab_api import (
    ColabApiError,
    ColabClient,
    ColabRuntime,
    ColabSessionLostError,
    ColabTooManyAssignmentsError,
    ColabWsDisconnectedError,
)
from .ming import TTSError

REMOTE_WORKDIR = "videolingo_colab"
REMOTE_RUNTIME_REL = f"{REMOTE_WORKDIR}/ming_colab_runtime.py"
MARKER_PREFIX = "__MING_COLAB_JSON__:"

#: Uploaded & executed inside Colab Jupyter kernel. Kept self-contained so no
#: external files or Windows dependencies are needed on the Linux VM.
COLAB_MING_RUNTIME_PY = r'''
import contextlib
import importlib
import importlib.metadata
import importlib.util
import json
import os
import random
import shutil
import subprocess
import sys
import time
from pathlib import Path

MARKER = "__MING_COLAB_JSON__:"

def _find_work_base() -> Path:
    candidates = [
        Path.cwd() / "videolingo_colab",
        Path("/content/videolingo_colab"),
        Path("/videolingo_colab"),
    ]
    for cand in candidates:
        if (cand / "ming_colab_runtime.py").is_file():
            return cand
    base = Path("/content/videolingo_colab") if Path("/content").is_dir() else (Path.cwd() / "videolingo_colab")
    base.mkdir(parents=True, exist_ok=True)
    return base

_WORK_BASE = _find_work_base()
_REPO_DIR = Path("/content/Ming-3.0-tts") if Path("/content").is_dir() else (_WORK_BASE / "Ming-3.0-tts")
_MODELS_DIR = Path("/content/ming_models") if Path("/content").is_dir() else (_WORK_BASE / "models")
_VOICES_DIR = _WORK_BASE / "voices"
_OUT_DIR = _WORK_BASE / "out"
_VOICES_DIR.mkdir(parents=True, exist_ok=True)
_OUT_DIR.mkdir(parents=True, exist_ok=True)

_EXISTING_STATE = globals().get("_STATE")
if isinstance(_EXISTING_STATE, dict):
    _STATE = _EXISTING_STATE
    _STATE.setdefault("bootstrapped_variant", None)
    _STATE.setdefault("loaded_variant", None)
    _STATE.setdefault("model", None)
    _STATE.setdefault("sample_rate", 44100)
    _STATE.setdefault("fst_normalization", False)
else:
    _STATE = {
        "bootstrapped_variant": None,
        "loaded_variant": None,
        "model": None,
        "sample_rate": 44100,
        "fst_normalization": False,
    }

def _emit(payload: dict) -> None:
    print(MARKER + json.dumps(payload, ensure_ascii=False), flush=True)

def _run(cmd, cwd=None, check=True):
    print(f"[colab-ming] $ {' '.join(cmd)}", flush=True)
    proc = subprocess.run(cmd, cwd=cwd, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if proc.stdout:
        for line in proc.stdout.splitlines()[-25:]:
            print(line, flush=True)
    if check and proc.returncode != 0:
        raise RuntimeError(f"Command failed ({proc.returncode}): {' '.join(cmd)}")
    return proc

def _ensure_pynini() -> bool:
    if importlib.util.find_spec("pynini") is not None:
        return True
    # Try pip first (many Linux Python 3.10/3.11/3.12 environments have pynini wheels;
    # on Python 3.13 fall back to unpinned pynini or conda if 2.1.6 wheel is absent).
    for pkg in ("pynini==2.1.6", "pynini"):
        res = subprocess.run(
            [sys.executable, "-m", "pip", "install", "-q", pkg],
            text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        importlib.invalidate_caches()
        if res.returncode == 0 and importlib.util.find_spec("pynini") is not None:
            return True
    if shutil.which("conda"):
        subprocess.run(
            ["conda", "install", "-y", "-c", "conda-forge", "pynini==2.1.6"],
            text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        importlib.invalidate_caches()
    return importlib.util.find_spec("pynini") is not None

def _pkg_version(dist_name: str) -> str:
    try:
        return str(importlib.metadata.version(dist_name) or "")
    except Exception:
        return ""

def _purge_modules(prefixes: tuple) -> None:
    for mod_name in list(sys.modules):
        if any(mod_name == p or mod_name.startswith(p + ".") for p in prefixes):
            sys.modules.pop(mod_name, None)
    importlib.invalidate_caches()

def _no_bcomplex32(force: bool = False):
    """Avoid PyTorch 2.10+ experimental bcomplex32 (missing CUDA mul_cuda kernel)."""
    import torch

    bcomplex32_dtype = getattr(torch, "bcomplex32", None)
    if bcomplex32_dtype is None and not force:
        return contextlib.nullcontext()

    def _promote_complex_args(obj):
        if isinstance(obj, torch.Tensor):
            if bcomplex32_dtype is not None and obj.dtype is bcomplex32_dtype:
                return obj.to(torch.complex64)
            if obj.dtype is torch.bfloat16:
                return obj.float()
            return obj
        if isinstance(obj, list):
            return [_promote_complex_args(x) for x in obj]
        if isinstance(obj, tuple):
            return tuple(_promote_complex_args(x) for x in obj)
        if isinstance(obj, dict):
            return {k: _promote_complex_args(v) for k, v in obj.items()}
        return obj

    def _wrap_complex_fn(orig):
        def _fn(*args, **kwargs):
            return orig(*_promote_complex_args(args), **_promote_complex_args(kwargs))
        return _fn

    def _wrap_tensor_binop(orig):
        def _fn(self, other, *args, **kwargs):
            if type(other) is complex:
                if self.dtype is torch.bfloat16:
                    return orig(self.float(), other, *args, **kwargs)
                if bcomplex32_dtype is not None and self.dtype is bcomplex32_dtype:
                    return orig(self.to(torch.complex64), other, *args, **kwargs)
            elif bcomplex32_dtype is not None:
                self_bc = self.dtype is bcomplex32_dtype
                other_bc = isinstance(other, torch.Tensor) and other.dtype is bcomplex32_dtype
                if self_bc or other_bc:
                    s = self.to(torch.complex64) if self_bc else (self.float() if self.dtype is torch.bfloat16 else self)
                    o = other.to(torch.complex64) if other_bc else (
                        other.float() if isinstance(other, torch.Tensor) and other.dtype is torch.bfloat16 else other
                    )
                    return orig(s, o, *args, **kwargs)
            return orig(self, other, *args, **kwargs)
        return _fn

    def _wrap_torch_binop(orig):
        def _fn(a, b, *args, **kwargs):
            a_cx = type(a) is complex or (isinstance(a, torch.Tensor) and a.is_complex())
            b_cx = type(b) is complex or (isinstance(b, torch.Tensor) and b.is_complex())
            if a_cx or b_cx:
                if isinstance(a, torch.Tensor):
                    if bcomplex32_dtype is not None and a.dtype is bcomplex32_dtype:
                        a = a.to(torch.complex64)
                    elif a.dtype is torch.bfloat16:
                        a = a.float()
                if isinstance(b, torch.Tensor):
                    if bcomplex32_dtype is not None and b.dtype is bcomplex32_dtype:
                        b = b.to(torch.complex64)
                    elif b.dtype is torch.bfloat16:
                        b = b.float()
            return orig(a, b, *args, **kwargs)
        return _fn

    @contextlib.contextmanager
    def _ctx():
        saved = []
        try:
            for attr in ("polar", "complex", "view_as_complex", "stft", "istft"):
                if hasattr(torch, attr):
                    orig = getattr(torch, attr)
                    saved.append((torch, attr, orig))
                    setattr(torch, attr, _wrap_complex_fn(orig))
            fft_mod = getattr(torch, "fft", None)
            if fft_mod is not None:
                for attr in (
                    "rfft", "fft", "irfft", "ifft",
                    "rfft2", "fft2", "irfft2", "ifft2",
                    "rfftn", "fftn", "irfftn", "ifftn",
                ):
                    if hasattr(fft_mod, attr):
                        orig = getattr(fft_mod, attr)
                        saved.append((fft_mod, attr, orig))
                        setattr(fft_mod, attr, _wrap_complex_fn(orig))
            for attr in (
                "__mul__", "__rmul__",
                "__add__", "__radd__",
                "__sub__", "__rsub__",
                "__truediv__", "__rtruediv__",
                "mul", "add", "sub", "div",
            ):
                if hasattr(torch.Tensor, attr):
                    orig = getattr(torch.Tensor, attr)
                    saved.append((torch.Tensor, attr, orig))
                    setattr(torch.Tensor, attr, _wrap_tensor_binop(orig))
            for attr in ("mul", "add", "sub", "div", "true_divide"):
                if hasattr(torch, attr):
                    orig = getattr(torch, attr)
                    saved.append((torch, attr, orig))
                    setattr(torch, attr, _wrap_torch_binop(orig))
            yield
        finally:
            for owner, attr, orig in reversed(saved):
                setattr(owner, attr, orig)

    return _ctx()

def _install_packages(variant: str) -> None:
    reqs = _REPO_DIR / ("requirements-tiny.txt" if variant == "tiny" else "requirements.txt")
    # Colab already ships torch/torchaudio/numpy; install only missing lightweight deps
    # without breaking Colab's CUDA torch stack unless explicitly missing.
    needed = []
    if variant == "tiny":
        packages = [
            ("transformers", "transformers==4.46.3"),
            ("accelerate", "accelerate>=1.3.0"),
            ("huggingface_hub", "huggingface_hub>=0.30.0"),
            ("soundfile", "soundfile>=0.12.1"),
            ("onnxruntime", "onnxruntime"),
            ("einops", "einops"),
            ("einx", "einx"),
            ("loguru", "loguru"),
            ("x_transformers", "x-transformers==2.7.4"),
            ("fla", "fla-core==0.4.2"),
            ("inflect", "inflect"),
        ]
    else:
        packages = [
            ("transformers", "transformers==4.46.3"),
            ("accelerate", "accelerate>=1.3.0"),
            ("huggingface_hub", "huggingface_hub>=0.30.0"),
            ("soundfile", "soundfile>=0.12.1"),
            ("onnxruntime", "onnxruntime"),
            ("einops", "einops"),
            ("loguru", "loguru"),
            ("inflect", "inflect"),
            ("x_transformers", "x_transformers==2.9.2"),
            ("diffusers", "diffusers==0.33.0"),
        ]
    for mod, pkg in packages:
        if importlib.util.find_spec(mod) is None:
            needed.append(pkg)
    # Check version via importlib.metadata WITHOUT importing transformers into sys.modules,
    # otherwise pip downgrading transformers leaves stale submodules cached in-process.
    if not _pkg_version("transformers").startswith("4.46."):
        if "transformers==4.46.3" not in needed:
            needed.append("transformers==4.46.3")
    if variant != "tiny" and not _pkg_version("diffusers").startswith("0.33."):
        if "diffusers==0.33.0" not in needed:
            needed.append("diffusers==0.33.0")
    if needed:
        _run([sys.executable, "-m", "pip", "install", "-q", *needed])
        _purge_modules((
            "transformers",
            "tokenizers",
            "huggingface_hub",
            "accelerate",
            "diffusers",
            "x_transformers",
            "onnxruntime",
        ))
    elif reqs.is_file():
        print("[colab-ming] Core packages already present", flush=True)

def bootstrap_and_load(model_variant: str = "0.5b", git_url: str = "https://github.com/inclusionAI/Ming-3.0-tts.git") -> None:
    variant = "tiny" if str(model_variant).strip().lower() == "tiny" else "0.5b"
    if not (_REPO_DIR / "ming_tts.py").is_file():
        if _REPO_DIR.exists():
            shutil.rmtree(_REPO_DIR, ignore_errors=True)
        _run(["git", "clone", "--depth", "1", git_url, str(_REPO_DIR)])
    if str(_REPO_DIR) not in sys.path:
        sys.path.insert(0, str(_REPO_DIR))

    if _STATE["bootstrapped_variant"] != variant:
        _install_packages(variant)
        _STATE["fst_normalization"] = _ensure_pynini()
        _STATE["bootstrapped_variant"] = variant

    repo_id = "inclusionAI/Ming-3.0-tts-tiny" if variant == "tiny" else "inclusionAI/Ming-3.0-tts-0.5b"
    model_dir = _MODELS_DIR / f"Ming-3.0-tts-{variant}"
    model_dir.mkdir(parents=True, exist_ok=True)
    need_download = not (model_dir / "config.json").is_file()
    if variant == "0.5b" and not (model_dir / "model.safetensors").is_file():
        need_download = True
    if variant == "tiny" and not (model_dir / "model.safetensors.index.json").is_file():
        need_download = True
    if need_download:
        from huggingface_hub import snapshot_download
        print(f"[colab-ming] Downloading {repo_id} -> {model_dir}", flush=True)
        snapshot_download(repo_id=repo_id, local_dir=str(model_dir))

    if _STATE["loaded_variant"] != variant or _STATE["model"] is None:
        _STATE["model"] = None
        import gc
        import torch
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
            torch.backends.cuda.matmul.allow_tf32 = True
            torch.backends.cudnn.allow_tf32 = True
            if hasattr(torch, "set_float32_matmul_precision"):
                torch.set_float32_matmul_precision("high")
        device = "cuda:0" if torch.cuda.is_available() else "cpu"
        with _no_bcomplex32():
            if variant == "tiny":
                from ming_tiny import MingTinyTTS
                _STATE["model"] = MingTinyTTS.from_pretrained(str(model_dir), device=device)
            else:
                from ming_tts import MingTTS
                _STATE["model"] = MingTTS(str(model_dir), device=device, text_normalization=True)
        _STATE["sample_rate"] = int(getattr(_STATE["model"], "sample_rate", 44100))
        _STATE["loaded_variant"] = variant

    import torch
    gpu_name = torch.cuda.get_device_name(0) if torch.cuda.is_available() else "cpu"
    _emit({
        "ok": True,
        "variant": variant,
        "sample_rate": _STATE["sample_rate"],
        "fst_normalization": bool(_STATE["fst_normalization"]),
        "gpu": gpu_name,
    })

def register_voice(voice_hash: str, rel_wav: str, transcript: str, voice_name: str, voice_id: str) -> None:
    src = (_WORK_BASE.parent / rel_wav) if not os.path.isabs(rel_wav) else Path(rel_wav)
    if not src.is_file():
        raise FileNotFoundError(f"Uploaded voice file not found: {src}")
    dst = _VOICES_DIR / f"{voice_hash}.wav"
    if src.resolve() != dst.resolve():
        shutil.copy2(src, dst)
    # Mirror custom voice into Ming Studio uploads so Colab Studio/cache mirrors local voice
    uploads_dir = _REPO_DIR / "studio" / "data" / "uploads"
    uploads_dir.mkdir(parents=True, exist_ok=True)
    studio_file = f"up_{voice_hash[:12]}.wav"
    shutil.copy2(dst, uploads_dir / studio_file)
    index_path = uploads_dir / "index.json"
    try:
        items = json.loads(index_path.read_text(encoding="utf-8")) if index_path.is_file() else []
    except Exception:
        items = []
    if not isinstance(items, list):
        items = []
    entry = {
        "id": voice_id or f"up_{voice_hash[:12]}",
        "name": voice_name or studio_file,
        "file": studio_file,
        "transcript": transcript,
    }
    items = [item for item in items if not (isinstance(item, dict) and item.get("id") == entry["id"])]
    items.append(entry)
    index_path.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
    _emit({"ok": True, "voice_hash": voice_hash, "path": str(dst)})

def synthesize_job(job: dict) -> None:
    import numpy as np
    import soundfile as sf
    import torch

    for stale_rel in (job.get("cleanup_rel_wavs") or ()):
        if stale_rel:
            cleanup_job_wav(str(stale_rel))

    model = _STATE["model"]
    variant = _STATE["loaded_variant"]
    if model is None:
        raise RuntimeError("Ming model is not loaded on Colab runtime")

    job_id = str(job.get("id") or "job")
    text = str(job.get("text") or "").strip()
    task = str(job.get("task") or "TTS").upper()
    language = str(job.get("language") or "Chinese")
    ip = str(job.get("ip") or "").strip()
    voice_hash = str(job.get("voice_hash") or "").strip()
    ref_text = str(job.get("reference_text") or "").strip()
    ref_wav = str(_VOICES_DIR / f"{voice_hash}.wav") if voice_hash else ""

    random.seed(1895)
    np.random.seed(1895)
    torch.manual_seed(1895)
    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(1895)

    out_name = f"{job_id}.wav"
    out_path = _OUT_DIR / out_name
    sr = int(_STATE["sample_rate"])
    infer_t0 = time.perf_counter()
    with torch.no_grad(), _no_bcomplex32():
        if variant == "tiny":
            if task == "IP":
                if not ip:
                    raise ValueError("IP task requires ip")
                res = model.generate(task="ip", text=text, ip=ip, output_path=str(out_path), seed=1895)
            else:
                if not ref_wav or not os.path.isfile(ref_wav):
                    raise FileNotFoundError(f"Reference voice missing on Colab: {ref_wav}")
                res = model.generate(
                    task="seed",
                    text=text,
                    target_language=language,
                    prompt_wav=ref_wav,
                    prompt_text=ref_text,
                    output_path=str(out_path),
                    seed=1895,
                )
            infer_seconds = round(max(0.0, time.perf_counter() - infer_t0), 3)
            duration = float(res.waveform.shape[-1]) / float(sr)
            array, sr_actual = sf.read(str(out_path), dtype="float32")
            sr = int(sr_actual or sr)
        else:
            if task == "IP":
                if not ip:
                    raise ValueError("IP task requires ip")
                wav = model.synthesize(
                    task="IP", text=text, controls={"ip": ip},
                    use_zero_spk_emb=True, max_length=24,
                )
            else:
                if not ref_wav or not os.path.isfile(ref_wav):
                    raise FileNotFoundError(f"Reference voice missing on Colab: {ref_wav}")
                wav = model.synthesize(
                    task="TTS",
                    text=text,
                    language_id=language,
                    prompt_wav_path=ref_wav,
                    prompt_text=ref_text,
                    use_spk_emb=True, max_length=24,
                )
            infer_seconds = round(max(0.0, time.perf_counter() - infer_t0), 3)
            array = wav.squeeze(0).cpu().numpy().astype(np.float32)
            duration = float(array.shape[-1]) / float(sr)

    flac_path = _OUT_DIR / f"{job_id}.flac"
    audio_fmt = "flac"
    audio_path = flac_path
    try:
        sf.write(str(flac_path), array, sr, format="FLAC", subtype="PCM_16")
        if variant == "tiny" and out_path.is_file():
            try:
                out_path.unlink()
            except Exception:
                pass
    except Exception:
        audio_fmt = "wav"
        audio_path = out_path
        if not out_path.is_file():
            sf.write(str(out_path), array, sr)

    try:
        rel_wav = audio_path.relative_to(_WORK_BASE.parent).as_posix()
    except Exception:
        rel_wav = f"videolingo_colab/out/{audio_path.name}"

    _emit({
        "ok": True,
        "id": job_id,
        "rel_wav": rel_wav,
        "audio_format": audio_fmt,
        "duration": duration,
        "sample_rate": sr,
        "fst_normalization": bool(_STATE["fst_normalization"]),
        "infer_seconds": infer_seconds,
    })

def cleanup_job_wav(rel_wav: str) -> None:
    try:
        target = _WORK_BASE.parent / rel_wav
        if target.is_file():
            target.unlink()
    except Exception:
        pass
'''


def _strip_ansi(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", str(text or ""))


def _parse_marker_json(
    stdout: str,
    *,
    stderr: str = "",
    text_result: str = "",
) -> Dict[str, Any]:
    for line in reversed((stdout or "").splitlines()):
        line = line.strip()
        if line.startswith(MARKER_PREFIX):
            raw = line[len(MARKER_PREFIX):].strip()
            return json.loads(raw)
    details: List[str] = [f"stdout_len={len(stdout or '')}"]
    if stdout:
        details.append(f"stdout_tail={stdout[-400:]!r}")
    if stderr:
        details.append(f"stderr_tail={stderr[-300:]!r}")
    if text_result:
        details.append(f"text_result={text_result[-200:]!r}")
    raise TTSError(f"Colab 未返回结构化响应（{', '.join(details)}）")


class ColabWorkerSlot:
    """Manages one Colab GPU VM running Ming-3.0-tts inside a persistent Jupyter kernel."""

    def __init__(
        self,
        slot_id: str,
        client: ColabClient,
        *,
        model_variant: str = "0.5b",
        accelerator: str = "L4",
        fallback_accelerators: Optional[List[str]] = None,
        shape: str = "standard",
        git_url: str = "https://github.com/inclusionAI/Ming-3.0-tts.git",
        startup_timeout: float = 900.0,
        request_timeout: float = 180.0,
        log: Callable[[str], None] = print,
    ):
        self.slot_id = slot_id
        self.client = client
        self.model_variant = "tiny" if str(model_variant).strip().lower() == "tiny" else "0.5b"
        self.accelerator = str(accelerator or "L4").strip().upper()
        self.fallback_accelerators: List[str] = [
            str(a).strip().upper() for a in (fallback_accelerators or []) if str(a).strip()
        ]
        self.shape = str(shape or "standard").strip().lower()
        self.git_url = str(git_url or "https://github.com/inclusionAI/Ming-3.0-tts.git").strip()
        self.startup_timeout = float(startup_timeout or 900.0)
        self.request_timeout = float(request_timeout or 180.0)
        self.log = log

        self.runtime: Optional[ColabRuntime] = None
        self.status: str = "idle"  # idle | starting | ready | busy | error | released
        self.last_error: str = ""
        self.sample_rate: int = 44100
        self.fst_normalization: bool = False
        self.gpu_name: str = self.accelerator
        self.completed_jobs: int = 0
        self.started_at: float = 0.0
        self.last_boot_seconds: float = 0.0
        self.last_infer_seconds: float = 0.0
        self.last_total_seconds: float = 0.0
        self.boot_count: int = 0
        self._synced_voices: set[str] = set()
        self._pending_cleanup: List[str] = []
        self._exec_lock = threading.Lock()
        self._script_loaded: bool = False
        self._releasing: bool = False

    def is_ready(self) -> bool:
        return self.runtime is not None and self.status in ("ready", "busy")

    def start(self, cancel_check: Optional[Callable[[], None]] = None) -> None:
        """Allocate Colab VM (if needed), deploy Ming runtime, and load weights."""
        with self._exec_lock:
            self._releasing = False
            if self.is_ready() and self._script_loaded:
                return
            self.status = "starting"
            self.last_error = ""
            boot_t0 = time.monotonic()
            if self.started_at <= 0:
                self.started_at = time.time()
            try:
                candidates = [
                    self.accelerator,
                    *[a for a in self.fallback_accelerators if a != self.accelerator],
                ]

                def allocate_runtime() -> None:
                    for idx, acc in enumerate(candidates):
                        if cancel_check:
                            cancel_check()
                        self.log(
                            f"[{self.slot_id}] 正在申请 Colab 实例（{acc} / {self.model_variant}）…"
                        )
                        try:
                            self.runtime = self.client.assign_runtime(
                                accelerator=acc,
                                shape=self.shape,
                            )
                            self.accelerator = acc
                            break
                        except ColabTooManyAssignmentsError:
                            adopted = None
                            if hasattr(self.client, "find_reusable_runtimes"):
                                try:
                                    reusable = self.client.find_reusable_runtimes(
                                        preferred_accelerators=candidates,
                                        require_match=False,
                                    )
                                    if reusable:
                                        adopted = reusable[0]
                                except Exception:  # noqa: BLE001
                                    adopted = None
                            if adopted is not None:
                                self.runtime = adopted
                                self.gpu_name = adopted.accelerator or acc
                                self.accelerator = self.gpu_name
                                self.log(
                                    f"[{self.slot_id}] 检测到远端已达实例上限，自动接管已有活跃实例"
                                    f"（{adopted.endpoint[:10]} / {self.gpu_name}）"
                                )
                                break
                            raise
                        except ColabApiError as exc:
                            if exc.status_code in (502, 503, 504) and idx + 1 < len(candidates):
                                next_acc = candidates[idx + 1]
                                self.log(
                                    f"[{self.slot_id}] {acc} 暂不可用（HTTP {exc.status_code}），"
                                    f"自动尝试下一档可用 GPU：{next_acc}…"
                                )
                                continue
                            raise
                    assert self.runtime is not None
                    self.gpu_name = self.runtime.accelerator or self.accelerator

                def deploy_and_boot() -> Dict[str, Any]:
                    assert self.runtime is not None
                    if not self._script_loaded:
                        self.client.upload_bytes(
                            self.runtime,
                            REMOTE_RUNTIME_REL,
                            COLAB_MING_RUNTIME_PY.encode("utf-8"),
                        )
                        loader_code = (
                            "import os\n"
                            "_p = next((p for p in ("
                            f"{REMOTE_RUNTIME_REL!r}, "
                            f"'/content/{REMOTE_RUNTIME_REL}', "
                            f"'/{REMOTE_RUNTIME_REL}'"
                            ") if os.path.isfile(p)), None)\n"
                            "if not _p:\n"
                            "    raise FileNotFoundError('ming_colab_runtime.py not found')\n"
                            "exec(open(_p, encoding='utf-8').read(), globals())\n"
                        )
                        res = self.client.execute_code(
                            self.runtime,
                            loader_code,
                            timeout=60.0,
                            cancel_check=cancel_check,
                            reuse_connection=True,
                        )
                        if not res.ok:
                            raise TTSError(f"Colab 初始化运行时脚本失败：{res.error_name}: {res.error_value}")
                        self._script_loaded = True

                    boot_code = (
                        f"bootstrap_and_load(model_variant={self.model_variant!r}, git_url={self.git_url!r})"
                    )
                    res = self.client.execute_code(
                        self.runtime,
                        boot_code,
                        timeout=self.startup_timeout,
                        on_stream=self._on_boot_stream,
                        cancel_check=cancel_check,
                        reuse_connection=True,
                    )
                    if not res.ok:
                        clean_tb = "\n".join(_strip_ansi(line) for line in res.traceback[-4:])
                        raise TTSError(
                            f"Colab 部署/加载 Ming 失败：{res.error_name}: {_strip_ansi(res.error_value)}\n"
                            + clean_tb
                        )
                    return _parse_marker_json(
                        res.stdout,
                        stderr=res.stderr,
                        text_result=res.text_result,
                    )

                if cancel_check:
                    cancel_check()
                adopted_vm = self.runtime is not None
                if self.runtime is None:
                    allocate_runtime()
                    assert self.runtime is not None
                    self.log(
                        f"[{self.slot_id}] 实例已分配（{self.runtime.endpoint[:10]} / {self.gpu_name}），"
                        "正在启动 Kernel 并部署 Ming 3.0…"
                    )

                if cancel_check:
                    cancel_check()
                adopted_kernel = False
                if self.runtime is not None and not self.runtime.kernel_id:
                    if adopted_vm and hasattr(self.client, "list_kernels"):
                        try:
                            kernels = self.client.list_kernels(self.runtime)
                        except ColabSessionLostError:
                            kernels = []
                            self.log(
                                f"[{self.slot_id}] 接管的远端实例已过期，改为重新申请新实例…"
                            )
                            self.runtime = None
                            self._script_loaded = False
                            adopted_vm = False
                            allocate_runtime()
                        except Exception:  # noqa: BLE001
                            kernels = []
                        for item in kernels:
                            kid = str(item.get("id") or "").strip()
                            state = str(item.get("execution_state") or "").strip().lower()
                            if kid and state != "dead":
                                self.runtime.kernel_id = kid
                                adopted_kernel = True
                                self.log(
                                    f"[{self.slot_id}] 已接管远端活跃 Kernel（{kid[:8]}），跳过重复分配 VM…"
                                )
                                break
                    if self.runtime is not None and not self.runtime.kernel_id:
                        self.client.create_kernel(self.runtime, cancel_check=cancel_check)

                try:
                    payload = deploy_and_boot()
                except ColabSessionLostError:
                    if not adopted_vm:
                        raise
                    self.log(
                        f"[{self.slot_id}] 接管的远端实例已失效，正在重新申请 Colab 实例…"
                    )
                    if self.runtime is not None:
                        self.client.close_kernel_channel(self.runtime)
                    self.runtime = None
                    self._script_loaded = False
                    allocate_runtime()
                    assert self.runtime is not None
                    self.client.create_kernel(self.runtime, cancel_check=cancel_check)
                    payload = deploy_and_boot()
                except Exception:
                    if not adopted_kernel or self.runtime is None:
                        raise
                    self.log(
                        f"[{self.slot_id}] 接管已有 Kernel 异常，正在该实例上重建全新 Kernel 重试…"
                    )
                    old_kid = self.runtime.kernel_id
                    self.client.close_kernel_channel(self.runtime)
                    if old_kid and hasattr(self.client, "delete_kernel"):
                        try:
                            self.client.delete_kernel(self.runtime, old_kid)
                        except Exception:  # noqa: BLE001
                            pass
                    self.runtime.kernel_id = ""
                    self._script_loaded = False
                    self.client.create_kernel(self.runtime, cancel_check=cancel_check)
                    payload = deploy_and_boot()
                self.sample_rate = int(payload.get("sample_rate") or 44100)
                self.fst_normalization = bool(payload.get("fst_normalization"))
                self.gpu_name = str(payload.get("gpu") or self.gpu_name)
                self.status = "ready"
                self.last_boot_seconds = max(0.0, time.monotonic() - boot_t0)
                self.boot_count += 1
                fst_note = "pynini FST 完整正则化已开启" if self.fst_normalization else "仅正则文本清理"
                self.log(
                    f"[{self.slot_id}] Colab 就绪（{self.gpu_name} / {self.model_variant} / {fst_note}）"
                )
            except Exception as exc:
                self.status = "error"
                self.last_error = str(exc)
                raise

    def _on_boot_stream(self, _stream: str, text: str) -> None:
        for line in text.splitlines():
            clean = line.strip()
            if clean.startswith("[colab-ming]"):
                self.log(f"[{self.slot_id}] {clean}")

    def sync_voice(
        self,
        voice: Dict[str, Any],
        *,
        cancel_check: Optional[Callable[[], None]] = None,
    ) -> str:
        """Upload & register a local custom/reference voice on Colab (cached by SHA-256)."""
        audio = str(voice.get("audio") or "").strip()
        if not audio:
            return ""
        path = Path(audio)
        if not path.is_file():
            raise TTSError(f"音色参考音频不存在：{path}")
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        voice_hash = digest.hexdigest()[:24]
        if voice_hash in self._synced_voices:
            return voice_hash

        assert self.runtime is not None
        remote_rel = f"{REMOTE_WORKDIR}/voices/upload_{voice_hash}.wav"
        self.log(f"[{self.slot_id}] 正在同步音色到 Colab：{voice.get('name') or path.name}")
        self.client.upload_bytes(self.runtime, remote_rel, path.read_bytes())
        code = (
            "register_voice("
            f"voice_hash={voice_hash!r}, "
            f"rel_wav={remote_rel!r}, "
            f"transcript={str(voice.get('text') or '')!r}, "
            f"voice_name={str(voice.get('name') or path.stem)!r}, "
            f"voice_id={str(voice.get('id') or '')!r})"
        )
        res = self.client.execute_code(
            self.runtime,
            code,
            timeout=60.0,
            cancel_check=cancel_check,
            reuse_connection=True,
        )
        if not res.ok:
            raise TTSError(f"Colab 创建/同步音色失败：{res.error_name}: {res.error_value}")
        _parse_marker_json(
            res.stdout,
            stderr=res.stderr,
            text_result=res.text_result,
        )
        self._synced_voices.add(voice_hash)
        return voice_hash

    def synthesize(
        self,
        text: str,
        voice: Dict[str, Any],
        output_wav: Path,
        *,
        cancel_check: Optional[Callable[[], None]] = None,
    ) -> float:
        """Synthesize one text group on this Colab instance and write ``output_wav``."""
        with self._exec_lock:
            if not self.is_ready():
                self.start(cancel_check=cancel_check)
            assert self.runtime is not None
            prev_status = self.status
            self.status = "busy"
            try:
                t0 = time.monotonic()
                task = str(voice.get("task") or "TTS").upper()
                res = None
                for ws_attempt in range(2):
                    try:
                        voice_hash = ""
                        if task != "IP":
                            voice_hash = self.sync_voice(voice, cancel_check=cancel_check)
                        job_id = f"job_{uuid.uuid4().hex[:10]}"
                        job: Dict[str, Any] = {
                            "id": job_id,
                            "text": text,
                            "task": task,
                            "language": "Chinese",
                            "ip": str(voice.get("ip") or ""),
                            "voice_hash": voice_hash,
                            "reference_text": str(voice.get("text") or ""),
                        }
                        if self._pending_cleanup:
                            job["cleanup_rel_wavs"] = list(self._pending_cleanup)
                        code = f"synthesize_job({json.dumps(job, ensure_ascii=False)})"
                        res = self.client.execute_code(
                            self.runtime,
                            code,
                            timeout=self.request_timeout,
                            cancel_check=cancel_check,
                            reuse_connection=True,
                        )
                        break
                    except ColabWsDisconnectedError as exc:
                        if (
                            ws_attempt == 0
                            and not self._releasing
                            and self.status != "released"
                            and self.runtime is not None
                        ):
                            if cancel_check is not None:
                                cancel_check()
                            self.client.close_kernel_channel(self.runtime)
                            self.log(
                                f"[{self.slot_id}] Colab Kernel WebSocket 连接中断（{exc}），"
                                "尝试重连当前 Kernel 重试本句…"
                            )
                            continue
                        raise
                assert res is not None
                if not res.ok:
                    if res.error_name == "NameError" and "synthesize_job" in str(res.error_value):
                        raise ColabSessionLostError(
                            "Colab Kernel 运行时状态已丢失（NameError: synthesize_job）"
                        )
                    tail_tb = " | ".join(
                        _strip_ansi(line).strip()
                        for line in res.traceback[-2:]
                        if _strip_ansi(line).strip()
                    )
                    tb_suffix = f"（{tail_tb}）" if tail_tb else ""
                    raise TTSError(
                        f"Colab 合成失败：{res.error_name}: {_strip_ansi(res.error_value)}{tb_suffix}"
                    )
                self._pending_cleanup.clear()
                payload = _parse_marker_json(
                    res.stdout,
                    stderr=res.stderr,
                    text_result=res.text_result,
                )
                out = Path(output_wav)
                out.parent.mkdir(parents=True, exist_ok=True)
                tmp = out.with_suffix(".wav.tmp")

                audio_b64 = str(payload.get("audio_b64") or "")
                audio_format = str(payload.get("audio_format") or "").strip().lower()
                rel_wav = str(payload.get("rel_wav") or "")
                if audio_b64:
                    raw_bytes = base64.b64decode(audio_b64)
                else:
                    if not rel_wav:
                        raise TTSError("Colab 未返回输出音频路径")
                    raw_bytes = self.client.download_bytes(self.runtime, rel_wav)
                    self._pending_cleanup.append(rel_wav)

                if len(raw_bytes) < 64:
                    raise TTSError("Colab 返回的音频文件过小或为空")

                is_flac = (audio_format == "flac") or rel_wav.lower().endswith(".flac")
                if is_flac:
                    import soundfile as sf

                    data, sr = sf.read(io.BytesIO(raw_bytes), dtype="float32")
                    sf.write(str(tmp), data, int(sr), format="WAV", subtype="PCM_16")
                else:
                    tmp.write_bytes(raw_bytes)
                tmp.replace(out)

                self.last_infer_seconds = float(payload.get("infer_seconds") or 0.0)
                self.last_total_seconds = max(0.0, time.monotonic() - t0)
                self.completed_jobs += 1
                self.sample_rate = int(payload.get("sample_rate") or self.sample_rate)
                self.status = "ready"
                return float(payload.get("duration") or 0.0)
            except (ColabSessionLostError, ColabApiError, TimeoutError) as exc:
                self.status = "error"
                self.last_error = str(exc)
                if self.runtime is not None:
                    self.client.close_kernel_channel(self.runtime)
                # Force fresh kernel/runtime if session died
                if isinstance(exc, ColabSessionLostError):
                    self._script_loaded = False
                    if self.runtime is not None:
                        self.runtime.kernel_id = ""
                raise TTSError(f"[{self.slot_id}] {exc}") from exc
            except Exception as exc:
                self.status = prev_status if prev_status == "ready" else "error"
                self.last_error = str(exc)
                raise

    def keep_alive(self) -> None:
        if self.runtime is None or self.status in ("released", "error"):
            return
        try:
            self.client.keep_alive(self.runtime)
        except ColabSessionLostError as exc:
            self.status = "error"
            self.last_error = str(exc)
            self._script_loaded = False
        except Exception:
            pass

    def release(self, *, timeout: float = 20.0, fast: bool = False) -> None:
        self._releasing = True
        # 先断开 WebSocket 通道，唤醒正在 execute_code() 中阻塞的线程
        rt = self.runtime
        if rt is not None:
            try:
                self.client.close_kernel_channel(rt)
            except Exception:
                pass
        lock_timeout = 1.0 if fast else 3.0
        acquired = self._exec_lock.acquire(timeout=lock_timeout)
        try:
            runtime, self.runtime = self.runtime, None
            self._script_loaded = False
            self._synced_voices.clear()
            self._pending_cleanup.clear()
            self.status = "released"
        finally:
            if acquired:
                self._exec_lock.release()
        if runtime is not None:
            try:
                self.client.close_kernel_channel(runtime)
            except Exception:
                pass
            try:
                if fast or timeout != 20.0:
                    try:
                        self.client.unassign_runtime(
                            runtime,
                            timeout=timeout,
                            skip_delete_kernel=fast,
                        )
                    except TypeError:
                        self.client.unassign_runtime(runtime)
                else:
                    self.client.unassign_runtime(runtime)
            except Exception as exc:
                self.last_error = f"释放失败：{exc}"

    def snapshot(self) -> Dict[str, Any]:
        return {
            "slot_id": self.slot_id,
            "endpoint": self.runtime.endpoint if self.runtime else "",
            "accelerator": self.gpu_name,
            "model_variant": self.model_variant,
            "status": self.status,
            "completed_jobs": self.completed_jobs,
            "fst_normalization": self.fst_normalization,
            "elapsed": (time.time() - self.started_at) if self.started_at > 0 and self.runtime else 0.0,
            "error": self.last_error,
        }
