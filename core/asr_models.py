"""Qwen3-ASR 模型管理：位置、完整性校验、下载（魔搭优先）与删除。

为什么单独一模块
----------------
模型权重 8.4GB，不能塞进仓库，也不能指望用户自己去 HuggingFace 点下载：

* 国内直连 huggingface.co 实测只有 **0.2 MB/s**（下 8.4GB 要十来个小时），
  ModelScope 能到 **40–50 MB/s**（约 3.5 分钟）——所以默认走魔搭，失败再回退 HF；
* 下载中断会留下 `.incomplete` / 半截分片，只看 `config.json` 会误判"已下载"，
  加载时才报 `FileNotFoundError`（2026-11-30 实测踩过），必须按 `index.json`
  逐个核对分片；
* 用户要能"分别选择、分别下载、随时切换、离线导入"，这些都需要一个统一入口。

数据位置（按优先级）
--------------------
1. `asr.offline_dir`：用户指定的现成模型目录（离线导入，只读使用）；
2. `asr.model_dir`：默认 `./_model_cache/qwen3_asr`（本模块下载到这里）；
3. 旧 `model_dir`（`./_model_cache`）与 `_model_cache/qwen3_asr`：兼容旧布局。

每个模型一个子目录，例如 `.../qwen3_asr/Qwen3-ASR-1.7B`。
"""

from __future__ import annotations

import fnmatch
import json
import os
import shutil
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, Optional

MODELS: Dict[str, "ModelSpec"] = {}


class DownloadCancelled(RuntimeError):
    """用户取消下载（已下载部分保留 .part，可续传）。"""
MODELSCOPE_FILES_API = (
    "https://modelscope.cn/api/v1/models/{repo}/repo/files?Revision=master&Recursive=true"
)
MODELSCOPE_FILE_URL = "https://modelscope.cn/models/{repo}/resolve/master/{path}"
DEFAULT_MODEL_DIR = "./_model_cache/qwen3_asr"


@dataclass(frozen=True)
class ModelSpec:
    key: str
    repo: str
    folder: str
    approx_gb: float
    required: bool
    label: str
    #: qwen（默认，Qwen3-ASR/对齐）/ whisper（faster-whisper 权重）/ align（wav2vec2 对齐）
    kind: str = "qwen"
    #: align 专用：ISO 语言码，决定 `<model_dir>/align/<lang>/` 落点
    language: Optional[str] = None
    #: 用户可能用这些名字引用同一个模型（如 whisper.model=large-v3）
    aliases: tuple = ()


MODELS.update({
    "1.7b": ModelSpec("1.7b", "Qwen/Qwen3-ASR-1.7B", "Qwen3-ASR-1.7B", 4.70, False,
                      "Qwen3-ASR 1.7B（更准，约 5GB 显存）"),
    "0.6b": ModelSpec("0.6b", "Qwen/Qwen3-ASR-0.6B", "Qwen3-ASR-0.6B", 1.88, False,
                      "Qwen3-ASR 0.6B（省显存，约 2.5GB）"),
    "aligner": ModelSpec("aligner", "Qwen/Qwen3-ForcedAligner-0.6B", "Qwen3-ForcedAligner-0.6B",
                         1.84, True, "Qwen3-ForcedAligner 0.6B（时间轴对齐，必装）"),
    # 日/韩默认走 Whisper：不预取的话，新机第一次会静默从 HF 拉 3GB。
    "whisper-large-v3": ModelSpec(
        "whisper-large-v3", "Systran/faster-whisper-large-v3", "whisper-large-v3",
        3.10, False, "Whisper large-v3（日/韩识别，约 3.1GB）",
        kind="whisper", aliases=("large-v3", "faster-whisper-large-v3")),
    "whisper-zh-punct": ModelSpec(
        "whisper-zh-punct", "Huan69/Belle-whisper-large-v3-zh-punct-fasterwhisper",
        "whisper-zh-punct", 3.10, False, "Whisper 中文标点版（强制 whisper 跑中文时用，约 3.1GB）",
        kind="whisper", aliases=("Belle-whisper-large-v3-zh-punct-fasterwhisper",)),
    "align-ja": ModelSpec(
        "align-ja", "jonatasgrosman/wav2vec2-large-xlsr-53-japanese", "", 1.20, False,
        "日语对齐模型 wav2vec2（约 1.2GB）", kind="align", language="ja"),
    "align-ko": ModelSpec(
        "align-ko", "kresnik/wav2vec2-large-xlsr-korean", "", 1.20, False,
        "韩语对齐模型 wav2vec2（约 1.2GB）", kind="align", language="ko"),
})


