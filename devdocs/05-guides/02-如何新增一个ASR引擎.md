---
title: 如何新增一个 ASR 引擎
layer: 05-guides
source_files:
 - core/asr_router.py
 - core/step2_asr.py
 - core/qwen_asr.py
 - core/all_whisper_methods/whisperX_utils.py
 - core/all_whisper_methods/transcription_cache.py
 - core/asr_models.py
 - core/config_utils.py
 - config.example.yaml
status: verified
last_verified: 2026-12-18
---

# 如何新增一个 ASR 引擎

以"新增一个本地/远程 ASR 后端"为例，给出可照做的清单。核心原则：**保持返回结构契约、把引擎差异收在适配层、缓存身份包含所有影响识别结果的参数、显存/子进程用完即释放**。

> 历史背景：火山引擎 ASR（`volcano_asr.py`）与 TOS（`tos_service.py`）已删除，旧 `asr_engine` 键与 `config_utils.get_source_language` 之外的火山配置都不再存在；当前只有 Qwen3-ASR 与 WhisperX 两个后端，可对照实现。

---

## 一、设计前先回答 4 个问题

1. **返回结构怎么对齐？** 统一契约（必须）：
   ```python
   {
     "segments": [
       {"start": 0.0, "end": 3.2, "text": "句子文本",
        "words": [{"word": "词", "start": 0.0, "end": 0.4}, ...]}
     ],
     "language": "zh",  # ISO 639-1（Cantonese 归 zh）
   }
   ```
   时间单位秒且必须是**整条音频的全局时间**（分段调用时把片段内时间加回 `start`）；`words` 必须非空（`process_transcription` 强依赖）。没有词级时间的引擎需要自己把句子文本按字数/对齐器分配到词。
2. **整段音频还是分段？** 外层 `step2_asr.transcribe` 会先 `split_audio(for_whisper.mp3)` 切成 ≤30 分钟段并逐段调用 `transcribe_audio(audio_file, start, end)`；如果引擎适合整条处理，可以在适配器内部忽略 `start/end` 但要保证输出全局时间。WhisperX/Qwen 都按段调用。
3. **需不需要模型管理？** 需要独立模型文件的，在 `core/asr_models.py` 的 `MODELS` 增加 `ModelSpec`（key/repo/folder/approx_gb/required/label/kind/aliases），并实现 `local_*_path` / 完整性校验；否则可跳过，由引擎自己下载。
4. **要不要缓存？** 统一走 `core/all_whisper_methods/transcription_cache.py`（`.cache/asr/<key>/<part>.json`），不要另建缓存目录；ASR 相关设置必须进入 `step2_asr._asr_cache_settings()`。

---

## 二、文件清单（改哪些）

| 文件 | 改什么 |
| --- | --- |
| `core/asr_router.py` | 把新后端名加入 `BACKENDS`；`installed(backend)` 映射到可 import 的包；`available()` 自动包含；决定 `preferred_for()` 路由规则或只允许显式配置 |
| `core/step2_asr.py` | `transcribe_audio(audio_file, start, end)` 里增加分支（当前 `_ACTIVE_BACKEND` 为 `qwen`/`whisper`）；`_asr_cache_settings()` 写入新后端与模型标识；`resolve_backend` 失败回退逻辑确认覆盖新后端；如需独立音频准备在 `transcribe()` 中加分支 |
| 新适配模块（如 `core/xxx_asr.py`） | 引擎实现、模型加载与释放、`transcribe_audio(...)` 返回统一结构；不要在模块级持有大模型全局引用而不提供释放函数 |
| `core/asr_models.py` | （可选）模型下载/完整性/路径解析；`app/models.py` / `app/models_dialog.py` 可扩展按钮或 CLI key |
| `config.example.yaml` | 在 `asr:` 下新增配置键与注释；旧 `config.yaml` 用 `load_key_or` 读取兼容 |
| `app/settings.py` | 「语音识别（ASR）」页：`asr.backend` 下拉加选项；若新引擎有专属参数加到该页并在 `_sync_asr_controls` 中联动禁用无关项；`_save()` 的 `updates` 加键 |
| `core/workers.py` | 若需要新的并发规则，复用 `api_workers()` / `local_workers()`，不要恢复顶层 `max_workers` |
| `tests/` | 路由（强制/回退/依赖缺失）、返回结构契约、缓存键、空语音/`SkipTask`、释放与异常路径 |

