---
title: ASR 引擎适配层（路由 / Qwen3-ASR / WhisperX / 缓存）
layer: 03-subsystems
source_files:
 - core/asr_router.py
 - core/step2_asr.py
 - core/qwen_asr.py
 - core/asr_models.py
 - core/align_model.py
 - core/speech_edges.py
 - core/all_whisper_methods/whisperX_utils.py
 - core/all_whisper_methods/transcription_cache.py
 - config.example.yaml
status: verified
last_verified: 2026-12-18
---

# ASR 引擎适配层（路由 / Qwen3-ASR / WhisperX / 缓存）

本层把「选哪个引擎、用什么模型、结果怎么写缓存、词级结果怎么落盘」统一收口。当前只有两个本地引擎：**Qwen3-ASR** 与 **WhisperX**。
火山引擎 ASR（`volcano_asr.py`）与 TOS 对象存储（`tos_service.py`）已删除；旧键 `asr_engine`、`volcano_asr.*`、`tos.*` 不再读取。

---

## 一、职责与边界

- **负责**：按 `asr.backend` 与识别语言选择后端（依赖缺失回退）；Qwen 模型定位/加载/加速/对齐/显存回收；WhisperX 模型解析/转写/对齐；统一返回结构；内容寻址缓存；词级表落盘与语言写回；Silero VAD 边缘扫描。
- **不负责**：音频抽取/压缩/分段（`whisperX_utils` 提供函数但由 `step2_asr` 编排，见 [`../02-pipeline/01-下载与音频提取.md`](../02-pipeline/01-下载与音频提取.md)）；句子切分/字幕对齐/翻译；模型下载的 UI（见 `app/models_dialog.py` / `app/models.py`，核心在 `core/asr_models.py`）。

---

## 二、文件清单

| 文件 | 主要职责 |
| --- | --- |
| `core/asr_router.py` | `WHISPER_LANGUAGES`、`BACKENDS`、`AUTO`、`normalize_language`、`installed`、`available`、`configured_backend`、`preferred_for`、`resolve_backend` |
| `core/step2_asr.py` | 编排入口 `transcribe`；`transcribe_audio` 分发；`transcribe_audio_with_whisper`；`enhance_vocals`；`load_whisper_model_name` / `resolve_whisper_model`；`_asr_cache_settings`；`_save_asr_segments`；`_segments_have_text`；`_patch_torch_load_weights_only`；`default_initial_prompt` |
| `core/qwen_asr.py` | Qwen3-ASR 与 ForcedAligner：`transcribe_audio`、`detect_language`、`asr_session`、`keep_models_loaded`、`release_cached_models`、`_QwenCudaGraphDecoder`、`_transcribe_once`、`_align_transformers_batched`、`plan_languages`、`_probe_many`、`is_repetitive`、`repeated_sentence_share`、`script_mismatch`、`split_windows`、`_split_subwindows`、`attach_words` |
| `core/asr_models.py` | `MODELS`（`1.7b`/`0.6b`/`aligner`/`whisper-large-v3`/`whisper-zh-punct`/`align-ja`/`align-ko`）、`model_path`、`status`、`required_ready`、`download`、`remove`、`set_active`、`ready_for`、`local_whisper_path` |
| `core/align_model.py` | WhisperX wav2vec2 对齐模型：`huggingface_align_models`、`ensure_align_model_cached`、`load_align_model`、`AlignModelUnavailable`、CLI `_main` |
| `core/speech_edges.py` | `trim_speech_windows`（Silero VAD 缓存 + 两端 5s 扫描） |
| `core/all_whisper_methods/transcription_cache.py` | `CACHE_DIR=.cache/asr`、`cache_key`、`valid_result`、`read_result`、`write_result`、`clear_cache` |
| `core/all_whisper_methods/whisperX_utils.py` | `convert_video_to_audio`、`compress_audio`、`split_audio`、`get_audio_duration`、`process_transcription`、`save_results`、`save_language`、`compute_normalization_gain` |

---

