"""单视频无头编排：原生 app（以及以后命令行）共用的一套流程。

一段任务的完整生命周期：

    prepare_workspace()  清空 output/ → 写 input_manifest.json（直接指向源文件，不复制）
    build_steps()        按配置拼出步骤（转录 → 断句 → 术语 → 翻译 → 切分 → 润色 → 时间轴 → 压制）
    TaskRunner           在后台线程里顺序执行，支持暂停/停止（core.task_runner）
    archive_results()    把产物复制到 results/<视频名>/，并写 task.json

另有 `run_dubbing_task()`：从 results 的既有字幕只重跑配音（v4.3.19），
不重新转录/翻译；由队列右键「重新配音…」调用。

GUI 只负责：拖入 → 入队 → 调 run_task() → 展示进度/日志/结果。
"""

from __future__ import annotations

import json
import os
import shutil
import time
from dataclasses import dataclass, field
from glob import escape as glob_escape
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from core.config_utils import load_key, load_key_or


@dataclass
class TaskResult:
    source: str
    ok: bool = False
    error: str = ""
    error_step: str = ""
    result_dir: str = ""
    seconds: float = 0.0
    amount: float = 0.0
    video: str = ""
    #: 没有可处理内容（纯音乐/静音）而主动跳过；不是失败
    skipped: bool = False
    #: 因 LLM 余额不足中断/仅完成 ASR；不是任务自身失败
    insufficient_balance: bool = False
    asr_only: bool = False
    asr_completed: bool = False
    # 时长估算用（v4.3.25）：媒体时长、原文字幕字数、配音步骤实际耗时、各步骤耗时
    duration: float = 0.0
    chars: int = 0
    trans_chars: int = 0
    dubbing_seconds: float = 0.0
    step_seconds: dict = field(default_factory=dict)
    asr_cache_hit: bool = False
    dubbing_telemetry: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        payload = {
            "source": self.source,
            "ok": self.ok,
            "error": self.error,
            "error_step": self.error_step,
            "result_dir": self.result_dir,
            "seconds": round(self.seconds, 1),
            "amount": round(self.amount, 4),
            "video": self.video,
            "skipped": bool(self.skipped),
            "duration": round(float(self.duration or 0), 3),
            "chars": int(self.chars or 0),
            "trans_chars": int(self.trans_chars or 0),
            "dubbing_seconds": round(float(self.dubbing_seconds or 0), 3),
            "step_seconds": {str(key): round(float(value), 3)
                             for key, value in (self.step_seconds or {}).items()},
        }
        if self.asr_cache_hit:
            payload["asr_cache_hit"] = True
        if self.insufficient_balance:
            payload["insufficient_balance"] = True
        if self.asr_only:
            payload["asr_only"] = True
        if self.asr_completed:
            payload["asr_completed"] = True
        if self.dubbing_telemetry:
            payload["dubbing_telemetry"] = dict(self.dubbing_telemetry)
        return payload


def results_root() -> Path:
    return Path(str(load_key_or("output.results_dir", "./results")))


def sanitize_name(name: str) -> str:
    """去掉 Windows 不允许的字符，保留中文与空格。"""
    cleaned = "".join(ch for ch in str(name) if ch not in '<>:"/\\|?*').strip()
    return cleaned.rstrip(". ") or "untitled"


