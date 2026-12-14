import os
import sys
import json
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import warnings
warnings.filterwarnings("ignore")

import functools

import torch


# ---------------------------------------------------------------- torch.load 兼容垫片
# torch ≥ 2.6 把 torch.load 的 weights_only 默认值从 False 改成了 True。
# WhisperX 3.8 的 VAD 走 pyannote-audio 4，而 pyannote 的 checkpoint 里含
# omegaconf 对象（OmegaConf / ListConfig），会被 weights_only=True 的
# unpickler 按"安全机制"拒掉，报 UnpicklingError。上游
# core/asr_backend/whisperX_local.py 顶部就是这段垫片。
#
# 必须在 `import whisperx` **之前**打上：whisperx 在 import 期就会
# import pyannote.audio，之后任何一次 torch.load 调用都要走这里。
#
# 只包一层、只改默认值：调用方显式传 weights_only=True 时依然尊重，
# 所以并不会削弱"我们主动要求安全加载"的路径。
#: 按语种给 Whisper 的中性 initial_prompt —— 目的只是让输出**带标点**。
#: 句子必须与视频内容无关，否则模型会"顺着提示词续写"。
_INITIAL_PROMPTS = {
    "ja": "こんにちは。今日はいい天気ですね。",
    "zh": "大家好，今天我们来讲一个话题。",
    "en": "Hello, and welcome. Today we are going to talk about something.",
    "ko": "안녕하세요. 오늘은 날씨가 좋네요.",
    "es": "Hola, ¿qué tal? Hoy hace buen tiempo.",
    "fr": "Bonjour. Aujourd'hui, il fait beau.",
    "de": "Hallo. Heute ist das Wetter schön.",
    "it": "Ciao. Oggi il tempo è bello.",
    "pt": "Olá. Hoje o tempo está bom.",
    "ru": "Здравствуйте. Сегодня хорошая погода.",
}


def default_initial_prompt(language) -> str:
    """按语种取中性的 initial_prompt；未知语种返回空串（＝历史行为）。"""
    return _INITIAL_PROMPTS.get(str(language or "").strip().lower(), "")


def _patch_torch_load_weights_only():
    original = torch.load
    if getattr(original, "_videolingo_weights_only_shim", False):
        return original

    @functools.wraps(original)
    def patched(*args, **kwargs):
        kwargs.setdefault("weights_only", False)
        return original(*args, **kwargs)

    patched._videolingo_weights_only_shim = True
    torch.load = patched
    return original


_patch_torch_load_weights_only()

import whisperx
from whisperx.audio import load_audio as _whisperx_load_audio
from typing import Dict
import librosa
from rich import print as rprint
import subprocess
import tempfile
import time
import gc
import numpy as np

from core.config_utils import load_key, load_key_or
import easy_util as eu
from core.task_runner import SkipTask
from core import align_model as align_model_utils
from core.all_whisper_methods import transcription_cache
from core.all_whisper_methods.demucs_vl import demucs_main, RAW_AUDIO_FILE, VOCAL_AUDIO_FILE
from core.all_whisper_methods.whisperX_utils import process_transcription, convert_video_to_audio, split_audio, save_results, save_language, compress_audio, compute_normalization_gain, CLEANED_CHUNKS_EXCEL_PATH
from core.step1_input import find_media_file
from core.asr_router import resolve_backend, normalize_language, configured_backend
from core.subprocess_utils import run_hidden
from core.vram_utils import detect_and_reclaim_main_process_vram, reclaim_torch_cuda_vram


#: 本次运行选定的后端（transcribe() 里设置，分段调用时复用，避免每段重复探测）
_ACTIVE_BACKEND = None

# 注意：`ENHANCED_VOCAL_PATH` 只在 demucs=true 时被 enhance_vocals() 使用。
MODEL_DIR = load_key("model_dir")
WHISPER_FILE = "output/audio/for_whisper.mp3"
ENHANCED_VOCAL_PATH = "output/audio/enhanced_vocals.mp3"

