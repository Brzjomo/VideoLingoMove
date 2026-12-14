---
title: Qwen3-ASR CUDA Graph 与批处理加速（v4.3.42）
layer: 05-guides
source_files:
 - core/qwen_asr.py
 - core/speech_edges.py
 - core/step2_asr.py
 - core/vram_utils.py
 - app/settings.py
 - config.example.yaml
status: verified
last_verified: 2026-12-15
---

# Qwen3-ASR CUDA Graph 与批处理加速（v4.3.42）

## 一、职责与边界

本优化针对本地 **Qwen3-ASR（特别是 1.7B，CUDA `transformers` 后端）** 转录阶段 GPU 利用率偏低、单段串行解码耗时高的问题。

优化前在 RTX 3080 (20 GB) 上实测：`BS=1` 串行调用 HF `model.generate()` 时 GPU 利用率仅约 `36%`、显存利用率 `21%`，单段 180 秒音频需 `49.51s`；全流程还有 23.5 分钟音频全量单线程 Silero VAD（`22.63s`）以及语言探测后重复加载 1.7B 权重的问题。优化后在不改变下游 `segments/words` 契约与 `utterance_mode` 逻辑分段粒度的前提下，将 28.22 分钟音频端到端识别降至 **`56.64s`（`29.9x` 实时）**、峰值显存控制在 **`7.33 GB`**。

---

## 二、文件清单

| 文件 | 主要职责 |
| --- | --- |
| `core/qwen_asr.py` | `_QwenCudaGraphDecoder`（`StaticCache` + `CUDA Graph` + 尾 token `lm_head`）、45 秒子窗口并行转录与批量 `ForcedAligner`、逻辑段回并、整批语言探测、模型会话复用与显存回收 |
| `core/speech_edges.py` | `_load_vad_model()` 缓存模型加载（优先 `onnxruntime`），`trim_speech_windows()` 左右边界向内块扫描 |
| `core/step2_asr.py` | `transcribe()` 用 `keep_models_loaded()` 包裹语言探测与分段循环；分流至 Whisper 时立刻释放 Qwen 缓存；退出与 WhisperX/Demucs 结束后调用 `core/vram_utils.py` 回收显存 |
| `core/vram_utils.py` | 惰性检测主进程 PyTorch CUDA 保留显存与残留 Qwen 缓存，安全清理 cuBLAS workspace 并执行 `empty_cache()` / `ipc_collect()`（v4.3.43） |
| `app/settings.py` | 设置窗「语音识别（ASR）」页新增「Qwen GPU 加速（CUDA）」分组（并发、CUDA Graph、切分子窗口及后端联动） |
| `config.example.yaml` | 新增 `asr.qwen_batch_size`、`asr.qwen_cuda_graph`、`asr.qwen_window_seconds` 模板说明 |
| `tests/test_qwen_asr_perf.py` | 批处理、动态 batch 估算、OOM 回退、子窗口合并、首窗口快败、模型缓存与 VAD 边缘扫描单测 |
| `tests/qt_smoke_cases.py` | `settings_case()` 增加新控件默认值、Whisper 联动禁用及保存写回冒烟断言 |

---

## 五、逐模块实现说明

### 1. `_QwenCudaGraphDecoder`（`core/qwen_asr.py`）

- **TF32 加速**：`_enable_cuda_fast_math()` 开启 `allow_tf32` 与 `set_float32_matmul_precision("high")`。
- **Prefill 减负**：直接调用 `text_model(...)` 获取隐藏状态后，只对最后一个 prompt token 计算 `thinker.lm_head(last_hidden_state[:, -1:, :])`，省去整段音频/文本序列的巨型 logits 物化（省 2–4 GB 显存）。
- **StaticCache + CUDA Graph 解码**：
  - 槽位键为 `(batch_size, max_cache_len)`（长度按 256 向上对齐），`MAX_CUDA_GRAPH_ENTRIES = 1` 仅保留当前活跃图槽位，切换批次尺寸时立即释放旧图与静态 KV 并 `gc.collect()` + `torch.cuda.empty_cache()`。
  - 短序列（`max_new_tokens < MIN_CUDA_GRAPH_TOKENS`，即 `< 80`，覆盖 `detect_language` 的 `48` token 上限）跳过图捕获，直接走 `StaticCache` 常规解码。
  - 长序列首次捕获前先在实槽位跑完第 1 步，随后在未进入 attention mask 的尾端哑元位置 `max_cache_len - 1` 捕获推理步，避免污染真实 KV；循环内每 8 步检测一次 `EOS` 完成标志以减少同步停顿。
  - 捕获或回放遇到非 OOM 异常时自动降级回常规解码并仅告警一次；遇到 CUDA OOM（`_is_oom_error()`）时清理图缓存并在 `transcribe_batch()` 中将 `batch_size` 自动减半重试（最低降至 `1`）。
- **动态并发估算**：`_resolve_asr_batch_size()` 按 `torch.cuda.mem_get_info()` 空闲显存（预留 `1536 MB`）计算并发上限（45s 窗口最高 `16`、语言探测最高 `24`），也支持配置固定正整数。

### 2. 子窗口并行、整批探测与批量对齐（`core/qwen_asr.py`）