**不用改**：`utterance_mode` / `step3~7` / `dubbing` / `engine.build_steps`（它们只消费 `cleaned_chunks.xlsx`、`asr_segments.json` 与缓存结果）。

---

## 三、调用链与接入点

```mermaid
flowchart TD
 T["core/step2_asr.transcribe()"] --> F["find_media_file → convert_video_to_audio / demucs / compress"]
 F --> S["split_audio(for_whisper.mp3)"]
 S --> L["逐段 eu.check_cancel → 分段缓存 → transcribe_audio(audio, start, end)"]
 L --> D{"_ACTIVE_BACKEND"}
 D -->|qwen| Q["core/qwen_asr.transcribe_audio(raw, vocal, start, end)"]
 D -->|whisper| W["step2_asr.transcribe_audio_with_whisper(...)"]
 D -->|new| X["core/xxx_asr.transcribe_audio(...) → 统一结构"]
 Q --> C["transcription_cache.write_result(part) → 合并 → complete 缓存"]
 W --> C
 X --> C
 C --> P["process_transcription → output/log/cleaned_chunks.xlsx"]
 C --> A["_save_asr_segments → output/log/asr_segments.json"]
```

- 路由在 `transcribe()` 内完成：语言为 `auto` 且 `asr.backend=auto` 时先 `qwen_asr.detect_language(raw.mp3, 30s)`；若新后端也要参与自动分流，在 `preferred_for()` 返回它，或让用户显式设置 `asr.backend: xxx`。
- 分段循环对每段先查 `part = f"{start:.2f}_{end:.2f}"` 缓存，命中直接用；新引擎只需保证返回结构正确，缓存由外围统一处理。
- 结束 `finally` 里已有 `detect_and_reclaim_main_process_vram(threshold_mb=128)`；若引擎用 torch/CUDA，释放模型后调用 `core.vram_utils.reclaim_torch_cuda_vram(clear_cublas=True)`。
- 无人声：若最终 `combined_result['segments']` 无文本，`transcribe()` 会抛 `SkipTask`（不是失败，归档 `_skipped`）；新引擎返回空 segments 即可复用这套语义。

---

## 四、关键数据结构

- **输入**：`transcribe_audio(audio_file: str, start: float, end: float)`；`audio_file` 是 `output/audio/for_whisper.mp3`（16k/96k/mono；无 libmp3lame 时可能是 WAV 内容但后缀 `.mp3`，用 ffmpeg/librosa 解码时按文件头识别）。
- **输出**：见 §一；`language` 用 ISO 码（`qwen_asr.QWEN_TO_ISO` 可参考）。
- **中间落盘**：不要求引擎自己写文件；需要调试可写 `output/audio/` 或 `output/log/`，但不要覆盖 `cleaned_chunks.xlsx` / `asr_segments.json`（由 `step2_asr` 统一写）。
- **模型**：若用 `core/asr_models.ModelSpec`，放在 `asr.model_dir`（默认 `./_model_cache/qwen3_asr`）下并实现 `is_complete_model` / `model_path` 判定；离线目录 `asr.offline_dir` 优先。

---

## 五、逐点实现说明与异常

| 位置 | 要做的事 | 常见坑 |
| --- | --- | --- |
| `asr_router.BACKENDS` / `installed` | 注册新后端与 import 探测（`importlib.util.find_spec`） | 只查模块不加载模型；缺包时要能回退到其它可用后端并打印原因 |
| `step2_asr.transcribe_audio` | 根据 `_ACTIVE_BACKEND` 分发；Qwen 双轨（raw 识别/vocal 对齐）的分支保持 | 不要在每次分段调用里重复探测语言/加载模型；用 `_ACTIVE_BACKEND` 与模块级缓存，但退出时释放 |
| `step2_asr._asr_cache_settings` | 把 `asr_backend`、模型档位/名、语言、demucs 写进设置字典 | 漏掉任何影响识别结果的参数 → 换模型/参数后仍命中旧缓存 |
| 异常类型 | 用户停止/暂停用 `easy_util.check_cancel()` / `TaskRunner.check_cancel()`；空语音用 `SkipTask`；余额类错误（若引擎调用付费 API）可复用 `InsufficientBalanceError` | 不要吞 `StopTask` / `InsufficientBalanceError` |
| 模型释放 | 用 `try/finally` 清掉本地引用后调 `gc.collect()` + `reclaim_torch_cuda_vram(clear_cublas=True)` | 残留局部变量/闭包强引用会钉住显存（见 `core/qwen_asr.py` 的 `asr_session` / `_align` 写法） |
| 超时/重试 | 网络引擎自行设 `timeout`，重试策略放在适配器内部；不要把整段重试无限拉长 | 长视频 30 分钟分段里每段都要响应 `check_cancel()` |
| 进度/日志 | 用 `print`/rich 输出会进窗口日志区；不要写 `logs/` | — |
| 测试 | 用假模型/假响应验证结构与缓存键；Qt 冒烟覆盖设置页选项 | 确保 `tests/test_import_smoke.py` 不会因新依赖失败 |