# 把实际生效的 whisperx 版本打进日志：升级到 3.8 之后，出问题时第一件要
# 确认的就是"跑的到底是哪一版"（旧环境的 3.2 与 3.8 的 API/行为都不同）。
#
# ⚠️ 别写 `getattr(whisperx, '__version__', '未知版本')`：上游 whisperx **不定义**
# 这个属性（2026-09-20 实测 3.8.6：属性缺失），那样写这行日志永远显示"未知版本"，
# 而版本其实一直在发行元数据里（`whisperx-3.8.6.dist-info`）。
# easy_util.package_version 先看属性、再看 importlib.metadata，见其 docstring。
rprint(f"[cyan]🔧 whisperx {eu.package_version('whisperx', whisperx) or '未知版本'} | "
       f"torch {torch.__version__} | "
       f"weights_only 垫片：{'已启用' if getattr(torch.load, '_videolingo_weights_only_shim', False) else '未启用'}[/cyan]")

# 镜像探测结果缓存：同一进程只探测一次。
# 原实现把探测放在 transcribe_audio_with_whisper() 里，而该函数是按音频分段
# 反复调用的（长视频几十段），于是每一段都要 ping 两个域名、最坏各等 3 秒。
_HF_ENDPOINT_CACHE = None

def check_hf_mirror() -> str:
    """探测并返回最快的 HuggingFace 镜像（同进程只探测一次）。

    若用户已显式设置 HF_ENDPOINT，则直接尊重该值、不做探测。
    """
    global _HF_ENDPOINT_CACHE
    if _HF_ENDPOINT_CACHE is not None:
        return _HF_ENDPOINT_CACHE

    preset = os.environ.get('HF_ENDPOINT', '').strip()
    if preset:
        rprint(f"[cyan]🌐 Using preset HF_ENDPOINT:[/cyan] {preset}")
        _HF_ENDPOINT_CACHE = preset
        return _HF_ENDPOINT_CACHE

    mirrors = {
        'Official': 'huggingface.co',
        'Mirror': 'hf-mirror.com'
    }
    fastest_url = f"https://{mirrors['Official']}"
    best_time = float('inf')
    rprint("[cyan]🔍 Checking HuggingFace mirrors...[/cyan]")
    for name, domain in mirrors.items():
        try:
            if os.name == 'nt':
                cmd = ['ping', '-n', '1', '-w', '3000', domain]
            else:
                cmd = ['ping', '-c', '1', '-W', '3', domain]
            start = time.time()
            result = run_hidden(cmd, capture_output=True, text=True, errors="replace")
            response_time = time.time() - start
            if result.returncode == 0:
                if response_time < best_time:
                    best_time = response_time
                    fastest_url = f"https://{domain}"
                rprint(f"[green]✓ {name}:[/green] {response_time:.2f}s")
        except:
            rprint(f"[red]✗ {name}:[/red] Failed to connect")
    if best_time == float('inf'):
        rprint("[yellow]⚠️ All mirrors failed, using default[/yellow]")
    rprint(f"[cyan]🚀 Selected mirror:[/cyan] {fastest_url} ({best_time:.2f}s)")
    _HF_ENDPOINT_CACHE = fastest_url
    return _HF_ENDPOINT_CACHE

# 一个可用的本地 whisper 模型目录必须同时具备这三个非空文件。
# 只判断 os.path.exists(目录) 会让"下载到一半"的目录通过检查，
# 之后 whisperx 要么重新联网、要么抛出难以定位的错误。
_REQUIRED_MODEL_FILES = ("config.json", "model.bin", "tokenizer.json")


def _complete_model_directory(path: str) -> bool:
    if not os.path.isdir(path):
        return False
    for name in _REQUIRED_MODEL_FILES:
        candidate = os.path.join(path, name)
        if not os.path.isfile(candidate) or os.path.getsize(candidate) == 0:
            return False
    return True


def load_whisper_model_name(language: str) -> str:
    """中文强制使用带标点的 Belle 模型，其余用配置里的模型名。"""
    if language == 'zh':
        return "Huan69/Belle-whisper-large-v3-zh-punct-fasterwhisper"
    return load_key("whisper.model")