## 三、路由：`core/asr_router.py`

```mermaid
flowchart TD
 A["resolve_backend(language=None, forced=None)"] --> B["choice = forced or configured_backend() or 'auto'"]
 B --> C{"choice in qwen/whisper?"}
 C -->|是| D{"installed(choice)?"}
 D -->|是| E["返回 choice"]
 D -->|否| F{"另一后端可用?"}
 F -->|是| G["打印回退提示，返回另一后端"]
 F -->|否| H["ImportError：请运行 installer.py 安装依赖"]
 C -->|否 auto| I["want = preferred_for(language)<br/>ja/ko→whisper，其余→qwen"]
 I --> J{"installed(want)?"}
 J -->|是| K["返回 want"]
 J -->|否| L["回退另一后端 or ImportError"]
```

- `configured_backend()`：读 `asr.backend`，非法值按 `auto`；缺键也 `auto`。
- `normalize_language`：`zh-CN`/`zh_CN`/`JA` → `zh`/`ja`；`auto`/空/`none`/`null` → `None`。
- `available()` 用 `importlib.util.find_spec` 只查包是否存在（`qwen`→`qwen_asr`，`whisper`→`whisperx`），不加载模型。
- 调用方约定：`asr.backend: auto` 且 `whisper.language: auto` 时，`step2_asr.transcribe()` 先用 `qwen_asr.detect_language(raw_mp3, seconds=30)` 探语言，再把结果传给 `resolve_backend`；探测失败按默认（qwen）继续。
- 路由结论写入模块级 `step2_asr._ACTIVE_BACKEND`，分段循环内 `transcribe_audio()` 复用。

---

## 四、Qwen3-ASR 适配（`core/qwen_asr.py`）

### 4.1 入口与模型

- `transcribe_audio(raw_audio_file, vocal_audio_file, start, end)`：外层 `start/end` 是该 30 分钟分段的偏移；内部 `load_audio_segment` 读音频（raw 用于识别、vocal 用于对齐，demucs 时二者不同），按 180s 逻辑窗口切分（`split_windows` 用能量/静音搜索切点；CUDA 下再拆 45s 子窗口整批转录）。
- `model_size()` 校验 `asr.qwen_model ∈ {1.7b, 0.6b}`；`resolve_engine()` 校验 `asr.qwen_engine ∈ {auto, mlx, transformers, audiocpp}`，`auto` → Apple Silicon+mlx 可用时 `mlx`，否则 `transformers`；依赖缺失抛 `ImportError`。
- `_model_source(repo_id)` 优先本地完整副本（`core.asr_models.model_path`，含 `asr.offline_dir`），否则交给 HF/魔搭缓存。

### 4.2 窗口、探测与防退化

| 机制 | 实现 | 说明 |
| --- | --- | --- |
| 逻辑窗口 | `WINDOW_SECONDS=180`、`split_windows(wav, window_seconds, search_seconds=30)` | 按静音/能量搜索切点，写回时按逻辑窗口合并 |
| 语言探测 | `detect_language(audio_file, seconds=30)`、`PROBE_SECONDS=20`、`PROBES_PER_WINDOW=3`、`_vote` | `DETECT_LANGUAGE_MAX_TOKENS=48`；`plan_languages()` 用 `_probe_many()` 单批探测所有窗口 |
| 脚本校验 | `script_mismatch`、`probe_mismatch`、`language_mismatch_error` | 检测识别文字是否符合声明语言（CJK 假名/汉字占比规则），不符触发重探/重试 |
| 复读/退化 | `is_repetitive`（短周期正则 + 句子级 `repeated_sentence_share` ≥0.5）、`degeneration`、`missed_speech` | 判退化 → `RETRY_WINDOW_SECONDS=60` 拆窗重试；仍退化报错 |
| 词时间 | `attach_words`、`_is_token_char` | 把识别文字逐字对齐到 ForcedAligner 返回的 items |

### 4.3 加速与显存

