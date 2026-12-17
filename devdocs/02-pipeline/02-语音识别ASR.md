---
title: 语音识别 ASR（step2）
layer: 02-pipeline
source_files:
 - core/step2_asr.py
 - core/qwen_asr.py
 - core/asr_router.py
 - core/asr_models.py
 - core/align_model.py
 - core/speech_edges.py
 - core/all_whisper_methods/whisperX_utils.py
 - core/all_whisper_methods/transcription_cache.py
 - core/all_whisper_methods/demucs_vl.py
 - core/vram_utils.py
 - core/step1_input.py
 - app/settings.py
status: verified
last_verified: 2026-12-18
---

# 语音识别 ASR（step2）

step2 的主产物是 `output/log/cleaned_chunks.xlsx`（**词级**时间戳表），另外写 `output/log/asr_segments.json`（ASR 原始分段，供整段翻译与配音音色参考）和 `.cache/asr/<key>/` 内容寻址缓存。当前有两个本地引擎：

- **Qwen3-ASR**（默认 zh/en 等；`asr.backend: auto` 时除 ja/ko 外走它），支持 CUDA Graph、自适应批处理、45s 子窗口并行与批量 ForcedAligner；
- **WhisperX 3.8**（faster-whisper 后端；默认 ja/ko）。

火山引擎 ASR / TOS 上传已删除（`core/all_whisper_methods/volcano_asr.py`、`tos_service.py` 不在仓库，旧 `asr_engine` / `volcano_asr.*` / `tos.*` 键不再读取）。

---

## 一、职责与边界

**负责**：按语言与配置解析 ASR 后端 → （缓存未命中时）确保本地配音池让出显存 → 抽音频（`raw.mp3`）→ 可选 Demucs → 压缩 `for_whisper.mp3` → 按 30min/静音分段 → 逐段转写（带分段级缓存）→ 合并 `segments` → 写完整缓存与 `asr_segments.json` → 无人声判定（`SkipTask`）→ 词级清洗生成 `cleaned_chunks.xlsx` → 写回 `whisper.detected_language`。

**不负责**：不做句子切分/翻译（step3/4 或 `utterance_mode`）、不做字幕对齐（step6 / `write_subtitles`）、不做配音；音频抽取实现详见 [`01-下载与音频提取.md`](01-下载与音频提取.md)。

**核心契约**：`transcribe_audio` 的返回必须是 `{"segments": [{"start": float, "end": float, "text": str, "words": [{"word": str, "start": float, "end": float}]}], "language": str}`；时间单位是**秒**且是整条音频的全局时间（含段偏移）。`process_transcription` 强依赖 `segments[].words`。

---

## 二、文件清单

| 文件 | 主要职责 |
| --- | --- |
| `core/asr_router.py` | `normalize_language`、`installed`、`available`、`configured_backend`、`preferred_for`、`resolve_backend`；`WHISPER_LANGUAGES = {"ja","ko"}` |
| `core/step2_asr.py` | 编排：`transcribe`、`transcribe_audio` 分发、`transcribe_audio_with_whisper`、`enhance_vocals`、`check_hf_mirror`、`load_whisper_model_name`、`resolve_whisper_model`、`_asr_cache_settings`、`_save_asr_segments`、`_segments_have_text`、`default_initial_prompt`、`_patch_torch_load_weights_only` |
| `core/qwen_asr.py` | Qwen3-ASR 引擎：`transcribe_audio`、`detect_language`、`keep_models_loaded`、`release_cached_models`、`asr_session`、`_QwenCudaGraphDecoder`、`_transcribe_once`、`_align_transformers_batched`、`_resolve_asr_batch_size`、`_resolve_align_batch_size`、`is_repetitive` / `repeated_sentence_share`、`script_mismatch`、窗口切分 `split_windows` / `_split_subwindows` |
| `core/asr_models.py` | Qwen/Whisper/对齐模型的位置解析、完整性校验、下载（魔搭优先、HF 回退、断点续传）、删除、切换档位 |
| `core/align_model.py` | WhisperX 对齐模型加载：本地目录优先 → 官方/hf-mirror 逐端点尝试，`ensure_align_model_cached`、`load_align_model`、`AlignModelUnavailable` |
| `core/speech_edges.py` | Silero VAD 缓存加载（优先 onnxruntime）与 `trim_speech_windows` 5s 边缘扫描 |
| `core/all_whisper_methods/whisperX_utils.py` | 音频抽取/压缩/分段、`process_transcription`、`save_results`、`save_language`、`compute_normalization_gain` |
| `core/all_whisper_methods/transcription_cache.py` | `cache_key`、`valid_result`、`read_result`、`write_result`、`clear_cache` |
| `core/all_whisper_methods/demucs_vl.py` | Demucs 人声分离（`demucs_main`） |
| `core/vram_utils.py` | `reclaim_torch_cuda_vram`、`detect_and_reclaim_main_process_vram` |