def resolve_whisper_model(model_name: str, model_dir: str) -> str:
    """决定交给 whisperx 的模型标识。

    优先用本地已下载且**完整**的目录（避免重复联网 / 避免半成品目录），
    否则返回原始名字，由 whisperx 下载到 model_dir。
    """
    # 先看模型管理器登记过的本地副本（含 HF 缓存里的 snapshot）
    try:
        from core.asr_models import local_whisper_path

        managed = local_whisper_path(model_name)
        if managed is not None:
            rprint(f"[green]📥 Loading local WHISPER model (managed):[/green] {managed} ...")
            return str(managed)
    except Exception:
        pass

    candidates = []
    if os.path.isdir(model_name):
        candidates.append(model_name)  # 调用方直接给了路径
    candidates.append(os.path.join(model_dir, model_name))  # 约定的本地缓存目录

    for candidate in candidates:
        if _complete_model_directory(candidate):
            rprint(f"[green]📥 Loading local WHISPER model:[/green] {candidate} ...")
            return candidate

    for candidate in candidates:
        if os.path.isdir(candidate):
            rprint(f"[yellow]⚠️ 本地模型目录不完整（缺少 {'/'.join(_REQUIRED_MODEL_FILES)} 之一），"
                   f"将重新获取：{candidate}[/yellow]")
    rprint(f"[green]📥 Using WHISPER model from HuggingFace:[/green] {model_name} ...")
    return model_name