- `_QwenCudaGraphDecoder`：TF32、尾 token `lm_head`、`StaticCache`、`CUDAGraph`（`MAX_CUDA_GRAPH_ENTRIES=1`、`MIN_CUDA_GRAPH_TOKENS=80`）、每 8 步轮询 EOS、失败自动回退 eager；OOM 由 `transcribe_batch` 捕获并减半批大小重试。
- `asr.qwen_batch_size`：`_resolve_asr_batch_size` 用 `_estimate_cuda_batch_size(free_mb, clip_seconds, per_sec_mb=4.5, min_item_mb=90, reserve_mb=_qwen_vram_reserve_mb(), max_cap=16/24)`；`_qwen_vram_reserve_mb()` 在 `dubbing.low_vram_reserve=true` 时 384MB，否则 1536MB。
- `asr.qwen_window_seconds`：`_subwindow_seconds(engine, device)` 仅 CUDA+transformers 生效，范围 15–180（默认 45）；`_split_subwindows` 拆分子窗口，`_transcribe_once` 合并回逻辑窗口。
- `_align_transformers_batched`：批调用 `Qwen3ForcedAligner.align()`，批大小由 `_resolve_align_batch_size` 估算（`asr.qwen_align_batch_size` 可选，缺省 auto，上限 8，OOM 减半）。
- 模型复用：`keep_models_loaded()` 上下文缓存 ASR/Aligner 实例；`release_cached_models(kind="all")` 释放并清空 CUDA Graph；`_free(engine, clear_cublas=...)` + `core/vram_utils.reclaim_torch_cuda_vram`。
- VAD：`core/speech_edges.trim_speech_windows` 使用缓存的 `load_silero_vad(onnx=True)`，从窗口两端按 `EDGE_SCAN_BLOCK_SECONDS=5.0`（重叠 0.5s）向内扫描。

### 4.4 返回结构

```python
{
  "segments": [
    {"start": 0.0, "end": 5.2, "text": "…",
     "words": [{"word": "…", "start": 0.0, "end": 0.4}, ...]}
  ],
  "language": "zh"  # ISO 码（内部 QWEN_TO_ISO，Cantonese→zh）
}
```

`QWEN_TO_ISO` / `ISO_TO_QWEN` 映射受支持语言；`primary_language` / `iso_language` / `qwen_language` 负责名称归一。

---

## 五、WhisperX 适配（`core/step2_asr.py`）

| 步骤 | 函数/行为 |
| --- | --- |
| torch.load 垫片 | 模块导入时 `_patch_torch_load_weights_only()` 把默认 `weights_only` 改为 False，只包一层，显式 `weights_only=True` 仍尊重；WhisperX 3.8 + pyannote VAD 必需 |
| HF 镜像 | `check_hf_mirror()`：显式 `HF_ENDPOINT` 优先，否则 ping 官方 / hf-mirror 选延迟低的；同进程缓存 |
| 模型名 | `load_whisper_model_name(language)`：`zh` → Belle 标点模型；否则 `whisper.model` |
| 本地解析 | `resolve_whisper_model(model_name, MODEL_DIR)`：`asr_models.local_whisper_path` 管理的完整目录 → `model_dir/<name>` 或给定路径（校验 `config.json`/`model.bin`/`tokenizer.json` 非空）→ 否则返回名字让 whisperx 下载 |
| 加载与转写 | `whisperx.load_model(model_name, device, compute_type, language, vad_options, asr_options, download_root=MODEL_DIR)`；CUDA 显存 >8GB `batch_size=16` 否则 2；`compute_type=float16`（bf16 支持）否则 `int8`；VAD `{vad_onset:0.5, vad_offset:0.363}`；`temperatures=[0]`；`initial_prompt` 来自 `whisper.initial_prompt` 或 `default_initial_prompt(language)` |
| 音频解码 | ffmpeg 切 16k 单声道临时 wav → `whisperx.audio.load_audio`；空/过短回退 `librosa.load`；最短 0.5s |
| 对齐 | `core.align_model.load_align_model(language_code, device, model_dir=MODEL_DIR)` → `whisperx.align(segments, model_a, metadata, audio_tensor, device, return_char_alignments=False)`；时间戳加回 `start` |
| 语言 | `save_language(result["language"])`；若检测 zh 而配置语言不是 zh → `ValueError("Please specify the transcription language as zh and try again!")` |
| 显存 | 每次转写/对齐后与 `finally` 调 `reclaim_torch_cuda_vram(clear_cublas=True)` |