---

## 三、调用链与数据流

```mermaid
flowchart TD
 T["step2_asr.transcribe()"] -->|"cleaned_chunks.xlsx 存在"| SKIP0["直接返回"]
 T --> FM["find_media_file() → (media, media_type)"]
 FM --> PR["pricing.start_video(basename)"]
 PR --> KEY{"whisper.cache 开启?"}
 KEY -->|是| CK["transcription_cache.cache_key(media, _asr_cache_settings())"]
 CK --> HIT{"complete 命中?"}
 HIT -->|是，有效| NOSP{"segments 有文字?"}
 NOSP -->|否| SKT["抛 SkipTask（纯音乐/静音）"]
 NOSP -->|是| REUSE["save_language / _save_asr_segments<br/>process_transcription → save_results → return"]
 HIT -->|否| POOL["local_pool.ensure_vram_headroom(needed_mb, device)"]
 KEY -->|否| POOL
 POOL --> CV["convert_video_to_audio → raw.mp3"]
 CV --> DEM{"demucs?"}
 DEM -->|是| DM["demucs_main → vocal.mp3/background.mp3"]
 DEM -->|否| QSCOPE
 DM --> QSCOPE["qwen_asr.keep_models_loaded() 上下文"]
 QSCOPE --> LANG{"whisper.language 非 auto 或 asr.backend != auto?"}
 LANG -->|否| PROBE["qwen_asr.detect_language(raw.mp3, 30s)"]
 LANG -->|是| RES
 PROBE --> RES["resolve_backend(language) → qwen | whisper"]
 RES --> REL{"whisper 且 qwen 模型已缓存?"}
 REL -->|是| FREE["qwen_asr.release_cached_models()"]
 REL -->|否| AUD
 FREE --> AUD["enhance_vocals / compress_audio → for_whisper.mp3"]
 AUD --> SPL["split_audio(for_whisper.mp3) → [(start,end)]"]
 SPL --> LOOP["逐段：eu.check_cancel → 分段缓存 → transcribe_audio(...) → write_result(part)"]
 LOOP --> COMB["合并 segments → write_result('complete') → _save_asr_segments"]
 COMB --> EMPTY{"有文字?"}
 EMPTY -->|否| SKT2["抛 SkipTask"]
 EMPTY -->|是| SAVE["save_language(language) → process_transcription → save_results(cleaned_chunks.xlsx)"]
 SAVE --> FIN["finally: detect_and_reclaim_main_process_vram"]
```

补充：

- `_asr_cache_settings()`：`{asr_backend, asr_model, model, language, demucs}`；Qwen 的 `asr_model` 取 `asr.qwen_model`，Whisper 取 `whisper.model`。`cache_key` 把 `{schema:1, media_md5, packages, **settings}` 做 sha256。
- 进入 ASR 前 `local_pool.ensure_vram_headroom(needed_mb, device)`：若本地配音热池占着显存，先卸载空闲 worker（`low_vram_reserve` 时门槛从约 6500/4200 MB 降到 5200/3500 MB）；失败不影响 ASR。
- `_ACTIVE_BACKEND` 模块级缓存：`transcribe()` 定好后端后，分段循环里的 `transcribe_audio()` 直接复用，不再重复探测。

---

## 四、Qwen3-ASR 引擎要点（`core/qwen_asr.py`）

详见 [`../05-guides/15-qwen-asr-cuda-optimization.md`](../05-guides/15-qwen-asr-cuda-optimization.md) 与 [`../05-guides/13-asr-repetition-and-subtitle-timing.md`](../05-guides/13-asr-repetition-and-subtitle-timing.md)。