def transcribe_audio_with_whisper(audio_file: str, start: float, end: float) -> Dict:
    """
    使用WhisperX转录音频

    Args:
        audio_file: 音频文件路径
        start: 开始时间（秒）
        end: 结束时间（秒）

    Returns:
        dict: 转录结果
    """
    os.environ['HF_ENDPOINT'] = check_hf_mirror()
    WHISPER_LANGUAGE = load_key("whisper.language")
    device = "cuda" if torch.cuda.is_available() else "cpu"
    rprint(f"🚀 Starting WhisperX using device: {device} ...")

    if device == "cuda":
        gpu_mem = torch.cuda.get_device_properties(0).total_memory / (1024**3)
        batch_size = 16 if gpu_mem > 8 else 2
        compute_type = "float16" if torch.cuda.is_bf16_supported() else "int8"
        rprint(f"[cyan]🎮 GPU memory:[/cyan] {gpu_mem:.2f} GB, [cyan]📦 Batch size:[/cyan] {batch_size}, [cyan]⚙️ Compute type:[/cyan] {compute_type}")
    else:
        batch_size = 1
        compute_type = "int8"
        rprint(f"[cyan]📦 Batch size:[/cyan] {batch_size}, [cyan]⚙️ Compute type:[/cyan] {compute_type}")
    rprint(f"[green]▶️ Starting WhisperX for segment {start:.2f}s to {end:.2f}s...[/green]")
    
    model = None
    model_a = None
    audio_tensor = None
    try:
        model_name = load_whisper_model_name(WHISPER_LANGUAGE)
        model_name = resolve_whisper_model(model_name, MODEL_DIR)

        vad_options = {"vad_onset": 0.500,"vad_offset": 0.363}
        # Whisper 的标点风格高度依赖 initial_prompt：留空时日语几乎不出「、」「。」
        # （2026-09-20 实测：一支 6 分钟视频只有 27 个「。」、50 个「、」）→ 下游 step3 的
        # 标点/接续切分几乎没有边界可用，最后只能按显示宽度硬切，出现"一句话被切成两半、
        # 前半接上一条后半接下一条"。这里按语种给一句**中性**示例（与视频内容无关，
        # 避免模型顺着提示词续写）。要关掉/自定义：`whisper.initial_prompt`（留空=旧行为）。
        asr_options = {"temperatures": [0],
                       "initial_prompt": (load_key_or("whisper.initial_prompt", "")
                                          or default_initial_prompt(WHISPER_LANGUAGE)),}
        whisper_language = None if 'auto' in WHISPER_LANGUAGE else WHISPER_LANGUAGE
        rprint("[bold yellow]**You can ignore warning of `Model was trained with torch 1.10.0+cu102, yours is 2.0.0+cu118...`**[/bold yellow]")
        model = whisperx.load_model(model_name, device, compute_type=compute_type, language=whisper_language, vad_options=vad_options, asr_options=asr_options, download_root=MODEL_DIR)

        # Create temp file with wav format for better compatibility
        with tempfile.NamedTemporaryFile(suffix='.wav', delete=False) as temp_audio:
            temp_audio_path = temp_audio.name
        
        # Extract audio segment using ffmpeg
        # Ensure minimum duration of 0.5 seconds
        MIN_DURATION = 0.5  # minimum duration in seconds
        duration = end - start
        if duration < MIN_DURATION:
            rprint(f"[yellow]⚠️ Audio segment too short ({duration:.3f}s), extending to {MIN_DURATION}s...[/yellow]")
            end = start + MIN_DURATION
        
        ffmpeg_cmd = f'ffmpeg -y -i "{audio_file}" -ss {start} -t {end-start} -vn -ar 16000 -ac 1 "{temp_audio_path}"'
        rprint(f"[cyan]Executing ffmpeg command: {ffmpeg_cmd}[/cyan]")
        process = run_hidden(
            ffmpeg_cmd, shell=True, capture_output=True, text=True,
            encoding="utf-8", errors="replace")
        
        if process.returncode != 0:
            rprint(f"[red]FFmpeg error: {process.stderr}[/red]")
            raise RuntimeError(f"FFmpeg failed with error: {process.stderr}")
        
        if not os.path.exists(temp_audio_path) or os.path.getsize(temp_audio_path) == 0:
            rprint("[red]FFmpeg output file is empty or does not exist![/red]")
            raise RuntimeError("FFmpeg failed to create output file")
        
        try:
            # whisperx 的音频解码入口。3.8 把它放在 whisperx.audio 下（本模块
            # 顶部已按该路径导入），语义与旧版 whisperx.load_audio 相同：
            # 调用 ffmpeg CLI 解成 16kHz 单声道 float32 numpy。
            audio_numpy = _whisperx_load_audio(temp_audio_path)
            if audio_numpy.size == 0 or len(audio_numpy) < 100:  # 100 samples at 16kHz = 6.25ms
                rprint("[yellow]⚠️ WhisperX load_audio returned empty or too short array, falling back to librosa...[/yellow]")
                audio_numpy, _ = librosa.load(temp_audio_path, sr=16000)
            
            # Ensure numpy array is float32 and not empty
            audio_numpy = audio_numpy.astype(np.float32)
            if audio_numpy.size == 0 or len(audio_numpy) < 100:
                rprint(f"[red]Audio segment too short: {len(audio_numpy)/16000:.6f}s[/red]")
                raise ValueError("Audio segment too short for processing")
            
            # Create tensor version for alignment
            audio_tensor = torch.from_numpy(audio_numpy)
            if audio_tensor.dim() == 1:
                audio_tensor = audio_tensor.unsqueeze(0)
            audio_tensor = audio_tensor.float()
            
            rprint(f"[cyan]Audio numpy shape: {audio_numpy.shape}, dtype: {audio_numpy.dtype}[/cyan]")
            rprint(f"[cyan]Audio tensor shape: {audio_tensor.shape}, dtype: {audio_tensor.dtype}[/cyan]")
            
            # Verify the audio data
            rprint(f"[cyan]Audio duration: {len(audio_numpy)/16000:.3f}s[/cyan]")
            rprint(f"[cyan]Audio range: [{audio_numpy.min():.3f}, {audio_numpy.max():.3f}][/cyan]")
            
        except Exception as e:
            rprint(f"[red]Error loading audio: {str(e)}[/red]")
            raise
        finally:
            # Clean up temp file
            if os.path.exists(temp_audio_path):
                os.unlink(temp_audio_path)

        rprint("[bold green]note: You will see Progress if working correctly[/bold green]")
        result = model.transcribe(audio_numpy, batch_size=batch_size, print_progress=True)

        # Free GPU resources
        model = None
        reclaim_torch_cuda_vram(clear_cublas=True)

        # Save language
        save_language(result['language'])
        if result['language'] == 'zh' and WHISPER_LANGUAGE != 'zh':
            raise ValueError("Please specify the transcription language as zh and try again!")

        # Align whisper output
        # ⚠️ 必须显式传 model_dir（= config 的 model_dir，项目内 _model_cache）：
        #   * 英语走 torchaudio 的 WAV2VEC2_* 管线，它最终调到
        #     torch.hub.load_state_dict_from_url -> 只认 TORCH_HOME；
        #   * 其他语言走 HuggingFace 的 from_pretrained(cache_dir=...) ->
        #     传 None 时落到 transformers 默认缓存。
        # 两者都传项目内路径，才不会下到 C:\Users\<你>\.cache\ 里。
        # （运行期 TORCH_HOME / HF_HOME 已由 runtime_libraries.setup() 指到项目内，
        #   这里再显式传一次，双重保险。）
        #
        # 用 core.align_model 而不是直接调 whisperx：日语/中文/韩语等语种的对齐模型
        # 要联网从 HuggingFace 下，上游遇到网络问题只会抛一句误导性的
        # "could not be found in huggingface"（还把 transformers 吞掉网络错误的
        # "make sure you don't have a local directory with the same name" 一起带上），
        # 而且只试一个端点就放弃。core.align_model 会：本地目录优先 → 官方/hf-mirror
        # 逐个试 → 全失败时给出"去哪下、要哪些文件、放到哪个目录"的明确提示。
        # 见 devdocs/05-guides/05-常见故障排查.md「对齐模型」一节。
        model_a, metadata = align_model_utils.load_align_model(
            language_code=result["language"], device=device, model_dir=MODEL_DIR)
        result = whisperx.align(result["segments"], model_a, metadata, audio_tensor, device, return_char_alignments=False)

        # Free GPU resources again
        model_a = None
        audio_tensor = None
        reclaim_torch_cuda_vram(clear_cublas=True)

        # Adjust timestamps
        for segment in result['segments']:
            segment['start'] += start
            segment['end'] += start
            for word in segment['words']:
                if 'start' in word:
                    word['start'] += start
                if 'end' in word:
                    word['end'] += start
        return result
    except Exception as e:
        rprint(f"[red]WhisperX processing error:[/red] {e}")
        raise
    finally:
        model = None
        model_a = None
        audio_tensor = None
        reclaim_torch_cuda_vram(clear_cublas=True)