`core/align_model.py` 的对齐模型解析：`huggingface_align_models()` → `align_model_repo(language)`；本地目录 `<model_dir>/align/<lang>/` 有 `config.json` + `preprocessor_config.json` + 权重即用；否则 `ensure_align_model_cached` 依次尝试官方 `huggingface.co` 与 `hf-mirror.com`（忽略 `flax_model*`/`tf_model*` 等），失败抛带指引的 `AlignModelUnavailable`；`python -m core.align_model [lang]` 可预下载。

---

## 六、转录缓存（`core/all_whisper_methods/transcription_cache.py`）

| 项 | 规则 |
| --- | --- |
| 目录 | `.cache/asr/<key>/<part>.json`（仓库根；在 `output/` 之外） |
| `key` | `sha256(json({schema:1, media_md5, packages:_package_versions(), **settings}, sort_keys=True))`；`settings` 来自 `step2_asr._asr_cache_settings()`：`asr_backend`、`asr_model`、`model`、`language`、`demucs` |
| `part` | `"complete"` 或 `f"{start:.2f}_{end:.2f}"` |
| 条目 | `{schema, key, language, result}` |
| 有效性 | `valid_result(result)`：必须是 dict 且 `segments` 是 list；每段 dict，`words` 是 list，words 为空时 `text` 必须是 str；每个 word 有 str 的 `word` |
| 写入 | `write_result(key, part, result, language=None)`（原子写） |
| 清空 | `clear_cache()` 删除 `.cache/asr` 并返回条目数 |

读取/写入调用点全部在 `core/step2_asr.transcribe`；完整命中/分段命中的行为见 [`../02-pipeline/02-语音识别ASR.md`](../02-pipeline/02-语音识别ASR.md)。

---

## 七、`whisperX_utils.py` 的引擎无关工具

| 函数 | 输入 → 输出 | 说明 |
| --- | --- | --- |
| `convert_video_to_audio(video_file)` | 源媒体 → `output/audio/raw.mp3` | 直接从源编码，32k/128k/mono；`raw.mp3` 存在即跳过 |
| `compress_audio(input_file, output_file)` | 任意音频 → `for_whisper.mp3` | 16k/96k/mono；存在即跳过；无 libmp3lame 回退 WAV |
| `get_audio_duration(audio_file)` | 路径 → float 秒 | 解析 `ffmpeg -i` stderr；不存在/解析失败抛异常 |
| `_detect_silence(audio_file, start, end)` | 区间 → 静音结束点列表 | `silencedetect=n=-30dB:d=0.5` |
| `split_audio(audio_file, target_len=1800, win=60, min_segment_len=0.5)` | → `List[(start,end)]` | 30min 目标 + 静音切点；剩余过短并入上一段 |
| `process_transcription(result)` | ASR 结果 → `DataFrame(text,start,end)` | 展平 segments 的 words；跳过空白与超 20 字符词；去法文 `»`/`«`；缺时间戳词补齐；`text` 列带双引号由下游剥离 |
| `save_results(df)` | 写 `output/log/cleaned_chunks.xlsx` | 词级表落盘 |
| `save_language(language)` | 写 `whisper.detected_language` | 过滤 None/空/`auto`；`update_key` 原子写配置 |
| `compute_normalization_gain(audio_path, target_db=-20.0, ...)` | 路径 → 增益 dB | `enhance_vocals` 使用，峰值受限 |

---

## 八、关键参数与配置