### 4.1 模型与引擎

- `asr.qwen_model`：`1.7b`（默认，约 4.7GB）或 `0.6b`（约 1.9GB）；必装对齐模型 `aligner`（`Qwen3-ForcedAligner-0.6B`，约 1.8GB）。
- `asr.qwen_engine`：默认 `transformers`（Windows/Linux CUDA）；`auto` 在 Apple Silicon + 可用 mlx 时走 `mlx`，否则 `transformers`；`audiocpp` 需外部服务，不会自动选。
- 模型定位：`asr.offline_dir`（若配置且存在，只读优先）→ `asr.model_dir`（默认 `./_model_cache/qwen3_asr`）→ 旧 `model_dir` / 默认目录 / HF 缓存兼容；完整性按 `index.json` 分片核对（`core/asr_models.py`）。
- `transcribe_audio(raw_audio_file, vocal_audio_file, start, end)`：`start/end` 只是外层 30min 分段；Qwen 内部会把片段再按 180s 逻辑窗口切分并探语言。

### 4.2 解码加速与批处理

- `_QwenCudaGraphDecoder`：开启 TF32；prefill 只对最后一个 token 算 `lm_head`；`StaticCache` + `torch.cuda.CUDAGraph`（`MAX_CUDA_GRAPH_ENTRIES=1`，`MIN_CUDA_GRAPH_TOKENS=80` 以下跳过图捕获）；异常自动回退常规解码；CUDA OOM 时 batch 减半重试（最低 1）。
- `asr.qwen_batch_size`：`auto` 时 `_resolve_asr_batch_size` 按 `torch.cuda.mem_get_info()` 空闲显存减去预留（`dubbing.low_vram_reserve=true` 时 384MB，否则 1536MB）与每项估算显存算并发上限（45s 窗口最高 16、更短窗口最高 24）；也可填固定 1–32。
- `asr.qwen_cuda_graph`（默认 true）：关闭时 `_QwenCudaGraphDecoder` 走 eager StaticCache。
- `asr.qwen_window_seconds`（默认 45，范围 15–180）：CUDA `transformers` 路径把 180s 逻辑窗口拆成子窗口整批转录，再按原逻辑窗口合并 `text`/`words`；非 CUDA 或其它引擎保持 180s。
- 语言探测：`detect_language(audio_file, seconds=30)`（`DETECT_LANGUAGE_MAX_TOKENS=48`）；分段循环里 `plan_languages` 用 `_probe_many` 单批探测所有窗口；脚本不匹配（`script_mismatch`）与稀疏/退化检测会触发重探或拆窗重试。
- 复读检测：`is_repetitive` 结合短周期正则（`.{1,40}?` 重复 4+ 次）与句子级 `repeated_sentence_share`（同句 ≥8 字出现 3+ 次且覆盖 ≥50%），判为退化时按 60s 窗口重试（`RETRY_WINDOW_SECONDS`），仍退化报错。

### 4.3 对齐与显存

- 每个逻辑窗口的对齐：`_align_transformers_batched` 按长度降序分批调用 `Qwen3ForcedAligner.align()`（`_resolve_align_batch_size` 动态上限 8，OOM 减半）；`attach_words` 把文字对齐回词。
- 词时间兜底在 `utterance_mode._utterance_units`（不是本模块）：≥30% 且 ≥2 句时长 ≤50ms → 按文本宽度重排。
- 会话复用：`keep_models_loaded()` / `asr_session()` 缓存 ASR 与 Aligner，避免 `detect_language()` 后重复加载；`release_cached_models()` 在切到 Whisper 时立刻清理。
- 显存回收：`core/vram_utils.reclaim_torch_cuda_vram(clear_cublas=True)` 在释放模型后执行 `gc.collect()` → `cuda.synchronize()` → `_cuda_clearCublasWorkspaces()` → `empty_cache()` → `ipc_collect()`；`transcribe()` 退出 `finally` 再 `detect_and_reclaim_main_process_vram(threshold_mb=128)`。
- VAD 边缘扫描：`core/speech_edges.trim_speech_windows` 用缓存的 Silero VAD（优先 onnxruntime）从窗口两端按 5s 块（0.5s 重叠）向内扫描，命中首/尾语音即停。

---