def transcribe_audio(audio_file: str, start: float, end: float) -> Dict:
    """转录音频文件：按 `asr.backend` / 识别语言分流到 Qwen 或 whisper。

    返回结构与 whisper 分支一致（`{"segments": [...], "language": "zh"}`），
    下游 process_transcription / 缓存都按同一契约消费。
    """
    backend = _ACTIVE_BACKEND or resolve_backend(load_key_or("whisper.language", ""))

    if backend == "qwen":
        from core import qwen_asr

        # Demucs 开启时：用原始音轨做识别、用人声轨做强制对齐（上游同款双轨）
        vocal_file = VOCAL_AUDIO_FILE if load_key("demucs") else audio_file
        return qwen_asr.transcribe_audio(audio_file, vocal_file, start, end)

    return transcribe_audio_with_whisper(audio_file, start, end)


def enhance_vocals(target_db=-20.0, asr_engine="whisper"):
    """把人声轨归一到合适电平后再送去识别。

    whisper 与 qwen 共用同一条链路：输出 MP3，编码参数不变。
    """
    if not load_key("demucs"):
        return RAW_AUDIO_FILE

    try:
        gain = compute_normalization_gain(VOCAL_AUDIO_FILE, target_db=target_db)
        print(f"[cyan]🎙️ Normalizing vocals by {gain:+.2f}dB (target {target_db}dBFS)[/cyan]")
        ffmpeg_cmd = (
            f'ffmpeg -y -i "{VOCAL_AUDIO_FILE}" '
            f'-filter:a "volume={gain}dB" '
            f'"{ENHANCED_VOCAL_PATH}"'
        )
        run_hidden(ffmpeg_cmd, shell=True, check=True, capture_output=True)
        return ENHANCED_VOCAL_PATH
    except subprocess.CalledProcessError as e:
        print(f"[red]Error enhancing vocals: {e}[/red]")
        return VOCAL_AUDIO_FILE

def _segments_have_text(segments) -> bool:
    """判断 ASR 是否真的识别出了文字（纯音乐/静音会返回空 segments）。

    不同后端字段略有差异：whisper 的 segment 有 `text`，对齐后还有 `words`；
    这里两者都看，避免把“只有空壳 segment”误判成有语音。
    """
    for segment in segments or []:
        if not isinstance(segment, dict):
            continue
        if str(segment.get("text", "") or "").strip():
            return True
        for word in segment.get("words", []) or []:
            if isinstance(word, dict) and str(word.get("word", "") or "").strip():
                return True
    return False