| 键 | 默认 | 作用 |
| --- | --- | --- |
| `asr.backend` | `auto` | `auto`/`qwen`/`whisper` |
| `asr.qwen_model` | `1.7b` | Qwen 档位 |
| `asr.model_dir` / `asr.offline_dir` | `./_model_cache/qwen3_asr` / `""` | 模型目录 / 离线只读目录 |
| `asr.qwen_engine` | `transformers` | `auto`/`transformers`/`mlx`/`audiocpp` |
| `asr.qwen_batch_size` | `auto` | 并发批大小（1–32） |
| `asr.qwen_cuda_graph` | `true` | CUDA Graph 加速 |
| `asr.qwen_window_seconds` | `45` | CUDA 子窗口秒数（15–180） |
| `asr.qwen_align_batch_size` | 代码读取（缺省 auto） | 对齐批大小（1–16）；模板未列出 |
| `whisper.model` / `whisper.language` / `whisper.initial_prompt` / `whisper.cache` | `large-v3` / `auto` / `""` / 代码默认 `true` | 见 ASR 文档 |
| `demucs` | `false` | 人声分离 |
| `dubbing.low_vram_reserve` | `false` | 影响 Qwen 批处理/配音预留 |

---

## 九、技术要点与坑

1. **返回结构是硬契约**：任何新引擎必须输出 `segments[].words[]`（含 `word/start/end`），否则 `process_transcription` / `utterance_mode` 会失败。
2. **时间必须是全局时间**：分段转写要把片段内时间加回 `start`；Qwen 与 Whisper 均由各自逻辑加偏移。
3. **`valid_result` 宁缺毋滥**：结构不完整的缓存视为未命中并重跑。
4. **缓存身份包含后端与模型**；新增影响识别结果的可调参数（如 `whisper.initial_prompt`）时应同步 `_asr_cache_settings`，否则改提示词不会失效缓存。
5. **`release_cached_models` 要清闭包引用**：`asr_session`/`_align` 已注意；新增函数不要把模型存到全局/外部闭包。
6. **Whisper 中文检测保护**：`zh` 必须显式配置（走 Belle 模型）；auto 模式下若 Qwen 探测为 zh 应让 `resolve_backend` 选 qwen 而不是 Whisper。
7. **`core/step2_whisperX.py` 是兼容垫片**，monkeypatch 测试时注意它转发到 `core.step2_asr`。

---

## 十、扩展点

- 新增 ASR 后端：见 [`../05-guides/02-如何新增一个ASR引擎.md`](../05-guides/02-如何新增一个ASR引擎.md)。
- 改路由规则：`asr_router.preferred_for` / `WHISPER_LANGUAGES`；同步测试 `tests/test_asr_router.py`。
- 改缓存身份：`step2_asr._asr_cache_settings` + `transcription_cache.SCHEMA`（结构变更时递增）。
- 改 Qwen 加速/显存策略：`core/qwen_asr.py`、`core/vram_utils.py`、`core/speech_edges.py`，详见 `05-guides/15`。

---

## 十一、验证方式

```powershell
$py = ".venv\Scripts\python.exe"
& $py -m unittest tests.test_asr_router tests.test_asr_models tests.test_transcription_cache tests.test_no_speech -v
& $py -m unittest tests.test_qwen_asr_perf tests.test_qwen_fallback tests.test_align_model_fallback -v
& $py -m app.models list
& $py -m app.models verify
```

---

## 十二、相关文档

- [`../02-pipeline/02-语音识别ASR.md`](../02-pipeline/02-语音识别ASR.md)
- [`../02-pipeline/01-下载与音频提取.md`](../02-pipeline/01-下载与音频提取.md)
- [`../05-guides/02-如何新增一个ASR引擎.md`](../05-guides/02-如何新增一个ASR引擎.md)
- [`../05-guides/13-asr-repetition-and-subtitle-timing.md`](../05-guides/13-asr-repetition-and-subtitle-timing.md)
- [`../05-guides/15-qwen-asr-cuda-optimization.md`](../05-guides/15-qwen-asr-cuda-optimization.md)
