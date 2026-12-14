import os,sys
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import glob
import json
import re
import subprocess
import threading
import time
from typing import Optional
from core.config_utils import load_key, load_key_or
from core.subprocess_utils import popen_hidden, run_hidden

def sanitize_filename(filename):
    # Remove or replace illegal characters
    filename = re.sub(r'[<>:"/\\|?*]', '', filename)
    # Ensure filename doesn't start or end with a dot or space
    filename = filename.strip('. ')
    # Use default name if filename is empty
    return filename if filename else 'video'

# 纯音频输入：input_manifest.json 里记录 media_type=audio，下游据此跳过压制。
# 历史上曾把音频包成 black_screen.mp4 占位视频；v4 已改为清单标记，这里保留旧名兼容。
AUDIO_PLACEHOLDER_NAME = 'black_screen.mp4'

def is_audio_placeholder(video_file: str) -> bool:
    """判断源文件是否由"上传音频"自动转换而来的黑底占位视频。

    这类文件本身就是一个**可播放的成片**（黑底 + 完整音频，时长与音频一致），
    因此下游不应再用 1 秒黑帧去覆盖它——那会丢掉音频。
    """
    return os.path.basename(video_file).lower() == AUDIO_PLACEHOLDER_NAME

def probe_duration(
    media_file: str,
    timeout: float | None = None,
    *,
    cancel_event: Optional[threading.Event] = None,
) -> float:
    """用 ffprobe 读取媒体时长（秒）。

    不依赖 librosa：`librosa.get_duration(filename=...)` 在 librosa 1.x 已被
    移除，而 ffmpeg/ffprobe 本来就是本项目的硬依赖。

    ``timeout`` 只在后台估算等可降级的场景传：外置盘/网络盘上的 ffprobe 可能
    卡很久，超时应由调用方当成“读不到时长”而不是拖住线程。
    """
    cmd = ['ffprobe', '-v', 'error', '-show_entries', 'format=duration',
           '-of', 'default=nw=1:nk=1', media_file]
    if cancel_event is None:
        # Windows 中文环境默认用 GBK 解码；ffprobe 的 stderr 里可能带 UTF-8 文件名
        # （例如带“–”/重音字符的课程目录），不显式指定会在线程里抛 UnicodeDecodeError。
        result = run_hidden(
            cmd,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout,
        )
        stdout = result.stdout
        stderr = result.stderr
    else:
        if cancel_event.is_set():
            raise RuntimeError("已取消")
        proc = popen_hidden(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        deadline = (time.monotonic() + float(timeout)) if timeout is not None else None
        stdout = ""
        stderr = ""
        try:
            while True:
                if cancel_event.is_set():
                    proc.kill()
                    try:
                        proc.communicate(timeout=1.0)
                    except Exception:
                        pass
                    raise RuntimeError("已取消")
                step_timeout = 0.1
                if deadline is not None:
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        proc.kill()
                        try:
                            proc.communicate(timeout=1.0)
                        except Exception:
                            pass
                        raise subprocess.TimeoutExpired(cmd, timeout)
                    step_timeout = min(0.1, rem)
                try:
                    stdout, stderr = proc.communicate(timeout=step_timeout)
                    break
                except subprocess.TimeoutExpired:
                    continue
        except BaseException:
            if proc.poll() is None:
                proc.kill()
                try:
                    proc.communicate(timeout=1.0)
                except Exception:
                    pass
            raise
    try:
        return float((stdout or '').strip())
    except ValueError:
        raise RuntimeError(
            f"无法用 ffprobe 读取时长：{media_file}（{(stderr or '').strip()[:200]}）"
        )


# ---------------------------------------------------------------- TS 识别 ----
# `.ts` 同时是「MPEG-TS 视频」和「TypeScript 源码」的后缀：只按扩展名过滤，
# 拖一个代码目录进来就会把 .ts 源码当成视频入队（后面时长探测失败、任务报错）。
# MPEG-TS 是定长分包：188 字节裸 TS、192 字节 M2TS（前 4 字节时间戳），包首
# 固定 0x47。读前 1KB 比对同步字节即可判定，不发子进程、不调 ffprobe。
MPEGTS_SUFFIXES = {'.ts', '.m2ts', '.mts'}
_MPEGTS_SYNC = 0x47
#: (包长, 同步字节偏移)
_MPEGTS_LAYOUTS = ((188, 0), (192, 4))
#: 连读多少个同步字节才认；4 个足以让文本误判概率低到可忽略
_MPEGTS_PACKETS = 4
_MPEGTS_HEAD = 192 * _MPEGTS_PACKETS + 8


def looks_like_mpegts(path) -> bool:
    """这个 `.ts`/`.m2ts`/`.mts` 到底是 MPEG-TS 视频，还是同后缀的源码文件？

    同步字节不一定在文件开头（录到一半开始录像的流照样能播），所以在包长
    对齐的前提下向后扫描；连续 4 个同步字节才算视频。文本文件里恰好每隔
    188 字节都是 0x47 几乎不可能，误判可忽略。
    读不到（权限/文件被占）时返回 True：宁可让它在后面探测时报错，也不要
    静默吞掉用户的真实素材。
    """
    try:
        with open(path, 'rb') as handle:
            head = handle.read(_MPEGTS_HEAD)
    except OSError:
        return True
    for stride, skip in _MPEGTS_LAYOUTS:
        last = len(head) - stride * (_MPEGTS_PACKETS - 1)
        for start in range(skip, last):
            if all(head[start + stride * i] == _MPEGTS_SYNC
                   for i in range(_MPEGTS_PACKETS)):
                return True
    return False


def is_supported_video(path, video_exts=None) -> bool:
    """这个文件算不算「可处理的视频」。

    `allowed_video_formats` 是随安装生成的用户配置（`config.yaml` 不进版本库，
    升级时也不会补新键），所以给旧配置加 `ts` 是加不进去的。这里让 MPEG-TS
    家族按**内容**放行：必须通过同步字节校验，同后缀的 TypeScript 源码照样
    进不来，白名单对其它格式的作用不变。
    """
    ext = os.path.splitext(str(path))[1].lower()
    if ext in MPEGTS_SUFFIXES:
        return looks_like_mpegts(path)
    if video_exts is None:
        video_exts = load_key("allowed_video_formats")
    return ext.lstrip('.') in video_exts


# 本流程自己生成的成品，永远不算"待处理的源视频"。
# 旧实现用 `not file.startswith("output/output")` 过滤，方向是错的（两个方向都错）：
#   - 标题以 output 开头的合法输入（如 `output tutorial.mp4`）会被误排除；
#   - 自己生成的 `output/OUTPUT_SUB.MP4`（大写扩展名）反而绕过过滤被当成输入。
# 注意：`black_screen.mp4`（上传音频时包装出的占位视频）是**合法源文件**，不能排除。
GENERATED_VIDEO_NAMES = {"output_sub.mp4", "output_dub.mp4"}

def find_video_files(save_path='output'):
    """定位待处理的源视频，要求 output/ 下恰好一个视频文件。

    为避免"多了一个文件就整条流程跑不起来"，这里的行为是：
      - 0 个 → 抛 FileNotFoundError（提示先用 UI 下载/上传）
      - 1 个 → 返回该文件
      - 多个 → 打印告警并返回**修改时间最新**的那个（旧行为是直接抛错）
    """
    video_exts = load_key("allowed_video_formats")
    video_files = [file for file in glob.glob(save_path + "/*")
                   if os.path.isfile(file) and is_supported_video(file, video_exts)]
    # change \\ to /, this happen on windows
    if sys.platform.startswith('win'):
        video_files = [file.replace("\\", "/") for file in video_files]
    video_files = [
        file for file in video_files
        if os.path.basename(file).lower() not in GENERATED_VIDEO_NAMES
    ]

    if len(video_files) == 0:
        raise FileNotFoundError(
            f"在 {save_path}/ 下没有找到任何支持的视频文件。"
            "请先在页面上下载或上传视频。"
        )
    if len(video_files) > 1:
        video_files = sorted(video_files, key=os.path.getmtime, reverse=True)
        print(f"⚠️ {save_path}/ 下检测到 {len(video_files)} 个视频文件，将使用最新的一个：{video_files[0]}")
        print(f"   其余文件：{video_files[1:]}（如需处理它们，请先归档或移走）")
    return video_files[0]


# ================================================================
# 输入清单（input_manifest.json）
# ================================================================
# 旧做法：上传音频时用 ffmpeg 把它包成一个黑底视频 black_screen.mp4，再走与
# 视频完全相同的流程。代价是多一次转码、多一份磁盘，还要靠文件名特判。
# 现在下载/上传时写一份清单记录"哪个文件是输入、它是音频还是视频"，
# 音频直接按音频处理（见上游 a479d07 / 3b0fbab 的 audio-only flow）。
INPUT_MANIFEST = "input_manifest.json"
GENERATED_AUDIO_NAMES = {"dub.mp3", "normalized_dub.wav"}

def write_input_manifest(media_file: str, media_type: str, save_path='output'):
    """记录本次要处理的输入媒体。"""
    os.makedirs(save_path, exist_ok=True)
    media_path = media_file.replace("\\", "/") if sys.platform.startswith('win') else media_file
    with open(os.path.join(save_path, INPUT_MANIFEST), "w", encoding="utf-8") as f:
        json.dump({"path": media_path, "type": media_type}, f, ensure_ascii=False, indent=2)


def read_input_manifest(save_path='output'):
    """读取输入清单，返回 (路径, 类型)；不可用/已失效时返回 None。"""
    manifest_path = os.path.join(save_path, INPUT_MANIFEST)
    if not os.path.exists(manifest_path):
        return None
    try:
        with open(manifest_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    media_file = data.get("path")
    media_type = data.get("type")
    if media_type not in ("video", "audio") or not media_file or not os.path.exists(media_file):
        return None
    if sys.platform.startswith('win'):
        media_file = media_file.replace("\\", "/")
    return media_file, media_type


def find_audio_files(save_path='output'):
    """定位 output/ 下的源音频（与 find_video_files 同规则）。"""
    audio_files = [
        file for file in glob.glob(save_path + "/*")
        if os.path.isfile(file)
        and os.path.splitext(file)[1][1:].lower() in load_key("allowed_audio_formats")
        and os.path.basename(file).lower() not in GENERATED_AUDIO_NAMES
    ]
    if sys.platform.startswith('win'):
        audio_files = [file.replace("\\", "/") for file in audio_files]
    if not audio_files:
        raise FileNotFoundError(f"在 {save_path}/ 下没有找到任何支持的音频文件。")
    if len(audio_files) > 1:
        audio_files = sorted(audio_files, key=os.path.getmtime, reverse=True)
        print(f"⚠️ {save_path}/ 下检测到 {len(audio_files)} 个音频文件，将使用最新的一个：{audio_files[0]}")
    return audio_files[0]


def find_media_file(save_path='output'):
    """定位待处理的源媒体，返回 (路径, 'video'|'audio')。

    优先用 input_manifest.json（下载/上传时写入，能可靠区分音频与视频）；
    没有清单时按扩展名回退，先找视频再找音频。
    """
    manifest = read_input_manifest(save_path)
    if manifest:
        return manifest
    try:
        return find_video_files(save_path), "video"
    except FileNotFoundError:
        return find_audio_files(save_path), "audio"


def is_audio_only_input(save_path='output') -> bool:
    """输入是否是独立音频文件（没有视频轨）。

    这种情况下只产出字幕文件，不做压制。
    """
    try:
        _, media_type = find_media_file(save_path)
        return media_type == "audio"
    except Exception:
        return False