## 五、WhisperX 分支要点

- 模块导入前 `_patch_torch_load_weights_only()` 把 `torch.load` 默认 `weights_only=False`（WhisperX 3.8 的 pyannote VAD checkpoint 含 omegaconf 对象，否则 `UnpicklingError`）；调用方显式传 `weights_only=True` 仍被尊重。
- `check_hf_mirror()`：显式 `HF_ENDPOINT` 优先；否则 ping `huggingface.co` 与 `hf-mirror.com`，选延迟低的（同进程缓存一次）。
- 模型名：`load_whisper_model_name(language)`：`language == 'zh'` 强制 `Huan69/Belle-whisper-large-v3-zh-punct-fasterwhisper`，否则 `whisper.model`（默认 `large-v3`）。`resolve_whisper_model` 优先用 `core.asr_models.local_whisper_path` 管理的完整本地目录，其次是 `model_dir/<name>` / 直接路径（要求 `config.json`、`model.bin`、`tokenizer.json` 非空），否则交给 whisperx 下载。
- `whisperx.load_model(...)`：CUDA 时按显存 >8GB 用 batch_size 16 否则 2；`compute_type = float16`（bf16 支持）或 `int8`；VAD `vad_onset=0.5, vad_offset=0.363`；`asr_options.temperatures=[0]`；`initial_prompt = whisper.initial_prompt` 非空时原样使用，否则按语种取 `default_initial_prompt(language)`（模板注释称填 "none" 可关闭，但代码没有对 "none" 做特判，实际是把字符串 "none" 作为提示词传入）。
- 音频：ffmpeg 切出 16k 单声道临时 wav → `whisperx.audio.load_audio`，失败/过短回退 `librosa.load`；`model.transcribe(audio_numpy, batch_size=...)` → `save_language(result['language'])`；若检测为 `zh` 而配置语言不是 `zh` → 抛 `ValueError("Please specify the transcription language as zh and try again!")`。
- 对齐：`core.align_model.load_align_model(language_code, device, model_dir=MODEL_DIR)` 后再 `whisperx.align(...)`；时间戳加回 `start` 偏移；每段结束与 `finally` 用 `reclaim_torch_cuda_vram(clear_cublas=True)` 释放。
- `demucs=true` 时 Whisper 用 `enhanced_vocals.mp3`（`enhance_vocals`）；Qwen 用 `raw.mp3` 识别 + `vocal.mp3` 强制对齐（双轨）。

---

## 六、转录缓存与跳过

- `whisper.cache`（代码默认 true）：关闭后不计算缓存键，直接走识别。
- 完整命中：`read_result(key, "complete")` 且 `valid_result` 通过 → 若空 segments → `_save_asr_segments([])` + 抛 `SkipTask`；否则 `save_language(cached.language)`、`_save_asr_segments(segments)`、`process_transcription`、`save_results` 后返回。
- 分段命中：`part = f"{start:.2f}_{end:.2f}"`，命中直接 `all_results.append(cached['result'])` 并跳过该段识别；只补缺失段。
- 空结果也会写缓存：无文字时 `combined_result` 的 `complete` 被写入（下次快速 SkipTask），但不覆盖用户 `whisper.language`。
- 清理：`transcription_cache.clear_cache()` / 设置页「清理转录缓存」/ 手删 `.cache/asr`。

---

## 七、关键参数与配置

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `asr.backend` | `auto` | `auto`（ja/ko→whisper，其余→qwen）/ `qwen` / `whisper`；依赖缺失时回退另一后端并打印 |
| `asr.qwen_model` | `1.7b` | `1.7b` / `0.6b` |
| `asr.model_dir` | `./_model_cache/qwen3_asr` | Qwen/对齐模型下载与查找目录 |
| `asr.offline_dir` | `""` | 指定后优先只读使用（存在时） |
| `asr.qwen_engine` | `transformers` | `auto` / `transformers` / `mlx` / `audiocpp` |
| `asr.qwen_batch_size` | `auto` | `auto` 或 1–32 |
| `asr.qwen_cuda_graph` | `true` | StaticCache + CUDA Graph + TF32 |
| `asr.qwen_window_seconds` | `45` | CUDA 子窗口 15–180 秒，合并回 180s 逻辑段 |
| `asr.qwen_align_batch_size` | 代码读 `load_key_or("qwen_align_batch_size", "auto")` | 对齐批大小（模板未列出，缺省 auto） |
| `whisper.model` | `large-v3` | 非中文 Whisper 模型名/路径 |
| `whisper.language` | `auto` | 源语言；`auto` 时先探测 |
| `whisper.initial_prompt` | `""` | 留空按语种给中性标点示例；非空值原样作为 Whisper 的 initial_prompt 传入 |
| `whisper.cache` | 代码默认 `true` | `.cache/asr` 缓存开关（模板无此键） |
| `demucs` | `false` | 是否人声分离 |
| `dubbing.low_vram_reserve` | `false` | 极低显存预留，影响 ASR 批处理预留与本地配音并发 |
| `model_dir` | `./_model_cache` | Whisper/对齐模型缓存目录（`asr_models` 也作为旧布局候选） |