def _materialize(source: Path, target: Path) -> None:
    """优先硬链接（同盘、零拷贝），失败再复制。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        target.unlink()
    try:
        os.link(source, target)
    except OSError:
        shutil.copy2(source, target)


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def prepare_workspace(source: Path, workspace: str = "output") -> Tuple[Path, str]:
    """清空工作区，并让清单直接指向源文件（跨盘不再复制整个视频）。

    返回 (供下游读取的媒体路径, video/audio)。只有源文件本身就在 `output/` 内时，
    才先硬链接到 `.input_staging/`（否则清空工作区会把源删掉）。
    """
    try:  # 无头运行（命令行/测试）也要拿到项目内 ffmpeg 与缓存目录
        import runtime_libraries

        runtime_libraries.setup()
    except Exception:
        pass
    from core.step1_input import write_input_manifest

    source = Path(source).expanduser().resolve()
    if not source.is_file():
        raise FileNotFoundError(f"源文件不存在：{source}")
    work = Path(workspace)
    work_abs = work.resolve()

    if _is_within(source, work_abs):
        staging = work_abs.parent / ".input_staging"
        staging.mkdir(parents=True, exist_ok=True)
        media_for_manifest = staging / source.name
        _materialize(source, media_for_manifest)
    else:
        media_for_manifest = source

    if work.exists():
        shutil.rmtree(work, ignore_errors=True)
    (work / "audio").mkdir(parents=True, exist_ok=True)
    (work / "log").mkdir(parents=True, exist_ok=True)

    audio_formats = {str(item).lower() for item in (load_key_or("allowed_audio_formats", []) or [])}
    media_type = "audio" if source.suffix.lower().lstrip(".") in audio_formats else "video"
    write_input_manifest(str(media_for_manifest), media_type, save_path=str(work))
    return media_for_manifest, media_type


def _cleanup_staging(workspace: str = "output") -> None:
    """删除 prepare_workspace 为“源在 output 内”准备的临时硬链接。"""
    staging = Path(workspace).resolve().parent / ".input_staging"
    shutil.rmtree(staging, ignore_errors=True)


def _burn_enabled() -> bool:
    configured = load_key_or("output.burn_subtitles")
    if configured is not None:
        return bool(configured)
    return str(load_key_or("resolution", "0x0")) != "0x0"


def build_steps(log: Optional[Callable[[str], None]] = None,
                *, asr_only: bool = False
                ) -> List[Tuple[str, Callable[[], None]]]:
    """按当前 config 拼步骤；函数在调用时才 import（避免 GUI 启动即加载 torch）。

    ``log`` 会传给需要把过程写进任务日志的步骤（配音）。其它步骤目前只用
    ``print``，在 pythonw 下会丢；配音这类“长且容易失败”的步骤必须留痕，
    否则失败时 results/<视频>/details/run.log 里只剩两行。
    ``asr_only=True`` 时只执行本地 ASR（写入本地缓存），跳过后续所有 LLM 翻译与配音步骤。
    """
    log = log or print
    import core.step2_asr as step2
    if asr_only:
        return [("转录（ASR）", step2.transcribe)]
    import core.step3_1_spacy_split as step3_1
    import core.step3_2_splitbymeaning as step3_2
    import core.step4_1_summarize as step4_1
    import core.step4_2_translate_all as step4_2
    import core.step5_splitforsub as step5
    import core.step5_2_polish_subs as step5_2
    import core.step6_generate_final_timeline as step6
    import core.step7_merge_sub_to_vid as step7
    import core.utterance_mode as utterance
    import core.dubbing.timeline as dubbing

    def split_sentences() -> None:
        step3_1.split_by_spacy()
        step3_2.split_sentences_by_meaning()

    if not load_key("transcription_only") and load_key_or("translation.utterance_mode", False):
        steps: List[Tuple[str, Callable[[], None]]] = [
            ("转录（ASR）", step2.transcribe),
            ("整段分组", utterance.prepare_utterances),
            ("术语提取", step4_1.get_summary),
            ("整段翻译", utterance.translate_utterances),
            ("字幕切分/时间轴", utterance.write_subtitles),
        ]
        if _burn_enabled():
            steps.append(("压制字幕", step7.merge_subtitles_to_video))
        if load_key_or("dubbing.enabled", False):
            steps.append(("配音（副音轨）", lambda: dubbing.run_dubbing_step(log=log)))
        return steps

    steps: List[Tuple[str, Callable[[], None]]] = [
        ("转录（ASR）", step2.transcribe),
        ("断句（spaCy + LLM）", split_sentences),
    ]
    if not load_key("transcription_only"):
        steps.append(("术语提取", step4_1.get_summary))
    steps.extend([
        ("翻译", step4_2.translate_all),
        ("字幕切分", step5.split_for_sub_main),
        ("字幕润色", step5_2.polish_subs_main),
        ("时间轴对齐", step6.align_timestamp_main),
    ])
    if _burn_enabled():
        steps.append(("压制字幕", step7.merge_subtitles_to_video))
    if load_key_or("dubbing.enabled", False):
        steps.append(("配音（副音轨）", lambda: dubbing.run_dubbing_step(log=log)))
    return steps


RESULT_DETAILS_DIR = "details"

ARTIFACT_PATTERNS = (
    "*.srt", "*.ass", "*.mp4", "run.log",
    "log/*.json", "log/*.xlsx", "log/*.txt",
    "cost.txt",
)


def _direct_write_source() -> bool:
    """配音开启且设置为直接写回原视频时，结果目录不存成片（只存字幕/配音/日志）。"""
    return (bool(load_key_or("dubbing.enabled", False))
            and bool(load_key_or("dubbing.overwrite_source", False)))


_SPECIAL_ARCHIVE_SUFFIXES = ("_failed", "_skipped", "_asr")


def _result_target(base: str) -> Path:
    """重复处理同一视频时复用最近的结果目录（含旧的 <名>_时间戳），不新建。"""
    root = results_root()
    preferred = root / base
    candidates = []
    if preferred.exists():
        candidates.append(preferred)
    exclude = () if base.endswith(_SPECIAL_ARCHIVE_SUFFIXES) else _SPECIAL_ARCHIVE_SUFFIXES
    candidates.extend(path for path in root.glob(f"{glob_escape(base)}_*")
                      if path.is_dir() and not (exclude and path.name.endswith(exclude)))
    if candidates:
        return max(candidates, key=lambda path: path.stat().st_mtime)
    return preferred


def archive_results(source: Path, result: TaskResult, workspace: str = "output",
                    failed: bool = False, skipped: bool = False,
                    asr_only: bool = False) -> Path:
    """把 workdir 的产物复制到 `results/<视频名>/`，重名时加时间后缀。

    失败/停止的任务也归档（`_failed` 后缀），否则 output/ 会被下一条任务清空，
    用户连排查用的 srt/xlsx/日志都拿不到。没有语音而跳过的用 `_skipped`，
    仅完成 ASR / 余额不足中断的用 `_asr`，与真正的失败区分开。
    """
    work = Path(workspace)
    base = sanitize_name(Path(source).stem)
    if skipped:
        base += "_skipped"
    elif asr_only:
        base += "_asr"
    elif failed:
        base += "_failed"
    target = _result_target(base)
    if target.exists():
        # v4.3.19：同一视频重跑/重配复用同一个结果目录，先清空旧产物
        if _is_within(Path(source).resolve(), target.resolve()):
            raise RuntimeError("源视频位于结果目录内，不能清空该结果目录")
        if target.is_dir():
            shutil.rmtree(target)
        else:
            target.unlink()
    details = target / RESULT_DETAILS_DIR
    details.mkdir(parents=True, exist_ok=True)
    skip_video = _direct_write_source()

    for pattern in ARTIFACT_PATTERNS:
        for item in work.glob(pattern):
            if skip_video and item.suffix.lower() == ".mp4":
                continue
            if item.is_file():
                shutil.copy2(item, details / item.name)
    _archive_dubbing(work, details)

    # 顶部只放一个“翻译在上、原文在下”的双语字幕，文件名跟视频同名，方便播放器自动挂载
    bilingual = details / "trans_src.srt"
    if bilingual.is_file():
        shutil.copy2(bilingual, target / f"{sanitize_name(Path(source).stem)}.srt")

    result.result_dir = str(target)
    metadata = details / "task.json"
    payload = result.as_dict()
    payload["video_stored"] = not skip_video
    metadata.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    if not failed and not skipped and not asr_only:
        stale_asr = results_root() / f"{sanitize_name(Path(source).stem)}_asr"
        if stale_asr.is_dir() and not _is_within(Path(source).resolve(), stale_asr.resolve()):
            shutil.rmtree(stale_asr, ignore_errors=True)
    return target


def copy_bilingual_to_source(source: Path, subtitle: Path) -> Optional[Path]:
    """把选定的字幕复制到视频同目录、同名 `.srt`；返回目标路径（源字幕不存在则 None）。"""
    subtitle = Path(subtitle)
    if not subtitle.is_file():
        return None
    target = Path(source).with_suffix(".srt")
    if target.resolve() == subtitle.resolve():
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(subtitle, target)
    return target


def copy_subtitle_if_enabled(source: Path, result: TaskResult, workspace: str,
                             log=print) -> Optional[Path]:
    """按设置把 `trans_src`/`src_trans`/`trans` 复制回视频原目录；失败只记日志，不影响任务。"""
    if not bool(load_key_or("subtitle.copy_to_source_dir", False)):
        return None
    which = str(load_key_or("subtitle.copy_to_source_which", "trans_src") or "trans_src")
    if which not in ("trans_src", "src_trans", "trans"):
        which = "trans_src"
    base = Path(result.result_dir) / RESULT_DETAILS_DIR if result.result_dir else Path(workspace)
    subtitle = base / f"{which}.srt"
    if not subtitle.is_file():
        subtitle = Path(workspace) / f"{which}.srt"
    try:
        target = copy_bilingual_to_source(source, subtitle)
    except Exception as error:  # noqa: BLE001 - 复制失败不应让任务失败
        log(f"[warn] 字幕复制到视频目录失败：{type(error).__name__}: {error}")
        return None
    if target is None:
        log(f"[warn] 没找到 {which}.srt，跳过复制回视频目录")
        return None
    log(f"字幕已复制到视频目录：{target}")
    return target

def _format_elapsed(seconds: float) -> str:
    total = max(0, int(round(float(seconds or 0))))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"

def _archive_dubbing(workspace: Path, details: Path) -> None:
    """把配音音轨、字幕、TTS 缓存片段收进 results/<名>/details/dubbing/。"""
    source = Path(workspace) / "dubbing"
    if not source.is_dir():
        return
    target = details / "dubbing"
    temp = details / "dubbing.tmp"
    shutil.rmtree(temp, ignore_errors=True)
    temp.mkdir(parents=True, exist_ok=True)
    for name in ("dub.wav", "dub.srt", "dubbing.json", "manifest.json"):
        path = source / name
        if path.is_file():
            shutil.copy2(path, temp / name)
    clips = source / "clips"
    if clips.is_dir():
        (temp / "clips").mkdir()
        for clip in clips.glob("*.wav"):
            shutil.copy2(clip, temp / "clips" / clip.name)
    shutil.rmtree(target, ignore_errors=True)
    temp.replace(target)


def _remove_result_videos(details: Path) -> None:
    """直接写回原视频时，结果目录不再保留任何成片（含旧版遗留的 .prev）。"""
    for path in list(Path(details).glob("*.mp4")):
        if path.is_file():
            path.unlink()


def _replace_result_video(destination: Path, video_path: Path) -> None:
    """更新结果目录成片：直接替换，不保留 .prev 旧成片。"""
    if Path(video_path).resolve() == Path(destination).resolve():
        return
    if destination.exists():
        destination.unlink()
    previous = destination.with_name(destination.stem + ".prev.mp4")
    if previous.exists():
        previous.unlink()
    _materialize(Path(video_path), destination)


def _promote_result_dir(target: Path) -> Path:
    """把 `<名>_failed` 结果目录改回 `<名>`（重新配音成功后调用）。

    Windows 上目录里仍有文件被占用时 rename 会失败；这时保持原名，不影响结果。
    """
    name = Path(target).name
    if not name.endswith("_failed"):
        return Path(target)
    promoted = Path(target).with_name(name[: -len("_failed")])
    if promoted.exists():
        return Path(target)
    try:
        Path(target).rename(promoted)
    except OSError:
        return Path(target)
    return promoted


def _finalize_redub(source: Path, subtitle: Path, result_dir: Optional[Path],
                    video_path: Path, seconds: float, overwrite: bool) -> Path:
    """把重配结果写回既有结果目录：新成片、dub.srt、dubbing.json、redub.json。"""
    target = Path(result_dir) if result_dir else results_root() / sanitize_name(source.stem)
    details = target / RESULT_DETAILS_DIR
    details.mkdir(parents=True, exist_ok=True)
    stem = sanitize_name(source.stem)
    destination = details / f"{stem}.mp4"
    if overwrite:
        _remove_result_videos(details)
    else:
        _replace_result_video(destination, Path(video_path))
    _archive_dubbing(Path("output"), details)
    for legacy in ("dub.srt", "dubbing.json"):
        path = details / legacy
        if path.is_file():
            path.unlink()
    subtitle = Path(subtitle)
    top_level = target / f"{stem}.srt"
    if subtitle.is_file() and subtitle.resolve() == top_level.resolve():
        # 用户改的是归档顶层双语字幕：同步回 details，避免下次默认选到旧文件
        shutil.copy2(subtitle, details / "trans_src.srt")
    elif subtitle.is_file() and subtitle.name == "trans_src.srt" and subtitle.parent == details:
        shutil.copy2(subtitle, top_level)
    if subtitle.is_file() and subtitle.resolve().parent != details.resolve():
        destination_subtitle = details / "redub_source.srt"
        shutil.copy2(subtitle, destination_subtitle)
        os.utime(destination_subtitle, None)  # 保持“最近改过”的排序
    metadata = {
        "source": str(source),
        "subtitle": str(subtitle),
        "video": str(video_path),
        "result_dir": str(target),
        "seconds": round(seconds, 1),
        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "track_mode": str(load_key_or("dubbing.track_mode", "auto") or "auto"),
        "replace_track": load_key_or("dubbing.replace_track", 2),
        "overwrite_source": bool(overwrite),
        "video_stored": not overwrite,
    }
    promoted = _promote_result_dir(target)
    if promoted != target:
        # 重新配音成功：把旧的 `<名>_failed` 目录改回 `<名>`，避免界面上显示“失败”
        details = promoted / RESULT_DETAILS_DIR
        metadata["result_dir"] = str(promoted)
    (details / "redub.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
    return promoted


def run_dubbing_task(
    source: str | Path,
    subtitle_path: str | Path,
    *,
    result_dir: str | Path | None = None,
    progress: Optional[Callable[[float, str], None]] = None,
    log: Callable[[str], None] = print,
    on_runner=None,
    workspace: str = "output",
    overwrite: Optional[bool] = None,
) -> TaskResult:
    """只重新合成配音：读取既有字幕表/SRT，不重新转录或翻译。

    - ``source``：原视频（或结果目录里的成片）；
    - ``subtitle_path``：results 里的 xlsx / SRT，或用户手改后的字幕；
    - ``result_dir``：写回哪个结果目录；None 则新建 ``results/<视频名>``；
    - ``overwrite``：None 时沿用 ``dubbing.overwrite_source``。
    """
    from core.dubbing import timeline as dubbing
    from core.task_runner import TaskRunner

    source = Path(source)
    subtitle = Path(subtitle_path)
    result = TaskResult(source=str(source), video=source.name)
    started = time.time()
    if not source.is_file():
        result.error = f"视频不存在：{source}"
        return result
    if not subtitle.is_file():
        result.error = f"字幕不存在：{subtitle}"
        return result
    if not bool(load_key_or("dubbing.enabled", False)):
        result.error = "配音未启用（dubbing.enabled=false）"
        return result

    _log_lines: List[str] = []
    _raw_log = log

    def log(message):  # noqa: F811 - 同时落盘为 redub.log
        _raw_log(message)
        _log_lines.append(str(message))

    try:
        media, _ = prepare_workspace(source, workspace=workspace)
    except Exception as error:  # noqa: BLE001
        result.error = f"准备工作区失败：{type(error).__name__}: {error}"
        result.seconds = time.time() - started
        log(result.error)
        return result
    effective_overwrite = (bool(load_key_or("dubbing.overwrite_source", False))
                           if overwrite is None else bool(overwrite))
    if result_dir and _is_within(Path(source).resolve(), Path(result_dir).resolve()):
        # 输入就是结果目录里的成片：禁止原地覆盖，避免把自己读坏
        effective_overwrite = False
        log("源视频位于结果目录内，已改为输出新成片（不覆盖输入文件）")
    try:
        rows = dubbing.load_subtitle_rows(subtitle)
        dubbing.write_subtitle_table(rows)
        log(f"重新配音：{len(rows)} 条字幕，来源 {subtitle}")
        log(f"视频：{media}")
    except Exception as error:  # noqa: BLE001
        result.error = f"读取字幕失败：{type(error).__name__}: {error}"
        result.seconds = time.time() - started
        log(result.error)
        return result

    output: dict[str, Optional[Path]] = {"path": None}
    cache_dir = (Path(result_dir) / RESULT_DETAILS_DIR / "dubbing") if result_dir else None

    def dub_step() -> None:
        output["path"] = dubbing.run_dubbing(Path(media), log=log,
                                             overwrite=effective_overwrite,
                                             cache_dir=cache_dir)

    try:
        runner = TaskRunner()
        if on_runner is not None:
            on_runner(runner)
        runner.start([("配音（重新合成）", dub_step)])
        last = -1.0
        while runner.is_active:
            fraction = runner.progress
            if progress is not None and abs(fraction - last) > 1e-6:
                progress(fraction, runner.current_label or "配音")
                last = fraction
            time.sleep(0.2)
        runner.wait(timeout=5)

        if runner.state == "completed" and output["path"] is not None:
            result.ok = True
            if progress is not None:
                progress(1.0, "完成")
        elif runner.state == "stopped":
            result.error = "已停止"
            result.error_step = runner.current_label or ""
        elif runner.state == "completed":
            result.error = "配音未生成（请检查 dubbing.enabled 与音轨设置）"
        else:
            result.error = runner.error_msg or "重新配音失败"
            result.error_step = runner.current_label or ""
    except Exception as error:  # noqa: BLE001
        result.error = f"{type(error).__name__}: {error}"

    result.seconds = time.time() - started
    if result.ok and output["path"] is not None:
        try:
            result.result_dir = str(_finalize_redub(
                source, subtitle, Path(result_dir) if result_dir else None,
                Path(output["path"]), result.seconds, effective_overwrite))
            log(f"配音结果已更新：{result.result_dir}")
        except Exception as error:  # noqa: BLE001
            result.ok = False
            result.error = f"写回结果目录失败：{type(error).__name__}: {error}"
            log(result.error)
    try:
        log_path = Path(workspace) / "redub.log"
        log_path.write_text("\n".join(_log_lines), encoding="utf-8")
        if result.result_dir:
            details = Path(result.result_dir) / RESULT_DETAILS_DIR
            if details.is_dir():
                shutil.copy2(log_path, details / "redub.log")
    except OSError:
        pass
    _cleanup_staging(workspace)
    return result


def run_task(
    source: str | Path,
    *,
    progress: Optional[Callable[[float, str], None]] = None,
    on_text: Optional[Callable[[float, int], None]] = None,
    on_trans_text: Optional[Callable[[float, int, int], None]] = None,
    log: Callable[[str], None] = print,
    on_runner=None,
    workspace: str = "output",
    archive: bool = True,
    asr_only: bool = False,
) -> TaskResult:
    """跑完一个视频（阻塞，直到完成/停止/失败）。GUI 在后台线程里调用它。

    ``on_text(duration, chars)`` 在原文出现后回调一次（ASR/字幕落盘后），
    ``on_trans_text(duration, chars, trans_chars)`` 在译文出现后回调一次（进入配音前），
    让界面能用真实文本量刷新估算；回调失败不影响任务。
    """
    from core import pricing
    from core.task_runner import TaskRunner

    source = Path(source)
    result = TaskResult(source=str(source), video=source.name)
    started = time.time()
    _log_lines = []
    _raw_log = log

    def log(message):  # noqa: F811 - 同时落盘，供结果目录里的 run.log 使用
        _raw_log(message)
        _log_lines.append(str(message))

    prepared = False
    try:
        media, media_type = prepare_workspace(source, workspace=workspace)
        prepared = True
        result.video = Path(media).name
        pricing.start_video(Path(media).name)
        import easy_util as _eu
        _eu.start_time = started  # 让 step6 的"耗时"显示真实值（无头运行时原本是 0）
        log(f"开始处理：{source.name}（{media_type}）")
        try:  # 时长探测失败不影响任务，只是估算列显示“-”
            # 用估算模块的带缓存版本：入队时 DurationWorker 已经探测过的时长
            # 这里直接复用，避免对网络盘/外置盘再跑一次 ffprobe。
            from app import duration_estimate

            result.duration = duration_estimate.probe_media_duration(media)
        except Exception:  # noqa: BLE001
            result.duration = 0.0
    except Exception as error:  # noqa: BLE001 - 准备失败直接回报
        result.error = f"准备输入失败：{type(error).__name__}: {error}"
        result.seconds = time.time() - started
        log(result.error)
        return result

    # 记录“这次运行用的是哪套设置”，供时长估算区分配音/仅转录/压制等组合。
    try:
        from app import duration_estimate

        run_profile = duration_estimate.current_profile()
    except Exception:  # noqa: BLE001
        run_profile = {}

    text_reported = {"src": False, "trans": False}

    def maybe_report_text() -> None:
        """原文/译文 SRT 一旦出现，就用真实字数回调界面（各自只回调一次）。"""
        try:
            from app import duration_estimate

            if not text_reported["src"]:
                subtitle = Path(workspace) / "src.srt"
                if subtitle.is_file():
                    chars = duration_estimate.srt_text_chars(subtitle)
                    if chars > 0:
                        result.chars = chars
                        text_reported["src"] = True
                        if on_text is not None:
                            try:
                                on_text(result.duration, chars)
                            except Exception:  # noqa: BLE001 - 界面回调失败不能影响任务
                                pass

            if not text_reported["trans"]:
                trans_sub = Path(workspace) / "trans.srt"
                if trans_sub.is_file():
                    trans_chars = duration_estimate.srt_text_chars(trans_sub)
                    if trans_chars > 0:
                        result.trans_chars = trans_chars
                        text_reported["trans"] = True
                        if on_trans_text is not None:
                            try:
                                on_trans_text(result.duration, result.chars, trans_chars)
                            except Exception:  # noqa: BLE001
                                pass
        except Exception:  # noqa: BLE001
            return

    try:
        steps = build_steps(log, asr_only=asr_only)
        asr_done = {"ok": False}

        def timed(label: str, func):
            def wrapped():
                step_started = time.time()
                succeeded = False
                try:
                    func()
                    succeeded = True
                finally:
                    result.step_seconds[label] = time.time() - step_started
                    if succeeded and "转录" in str(label):
                        asr_done["ok"] = True
                    maybe_report_text()

            return wrapped

        timed_steps = [(label, timed(label, func)) for label, func in steps]
        runner = TaskRunner()
        if on_runner is not None:
            on_runner(runner)
        log("步骤：" + " → ".join(label for label, _ in steps))
        runner.start(timed_steps)

        last = -1.0
        while runner.is_active:
            fraction = runner.progress
            if progress is not None and abs(fraction - last) > 1e-6:
                progress(fraction, runner.current_label or "准备中")
                last = fraction
            time.sleep(0.2)
        runner.wait(timeout=5)

        if runner.state == "completed":
            if asr_only:
                result.ok = False
                result.asr_only = True
                result.asr_completed = True
                result.error = (
                    "LLM 账户余额不足，仅完成 ASR 并已写入本地缓存；充值后点「开始」继续翻译"
                )
                if progress is not None:
                    progress(0.25, "仅完成ASR")
            else:
                result.ok = True
                if progress is not None:
                    progress(1.0, "完成")
        elif runner.state == "skipped":
            result.skipped = True
            result.error = runner.skip_reason or "没有可处理的内容，已跳过"
            result.error_step = runner.current_label or ""
            if progress is not None:
                progress(1.0, "已跳过")
        elif runner.state == "insufficient_balance":
            result.insufficient_balance = True
            result.asr_completed = bool(asr_done["ok"])
            result.error = runner.balance_error or runner.error_msg or "LLM API 账户余额不足"
            result.error_step = runner.current_label or ""
            if progress is not None:
                progress(0.25 if result.asr_completed else 0.0, "余额不足")
        elif runner.state == "stopped":
            result.error = "已停止"
            result.error_step = runner.current_label or ""
        else:
            result.error = runner.error_msg or "处理失败"
            result.error_step = runner.current_label or ""
        result.amount = pricing.active_ledger().amount
    except Exception as error:  # noqa: BLE001 - 兜底，避免后台线程静默死掉
        result.error = f"{type(error).__name__}: {error}"

    # 保险：即使最后一步之后才落盘 src.srt，也再检查一次真实字数。
    maybe_report_text()

    # ffprobe 读不到时长（网络盘超时/文件异常）时，用本次产出的字幕结束时间兜底，
    # 至少让列表的“视频时长/速度”和估算历史有值。
    if result.duration <= 0:
        try:
            from app import duration_estimate

            for name in ("src.srt", "trans.srt", "trans_src.srt"):
                subtitle = Path(workspace) / name
                if subtitle.is_file():
                    result.duration = duration_estimate.srt_end_seconds(subtitle)
                    if result.duration > 0:
                        break
        except Exception:  # noqa: BLE001
            pass

    result.seconds = time.time() - started

    # 在 archive_results() 之前先汇总配音耗时、ASR 缓存命中与算力遥测，保证 task.json 落盘完整。
    if not result.dubbing_seconds:
        for label, seconds in (result.step_seconds or {}).items():
            if "配音" in str(label):
                result.dubbing_seconds += max(0.0, float(seconds or 0))
    asr_step_seconds = sum(
        max(0.0, float(seconds or 0))
        for label, seconds in (result.step_seconds or {}).items()
        if "转录" in str(label)
    )
    if 0 < asr_step_seconds < 3.0 and result.duration > 30.0:
        result.asr_cache_hit = True

    dub_groups = 0
    dub_cache_hits = 0
    dub_json_path = Path(workspace) / "dubbing" / "dubbing.json"
    if dub_json_path.is_file():
        try:
            dub_meta = json.loads(dub_json_path.read_text(encoding="utf-8"))
            if isinstance(dub_meta, dict):
                dub_groups = int(dub_meta.get("groups") or 0)
                tts_cache = dub_meta.get("tts_cache") if isinstance(dub_meta.get("tts_cache"), dict) else {}
                dub_cache_hits = int(tts_cache.get("hits") or 0)
                if dub_meta.get("execution_mode"):
                    run_profile["dubbing_execution_mode"] = str(dub_meta["execution_mode"]).lower()
                if dub_meta.get("colab_model"):
                    run_profile["dubbing_colab_variant"] = str(dub_meta["colab_model"]).lower()
                telem = dub_meta.get("telemetry")
                if isinstance(telem, dict) and telem:
                    result.dubbing_telemetry = dict(telem)
        except (OSError, ValueError, TypeError):
            pass

    try:
        pricing.write_report(video=result.video, duration=f"{int(result.seconds)}s")
    except Exception:
        pass

    if prepared:
        try:
            (Path(workspace) / "run.log").write_text("\n".join(_log_lines), encoding="utf-8")
        except OSError:
            pass

    if archive and prepared:
        try:
            asr_archived = bool(result.asr_only or result.insufficient_balance)
            result.result_dir = str(archive_results(
                source, result, workspace=workspace,
                failed=not result.ok and not result.skipped and not asr_archived,
                skipped=result.skipped,
                asr_only=asr_archived))
            log(f"产物已归档：{result.result_dir}")
        except Exception as error:  # noqa: BLE001
            log(f"归档失败：{type(error).__name__}: {error}")

    if (not result.dubbing_seconds and result.ok and run_profile.get("dubbing")
            and result.result_dir):
        try:
            from app import duration_estimate

            result.dubbing_seconds = duration_estimate.clip_span(
                Path(result.result_dir) / RESULT_DETAILS_DIR / "dubbing" / "clips")
        except Exception:  # noqa: BLE001
            result.dubbing_seconds = 0.0

    # 成功任务才进历史（失败/停止的耗时没有统计意义）。写盘失败不能影响出片。
    if result.ok:
        try:
            from app import duration_estimate

            duration_estimate.record_completion(
                source=source,
                seconds=result.seconds,
                duration=result.duration,
                chars=result.chars,
                dubbing_seconds=result.dubbing_seconds,
                profile=run_profile,
                result_dir=result.result_dir,
                trans_chars=result.trans_chars,
                groups=dub_groups,
                tts_cache_hits=dub_cache_hits,
                step_seconds=result.step_seconds,
                asr_cache_hit=result.asr_cache_hit,
                dubbing_telemetry=result.dubbing_telemetry,
            )
        except Exception as error:  # noqa: BLE001
            log(f"[warn] 记录时长估算样本失败：{type(error).__name__}: {error}")

    if result.ok:
        copy_subtitle_if_enabled(source, result, workspace, log)
        log(f"完成：{source.name}（{_format_elapsed(result.seconds)}，约 {result.amount:.3f} 元）")
    elif result.skipped:
        log(f"跳过：{source.name}（{result.error}）")
    elif result.insufficient_balance:
        asr_note = "（ASR 已缓存，充值后可跳过转录直接翻译）" if result.asr_completed else ""
        log(f"余额不足暂停：{source.name}：{result.error}{asr_note}")
    elif result.asr_only:
        log(f"仅完成ASR：{source.name}（已写入本地缓存，充值后点「开始」继续翻译）")
    else:
        log(f"失败：{source.name}：{result.error}")
    _cleanup_staging(workspace)
    return result