def _config(key: str, default=None):
    try:
        from core.config_utils import load_key_or

        value = load_key_or(key)
        return default if value is None else value
    except Exception:
        return default


def model_root() -> Path:
    """下载目标目录（项目内）。"""
    return Path(str(_config("asr.model_dir", DEFAULT_MODEL_DIR))).expanduser()


def offline_root() -> Optional[Path]:
    """用户指定的离线模型目录；未配置或不存在时返回 None。"""
    raw = _config("asr.offline_dir", "")
    if not raw:
        return None
    path = Path(str(raw)).expanduser()
    return path if path.is_dir() else None


def legacy_roots() -> list:
    """旧布局的候选根目录：旧 `model_dir` 与默认目录，兼容基准脚本下载的位置。

    单独成函数，便于测试把"真实项目目录"排除掉，避免单测读到本机已下好的模型。
    """
    return [
        Path(str(_config("model_dir", "./_model_cache"))),
        Path(DEFAULT_MODEL_DIR),
    ]


def align_root() -> Path:
    """wav2vec2 对齐模型的落点：`<model_dir>/align/<lang>/`（whisperx 约定）。"""
    return Path(str(_config("model_dir", "./_model_cache"))).expanduser() / "align"


def hf_cache_roots() -> list:
    """HuggingFace 缓存根（whisper 权重通常已经在这里）。"""
    roots = []
    env = os.environ.get("HF_HOME")
    if env:
        roots.append(Path(env).expanduser())
    roots.append(Path(str(_config("model_dir", "./_model_cache"))).expanduser())
    roots.append(Path("_model_cache"))
    seen = []
    for root in roots:
        if root not in seen:
            seen.append(root)
    return seen


def _hf_snapshot(spec: ModelSpec) -> Optional[Path]:
    """HF 缓存里该仓库的一个完整 snapshot（`models--org--name/snapshots/<hash>`）。"""
    cache_name = "models--" + spec.repo.replace("/", "--")
    for root in hf_cache_roots():
        snapshots = root / cache_name / "snapshots"
        if not snapshots.is_dir():
            continue
        for snapshot in sorted(snapshots.iterdir(), reverse=True):
            if snapshot.is_dir() and _files_ok(spec, snapshot):
                return snapshot
    return None


def _files_ok(spec: ModelSpec, path: Path) -> bool:
    """按模型类型校验关键文件是否非空。"""
    path = Path(path)
    if spec.kind == "whisper":
        required = ("config.json", "model.bin", "tokenizer.json")
    elif spec.kind == "align":
        required = ("config.json", "preprocessor_config.json")
    else:
        return is_complete(path)
    if not all((path / name).is_file() and (path / name).stat().st_size > 0 for name in required):
        return False
    if spec.kind == "align":
        weights = ("pytorch_model.bin", "model.safetensors")
        return any((path / name).is_file() and (path / name).stat().st_size > 0 for name in weights)
    if any(path.rglob("*.part")):
        return False
    return True


def is_complete_model(spec: ModelSpec, path: Path) -> bool:
    """类型感知的完整性判断（qwen 用分片校验，whisper/align 看关键文件）。"""
    path = Path(path)
    if spec.kind == "qwen":
        return is_complete(path)
    return _files_ok(spec, path)


def candidate_dirs(spec: ModelSpec) -> list:
    """按优先级返回所有可能存放该模型的位置（不保证存在）。"""
    if spec.kind == "align":
        roots = [align_root()]
        offline = offline_root()
        if offline is not None:
            roots.insert(0, offline / "align")
        paths = [root / (spec.language or "") for root in roots]
    else:
        roots = []
        offline = offline_root()
        if offline is not None:
            roots.append(offline)
        roots.append(model_root())
        roots.extend(legacy_roots())
        paths = [root / spec.folder for root in roots]
    seen, result = set(), []
    for path in paths:
        key = str(path.resolve()) if path.exists() else str(path)
        if key in seen:
            continue
        seen.add(key)
        result.append(path)
    return result


def model_path(spec: ModelSpec) -> Optional[Path]:
    """返回第一个"完整"的模型目录；都没有则 None（whisper 会额外查 HF 缓存）。"""
    for path in candidate_dirs(spec):
        if is_complete_model(spec, path):
            return path
    if spec.kind == "whisper":
        return _hf_snapshot(spec)
    return None