模型管理 CLI：`python -m app.models list|download [key...] [--source auto|modelscope|hf]|switch 1.7b|0.6b|remove key|offline dir|verify [--size]`。

---

## 八、技术要点与坑

1. **删除 `cleaned_chunks.xlsx` 不会重跑 ASR**：只要 `.cache/asr` 的 `complete` 命中就会重建 xlsx；要真正重跑必须清缓存（或换源文件内容/模型/语言/后端）。
2. **缓存键必须包含后端与模型**：从 Whisper 切 Qwen（或 1.7b↔0.6b）旧缓存不能命中，`_asr_cache_settings` 已包含；改缓存策略时别删这些字段。
3. **空 segments 不是失败**：`SkipTask` 让任务变成「已跳过」并归档 `_skipped`，不重试、不计入估算历史。
4. **`raw.mp3` 与 `for_whisper.mp3` 的编码器回退**：无 `libmp3lame` 时输出 PCM WAV 到 `.mp3` 文件名，下游按文件头识别；不要把后缀当格式。
5. **Qwen 与 Whisper 的显存互斥**：`auto` 先探测语言时可能加载 Qwen 权重；切到 Whisper 必须 `release_cached_models()`，否则显存被占。
6. **局部强引用会钉住显存**：`release_cached_models` / `asr_session` / `_align` 已特意清空闭包变量再 `_free()`；改这些函数时不要把模型赋给外部变量。
7. **ASR 结束必须回收主进程显存**：否则本地配音热池可用显存被 6–7GB 残留吃掉（`core/vram_utils`）。
8. **Qwen 子窗口只影响速度不影响下游分段粒度**：合并回 180s 逻辑窗口后再写 `segments`，`utterance_mode` 看到的仍是 180s 逻辑段。
9. **`core/step2_whisperX.py` 只是垫片**：新代码 import `core.step2_asr`；测试若 monkeypatch 旧路径要注意转发。
10. **多视频不要放同一 `output/`**：正常由 `prepare_workspace` 每任务清空；单步调试时 `find_media_file` 多个会取最新并告警。

---

## 九、验证方式

```powershell
$py = ".venv\Scripts\python.exe"
& $py -m unittest tests.test_asr_router tests.test_asr_models tests.test_transcription_cache -v
& $py -m unittest tests.test_qwen_asr_perf tests.test_qwen_fallback tests.test_no_speech tests.test_align_model_fallback -v
& $py -m unittest tests.test_media_input tests.test_audio_extraction -v
# 单步跑（先有 output/input_manifest.json）
& $py -m core.step2_asr
```

---

## 十、相关文档

- [`01-下载与音频提取.md`](01-下载与音频提取.md) — 音频抽取与分段
- [`../03-subsystems/03-ASR引擎适配层.md`](../03-subsystems/03-ASR引擎适配层.md) — 路由/引擎/缓存适配层
- [`../05-guides/02-如何新增一个ASR引擎.md`](../05-guides/02-如何新增一个ASR引擎.md)
- [`../05-guides/13-asr-repetition-and-subtitle-timing.md`](../05-guides/13-asr-repetition-and-subtitle-timing.md)
- [`../05-guides/15-qwen-asr-cuda-optimization.md`](../05-guides/15-qwen-asr-cuda-optimization.md)
- [`../00-overview/02-数据流与中间产物.md`](../00-overview/02-数据流与中间产物.md)