---

## 六、关键参数与配置

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `asr.backend` | `'auto'` | 增加新值（如 `xxx`）后在 `configured_backend`/`resolve_backend` 的合法集合里接受 |
| `asr.<engine>_model` 等 | — | 新引擎专属键放 `asr:` 下，用 `load_key_or` 读默认值 |
| `asr.model_dir` / `asr.offline_dir` | `./_model_cache/qwen3_asr` / `''` | 模型位置 |
| `whisper.language` | `'auto'` | 源语言；`auto` 时先探测 |
| `demucs` | `false` | 开启时传给引擎的音频可能是人声增强版；如需双轨在 `transcribe_audio` 里判断 |

---

## 七、技术要点与坑

1. **最大的坑是返回结构**：`segments[].words` 必须是词级列表且时间全局递增；缺 `words` 会让 `process_transcription` 抛 `KeyError`，`utterance_mode` 也无法生成句子单元。
2. **缓存身份必须含新后端**：`cache_key()` 会把 `_asr_cache_settings()` 的字段拼进 sha256；新增参数忘记加入会让"换了参数没生效"复现。
3. **不要自己绕过 `step2_asr.transcribe` 的缓存与 `SkipTask` 逻辑**：统一入口已处理分段缓存、complete 缓存、空结果缓存、语言写回。
4. **显存与模型复用**：`transcribe()` 用 `qwen_asr.keep_models_loaded()` 包裹整个分段循环；新引擎如也要会话复用，照此提供上下文管理器，并在选定其它后端时释放。
5. **`whisper.initial_prompt` 与 `whisper.detected_language`** 由 `step2_asr` 统一处理；新引擎不要另外写这两个键（除非像 Qwen 的文字不符自动改 `whisper.language=auto` 那样有明确理由）。
6. **本地模型管理对话框**：`app/models_dialog.py` 的「下载缺失项」会在当前档位就绪后把 `asr.backend` 切到 `qwen`；新增后端若不想被自动切走，要同步该逻辑或让用户手动改回。

---

## 八、扩展点

- 只增加引擎参数：优先 `asr.qwen_*` 风格的新键 + 设置页控件，无需动路由。
- 需要新语言路由：改 `asr_router.preferred_for` / `WHISPER_LANGUAGES` 并补 `tests/test_asr_router.py`。
- 需要付费云 ASR：在适配器里复用 `ask_gpt.is_insufficient_balance_error` 风格识别余额错误；注意不要把 API Key 写进 `output/run.log`。
- 需要模型下载：在 `core/asr_models.MODELS` 注册并在 `app/models.py` CLI 可选 key 列表自动生效（`MODELS` 动态遍历）。

---

## 九、验证方式

```powershell
$py = ".venv\Scripts\python.exe"
& $py -m unittest tests.test_asr_router tests.test_asr_models tests.test_transcription_cache tests.test_no_speech -v
& $py -m unittest tests.test_qwen_fallback tests.test_qwen_asr_perf -v
# 单步跑（先准备 output/input_manifest.json）
& $py -m core.step2_asr
# 检查产物
& $py -c "import pandas as pd; print(pd.read_excel('output/log/cleaned_chunks.xlsx').head())"
```

---

## 十、相关文档

- [`../02-pipeline/02-语音识别ASR.md`](../02-pipeline/02-语音识别ASR.md)
- [`../03-subsystems/03-ASR引擎适配层.md`](../03-subsystems/03-ASR引擎适配层.md)
- [`../03-subsystems/01-LLM调用与提示词.md`](../03-subsystems/01-LLM调用与提示词.md)
- [`../05-guides/15-qwen-asr-cuda-optimization.md`](../05-guides/15-qwen-asr-cuda-optimization.md)
- [`../04-interfaces/01-配置文件与参数.md`](../04-interfaces/01-配置文件与参数.md)