- **语言探测与批探测**：`detect_language()` 增加 `DETECT_LANGUAGE_MAX_TOKENS = 48` 上限；`plan_languages()` 通过 `_probe_many()` 将所有窗口的探测片段合并为单批推理，退化重探同样走批处理。
- **45s 子窗口拆分与 180s 逻辑段回并**：CUDA `transformers` 路径将 180s 逻辑窗口通过 `_split_subwindows()` 拆分为 `45s` 子窗口（`SUBWINDOW_SECONDS = 45`）整批并行转录；强制语言模式下若存在多个逻辑窗口，仍先跑第 0 个逻辑窗口做脚本快败校验（`WINDOW_SCRIPT_LIMITS`）。
- **批量对齐**：`_align_transformers_batched()` 按长度降序分批调用 `Qwen3ForcedAligner.align()`（动态上限 `8`，支持 OOM 减半重试）；完成后在 `_transcribe_once()` 中按原 `win_idx` 把词时间戳与文本合并回逻辑窗口段。

### 3. 跨步骤模型复用与显存清理（`core/qwen_asr.py`、`core/step2_asr.py`）

- `keep_models_loaded()` 与 `release_cached_models()` 在 `step2_asr.transcribe()` 期间缓存 ASR 与 Aligner 实例，避免 `detect_language()` 后重复加载 1.7B；若 `resolve_backend()` 选定 `whisper`，立刻释放 Qwen 缓存。
- `asr_session()` 通过可变 `state` 字典与 `finally:` 清理消除 `run` 闭包对模型/解码器的残留引用，并在退出 `asr_session` 时主动调用 `decoder.clear_graphs()`，确保在加载 `ForcedAligner-0.6B` 前释放图缓存与静态 KV 池（若剩余可用显存 `< 2800 MB` 会先释放 ASR 权重以防止 8 GB 显卡 OOM）。
- **v4.3.43 显存彻底回收修复**：修复 `release_cached_models()` / `asr_session()` / `_align()` 在调用 `_free()` 前残留解包局部变量强引用的问题，并通过 `core/vram_utils.py::reclaim_torch_cuda_vram(clear_cublas=True)` 在全部模型与 CUDA Graph 释放后调用 `torch._C._cuda_clearCublasWorkspaces()` + `empty_cache()` + `ipc_collect()`，解除 Windows 下 PyTorch C++ cuBLAS workspace 钉住 multi-GB caching allocator segment 的问题；`step2_asr.transcribe()` 退出 `finally:` 块同步调用 `detect_and_reclaim_main_process_vram()` 兜底回收。

### 4. Silero VAD 边缘快速扫描（`core/speech_edges.py`）

- `_load_vad_model()` 缓存模型实例并优先使用 `load_silero_vad(onnx=True)`。
- `trim_speech_windows()` 对每个窗口分别从左、右边界以 `5.0s` 块（`0.5s` 重叠）向内扫描，一旦检测到首/尾语音时间戳即停止，无需遍历整片中间音频；未检测到语音时保持原窗口不变。

---

## 六、关键参数与配置

| 配置键 | 默认值 | 说明 |
| --- | --- | --- |
| `asr.qwen_batch_size` | `'auto'` | CUDA 批处理并发数；`'auto'` 按空闲显存自动择优（OOM 自动降半重试），也可填 `1–32` |
| `asr.qwen_cuda_graph` | `true` | 是否开启 StaticCache + CUDA Graph + TF32 解码加速；失败自动回退 |
| `asr.qwen_window_seconds` | `45` | CUDA 下子窗口长度（秒，范围 `15–180`）；对齐后仍按 `180s` 逻辑段合并 |

设置界面入口：`设置` → `语音识别（ASR）` → `Qwen GPU 加速（CUDA）`（`app/settings.py`）；当后端选为 `Whisper（本地）` 时三项自动禁用。

---

## 九、验证方式与实测数据

- **单测与 UI 冒烟**：
  ```powershell
  .\.venv\Scripts\python.exe -m unittest tests/test_qwen_fallback.py tests/test_qwen_asr_perf.py tests/test_asr_router.py tests/test_asr_models.py tests/test_transcription_cache.py tests/test_no_speech.py tests/test_pack_release.py tests/test_engine.py tests/test_utterance_mode.py tests/test_qt_ui.py -v
  ```
- **RTX 3080 (20 GB) 实测**（`output/audio/raw.mp3`，`1693.12s` / 28.22 分钟，`1.7b` + `language: auto`）：
  - 全片端到端（含首次加载 1.7B、`detect_language`、11 逻辑窗口 / 33 次探测 / 44 子窗口转录、`ForcedAligner-0.6B` 对齐）：总耗时 **`56.64s`**（`RTF = 0.0335`，**`29.9x` 实时**；`time transcribe: 31.19s`、`time align: 5.75s`），峰值显存 **`7.33 GB`**，退出 `keep_models_loaded()` 后已分配显存 **`42.60 MB`**（v4.3.43 修复局部引用与 cuBLAS workspace 清理后，连续两轮退出 `keep_models_loaded()` 均降至 **`alloc=0.0 MB, reserved=0.0 MB`**）。
  - 180s 热态对比：`graph_on = 5.42s`（`time transcribe: 4.67s`）vs `graph_off = 11.53s`（`time transcribe: 10.82s`），输出逐字完全一致（`600` 词）。
  - 切分子窗口质量对比（180s 音频，以 180s 整段为基准）：`45s` 词相似度 `97.61%`、`60s` `97.37%`、`30s` `96.73%`。

---

## 十、相关文档

- [`../02-pipeline/02-语音识别ASR.md`](../02-pipeline/02-语音识别ASR.md)
- [`../03-subsystems/03-ASR引擎适配层.md`](../03-subsystems/03-ASR引擎适配层.md)
- [`13-asr-repetition-and-subtitle-timing.md`](13-asr-repetition-and-subtitle-timing.md)