def _weights_files(path: Path) -> list:
    """index.json 列出的分片；单文件模型返回目录下的 *.safetensors。"""
    index = path / "model.safetensors.index.json"
    if index.is_file():
        try:
            weight_map = json.loads(index.read_text(encoding="utf-8")).get("weight_map", {})
        except (OSError, ValueError):
            return []
        return sorted(set(weight_map.values()))
    return sorted(item.name for item in path.glob("*.safetensors"))


def is_complete(path: Path) -> bool:
    """目录是否真的可用于加载：配置在、分片齐全、没有残留下载临时文件。"""
    path = Path(path)
    if not (path / "config.json").is_file():
        return False
    shards = _weights_files(path)
    if not shards:
        return False
    for name in shards:
        shard = path / name
        if not shard.is_file() or shard.stat().st_size == 0:
            return False
    download_cache = path / ".cache" / "huggingface" / "download"
    if download_cache.is_dir() and any(download_cache.rglob("*.incomplete")):
        return False
    if any(path.rglob("*.part")):
        return False
    return True


def _dir_size(path: Path) -> int:
    total = 0
    for item in path.rglob("*"):
        if item.is_file():
            try:
                total += item.stat().st_size
            except OSError:
                pass
    return total


def status() -> Dict[str, dict]:
    """每个模型的状态：ok / partial / missing，字节数、路径与标签。"""
    result = {}
    for key, spec in MODELS.items():
        found = model_path(spec)
        if found is not None:
            state, path = "ok", found
        else:
            existing = next(
                (p for p in candidate_dirs(spec) if p.is_dir() and any(p.iterdir())), None
            )
            state, path = ("partial" if existing else "missing"), existing
        result[key] = {
            "key": key,
            "label": spec.label,
            "repo": spec.repo,
            "kind": spec.kind,
            "required": spec.required,
            "approx_gb": spec.approx_gb,
            "state": state,
            "path": str(path) if path else "",
            "bytes": _dir_size(path) if path else 0,
        }
    return result


def required_ready() -> bool:
    """对齐模型是否就绪（Qwen 路径的最低前提）。"""
    spec = MODELS["aligner"]
    return model_path(spec) is not None