def _save_asr_segments(segments):
    """保留 ASR 自己的 segment 边界，供整段翻译模式使用。"""
    try:
        from pathlib import Path
        path = Path("output/log/asr_segments.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(segments, ensure_ascii=False, default=str), encoding="utf-8")
    except Exception as error:  # noqa: BLE001
        rprint(f"[yellow]⚠️ 保存 ASR 分段失败：{error}[/yellow]")

def _asr_cache_settings() -> Dict:
    """构造参与转录缓存身份的 ASR 设置。

    只放"会实质改变识别结果"的东西：后端、模型、识别语言、是否人声分离。
    不含密钥、文件名与翻译设置。

    ⚠️ 后端与模型必须进缓存键：否则从 whisper 切到 Qwen（或 1.7b↔0.6b）后，
    旧缓存会被当成命中，用户以为换了后端其实还在用旧字幕。
    """
    whisper = load_key("whisper")
    configured_language = whisper.get("language") if isinstance(whisper, dict) else None
    backend = resolve_backend(configured_language)
    settings = {
        "asr_backend": backend,
        "asr_model": (
            load_key_or("asr.qwen_model", "1.7b")
            if backend == "qwen"
            else (whisper.get("model") if isinstance(whisper, dict) else None)
        ),
        "model": whisper.get("model") if isinstance(whisper, dict) else None,
        "language": configured_language,
        "demucs": bool(load_key("demucs")),
    }
    return settings


def transcribe():
    if os.path.exists(CLEANED_CHUNKS_EXCEL_PATH):
        rprint("[yellow]⚠️ Transcription results already exist, skipping transcription step.[/yellow]")
        return

    # step0 准备音频。find_media_file() 同时接受视频与音频输入：
    # 上传音频时不再包成 black_screen.mp4，convert_video_to_audio() 对音频文件
    # 同样适用（ffmpeg 的 -vn 只是丢弃不存在的视频轨）。
    video_file, _media_type = find_media_file()

    # 计价台账：一个视频一份，ask_gpt 每次调用往里记真实 usage
    try:
        from core import pricing

        pricing.start_video(os.path.basename(str(video_file)))
    except Exception:
        pass

    # 内容寻址缓存：命中"完整结果"时连 Demucs 人声分离都一起跳过。
    # 这是 dev 相对上游能多省一步的地方 —— dev 没有配音链路消费 vocal.mp3，
    # 所以缓存命中时根本不需要生成它。
    cache_enabled = load_key_or("whisper.cache", True)
    cache_key = None
    if cache_enabled:
        try:
            cache_key = transcription_cache.cache_key(video_file, _asr_cache_settings())
        except OSError as e:
            rprint(f"[yellow]⚠️ 计算转录缓存键失败，本次不启用缓存: {e}[/yellow]")
            cache_key = None

    if cache_key:
        cached = transcription_cache.read_result(cache_key, "complete")
        if cached:
            segments = cached['result'].get('segments', [])
            if not _segments_have_text(segments):
                _save_asr_segments([])
                raise SkipTask("未检测到人声/字幕文本（可能是纯音乐或静音）")
            rprint("[green]♻️ 命中转录缓存：跳过音频分离与识别，直接复用结果[/green]")
            save_language(cached.get('language'))
            _save_asr_segments(segments)
            df = process_transcription({'segments': segments})
            if df.empty or "text" not in df.columns:
                raise SkipTask("转录结果没有可用的字幕文本")
            save_results(df)
            return

    try:
        from core.dubbing.local_pool import get_local_pool

        low_reserve = bool(load_key_or("dubbing.low_vram_reserve", False))
        backend_cfg = configured_backend()
        qwen_size = str(load_key_or("asr.qwen_model", "1.7b") or "1.7b").strip().lower()
        if backend_cfg != "whisper" and qwen_size == "0.6b":
            needed_mb = 3500.0 if low_reserve else 4200.0
        else:
            needed_mb = 5200.0 if low_reserve else 6500.0

        get_local_pool().ensure_vram_headroom(
            needed_mb=needed_mb,
            device=str(load_key_or("dubbing.device", "cuda:0") or "cuda:0"),
            log=rprint,
        )
    except Exception:
        pass

    convert_video_to_audio(video_file)

    try:
        # step1 Demucs vocal separation:
        if load_key("demucs"):
            demucs_main()

        import contextlib

        qwen_mod = None
        if configured_backend() != "whisper":
            try:
                from core import qwen_asr as qwen_mod
            except Exception:
                qwen_mod = None
        qwen_scope = qwen_mod.keep_models_loaded() if qwen_mod is not None else contextlib.nullcontext()

        with qwen_scope:
            # step2 选择 ASR 后端：默认 auto（ja/ko → whisper，其余 → qwen），也可强制
            # 配置 `asr.backend: qwen|whisper`。语言为 auto 时先用 Qwen 探一次语言再分流。
            backend_language = load_key_or("whisper.language", "")
            if normalize_language(backend_language) is None and configured_backend() == "auto":
                try:
                    if qwen_mod is None:
                        from core import qwen_asr as qwen_mod

                    probed = qwen_mod.detect_language(RAW_AUDIO_FILE, seconds=30)
                    if probed:
                        backend_language = probed
                        rprint(f"[cyan]🌐 语言探测（Qwen, 前 30s）：{probed}[/cyan]")
                except Exception as error:
                    rprint(f"[yellow]⚠️ 语言探测失败，按默认后端继续：{error}[/yellow]")
            asr_engine = resolve_backend(backend_language)
            if asr_engine != "qwen" and qwen_mod is not None:
                # 切到 Whisper 时立刻释放语言探测缓存的 Qwen 模型，避免占显存
                qwen_mod.release_cached_models()

            global _ACTIVE_BACKEND
            _ACTIVE_BACKEND = asr_engine
            rprint(f"[cyan]🔧 ASR backend: {asr_engine}（语言 {backend_language!r}）[/cyan]")

            # whisper 与 qwen 共用同一条音频准备链路（qwen 内部再按需解码）
            choose_audio = enhance_vocals(asr_engine=asr_engine) if load_key("demucs") else RAW_AUDIO_FILE
            whisper_audio = compress_audio(choose_audio, WHISPER_FILE)
            audio_for_split = whisper_audio

            # step3 Extract audio
            segments = split_audio(audio_for_split)

            # step4 Transcribe audio
            all_results = []
            for start, end in segments:
                # 暂停时在此阻塞，停止时抛 StopTask 退出（分段结果已写入缓存，
                # 重新开始时只需补缺失的段）
                eu.check_cancel()

                audio_file_for_transcription = whisper_audio

                # 分段级缓存：长视频中途失败/被中断时，重跑只需补缺失的段
                part = f"{start:.2f}_{end:.2f}"
                if cache_key:
                    cached_part = transcription_cache.read_result(cache_key, part)
                    if cached_part:
                        rprint(f"[cyan]♻️ 复用缓存分段 {part}[/cyan]")
                        all_results.append(cached_part['result'])
                        continue

                result = transcribe_audio(audio_file_for_transcription, start, end)
                if cache_key:
                    transcription_cache.write_result(
                        cache_key, part, result, result.get('language')
                    )
                all_results.append(result)
    finally:
        detect_and_reclaim_main_process_vram(
            threshold_mb=128.0, log=rprint, reason="ASR 转录结束"
        )
    
    # step5 Combine results
    combined_result = {'segments': []}
    for result in all_results:
        combined_result['segments'].extend(result['segments'])

    # 写"完整结果"条目。语言取各分段里第一个非空值。
    language = next((r.get('language') for r in all_results if r.get('language')), None)
    if cache_key:
        transcription_cache.write_result(cache_key, "complete", combined_result, language)

    _save_asr_segments(combined_result['segments'])
    if not _segments_have_text(combined_result['segments']):
        # 有音轨但没有人声（纯音乐/环境音/静音）：不是失败，而是没有可翻译内容。
        # 缓存空结果，重试时快速跳过，不再重跑 90 秒 ASR；不要用音乐误判的语言
        # 改写用户的 whisper.language 设置。
        rprint("[yellow]⚠️ ASR 未识别到任何人声文本，任务标记为「已跳过」[/yellow]")
        raise SkipTask("未检测到人声/字幕文本（可能是纯音乐或静音）")
    if language:
        # Qwen 分支不会自己写 detected_language；下游 prompts 依赖它
        save_language(language)
    # step6 Process df
    df = process_transcription(combined_result)
    if df.empty or "text" not in df.columns:
        raise SkipTask("转录结果没有可用的字幕文本")
    save_results(df)
        
if __name__ == "__main__":
    # Windows 控制台默认是 GBK，本模块会打印 emoji 与中文，直接运行会抛
    # UnicodeEncodeError（实测 `python -m core.step2_asr` 会崩）。
    # rich 的终端编码是首次打印时才决定的，因此在入口处补一次即可修复。
    try:
        import easy_util as _eu
        _eu.ensure_utf8_console()
    except Exception:
        pass
    transcribe()