def _download_modelscope(spec: ModelSpec, target: Path, log: Callable[[str], None],
                        cancel: Optional[Callable[[], bool]] = None,
                        state: Optional[dict] = None) -> None:
    import requests

    response = requests.get(MODELSCOPE_FILES_API.format(repo=spec.repo), timeout=30)
    response.raise_for_status()
    files = (response.json().get("Data") or {}).get("Files") or []
    files = [item for item in files if item.get("Type") != "tree" and item.get("Path")]
    if spec.kind == "align":
        # 对齐仓库普遍带 1.27GB 的 flax 权重与 tf/onnx 导出，PyTorch 完全用不上
        ignored = ("flax_model", "tf_model", ".msgpack", ".h5", ".ot", ".onnx")
        files = [item for item in files
                 if not any(token in str(item["Path"]) for token in ignored)]
    total = sum(int(item.get("Size") or 0) for item in files)
    if state is not None:
        state["total"] = total
    log(f"[modelscope] {spec.repo}：{len(files)} 个文件，共 {total / 1e9:.2f} GB")

    for item in files:
        if cancel is not None and cancel():
            raise DownloadCancelled("下载已取消")
        path = str(item["Path"])
        if state is not None:
            state["file"] = path
        size = int(item.get("Size") or 0)
        destination = target / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.is_file() and destination.stat().st_size == size:
            continue

        part = destination.with_name(destination.name + ".part")
        done = part.stat().st_size if part.is_file() else 0
        headers = {"Range": f"bytes={done}-"} if done else {}
        started = time.time()
        with requests.get(
            MODELSCOPE_FILE_URL.format(repo=spec.repo, path=path),
            stream=True, timeout=60, headers=headers,
        ) as stream:
            if done and stream.status_code == 200:
                done = 0  # 服务器没理 Range
                part.unlink(missing_ok=True)
            stream.raise_for_status()
            step = 512 << 20
            next_mark = (done // step + 1) * step if size else 0
            written = done
            with open(part, "ab" if done else "wb") as handle:
                for chunk in stream.iter_content(1 << 20):
                    if cancel is not None and cancel():
                        raise DownloadCancelled("下载已取消")
                    handle.write(chunk)
                    written += len(chunk)
                    if size and written >= next_mark:
                        log(f"  {path}: {written / 1e9:.2f}/{size / 1e9:.2f} GB")
                        next_mark += step
        if size and part.stat().st_size != size:
            raise RuntimeError(f"下载不完整：{path} 得到 {part.stat().st_size} 字节，应为 {size}")
        part.replace(destination)
        log(f"  [ok] {path}（{size / 1e9:.2f} GB，{time.time() - started:.1f}s）")


def download_target(spec: ModelSpec) -> Path:
    """该模型的下载落点（qwen/whisper 在 model_root，align 在 <model_dir>/align/<lang>）。"""
    if spec.kind == "align":
        return align_root() / (spec.language or "")
    return model_root() / spec.folder




def _human_bytes(value: float) -> str:
    value = float(value or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


def _human_eta(seconds: float) -> str:
    seconds = max(float(seconds or 0), 0)
    if seconds < 60:
        return f"{seconds:.0f}s"
    if seconds < 3600:
        return f"{seconds / 60:.0f}m"
    return f"{seconds / 3600:.1f}h"


def _newest_name(target: Path) -> str:
    newest, newest_mtime = "", -1.0
    try:
        for item in target.rglob("*"):
            try:
                if item.is_file():
                    mtime = item.stat().st_mtime
                    if mtime > newest_mtime:
                        newest, newest_mtime = item.name, mtime
            except OSError:
                continue
    except OSError:
        pass
    return newest


def _format_download_line(done: int, total: int, speed: float, current: str) -> str:
    text = f"[download] {_human_bytes(done)}"
    if total:
        text += f" / {_human_bytes(total)}（{done / total * 100:.1f}%）"
    text += f" · {_human_bytes(speed)}/s"
    if total and speed > 0:
        text += f" · 剩 {_human_eta((total - done) / speed)}"
    if current:
        text += f" · {Path(current).name}"
    return text


def _progress_monitor(target: Path, state: dict, progress, log,
                      stop: threading.Event) -> None:
    """每秒汇报已下载字节/速度；慢速或卡住时也有心跳日志。"""
    last_done, last_time = 0, time.monotonic()
    speed, last_log = 0.0, 0.0
    while not stop.wait(1.0):
        done = _dir_size(target)
        now = time.monotonic()
        instant = max(done - last_done, 0) / max(now - last_time, 1e-6)
        speed = instant if speed == 0 else speed * 0.7 + instant * 0.3
        total = int(state.get("total") or 0)
        current = state.get("file") or _newest_name(target)
        try:
            if progress is not None:
                progress(done, total, current, speed)
        except Exception:
            pass
        if now - last_log >= 5:
            try:
                log(_format_download_line(done, total, speed, current))
            except Exception:
                pass
            last_log = now
        last_done, last_time = done, now
    try:
        if progress is not None:
            progress(_dir_size(target), int(state.get("total") or 0),
                     state.get("file", ""), 0.0)
    except Exception:
        pass

def _download_huggingface(spec: ModelSpec, target: Path, log: Callable[[str], None],
                           state: Optional[dict] = None) -> None:
    from huggingface_hub import snapshot_download

    log(f"[huggingface] {spec.repo}（国内可能很慢，可先试 --source modelscope）")
    if state is not None:
        state["file"] = "HuggingFace"
        try:
            from huggingface_hub import HfApi

            info = HfApi().model_info(spec.repo, files_metadata=True)
            ignored = (["flax_model*", "tf_model*", "*.msgpack", "*.h5", "*.ot", "*.onnx"]
                       if spec.kind == "align" else [])
            total = 0
            for item in (info.siblings or []):
                name = str(getattr(item, "rfilename", "") or "")
                if any(fnmatch.fnmatch(name, pattern) for pattern in ignored):
                    continue
                total += int(getattr(item, "size", 0) or 0)
            if total:
                state["total"] = total
        except Exception:
            pass
    kwargs = dict(repo_id=spec.repo, local_dir=str(target))
    if spec.kind == "align":
        # 对齐仓库里常带 1.27GB 的 flax 权重，PyTorch 用不上
        kwargs["ignore_patterns"] = ["flax_model*", "tf_model*", "*.msgpack", "*.h5", "*.ot", "*.onnx"]
    try:
        snapshot_download(**kwargs)
    except TypeError:  # 旧版 huggingface_hub
        snapshot_download(**kwargs, local_dir_use_symlinks=False)


def download(key: str, source: str = "auto", log: Callable[[str], None] = print,
             cancel: Optional[Callable[[], bool]] = None,
             progress: Optional[Callable[[int, int, str, float], None]] = None) -> Path:
    """下载/续传一个模型，返回其目录。

    `progress(done, total, current_file, bytes_per_second)` 每秒回调一次；
    `total` 未知时为 0。慢速/卡住时也会通过 log 每 5 秒发一次心跳。
    """
    spec = MODELS.get(key)
    if spec is None:
        raise KeyError(f"未知模型 {key!r}，可选：{sorted(MODELS)}")

    existing = model_path(spec)
    if existing is not None:
        log(f"[skip] {key} 已就绪：{existing}")
        if progress is not None:
            size = _dir_size(existing)
            progress(size, size, existing.name, 0.0)
        return existing
    if cancel is not None and cancel():
        raise DownloadCancelled("下载已取消")

    target = download_target(spec)
    if target.exists() and not is_complete_model(spec, target):
        log(f"[resume] 发现未完成的目录，续传：{target}")
    target.mkdir(parents=True, exist_ok=True)

    state: dict = {"total": 0, "file": ""}
    stop = threading.Event()
    monitor = None
    if progress is not None:
        monitor = threading.Thread(target=_progress_monitor,
                                   args=(target, state, progress, log, stop), daemon=True)
        monitor.start()
    try:
        if source in ("auto", "modelscope"):
            try:
                _download_modelscope(spec, target, log, cancel, state=state)
            except DownloadCancelled:
                raise
            except Exception as error:
                if source == "modelscope":
                    raise
                log(f"[warn] 魔搭下载失败（{type(error).__name__}: {error}），回退 HuggingFace")
                _download_huggingface(spec, target, log, state=state)
        elif source == "hf":
            if cancel is not None and cancel():
                raise DownloadCancelled("下载已取消")
            _download_huggingface(spec, target, log, state=state)
        else:
            raise ValueError(f"source 只能是 auto/modelscope/hf，收到 {source!r}")
    finally:
        stop.set()
        if monitor is not None:
            monitor.join(timeout=2)
        if progress is not None:
            try:
                progress(_dir_size(target), int(state.get("total") or 0), "", 0.0)
            except Exception:
                pass

    if not is_complete_model(spec, target):
        raise RuntimeError(
            f"模型仍不完整：{target}。删除该目录后重试，或换 --source hf / --source modelscope。"
        )
    return target


def remove(key: str) -> bool:
    """删除某个模型（本项目目录 + whisper 的 HF 缓存），不动离线目录。"""
    spec = MODELS.get(key)
    if spec is None:
        raise KeyError(f"未知模型 {key!r}，可选：{sorted(MODELS)}")
    removed = False
    target = download_target(spec)
    if target.exists():
        shutil.rmtree(target)
        removed = True
    if spec.kind == "whisper":
        cache_name = "models--" + spec.repo.replace("/", "--")
        for root in hf_cache_roots():
            cache = root / cache_name
            if cache.exists():
                shutil.rmtree(cache)
                removed = True
    return removed


def set_active(size: str) -> None:
    """切换默认 Qwen 档位（1.7b / 0.6b），写回 config.yaml。"""
    if size not in ("1.7b", "0.6b"):
        raise ValueError(f"档位只能是 1.7b 或 0.6b，收到 {size!r}")
    from core.config_utils import update_key

    update_key("asr.qwen_model", size, add_missing=True)


def ready_for(size: str) -> bool:
    """指定档位 + 对齐模型是否都就绪。"""
    if size not in ("1.7b", "0.6b"):
        raise ValueError(size)
    return (
        model_path(MODELS[size]) is not None
        and model_path(MODELS["aligner"]) is not None
    )

def local_whisper_path(name) -> Optional[Path]:
    """把 `whisper.model` 的别名（large-v3 / repo / 目录名）解析成本地完整目录。"""
    text = str(name or "")
    for spec in MODELS.values():
        if spec.kind != "whisper":
            continue
        known = {spec.repo, spec.folder, spec.key, Path(spec.repo).name, *spec.aliases}
        if text in known:
            return model_path(spec)
    return None


def whisper_ready(language) -> bool:
    """指定语言的 Whisper 模型是否就绪（中文强制用带标点的 Belle）。"""
    key = "whisper-zh-punct" if str(language or "").lower().startswith("zh") else "whisper-large-v3"
    return model_path(MODELS[key]) is not None


def align_ready(language) -> bool:
    """指定语言的 wav2vec2 对齐模型是否就绪。"""
    code = str(language or "").lower()
    for spec in MODELS.values():
        if spec.kind == "align" and spec.language == code:
            return model_path(spec) is not None
    return False