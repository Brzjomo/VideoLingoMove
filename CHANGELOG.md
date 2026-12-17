# 更新日志

## v4.3.49 — 2026-12-18

修复 700 条以上大队列场景下点击「暂停/继续」、滚动列表、运行期间以及打开「设置」窗口时界面卡顿甚至未响应数秒的问题（700 条真实队列实测：`rebuild_table` `16.261s → 0.041s`、暂停/恢复 `7.664s/7.675s → 0.013s/0.014s`、700 条批量估算更新 `~4s → 0.020s`、20 次进度刷新 `0.429s → <0.001s`、打开设置窗口 `10.807s → 0.042s`）。

- **大队列渲染与批量更新重构（`app/main.py`）**：
  - 主表格第 1–7 列由 `ResizeToContents` 改为 `Interactive` + 合理默认列宽（支持手动调整与双击表头按需自适应单列），消除逐行修改单元格触发 $O(N^2)$ 全表几何扫描的卡顿。
  - 新增零子控件委托 `ProgressBarDelegate`（`PROGRESS_ROLE`），使用原生 `CE_ProgressBar` 直接绘制第 3 列进度条，移除数百个 `QProgressBar` 子控件并统一通过 `_row_progress()` / `_set_row_progress()` 读写。
  - `rebuild_table()` 改为一次性 `setRowCount(len(self.items))` 预分配行，新增 `_path_to_row` $O(1)$ 路径索引；`_set_queue_paused()`、`stop_queue()`、`_normalize_queue_statuses()`、`_continue_asr_only_from_alert()`、`start_queue()` 与 `retry_failed()` 均用 `setUpdatesEnabled(False)` 包裹且跳过无变化单元格写入。
- **设置窗口秒开、鉴权锁分离与单次原子保存**：
  - `app/cleanup.py`：`dir_size()` 改用 `os.scandir()` 迭代遍历（34,062 个文件扫盘耗时由 9s+ 降至 ~0.16s）。
  - `app/settings.py`、`app/dubbing_settings.py`、`app/colab_settings.py`：打开设置弹窗不再同步扫描 `results/`、`.cache/asr`、ASR 模型目录、外置盘 Ming 音色或阻塞读取 Windows 凭据库，改为切页按需加载与后台异步统计（`_StorageStatsWorker` / `_reload_local_auth_status_async()`），嵌入态未切入 Colab 页时暂停 2s 状态表轮询。
  - `core/dubbing/colab_auth.py` & `core/dubbing/colab_pool.py`：`ColabAuthManager` 引入独立 `_refresh_lock` 串行网络 Token 刷新，`_lock` 不再跨网络持锁并内存缓存 `keyring` 状态；`ColabRuntimePool.refresh_client_config()` 不再持 `pool._lock` 嵌套调 `auth.configure()`，彻底消除设置弹窗被后台刷新阻塞的问题。
  - `core/config_utils.py`：新增 `update_keys()` 批量原子写；`SettingsDialog`、`DubbingSettingsDialog`、`ColabManagerDialog` 保存时合并为单次原子写盘（兼容单测对 `update_key` 的打桩）。
- **运行期防事件风暴、外置盘缓存与异步队列落盘**：
  - `app/main.py`：`DurationWorker` 支持传入 `known_durations` 跳过重复归档/ffprobe 探测，并通过 `estimated_batch` 合批回报结果（`on_estimates_batch()`）；新增 150ms 摘要刷新节流（`_schedule_summary_update()`）、2s `current_profile` 缓存与空闲跳过全表遍历的 `_on_summary_tick()`；`StreamBridge` 改为线程安全缓冲 + 60ms 合批刷新日志；新增 `_QueuePersistWorker` 使暂停/停止/任务完成/估算防抖走后台异步写盘，退出与显式 `persist_queue()` 保持同步刷盘。
  - `core/dubbing/reference.py`：为 `infer_local_model_variant()` 增加 30s 路径缓存，避免 UI 线程高频 `stat()` 外置盘。
  - `app/task_queue.py`：`QueueItem.as_dict()` 改为显式字典构造（避免 `dataclasses.asdict()` 递归拷贝开销），新增 `build_queue_payload()` 与 `save_queue_payload()`。
- **回归测试与文档**：
  - 更新并扩展 `tests/qt_smoke_cases.py`（零子控件断言与 700 项建表/暂停/批量估算/设置窗响应性回归）、`tests/test_config_atomic.py`、`tests/test_queue.py`、`tests/test_colab_tts.py`，并同步更新 `devdocs/`。

---

## v4.3.48 — 2026-12-18

调整 Google Colab 默认 GPU 算力规格为 **T4**、更新 T4 预估消耗速率为 `1.32 CU/h`，并精简算力规格文案（移除 `RTX 3080` 类比描述）。

- **Colab 默认规格与消耗速率调整**：
  - `core/dubbing/colab_api.py`：将 `GPU_CATALOG["T4"]["approx_cu_rate"]` 更新为 `1.32`、将 `T4` 设为 `0.5b` 模型默认推荐与 `ordered_accelerators()` 首位优先级（`tiny` 权重因 24GB+ 显存需求仍优先 `L4`），`assign_runtime()` 默认参数改为 `"T4"`；移除 `L4` / `A10G` 备注中的 `RTX 3080` 说明。
  - `core/dubbing/colab_pool.py`、`core/dubbing/colab_worker.py`、`app/duration_estimate.py`：同步将默认兜底 GPU 规格由 `L4` 调整为 `T4`（估算器对 `tiny` 仍兜底 `L4`）。
  - `app/colab_settings.py` & `config.example.yaml`：自动选择下拉框文案改为 `自动选择（默认 {default_pick} 优先）`，移除 `RTX 3080 相当算力` 描述，并更新示例配置注释。
- **回归测试与文档**：
  - 更新 `tests/test_colab_tts.py`（补充 T4 `1.32` 速率、默认 T4 选择及 L4 无 `3080` 文案断言）与 `devdocs/05-guides/14-colab-tts-guide.md`。

---

## v4.3.47 — 2026-12-18

修复长任务期间 Colab Proxy Token 到期前续期并发关闭在途 WebSocket 导致 `[WinError 10038] 在一个非套接字上尝试了一个操作` 并使远程实例误判失效回退本地的问题，并补齐瞬时 WebSocket 断链无损重连。

- **`core/dubbing/colab_api.py`**：
  - 新增 `ColabWsDisconnectedError(ColabSessionLostError)` 区分传输层断链与远端 VM/Kernel 失效。
  - 为每个 runtime 增加 `_token_locks` 串行化 Token 刷新；仅当 `proxy_token`/`proxy_url` 发生变化时调用 `close_kernel_channel(runtime, force=False)`，若通道正在执行任务则标记 `retire_after_use = True` 待本句完成后再平滑关闭，不再从 `colab-keepalive` 线程强拆在途 socket（`force=True` 保留用于主动释放实例/删除 Kernel 时立即唤醒阻塞线程）。
  - `execute_code(..., reuse_connection=True)` 全程在 `ch.lock` 内完成通道校验、创建与关闭；新增 `_ws_is_usable()` 校验 `connected` 与底层 `sock.fileno()`；将 `ws.settimeout(0.5)` 移入预帧断连重试范围；`_open_kernel_ws()` 遇到握手 `401` 时自动刷新一次 Token 后重试。
- **`core/dubbing/colab_worker.py`**：
  - `ColabWorkerSlot.synthesize()` 捕获 `ColabWsDisconnectedError` 且实例未进入 `release()`（`_releasing` 标记）时，自动关闭坏连接并重连同一活跃 Kernel 重试本句一次，保留已加载模型与同步音色；若远端返回 `NameError: synthesize_job` 则转为 `ColabSessionLostError` 触发重部署。
- **回归测试与文档**：
  - 扩展 `tests/test_colab_tts.py` 覆盖执行期 Token 续期延迟关断、空闲通道关闭与 `settimeout()` 报错重连、握手 401 刷新 Token 及 worker 单次断链重连/释放边界；同步更新 `devdocs/05-guides/14-colab-tts-guide.md`。

---

## v4.3.46 — 2026-12-16

修复后台高 GPU 占用/显存紧张触发 `CUDA error: an illegal memory access was encountered` 后，损坏的 CUDA 上下文进程未退出且被 `LocalRuntimePool` 反复复用导致后续视频连续失败的问题；同时支持突发 GPU 压力时主动让出资源、空闲后自动恢复与失败句子无损重跑。

- **毒化 CUDA 进程隔离与即时自毁**：
  - `core/dubbing/local_pool.py`：新增 `is_cuda_fatal_error()` / `is_gpu_error()`，在 `LocalRuntimePool` 的 `checkin()` / `checkout()` / `warm_count()` / `mark_idle()` 增加 `_is_provider_healthy()` 健康守卫彻底隔离毒化 worker。
  - `core/dubbing/ming_worker.py`：捕获不可恢复 CUDA 上下文异常时清理半成品音频、标记 `fatal_cuda: true` 并立即退出子进程释放显存（OOM 时调用 `empty_cache()`）。
  - `core/dubbing/ming.py`：`MingProvider` 新增 `_poisoned` / `is_healthy()` 与 `defer_cuda_error_recovery`，收到致命 CUDA 错误立即强杀子进程。
- **GPU 突发让出、空闲自动恢复与无损重跑**：
  - `core/dubbing/local_pool.py`：增强 `LocalAutoscaler`，新增 `record_gpu_fault()`、`compute_shed_count()`、`evaluate_standby_recovery()`、突发低显存多实例缩容与冷却期后并发上限自动回升。
  - `core/dubbing/scheduler.py`：`TTSJob` 新增 `infra_retries` / `max_infra_retries`，`TTSScheduler.requeue_on_infra_error()` 在 GPU/worker 故障时无损重派句子（不消耗 `attempts`）。
  - `core/dubbing/timeline.py`：分布式与单实例路径统一接入 GPU 故障即时销毁、按显存缺口主动让出多余/全部本地 worker 进入待机（混合模式下由 Colab 持续推进）、轮询检测到资源空闲后自动恢复并发、显存充裕连续异常时临时降级关闭 CUDA Graph（仅限当前视频且不回流热池），以及音频文件非空完整性校验。
- **回归测试与文档**：
  - 扩展 `tests/test_local_tts_pool.py` 与 `tests/test_dubbing.py`，同步更新 `devdocs/05-guides/12-dubbing-design.md`。

---

## v4.3.45 — 2026-12-15

修复队列全部完成后日志缺少汇总与空闲释放提示（暂停/继续 `_busy_count` 泄漏）、设置页 Colab 实例列表刷新未对账远端、以及释放/清理后上方账号活跃实例数不同步的问题。

- **主窗口完成日志与算力池 busy/idle 计数平衡**：
  - `app/main.py`：`MainWindow.on_all_done()` 在队列全部完成、有失败、中途停止及重新配音结束时均向日志区与状态栏输出明确汇总；新增 `_colab_pool_busy` / `_local_pool_busy` 守卫避免手动「暂停 → 继续」重复递增 `_busy_count` 导致结束时跳过空闲释放；若池内无本地托管 slot 但仍有未接管远端实例，日志提示可前往「Colab 算力」页查看或清理。
  - `core/dubbing/local_pool.py`：新增 `LocalRuntimePool.idle_remaining_seconds()`，并在 `mark_idle(idle_minutes=0, async_release=True)` 启动后台释放线程前先输出释放提示。
  - `core/dubbing/timeline.py`：`_synthesize_distributed()` 中使用 `try ... finally` 与标记变量保护 `local_pool.mark_busy()` / `pool.mark_busy()` 与 `mark_idle()` 的配对。
- **Colab 远端实时对账与账号状态同步**：
  - `core/dubbing/colab_pool.py`：`fetch_account_info()` 每次刷新均拉取实时 `list_assignments()`，自动清理远端已失效的本地 `self._slots`（保留 `starting` 状态）、取消失效空闲定时器，并以实时列表数量覆盖滞后的 `ccu-info` 活跃实例数（归零时同步将消耗速率置 `0.0`）；`release_all()`、`mark_idle()`（立即释放分支）、`clear_remote_assignments_cache()` 与 `acquire_workers()` 同步更新内存与磁盘账号缓存。
  - `app/colab_settings.py` 与 `app/settings.py`：`ColabSettingsPanel` 改用不可变标量元组比对账号状态并在 `refresh_runtime_table()`、手动释放、清理残留与 2 秒轮询时自动同步上方 `balance_label`；新增 `refresh_on_show()`，在设置窗切入「Colab 算力（TTS）」页或打开独立管理弹窗时自动刷新。
- **回归测试与文档**：
  - 扩展 `tests/test_colab_tts.py`、`tests/test_local_tts_pool.py`、`tests/qt_smoke_cases.py` 覆盖远端对账、缓存归零、暂停续跑池计数平衡与队列完成日志；同步更新 `devdocs/05-guides/14-colab-tts-guide.md` 与 `devdocs/04-interfaces/04-原生队列与入队规则.md`。

---

## v4.3.44 — 2026-12-15

新增 LLM 账户余额不足（HTTP 402 / 配额耗尽）检测、零重试快速熔断、队列自动暂停与「仅做 ASR 缓存续跑」机制，避免余额不足时反复报错、浪费重试或把任务误标为「失败」。

- **余额不足识别、零重试快失败与并发熔断**：
  - `core/task_runner.py` 新增 `InsufficientBalanceError` 与 `TaskRunner` 终态 `"insufficient_balance"`，新增 `signal_balance_error()` / `check_balance_abort()`（并在 `check_cancel()` 中检查），使高并发线程池内其余请求立即熔断。
  - `core/ask_gpt.py` 新增 `is_insufficient_balance_error()` 与 `format_balance_error_detail()`，识别 HTTP 402、`insufficient_balance_error`、`insufficient_quota`、`account_overdue` 及常见中英文余额不足/欠费报错（严格排除普通 429 限流、401/500/超时）；命中后跳过重试与退避等待并立即抛出 `InsufficientBalanceError`。
  - 更新 `core/utterance_mode.py`、`core/step4_2_translate_all.py`、`core/step5_splitforsub.py`、`core/step5_2_polish_subs.py`、`core/subtitle_trim.py`，透传 `InsufficientBalanceError` 与 `StopTask` 并取消未开始的并发 future，不再拆批重试或降级吞异常。
- **非失败归档与仅 ASR 模式**：
  - `app/engine.py` 的 `TaskResult` 新增 `insufficient_balance`、`asr_only`、`asr_completed` 字段，`build_steps(..., asr_only=True)` 支持只跑本地 `step2_asr.transcribe` 写入 `.cache/asr`。
  - 余额不足与仅完成 ASR 的任务归档至 `results/<视频名>_asr/`（不生成 `*_failed`），完整成功后不复用 `_asr` 并自动清理旧的 `<视频名>_asr`；`app/duration_estimate.py` 回溯历史时自动忽略 `_failed` / `_skipped` / `_asr`。
- **专属队列状态、提醒弹窗、默认暂停与设置页策略**：
  - `app/task_queue.py` 新增 `WAITING_BALANCE`（「余额不足」）与 `ASR_ONLY`（「仅完成ASR」）状态及持久化；启动加载队列时自动把旧版因 402 / `insufficient_balance_error` 标记为「失败」的记录迁移为「余额不足」。
  - `config.example.yaml` 与 `app/settings.py`（「大模型与计费」）新增 `api.on_insufficient_balance` 设置：默认 `pause`（提醒并暂停全部任务），可选 `asr_only`（跳过翻译与配音，继续完成本地 ASR 缓存）。
  - `app/main.py` 在触发余额不足时立刻释放/标空闲 Colab 与本地配音池、闪烁任务栏并弹出非模态提醒窗：默认暂停整批队列（支持充值/换 Key 后点「继续」原地续跑，或在弹窗切换「继续仅做 ASR」）；充值后点「开始」可直接续跑「余额不足」和「仅完成ASR」项并命中 `.cache/asr` 跳过转录直奔翻译。
- **回归测试与文档**：
  - 新增 `tests/test_insufficient_balance.py`，并扩展 `tests/qt_smoke_cases.py`（`balance_case` 与 `settings_case`）、`tests/test_qt_ui.py`、`tests/test_default_config.py` 与 `devdocs/04-interfaces/04-原生队列与入队规则.md`。

---

## v4.3.43 — 2026-12-15

修复 VideoLingo 主进程在 ASR 阶段结束后残留约 6–7 GB 显存未释放导致本地配音少开 worker 的问题，并新增主进程显存自动检测回收与「极低显存预留」设置。

- **主进程 ASR / cuBLAS 显存泄漏根因修复与自动回收**：
  - 新增 `core/vram_utils.py`（惰性检测 `sys.modules.get("torch")`，不影响 GUI 启动）：`reclaim_torch_cuda_vram()` 在模型释放且无活动 CUDA Graph 后依次执行 `gc.collect()` → `cuda.synchronize()` → `_cuda_clearCublasWorkspaces()` → `empty_cache()` → `ipc_collect()`，解除 Windows 下 PyTorch C++ cuBLAS workspace（`3 × 8.1 MB`）钉住 multi-GB caching allocator segment 的问题；`detect_and_reclaim_main_process_vram()` 自动检测并清理残留 Qwen 缓存与 PyTorch 保留显存。
  - 修复 `core/qwen_asr.py` 中 `release_cached_models()`、`asr_session()` 与 `_align()` 在 `_free()` 前保留局部变量强引用的问题，确保 `Qwen3-ASR-1.7B` 与 `Qwen3-ForcedAligner-0.6B` 权重立刻被回收；同步修复 `core/step2_asr.py`（WhisperX `transcribe_audio_with_whisper()` 清理顺序与 `finally:` 兜底、`transcribe()` 退出自动回收）及 `core/all_whisper_methods/demucs_vl.py`（`demucs_main()` `finally:` 显存回收）。
  - 在 `LocalRuntimePool.ensure_vram_headroom()` 卸载空闲配音 worker 前、以及 `core/dubbing/timeline.py` 进入配音前/调度启动前/动态扩缩容显存不足时自动触发主进程显存检测与回收；RTX 3080 实测连续两轮 `keep_models_loaded()` 退出后即降至 `alloc=0.0 MB, reserved=0.0 MB`。
- **新增「极低显存预留」设置（`dubbing.low_vram_reserve`）**：
  - `app/dubbing_settings.py`（「配音（TTS）→ 本地并发」下）与 `config.example.yaml` 新增 `dubbing.low_vram_reserve`（默认 `false`，`仅 Colab` 模式下禁用）。
  - 开启后将配音初始并发估算与动态扩容的显存预留从 `1.5–2.0 GB` 降至约 `0.25 GB`（`256 MB`），联动将 `LocalAutoscaler` 持续/紧急缩容门槛同步放宽至 `256 MB` / `128 MB`，并相应收紧 Qwen ASR 批处理预留（`384 MB`）与 `ensure_vram_headroom` 门槛，可在不运行其他高显存程序时多开本地并发 worker。
- **回归测试**：
  - 扩展 `tests/test_qwen_asr_perf.py`、`tests/test_local_tts_pool.py` 与 `tests/qt_smoke_cases.py`，覆盖强引用释放时机、`vram_utils` 自动检测回收、`ensure_vram_headroom` 预检、极低预留估算与扩缩容边界及设置页保存校验。

---

## v4.3.42 — 2026-12-15

大幅提升本地 Qwen3-ASR（1.7B / CUDA）转录与对齐吞吐（RTX 3080 实测 28.22 分钟音频端到端 `56.64s` / `29.9x` 实时，180s 热态较单条基线提速 ~10.6×），并集成到设置界面。

- **Qwen3-ASR CUDA Graph + StaticCache 批处理加速**：
  - `core/qwen_asr.py` 新增 `_QwenCudaGraphDecoder`：开启 TF32、prefill 仅对尾 token 计算 `lm_head` 省去整段 logits 显存、使用 `StaticCache` + 复用 `CUDA Graph`（`MAX_CUDA_GRAPH_ENTRIES = 1`，短于 `MIN_CUDA_GRAPH_TOKENS = 80` 的请求跳过图捕获）并每 8 步轮询 EOS；异常自动回退常规解码，遇到 CUDA OOM 自动减半 batch 重试。
  - 支持按当前可用显存自动估算并发数（`_resolve_asr_batch_size()`，45s 窗口最高 16 路、语言探测最高 24 路），同时优化 `plan_languages()` 为单批全窗口探测（`_probe_many()`），并为 `detect_language()` 增加 `48` token 上限。
- **45s 子窗口并行与批量 ForcedAligner（保持下游逻辑段不变）**：
  - CUDA 下默认将 180s 逻辑窗口拆为 `45s` 子窗口整批并行识别，并使用 `_align_transformers_batched()` 批量运行 `Qwen3ForcedAligner`；最后按原逻辑窗口重新合并 `text` 与 `words`，保证 `utterance_mode` 上下文与字幕切分质量不变。
- **会话级模型复用与严格显存回收**：
  - `core/qwen_asr.py` 新增 `keep_models_loaded()` 与 `release_cached_models()`，并在 `core/step2_asr.py` 中包裹语言探测与分段循环避免重复加载 1.7B；切分至 Whisper 或退出 ASR 时立刻清理闭包引用、图缓存并释放全部模型显存（实测峰值 `7.33 GB`、退出后仅余 `42.60 MB` CUDA 上下文）。
- **Silero VAD 边缘快速扫描**：
  - `core/speech_edges.py` 缓存 VAD 模型（优先 `onnxruntime`），`trim_speech_windows()` 改为从窗口两端以 5s 块向内扫描命中语音即停，23.5 分钟音频 VAD 耗时从 `22.63s` 降至 `1.42s`。
- **设置界面与测试**：
  - `app/settings.py`（`SettingsDialog._build_asr_page`）与 `config.example.yaml` 新增 `asr.qwen_batch_size`、`asr.qwen_cuda_graph`、`asr.qwen_window_seconds` 选项并与 `Whisper` 后端联动禁用；新增 `tests/test_qwen_asr_perf.py` 并扩展 `tests/qt_smoke_cases.py`，全部回归通过。

---

## v4.3.41 — 2026-12-15

解决点击「开始」「重试失败」以及「关闭主窗口」时界面无响应数 10 秒的问题（34 项真实队列实测：初始化 `16.38s → 0.82s`、`rebuild_table` `15.97s → 0.012s`、`retry_failed` `13.00s → 0.015s`、关闭窗口不再阻塞 UI 线程）。

- **配置原始字节校验读缓存**：
  - `core/config_utils.py` 新增 `_read_config_cached()` 与 `invalidate_config_cache()`，按配置文件路径与原始字节比对缓存解析结果，避免每次 `load_key()` / `load_key_or()` 重复触发 `ruamel.yaml` 解析（单次 ~22 ms → < 0.3 ms）；对返回的容器对象做 `copy.deepcopy()` 隔离，写入或外部修改立即失效。
- **队列刷新去重与防抖落盘**：
  - `app/main.py` 优化 `rebuild_table()`，使用 `setUpdatesEnabled(False)` 并在末尾统一调用一次 `update_queue_summary()`，消除 $O(N^2)$ 重复汇总。
  - `start_queue()` 与 `retry_failed()` 改为通过 `_refresh_row_cells()` 仅原地刷新状态变更行，不再重建整张表格；`on_estimate_ready()` 通过 500 ms 防抖定时器 `_schedule_persist_queue()` 批量落盘 `.state/queue.json`。
  - `_refresh_colab_status_bar()` 与 `on_all_done()` 先通过 `has_colab_pool()` / `has_local_pool()` 检查后再访问池实例，并通过信号 `log_message` 保证跨线程日志安全。
- **异步非阻塞关窗与并行快速释放**：
  - `MainWindow.closeEvent()` 在存在运行中任务或活跃算力实例时立即返回并置灰界面，交由 `_ShutdownWorker` 在后台并发停止队列、`DurationWorker`、Colab 实例与本地配音 worker（带 10s 看门狗与 `_detach_running_thread()` 安全解绑兜底），清理完成后自动关闭。
  - `core/dubbing/colab_api.py`、`core/dubbing/colab_worker.py` 与 `core/dubbing/colab_pool.py` 支持多槽位并行释放、先断 WebSocket 通道再带超时获取 `_exec_lock`（防止执行期死锁）、快速退出时跳过冗余 `delete_kernel`，以及 `mark_idle(..., async_release=True)` 异步释放。
  - `core/dubbing/ming.py`、`core/dubbing/local_pool.py` 与 `core/dubbing/timeline.py` 跟踪活跃本地配音 worker，支持 `release_all(fast=True, include_active=True)` 并行强杀与 `mark_idle(..., async_release=True)`。
  - `core/step1_input.py` 与 `app/duration_estimate.py` 支持通过 `cancel_event` 迅速终止 `ffprobe` 与归档回溯扫描。
- **回归测试**：在 `tests/test_config_atomic.py`、`tests/test_colab_tts.py`、`tests/test_local_tts_pool.py`、`tests/qt_smoke_cases.py` 与 `tests/test_qt_ui.py` 新增配置缓存、并发/防死锁释放、异步 `mark_idle` 及 `ui-responsiveness` 冒烟用例。

---

## v4.3.40 — 2026-12-14

全面优化本地 GPU TTS 推理与并发调度，并支持自动发现与接管远端活跃的 Colab 实例。

- **本地 TTS 单卡推理加速（CUDA Graph + TF32）**：
  - `core/dubbing/ming_worker.py` 开启 TF32 与 `set_float32_matmul_precision("high")`，收紧 `loguru` 日志级别为 `WARNING`，并对 Ming-3.0-tts-0.5b 的 CFM DiT 采样与 Aggregator 投影启用懒捕获 `torch.cuda.CUDAGraph`；在捕获项中持久持有 `t_buf`、执行 `.clone()` 输出隔离与首次数值一致性校验（不一致或非有限值自动降级回退 Eager）。
  - `core/dubbing/ming.py` 新增 `--worker-id` / `--no-cuda-graph` 参数与按 worker 分文件落盘 `stderr` 日志，并在 Windows 上跳过不支持的 `PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True`。
- **本地多并发自动择优、动态扩缩容与跨视频热池**：
  - 新增 `core/dubbing/local_pool.py`（`probe_gpu_metrics`、`compute_vram_reserve_mb`、`estimate_worker_vram_mb`、`recommend_local_workers`、`LocalAutoscaler`、`LocalRuntimePool`），支持自动/固定并发（`dubbing.local_workers`）、运行期间按显存/功耗/温度/吞吐饱和度动态增减 worker（`dubbing.local_dynamic_scale`）、以及 CUDA OOM 时自动降低并发上限并重派任务。
  - 默认关闭句尾缩容（`allow_tail_drain=False`），整批队列处理期间通过 `LocalRuntimePool` 跨视频复用已预热的本地 worker 与 CUDA Graph；跨视频持久化实测单实例显存并采用合理预留（8–12 GB 预留 1.5 GB，20 GB+ 上限 2.0 GB，自动上限 6），下一视频在 ASR（`core/step2_asr.py`）按需让出多余显存后进入配音可自动补齐并发；队列完成后按空闲超时自动释放显存（`app/main.py`）。
  - `app/dubbing_settings.py`、`config.example.yaml`、`app/duration_estimate.py` 新增本地并发/动态扩缩容/CUDA Graph 设置项，并将本地速率估算上限从 `15.0` 放宽至 `45.0` 字/秒。
- **远端活跃 Colab 实例自动发现与接管**：
  - `core/dubbing/colab_api.py` 新增 `runtime_from_assignment()`、`find_reusable_runtimes()`、`list_kernels()`，支持探测当前账号下远端已在运行的 GPU 实例与活跃内核。
  - `core/dubbing/colab_worker.py` 在部署脚本中保留既有内核 `_STATE` 避免重复加载权重，并在 `ColabWorkerSlot.start()` 优先复用活跃内核；`core/dubbing/colab_pool.py` 在申请实例与遇到 HTTP 412 配额上限时自动接管可复用远端实例，`app/colab_settings.py` 直接在运行时列表中展示未纳管的远端活跃实例。
- **测试与文档**：新增 `tests/test_local_tts_pool.py`（覆盖 CUDA Graph 数值校验与回退、显存预留、动态扩缩容、跨视频热池复用与实测显存记忆），扩展 `tests/test_colab_tts.py`（远端实例接管）与 `tests/qt_smoke_cases.py`，并更新 `devdocs/05-guides/12-dubbing-design.md` 与 `devdocs/05-guides/14-colab-tts-guide.md`。

---

## v4.3.39 — 2026-12-14

支持配音任务暂停后继续时自动按设置重新拉起或补齐缺失的 Colab 实例，并增强 OAuth Token 刷新在代理波动下的瞬时 TLS/网络重试能力。

- **暂停后继续自动恢复 Colab 实例**：
  - `TaskRunner` 新增 `_resume_count` 与 `current_resume_count()`，`resume()` 解除暂停阻塞前递增计数并在 `start()` / `reset()` 清零。
  - `TTSScheduler` 新增 `has_unfinished_jobs()`、`clear_worker_failures()`、`release_job()` 与 `set_prefer_numeric_remote()`，远程 worker 重新进入 `STARTING`/`READY` 时复位数字符号回退标记，允许同编号替换实例接手先前失败任务。
  - `core/dubbing/timeline.py` 将 Colab 启动封装为 `launch_colab_acquire()`，在 `_synthesize_distributed()` 监控循环中感知恢复后通过 `colab_config_loader` 读取最新配置，在无可用实例、在线数少于设置或配置变更时自动重新拉起/补齐实例；通过 `active_remote_slots` 防止对已存活热复用实例重复起线程或被旧线程覆盖状态。
- **OAuth 刷新网络重试与槽位清理**：
  - `ColabAuthManager._refresh_creds()` 对 `TransportError` / `SSLError`（如 `SSLZeroReturnError`）/ `ConnectionError` / `Timeout` 增加最多 3 次退避重试（`1.0s`、`2.5s`），每次重建并关闭 HTTP 会话；对 `RefreshError` 等凭证失效错误仍立即报错。
  - `ColabRuntimePool.acquire_workers()` 在启动失败或取消释放后立即从 `_slots` 移除失效槽位，避免状态快照残留。
- **工程协作规范与忽略规则**：
  - 新增根目录 [AGENTS.md](AGENTS.md) 固化版本迭代与提交规范，同步清理 `.gitignore`（放行 `!AGENTS.md`、显式忽略 `/参考文档/`、去除重复条目并统一 LF 换行）。
- **测试与文档**：在 `tests/test_colab_tts.py`、`tests/test_task_runner_pause.py`、`tests/test_pack_release.py` 补充恢复计数、OAuth 重试、失败槽位清理与暂停继续重拉起 Colab 集成测试，并更新 `devdocs/05-guides/14-colab-tts-guide.md`。

---

## v4.3.38 — 2026-12-14

修复视频末尾无解说时中文配音副音轨短于视频，导致播放器在尾段点击或拖动进度条跳回开头重播的问题。

- **根因**：`_assemble()` 仅按最后一条配音结束时间 + 0.2s 分配 WAV 缓冲区，混流也未对配音轨补齐尾部静音；当视频最后一段无解说时，MP4 内中文配音流比视频与原音轨更短，播放器在配音轨下 seek 越过音轨 EOF 后会卡顿并重置回 `00:00`。
- **拼轨补静音**：`_assemble()` 新增 `min_duration` 参数，在末尾补齐数字静音至不短于目标时长（同时不截断超出视频时长的语音）。
- **混流兜底与快启**：`_mux_command()` / `_mux()` 新增 `dub_min_duration`（未传时自动探测源视频时长兜底），为配音轨追加 `apad=whole_dur=...` 并启用 `-movflags +faststart`；`run_dubbing()` 取输入视频与成片视频的较大时长传给拼轨与混流。
- **回归测试**：在 `tests/test_dubbing.py` 新增 `_assemble` 补静音/不截断测试、`_mux_command` 参数测试及真实 `ffmpeg`/`ffprobe` 端到端混流时长验证，并同步更新 `tests/test_colab_tts.py` mock 签名与版本号 `4.3.38`。

---

## v4.3.33 — 2026-12-13

设置界面重构为 Windows 原生 16:9 横屏「左侧导航 + 右侧内容页」布局，并整合大模型与配音配置。

- **16:9 分栏导航**：`SettingsDialog` 默认尺寸调整为 `960×540`（最小 `860×480`），左侧固定导航栏分为
  「常规与字幕」「大模型与计费」「语音识别（ASR）」「配音（TTS）」「输出与维护」5 页，右侧套无边框
  `QScrollArea` 兜底，高 DPI 下不再出现竖屏感或按钮裁切。
- **大模型与计费收拢**：原独立的 API 接口配置（Base URL / Key / 模型 / 最大 Token / 并发）、
  LLM 翻译策略（断句优化 / 字幕润色 / 整段翻译）以及 Token 价格表统一归入「大模型与计费」页；
  新增 API Key 显示/隐藏切换，并在切换计费模型时自动暂存已修改的单价，避免切换丢失。
- **配音设置合入**：从 `app/dubbing_settings.py` 拆出可复用的 `DubbingSettingsPanel` 嵌入设置页，
  与「常规与字幕」页的配音总开关双向同步；保留 `DubbingSettingsDialog` 类以兼容既有调用与测试。
- **主窗口文案澄清**：主界面顶部「模型…」按钮与弹窗标题改为「本地模型管理… / 本地模型管理」，
  避免与大模型（LLM）配置混淆；设置页修改源语言保存后同步刷新主窗口工具栏。
- Qt 冒烟测试补充 16:9 比例、5 页切换、LLM 控件、配音开关双向同步与「本地模型管理」按钮断言。

---

## v4.3.32 — 2026-12-11

配音响度改为「标准化到标准响度」，不再拿原音轨当参考；顺带修掉单字/双字配音偏响。
同一版本新增 MPEG-TS 视频支持（`ts`/`m2ts`/`mts`），并按内容排除同后缀的 TypeScript 源码。

- **根因**：ffmpeg `ebur128` 的 integrated loudness 需要 ≥400ms 的 gated block，
  短于 0.4s 的输入会直接报绝对门限 **-70 LUFS**（实测 0.38s→-70.0、0.40s→-27.8）。
  旧代码按它算增益得到 `-23 - (-70) = +47dB`，被 clamp 成 **+15dB**——单字/双字
  裁完静音常不足 0.4s，于是成了整条音轨里最响的部分。
- **短句循环测量**：`_measure_clip_loudness()` 把不足 0.5s 的片段循环拼到 2s 再测
  integrated loudness（同一段语音电平不变，只是凑够 gated block）；-70 LUFS 视为
  “没测到”（静音/仍过短），增益记 0，不再被顶到 +15dB。
- **标准响度**：新增 `dubbing.loudness_mode`（`standard` 默认 / `source` / `off`）。
  `standard` 下逐句与整轨都归一到 `dubbing.loudness_target`（默认 **-16 LUFS**，
  范围 -30~-14），不再读取原音轨；`source` 保留旧的对齐原音行为；`off` 完全不处理。
- **旧配置自动映射**：只有 `dubbing.normalize_loudness` 时 `true`→`standard`、
  `false`→`off`，升级后不用改配置，也不会悄悄退回旧行为。
- **少动一次电平**：逐句目标从固定 -23 LUFS 改成同一目标响度，整轨补增益趋近 0，
  避免“先压到 -23、整轨再整体抬 +N dB”。
- 设置页「配音设置」新增「响度」「目标响度」两项，切到非 `standard` 时目标值自动禁用；
  `dubbing.json` 的 `loudness` 记录 `mode` / `clip_target` / `track_target` /
  `track_measured`。
- 新增用例：模式映射（含旧键兼容）、目标值 clamp、0.2s 短片段循环测量不再返回 -70、
  静音片段不产生增益；Qt 冒烟新增配音设置窗断言。

### 支持 TS / M2TS 视频（排除同后缀 TypeScript 源码）

- **之前为什么不行**：不是解码问题（流水线全程走 ffmpeg，容器格式本就无所谓），而是三处
  白名单都只写了 7 种后缀——`allowed_video_formats`、窗口的文件选择框、重新配音对话框。
- **白名单与选择框**：`config.example.yaml` 增加 `ts`/`m2ts`/`mts`（电视录制、AVCHD 原盘、
  摄像机素材）；文件选择框改为由 config 生成（`app/ingest.dialog_filter()`），不再在
  `app/main.py` / `app/redub_dialog.py` 里各自硬编码一份后缀表。
- **不依赖旧配置**：`config.yaml` 不进版本库、升级也不会补新键，所以 TS 家族改为**按内容**
  判定——`step1_input.looks_like_mpegts()` 读前 ~776 字节，按 188（裸 TS）/192（M2TS）字节
  包长扫同步字节 `0x47`，连中 4 个才算视频。旧配置直接可用，不必手改。
- **不把 TypeScript 当视频**：`.ts` 与源码撞后缀，上述内容校验同时挡住代码文件；同步字节不在
  文件开头（录到一半开始录像）也能认，读不到文件时放行，避免静默吞掉真素材。递归入队额外
  整层跳过 `node_modules`。
- **两处入口同规则**：入队（`app/ingest.is_media_file`）与流水线（`step1_input.find_video_files`
  经 `is_supported_video`）共用判定，批量模式也挡得住。
- 新增 8 个回归用例（源码拒绝、188/192 包、流从中间开始、过短文件、旧配置兼容、混合目录、
  `output/` 混入源码）；全量 593 例通过。

---

## v4.3.31 — 2026-12-09

队列列表下方新增「视频总数 / 视频总时长」，一眼看出这批任务有多少量。

- **视频总数**：队列里的视频条数（含排队中/已完成/失败，不区分状态）；悬停可看
  排队中 / 运行中 / 已完成 / 已跳过 / 失败 / 已停止 的分布。
- **视频总时长**：各视频源时长（ffprobe 或归档 `task.json`）之和，`HH:MM:SS`，小时不封顶。
- **未知不计入 0**：还没探测完时长的项单独标注「N 项时长待探测」，总时长只算已知部分，
  不会因为新入队还没跑 ffprobe 就显示成偏小的值；探测结果回来（`on_estimate_ready`）后
  自动刷新。
- 该行与原有的「总进度/总花费/总耗时/预计总耗时/预计完成」分成两行：这行是队列的
  静态体量信息，下面一行才每秒动态刷新；空队列时两行一起隐藏。
- 新增 1 个冒烟断言（总数/总时长求和、未知项标注、有任务时显示）；顺带补回
  `core/ask_gpt.py` 漏掉的 `import random`——`_retry_delay()` 的抖动用它，请求失败
  走重试时会抛 `NameError` 而不是按退避重试。

---

## v4.3.30 — 2026-12-07

配音阶段「暂停/停止」现在真的生效（此前点了不响应，TTS 会一路合成到整段结束）。

- **根因**：`core/dubbing/timeline.run_dubbing()` 的逐句合成循环没有
  `check_cancel()` 检查点；`TaskRunner.pause()` 只改状态，TTS 线程继续跑。
  点「停止」更糟：引擎线程继续合成，结束后还会被 `_run()` 覆盖成「完成」。
- **暂停语义**：每句开头检查——暂停会等当前这句合成完，在下一句前阻塞；
  进度冻结、GPU 空闲、模型保持加载；点「继续」从下一句接着合成。
- **停止语义**：同样在当前句之后退出；`finally` 把已完成片段写进 `.cache/tts`
  并关闭引擎，任务标记「已停止」。重新排队时配音直接复用缓存，不会从头重配。
- **其它检查点**：启动引擎前、变速/对齐循环、拼接整轨前、写回视频前，
  避免暂停后仍改动源文件。
- 新增 3 个回归用例（步骤内暂停阻塞/恢复、停止脱身、配音循环检查点守卫）；
  全量 579 例测试通过。

---

## v4.3.29 — 2026-12-07

字幕时间轴：ASR 整块复读导致 3–20ms 的畸形字幕，并让配音从该点起整体后移。

- **根因**：`5 Texturing in Substance Painter` 的第 7 个 ASR 窗口（1160–1323s）里，
  Qwen3-ASR 把同一段 13 句内容循环复读了 7 次（9366 字，正常窗口约 3000 字），
  ForcedAligner 随后把重复文本压到同一批时间戳上。于是 82 条字幕的时长只有
  3–20ms，其中 69 条挤在 2.3 秒里；配音排程为这些“一句也放不下”的字幕不断顺延，
  漂移累计到 326 秒（后面听起来整体偏移）。
- **整块复读检测**：`core/qwen_asr.is_repetitive()` 新增句子级判据——同一句
  （≥8 个字母/数字）出现 3+ 次且覆盖 ≥50% 转录字符，即判为退化，走既有的
  “拆成 60s 窗口重试”流程。实测事故窗口覆盖率 0.896，其余 15 个正常窗口均为 0.000。
- **词时间兜底**：`core/utterance_mode._utterance_units()` 发现一段里 ≥30%（且 ≥2 句）
  的句子时长 ≤50ms 时，判定词时间失效，按文本长度把整段时长重新分配给各句；
  不再沿用“每句强行 +0.01s”的畸形时间轴。
- **缓存日志**：配音缓存命中提示同时显示持久缓存和结果目录两个来源。
- **数据修复**：该视频窗口 7 已重新转录（3063 字/597 词，无复读）、重译并重配：
  字幕 737 条、0 条 <0.2s（原 808 条、82 条 <0.2s）；配音 659/729 组直接复用缓存，
  排程最大漂移从 326 秒降到 2.1 秒。
- 新增 5 个回归用例（复读检测、正常文本不误判、退化词时间重排）；全量 576 例通过。

---

## v4.3.28 — 2026-12-07

配音稳定性：外置盘掉线、Ming worker 崩溃时不再整条任务白跑。

- **崩溃原因不再丢失**：`core/dubbing/ming.py` 之前把 worker 的 stderr 丢进
  `DEVNULL`，失败时又去读 `process.stderr`（永远是 `None`），所以任务日志里只剩
  一句空白的「配音引擎退出：」。现在 stderr 追加写入
  `output/dubbing/ming_worker.stderr.log`，报错会带上退出码
  （如 `0xC0000005`，CUDA/torch 原生崩溃）和错误尾段。
- **worker 崩溃自动重启重试**：合成中 worker 异常退出时，自动重启引擎并重试当前
  句子（默认 3 次，`dubbing.tts_retry_attempts`），不再因为一次崩溃丢掉已完成的
  几十分钟配音；返回 JSON error 的业务错误不重试。
- **卡死看门狗**：单句合成超过 `dubbing.tts_timeout_seconds`（默认 300 秒）或加载
  模型超过 `dubbing.start_timeout_seconds`（默认 900 秒）即强制结束 worker，
  按崩溃流程重启重试，避免 GPU 挂死时整晚卡在一句上。
- **外置盘掉线可等待**：Ming 的 venv/模型/音色目录放在移动硬盘上时，目录暂时不可用
  会先等待 `dubbing.drive_wait_seconds`（默认 120 秒）再报错，并明确提示
  「Ming 目录不存在 / Python 不存在（磁盘可能已断开）」，而不是含糊的
  「Ming 音色不存在：builtin:灵小川」。
- **TTS 片段持久缓存**：新增 `.cache/tts/<voice_key>/`，每 10 组增量落盘（原子写
  manifest），失败后重跑/重试会直接复用已合成的句子；`output/` 被清空也不影响。
  上次结果目录里的旧 manifest 仍会被读取并迁移。全部命中缓存时不启动 TTS 引擎。
- **重新配音成功提升目录名**：`results/<名>_failed/` 重新配音成功后自动改回
  `results/<名>/`，队列里的结果路径同步更新，不再出现“已完成但目录带 _failed”。
- **配音日志进任务日志**：`app/engine.build_steps()` 把 `log` 传给配音步骤，
  `results/<视频>/details/run.log` 现在会记录音色、引擎启动、每 10 组进度、
  崩溃与重试，用于事后排查。
- **配音设置提示**：Ming 目录不可用时，音色下拉框会显示「Ming 目录不可用，请检查
  磁盘是否断开」并把原因放进 tooltip，而不是只给一个空列表。
- 新增崩溃重试、超时看门狗、缓存合并、目录不可用提示、目录名提升等 11 个回归用例；全量 571 例测试通过。

---

## v4.3.27 — 2026-12-06

队列结束后的预计完成对比。

- **保留预计完成**：全部任务结束后，`预计完成` 不再被覆盖成 `—`，继续显示最后
  一次预测时间；便于和实际结束时间对照。
- **新增完成时间**：汇总行在结束后显示 `完成时间 HH:MM:SS（晚/早 HH:MM:SS）`，
  实际与预计相差不到 1 秒显示「准时」。
- **持久化**：`finished_at` / `estimated_finish_at` 随 `.state/queue.json` 保存，
  重启后仍能回看上一批的预计完成、实际完成和偏差；新入队/重试/重新开始时清空。
- 新增队列时间元数据与 Qt 完成态回归用例；全量测试通过。

---

## v4.3.26 — 2026-12-06

处理时长预估/完成时间的准确性修正，以及无人声视频、macOS 元数据、中文路径解码的修复。

- **配音最后一步按组数预估**：`TaskRunner` 支持步骤内细进度；配音每合成一组调用
  `report_subprogress((i+1)/N)`，总计行用「配音已用时间 × 剩余组数 / 已完成组数」
  外推剩余，不再因步骤进度固定而每秒漂移；中途暂停的步骤时间也会扣除。
- **超时后不再把剩余归零**：当前项实际耗时超过原预估时，按当前进度外推剩余时间，
  并给后续未完成项乘实际速度系数（限幅 2.5×）；悬停总计行可看当前进度、已用时间、
  外推剩余和速度系数。
- **无语音视频正确处理**：有音轨但没有人声（纯音乐/静音）时，ASR 返回空 segments
  不再触发 `KeyError: 'text'`；新增 `SkipTask`/`已跳过` 状态，不当作失败、不进入重试、
  不计入估算历史，产物归档到 `results/<名>_skipped/`，状态提示写明原因；
  旧队列里因空 ASR 报 `KeyError: 'text'` 的失败项，启动时会自动迁移为「已跳过」。
- **忽略 macOS 元数据文件**：拖入从 macOS 拷贝的课程目录时，`._Overview.mp4` 这类
  AppleDouble 文件以前会被当成视频入队（ffprobe 读不出时长，列表显示 `-`）；
  现在 `app/ingest.py` 在入队时过滤 `._*`、`__MACOSX/`，`load_queue()` 也会在恢复
  旧队列时丢掉这类条目。
- **中文路径解码**：ffprobe/ffmpeg 的 stderr 改为 `encoding="utf-8", errors="replace"`，
  避免 Windows 默认 GBK 解码含 `–` 的目录名时抛 `UnicodeDecodeError`。
- 新增 `test_no_speech` / `test_task_runner` 细进度等回归用例；全量 559 例测试通过。

---

## v4.3.25 — 2026-12-05

队列列表新增「视频时长」「处理速度」「预计耗时」三列，并加入后台自动时长估算。

- **视频时长**：入队后后台用 ffprobe 探测（有归档时优先读 `task.json`/字幕结束时间，
  避免为了旧任务重复读外置盘）；结果写入 `.state/queue.json`，重启后直接显示。
- **处理速度**：`视频时长 ÷ 处理耗时`，显示为 `0.38×`；`1.00×` = 实时，越大越快。
- **底部总计新增**：在「总耗时」旁显示「预计总耗时」和「预计完成时间」，每秒动态刷新；
  处理中的条目按实时 elapsed（扣掉暂停时间）计算剩余，进度正常时完成时间保持稳定；
  队列暂停时显示「已暂停」，有未估算项时用 `≥` / 「待估算」标明下限。
- **清理安全性**：估算历史在 `.state/estimate_history.json`；设置页「清理转录缓存」
  （`.cache/asr`）与「清空结果目录」（`results/`）都不会删除它。
- **预计耗时**：新增 `app/duration_estimate.py`，把历史成功任务记到
  `.state/estimate_history.json`，拟合
  `基础耗时 = a×视频时长 + b×原文字数 + c` 与 `配音耗时 = d×原文字数`，
  再按当前设置叠加「配音 / 仅转录 / 压制字幕 / 逐行润色」。首次使用自动补录
  `results/` 里已有的归档（含 `details/src.srt` 字数与 `details/dubbing/clips`
  的时间跨度），没有历史时用实测默认系数兜底。
- 新增视频入队即后台计算一次；视频还没跑 ASR 时按「时长 × 历史每秒字数」估文本量，
  本次任务的 `src.srt` 一出现就用真实字数刷新预估；任务结束后记录真实耗时/字数/设置，
  并自动重算列表里未完成项。设置保存后也会自动重算。
- `app/engine.py` 记录每个步骤的真实耗时、媒体时长、原文字数和配音步骤耗时（写入
  `task.json`），并通过 `on_text` 回调把真实字数实时交给界面。
- `app/task_queue.py` 的 `QueueItem` 增加时长/字数/估算字段，兼容旧 `queue.json`。
- 新增 `tests/test_duration_estimate.py`；`test_queue` / `test_engine` / Qt 冒烟
  （新增 `estimate-columns` 用例）/ `test_ingest` / `test_media_input` 同步扩展。
- 全量测试通过；README 与队列接口文档更新。

---

## v4.3.24 — 2026-12-05

按实际使用习惯调整首次安装的默认设置，并去掉「整段翻译（实验）」里的“实验”标签。

- `config.example.yaml`（首次安装会自动复制为 `config.yaml`）默认值调整：
  - `subtitle.copy_to_source_dir: true` + `subtitle.copy_to_source_which: 'trans'`
    （处理完把**纯译文**字幕复制回视频目录）；
  - `subtitle.skip_if_source_has_subtitle: true`（视频旁已有同名 `.srt` 时不入队）；
  - `translation.utterance_mode: true`（整段翻译）；
  - `dubbing.enabled: true`（生成配音副音轨）；
  - 其余保持：仅转录关、LLM 断句优化开、字幕润色关、压制字幕关（`resolution: 0x0`）。
- 设置页「整段翻译（实验：…）」改为「整段翻译（按 ASR 分段整体翻译，再按译文切字幕）」；
  README、设计文档、`core/utterance_mode.py` 同步去掉“实验/默认关”的表述，
  状态改为“已实现（默认开）”。
- 已有 `config.yaml` **不会被覆盖**；想套用新默认值可删除/改名后重新生成，
  或在设置页逐项调整。
- `test_default_config` 按新默认值断言；全量 531 例测试通过。

---
## v4.3.23 — 2026-12-05

修复配音/压制阶段接连弹出大量控制台窗口的问题。

- 根因：GUI 用 `pythonw` 启动（`run_native.bat`），进程本身没有控制台；每次
  `subprocess` 启动 ffmpeg/ffprobe/独立 worker 时，Windows 都会给子进程新建一个
  黑色控制台窗口。配音阶段每段音频要跑多次 ffmpeg（裁静音、测响度、变速、重采样、
  混流），因而连续闪窗。
- 新增 `core/subprocess_utils.py`：
  - `run_hidden()` / `popen_hidden()`：Windows 下带 `CREATE_NO_WINDOW` +
    `STARTUPINFO(SW_HIDE)`，其余平台原样透传；
  - `install_no_console_default()`：GUI 入口（`app.main()`）装一次进程级默认值，
    第三方库（`whisperx.audio`、`pydub`）自己调 ffmpeg 时也不弹窗；显式传
    `creationflags` 的调用（设置页「体检/修复」要弹控制台）保持原样。
- 全部运行期 ffmpeg/ffprobe 调用改用隐藏版本：配音时间轴/参考音色/Ming worker、
  ASR 音频转换与静音检测、Qwen 音频解码、字幕压制、输入时长探测。
- `step7` 压制改为 `communicate()` 收 stderr：避免无控制台时写管道死锁，失败时
  把 ffmpeg 错误尾部带进异常信息。
- 新增 `tests/test_subprocess_utils.py`；在 `pythonw` 父进程下用
  `GetConsoleWindow()` 实测：修复前子进程能拿到控制台（`!=0`），修复后为 0。
- 全量测试通过；README、配音设计文档、流水线步骤指南同步。

---
## v4.3.22 — 2026-12-05

新增「已有字幕的视频自动跳过」开关。

- 设置 →「语言与字幕」新增「视频旁已有同名 .srt 时跳过（不加入队列）」，默认关，
  配置键 `subtitle.skip_if_source_has_subtitle`。
- 拖入文件/文件夹时，若源视频同目录下已有 `<视频名>.srt`（大小写不敏感），该视频
  直接跳过、不入队；状态栏与日志会显示跳过数量，全部被跳过时弹提示并说明如何关闭。
- 只认**完全同名**的 stem：`a.mp4` ↔ `a.srt`；`a.zh.srt` / `a.en.srt` 这类语言变体
  不算「已有字幕」。
- 只影响新入队；已在队列里的任务不受影响（可手动删除）。
- `app/ingest.py` 新增 `has_same_name_subtitle()`；`expand_paths()` 增加
  `skip_with_subtitle` / `skipped` 参数，默认行为不变。
- 新增 ingest / 默认配置用例与 Qt 冒烟 `skip-srt` 用例；README、队列接口文档、
  配置参数文档同步。

---
## v4.3.21 — 2026-12-04

新增「费用明细」：列表右键可查看该视频逐阶段、逐次调用的费用。

- 结果目录本来就保存了费用数据（`results/<名>/details/`）：
  `cost_ledger.json`（逐次调用：时间/阶段/模型/峰谷/三类 tokens/单价/金额）、
  `cost_report.txt`（人读报表）、`cost.txt`、`task.json`（总费用与耗时）。
- 右键菜单新增「费用明细…」：新窗口展示总费用、调用次数、缓存命中率、峰/谷次数、
  三类 token 总量与耗时；提供「按阶段」「逐次调用」两张表以及「报表原文」。
  支持一键「复制明细」（TSV，便于贴到表格/聊天）。
- 数据读取放在 `core.pricing.read_archived_cost()`：优先逐次台账；旧结果没有台账时
  退回 `task.json` 的总费用，再退回队列里记录的金额，并在窗口底部说明降级原因；
  台账损坏/缺失不会弹错，窗口始终可打开。
- 阶段名（`log_title`）映射成中文（术语提取 / 语义断句 / 翻译 / 整段翻译 / 字幕润色 /
  时间轴对齐…），未知阶段原样显示，不丢信息。
- 新增 `app/cost_dialog.py`；`tests/test_pricing.py` 增加归档回读用例，
  Qt 冒烟新增 `cost` 用例；README、队列接口文档、v4 方案文档同步。

---
## v4.3.20 — 2026-12-04

修复「暂停/停止只作用于当前一项」：现在一次点击就停住整个队列，再点「开始」从中断处继续。

- 暂停：
  - 列表里所有没结束的项一起显示「已暂停」（新增 `paused` 状态；重启时恢复为「排队中」，
    不会自动续跑）；
  - 当前任务冻结在检查点，队列线程停在「开始下一项」之前：即使当前项刚好在这时跑完，
    也不会再自动开始后面的视频（旧行为：按一次暂停只能停住一项，得一项项按过去）；
  - 暂停请求赶在任务创建之前到达时，新任务会带着暂停启动（`TaskRunner.pause()` 允许在
    `start()` 之前调用），不会再先跑出第一个步骤；
  - 点「继续」从暂停处接着处理。
- 停止：
  - 当前任务硬停，其余「排队中/已暂停」的项一起标成「已停止」，队列线程退出，
    不再静默继续处理后面的视频；
  - 再点「开始」只续跑被中断的项：已完成的不重跑，失败项仍要显式「重试失败」。
- 「重新配音…」是单条任务：暂停/停止不会改动队列里其它项；重配被中断时保留该条目
  原来的「已完成」状态，避免下次「开始」误把整条流水线重跑。
- 新增 `tests/test_task_runner_pause.py`（预置暂停/停止、运行中暂停），Qt 冒烟新增
  `pause-stop` 用例（暂停不偷跑下一项、停止后从第三项续跑）；队列接口文档、README 同步。

---
## v4.3.19 — 2026-12-03

新增“重新配音”：列表右键可基于已有结果重新合成配音，不重新转录/翻译。

- 队列右键菜单新增「重新配音…」（结果目录存在时可用）：
  - **默认固定使用 `results/<名>/details/trans.srt`**（纯译文；缺失才回退 xlsx/trans_src），
    不再让用户选字幕；
  - 视频优先取 `details/task.json` 的 `source`，缺失时可改选；
  - 音轨追加/替换、是否覆盖原视频完全按当前 `dubbing.*` 设置，不再每次勾选；
  - 只执行“配音（重新合成）”一步，不跑 ASR/翻译；费用为 0。
- 增量 TTS：配音产物（`dub.wav`、`dub.srt`、`dubbing.json`、`manifest.json`、`clips/*.wav`）
  随结果存到 `details/dubbing/`；重配时文本+音色相同的句子直接复用缓存，只合成改动过的行。
- 结果目录复用：重配/重跑同一视频都写同一个 `results/<名>`（先清理），不再新建
  `_时间` / `_redub_时间` 目录；`archive_results` 也会优先复用旧的 `<名>_时间戳` 目录。
  重配直接替换 `details/<视频名>.mp4`，不再保留 `.prev.mp4` 旧成片。
- 节省空间：`dubbing.overwrite_source=true`（直接写回原视频）时，结果目录不保存任何成片
  （跳过 `*.mp4`，重配还会删掉旧成片），`task.json` / `redub.json` 记 `video_stored=false`；
  「打开成片」直接打开源视频。
- 新增 `app/engine.run_dubbing_task()` 与 `app/redub_dialog.py`；`core/dubbing/timeline.py`
  增加字幕读取、`default_subtitle` 与 TTS 缓存函数；支持纯译文/译文在上/原文在上三种 SRT 排版。
- 修复「打开成片」找不到归档 `details/<视频名>.mp4` 的问题。
- README、队列接口文档、配音设计文档同步；全量 502 例测试通过。

---
## v4.3.18 — 2026-12-03

修复配音各句音量忽大忽小、整条配音比原音小约 6 dB 的问题。

- 实测（15 分钟、286 段 TTS）：逐段 integrated loudness 在 **-29.5 ~ -22.3 LUFS**
  （σ≈1.1 dB，跨度 7.2 dB）；整条 `dub.wav` -26.7 LUFS，而原音轨 -20.9 LUFS。
- 修复 `core/dubbing/timeline.py`：
  - 新增 `_measure_loudness`（ffmpeg ebur128）与 `_loudness_gain`；
  - 每段裁完静音后归一到 `CLIP_TARGET_LUFS = -23.0`，变速时一并补增益；
  - `alimiter` 只削峰（`level=false`，-1.5 dBFS、5ms attack、latency 补偿），不做自动抬电平；
  - 整轨混完后按原音轨 integrated loudness（默认自动测量，可用 `dubbing.loudness_target`
    覆盖）补一次增益并限幅，保证切轨音量一致；
- 实测效果：逐段 **-23.0 ± 0.09 LUFS**（原 ±1.07），整轨 **-20.9 LUFS**、true peak -1.0 dBTP；
- 新增配置：`dubbing.normalize_loudness`（默认 true）、`dubbing.loudness_target`（默认 null=匹配原音）；
- README、配音设计文档、配置参数表同步；全量 491 例测试通过。

---
## v4.3.17 — 2026-12-03

修复配音（副音轨）在密集讲解视频上“越配越滞后”的问题（实测 15 分钟视频滞后约 3 句 / 9.6s）。

- 根因：
  - Ming TTS 每段带 ~0.16s 首静音 + ~0.30–0.40s 尾静音，286 组合计 ~148s；
  - 旧调度每组固定 `cursor = end + 0.05`，286 组又多 14.3s；
  - 时间只按“本句字幕窗口”压缩，压不下就顺延，误差跨句累积。
- 修复 `core/dubbing/timeline.py`：
  - 新增 `_trim_edges`：按 RMS 裁掉首尾静音，只保留 `dubbing.trim_lead`（默认 0.05s）
    与 `dubbing.trim_trail`（默认 0.08s），8ms 淡入淡出；
  - 新增 `_schedule_timing`：以**下一句字幕起点**为 deadline 计算语速，
    `ratio = min(max_speedup, max(1, trimmed/available))`；取消固定组间缝；
  - 合成与排期拆分：先全部 TTS + 裁剪得到真实时长，再统一排期、统一变速。
- 实测（同一批 286 组 clip）：平均语速 1.09× → 1.06×，自然语速组 0 → 133，
  最大滞后 9.6s → **1.4s**，片尾不再被顶到 900.7s。
- 新增配置：`dubbing.trim_lead` / `dubbing.trim_trail`；README/设计文档同步。

---
## v4.3.16 — 2026-12-03

修复「整段翻译（实验）」在长视频上字幕漂移/漏译的问题（根因：整段译文被 `max_tokens=8192`
截断后仍当成功，且时间按译文宽度摊满 2–3 分钟）。

- 重写 `core/utterance_mode.py` 的翻译与时间轴：
  - utterance 只作上下文容器，内部按 **ASR 句子**拆单元（带首尾词的真实时间）；
  - 连续句子按 ≤1200 字 / ≤12 句分批翻译，返回**一句对一句**的 JSON 数组；
  - 校验数组长度/非空/单行；失败（含截断导致 JSON 不完整）自动**二分回退**，
    单句再兜底纯文本，绝不把半截译文写进字幕；
  - 时间直接用句子首尾词时间，句子内按译文宽度切行；不再按整段比例映射；
  - 移除整段 LLM 语义切行（改为本地标点/宽度切分），更稳也更省 token；
- `core/ask_gpt.py`：纯文本响应新增 `finish_reason=length` 拦截，重试 3 次仍截断则报错，
  不再静默返回半截内容；
- 实测出问题的 15 分钟视频：24 次请求、最大单次输出 1838 tokens、253/253 句均有译文、
  0.086 元（旧实现 3 段截断、0.259 元）；抽查 2:37 与 8:15 处字幕已与画面同步。

---
## v4.3.15 — 2026-12-03

- 队列表格改为**整行选中 + 多选**（Ctrl/Shift），「删除选中」现在会删除所有选中行
  （此前只删光标所在的一行，看起来能多选但实际只删一条）；右键菜单「删除」同样遵循多选；
- 运行中仍会提示先停止；删除只影响队列，不动 `results/` 与源文件。

---
## v4.3.14 — 2026-12-03

- 队列新增「清空列表」按钮：一键清掉所有任务（含**已添加但未处理**、已完成、失败/停止），
  清空前弹确认框并显示各类任务数量；只清队列，不删除 `results/` 里已归档的结果；
  任务运行中会提示先停止；
- 修复一批任务跑完后 `on_all_done` 重复连接按钮信号的问题：此前每跑完一批，
  再点「删除选中」「重试失败」「上移/下移」等会一次执行多次（`on_all_done` 不再重连，
  也不再重复 `restore_queue`）。

---
## v4.3.13 — 2026-12-03

- 修复批量视频排序：拖入文件夹、或同一目录下多选/拖入多个视频时，按**自然顺序**
  （1、2、3…10、11）入队，不再出现 `1、10、11…2` 的字符顺序；
- 跨目录拖入时仍保持传入顺序；入队后仍可用上移/下移手动调整；
- 文档同步：新增《原生队列与入队规则》，补齐 `dubbing.*` 配置表、流水线里的可选配音步骤，
  并按实际行为修正结果归档说明（配音成片在 `details/`，`output/dubbing/` 中间产物不归档）。

---
## v4.3.12 — 2026-12-03

- 配音音轨落位重做：默认从第 2 轨起找空位插入，原视频已有多条音轨时依次往后追加到
  第 3、4…轨，**不再覆盖**原音；原视频没有音轨时配音即第 1 轨；
- 新增 `dubbing.track_mode`（`auto` / `replace`）与 `dubbing.replace_track`（默认 2），
  「配音设置」里可改；“替换”会丢弃目标音轨内容，替换第 1 轨时界面会提示原声丢失；
- 修复源视频本来就有 2 条以上音轨时，原第 2 轨被误标成“中文配音”并取消默认、
  真正的配音轨反而没有标签的问题：现在逐轨 `-map`，语言/`handler_name`/默认轨各归其位，
  MP4 播放器里能直接看到“中文配音”；
- 原音轨能 copy 就 copy，PCM 等 MP4 不兼容编码单轨转 AAC；去掉 `-shortest`，
  配音比画面短时不再截短成片。

---
## v4.3.11 — 2026-12-03

- 真正修复最后一步进度提前 100%：当前步骤未完成时只算半步，
  配音进行中日志仍会继续输出，但进度不会先到 100%，完成后才到 100%。

---
## v4.3.10 — 2026-12-03

- 与 Studio 的 0.5b 推理参数对齐，修复内置音色（IP）吞尾句：
  - IP：`use_zero_spk_emb=True`，不传 `language_id`；
  - 克隆 TTS：`use_spk_emb=True`；
  - 固定 seed=1895；
  - `max_length` 恢复 24，不再靠 10 切碎换稳定。
- 实测内置“灵小川”同一句完整念出“一定要加入”。

---
## v4.3.9 — 2026-12-03

- 修复旧配置 `dubbing.voice_preset` 保存的是显示名（如“灵小川（内置）”）时，
  配音设置窗口无法重新选中的问题；现在按名称回退匹配，保存后写回
  `builtin:...` ID。

---
## v4.3.8 — 2026-12-03

- 修复 v4.3.6 的 `max_length=10` 实际未写进 worker 的问题：长句仍按 24 字
  单片段合成，导致“一定要加入”这类尾句被吞。现在 worker 两条合成路径
  （TTS / IP）都真正传 `max_length=10`，实测整句完整。

---
## v4.3.7 — 2026-12-03

- 主界面耗时改为 `HH:MM:SS`（小时不封顶），完成日志同步；
- 任务进度在最后一步（尤其配音）不再一开始就显示 100%，
  配音步骤会正常计入进度；
- 队列有 2 个及以上视频时，表格下方显示“总进度 / 总花费 / 总耗时”。

---
## v4.3.6 — 2026-12-03

- 修复配音尾句丢失：Ming 默认 `max_length=24` 会把约 25 字的一整句当成一个
  合成片段，模型可能漏掉末尾（如“一定要加入”）。worker 改为 `max_length=10`，
  按短句/标点拆成多个片段再拼接，实测完整念出整句。

---
## v4.3.5 — 2026-12-02

- 配音现有音色列表加入 Ming Studio 的 **32 个内置 premium 音色**（IP task），
  从 `studio/catalog.py` 的 `BUILTIN_VOICES` 动态读取；
- Studio 上传音色（`studio/data/uploads/index.json`）和参考音色继续保留；
- 内置音色不需要参考音频/文本，直接按 IP 合成。

---
## v4.3.4 — 2026-12-02

- 配音现有音色列表合并 Ming Studio 上传/定义的音色：
  `studio/data/uploads/index.json`，名称显示为“xxx（Studio）”，可直接选择。

---
## v4.3.3 — 2026-12-02

- 修复“模型 API 设置…”窗口初始化时缺少 `max_tokens` 控件导致的 AttributeError；
  现在可正常显示并保存最大输出 token。

---
## v4.3.2 — 2026-12-02

- 配音成片文件名不再加 `_dub`：关闭“直接写回原视频”时生成
  `<视频名>.mp4`（顶层结果目录同样），与 `<视频名>.srt` 配对；
- 直接写回仍覆盖原视频路径。

---
## v4.3.1 — 2026-12-02

### 新增

- **配音设置独立窗口**：配音后端、Ming 目录/Python/模型目录、设备、最大加速、
  短句合并间隔、直接写回原视频等集中配置；
- **音色来源**：可选“自动从视频截取”或“使用 Ming 现有音色”；
  现有音色读取 `data/voice_presets/voice_prompts.json`，用户新增条目刷新即可；
- **直接写入原视频**：`dubbing.overwrite_source`（默认关）；关闭时仍生成
  `<视频名>_dub.mp4`，不覆盖原文件；开启时直接覆盖原视频（无备份，UI 有警告）；
- **模型 API 独立窗口**：Base URL / API Key / 模型 / 最大输出 token / 翻译并发
  从设置页移到“模型 API 设置…”。

---
## v4.3.0 — 2026-12-02

### 新增（实验）

- **配音副音轨**：`dubbing.enabled`（默认关）。
  - 使用 `M:\Ming-3.0-tts` 的 0.5b，独立 Python worker 常驻加载；
  - 自动从原片截取 5–10s 干净语音作为音色参考；
  - 按译文生成配音，同一 ASR 段内合并短句，避免逐条读得断断续续；
  - 时间不够时先加速（最多 1.15×），再局部挪字幕；最后几组会向前借空隙，避免语音被截断；
  - 输出 `<视频名>_dub.mp4`：原音轨保留，配音作为第二条音轨，用户可切换；
  - 结果目录顶层放 `_dub.mp4`，`details/` 增加 `dub.srt`、`dub.wav`、`reference.wav`、`dubbing.json`。

### 说明

- 当前只支持 Ming；provider 接口已按多 TTS 预留；
- 配音默认不改译文；极长句仍可能产生偏移，后续可接轻微缩短；
- 未做说话人分离，一个视频一个音色。

---
## v4.2.0 — 2026-12-02

### 新增（实验）

- **整段翻译模式**：`translation.utterance_mode`（默认关）。
  - 以 ASR 自己的 segment 为 utterance，不额外设静音阈值，不限制正常段时长/字数；
  - 整个 utterance 一次性翻译，输出纯译文，不再逐句拼 JSON；
  - 译文按语义 → 句末标点 → 逗号 → 宽度切行；
  - 原文按译文宽度比例映射，时间在整段内按译文长度分配并吸附词边界；
  - 段内长停顿归后一行；失败回退现有逐句流程。
- 整段模式增加极短字幕合并（<0.8s 且与相邻条间隔 ≤0.35s、合并后不超宽），避免 0.2–0.3 秒的“就这样”一闪而过。
- 修复整段模式源文映射：目标行多于原文切点时，旧兜底会把整段原文塞进单行（表现为某条字幕重复整段 ASR）；现在切点卡住时退回字符比例，绝不整段复制。
- U2 提示词强化：意译而非逐词、短句自足，避免直译日式插入语；U3 会合并不超宽的逗号悬空行。
- 整段模式复用 step4.1 术语提取（术语写入翻译提示），并可选调用 step5.2 润色；
  润色只改译文、保留时间。
- “复制哪份字幕”新增“只有译文（纯译文字幕）”，可只把 `trans.srt` 复制回视频目录。
- 设置页新增“整段翻译（实验）”开关；设计见
  `devdocs/05-guides/11-utterance-translation-design.md`。

### 说明

- 该模式时间轴是段内估算 + 词边界微调，不保证逐词精确；原文列可能偏长/断在词中；
- 单 utterance 翻译失败暂时不会自动回退逐句（会令任务失败）；forced_split 安全阈值尚未启用；
- 默认关闭，现有逐句流程保持不变。

---
## v4.1.1 — 2026-12-02

v4.1.0 发布后的字幕可读性修复。

### 新增

- **按译文合并碎片**：翻译模式下，相邻行若被源文断词切碎（如「出力 / 品」「差し / 込ん」），
  按译文语义并回一句后再切；仅转录模式仍按原文逻辑。

### 文档

- README、devdocs 00/02 的断句开关、机械切分、结果归档、并发/`max_tokens` 描述同步到当前实现。

### 修复

- **长行切分补足轮次**：超长行最多切 5 轮（原 3 轮），避免 9–13 秒长字幕因轮次不足残留；
  实测 48 字长行拆成两条 26 字内字幕。
- **切分后仍有超长**会打印告警，便于定位异常行。

---
## v4.1.0 — 2026-12-01

以“能稳定跑完、结果可交付”为主的更新，集中在模型下载、字幕切分/对齐与结果目录。

### 新增

- **结果目录分层**：`results/<视频名>/` 顶层只放与视频同名的双语字幕（译文在上、原文在下），
  其余 srt/xlsx/成片/台账/日志/task.json 全部收进 `details/`。
- **字幕回送**：设置里可勾选把双语字幕复制回视频原目录（同名 `.srt`，可选译文/原文在上）。
- **模型下载进度**：确定进度条 + 已下载/总大小、百分比、实时速度、ETA；慢速时每 5 秒心跳日志；
  下载中可取消，对话框关闭有保护，不再出现 QThread 崩溃。
- **并发上限**：`api.max_workers` 可设到 2500（DeepSeek 新并发限制）；旧 `max_workers` 彻底移除。

### 修复

- **源视频零拷贝**：`input_manifest.json` 直接指向源文件，跨盘不再复制整个视频；
  仅源在 `output/` 内时临时硬链接。
- **语种不符自动恢复**：选成中文但音频是韩语时，Qwen 自动改用语言检测重试，并写回 auto。
- **字幕档位识别**：`whisper.language=auto` 时回退到 `detected_language`，不再显示“源 未知/兜底档”。
- **关闭 LLM 断句真正生效**：翻译模式也尊重开关；无标点长段先机械切分，修复字幕时间戳全部相同。
- **翻译抗截断**：`api.max_tokens` 默认 8192；条数校验；仍失败时按块对半拆开重译，不再整片失败。

- **超长句预切**：开启 LLM 断句时也先按标点预切异常长句，避免 8K 输出耗尽导致空响应。
- **模型管理**：修复 `app/queue.py` 与标准库重名导致的下载报错；打开目录不再静默无反应。

### 变更

- 启动/安装入口收敛为 `Install.bat` + `run_native*.bat` + `installer.py` +
  `scripts/setup_env.py`；删除 `OneKeyStart.bat`、`install.py`、`launch.py`、
  `Cleanup.bat`/`cleanup.py` 与遗留 `batch/`。
- 默认识别语言改为 **auto**，默认只开启 **LLM 断句优化**（仅转录/润色/压制默认关）。
- 测试增至 445 例。

---
## v4.0.0 — 2026-11-30

原生桌面版。相对 v3.0.4（fork 基线）是一次方向性重构：去掉浏览器与云端 ASR，
把 ASR 全部放到本地，并用原生窗口取代 Streamlit。

### 新增

- **原生窗口（PySide6）**：拖拽文件/多文件/目录、任务队列、逐行进度/耗时/费用、
  日志面板、暂停/停止、结果目录、设置页。
- **本地 ASR 双后端 + 语言分流**：Qwen3-ASR（1.7B/0.6B）用于中文等；
  Whisper large-v3 用于日语/韩语（实测 CER 更低）；可强制指定。
- **语言自动探测**：`asr.backend: auto` 且语言为 auto 时，先探测一次再选后端。
- **模型管理器**：`core/asr_models.py` + `python -m app.models`
  （list/download/switch/remove/offline/verify），魔搭优先、断点续传、
  按 `model.safetensors.index.json` 校验分片；首次启动窗口内向导下载。
- **费用台账与报表**：读取 API 真实 usage（缓存命中/未命中/输出），按北京时间
  峰谷自动计价；逐次写入 `output/log/cost_ledger.json`，出片时输出
  `cost_report.txt` 与窗口费用面板；价目表可在 `config.yaml` 编辑。
- **防破坏**：`config.yaml` 原子写 + `.bak`；单实例锁；安装器自动建桌面快捷方式；
  设置页「体检/修复」入口。
- **队列可编辑且持久化**：删除/清空已完成/重试失败/上移下移，`.state/queue.json` 重开恢复；
  失败任务也归档（`_failed` + `run.log`）；双击行打开结果，右键打开成片/字幕。
- **模型下载可取消**：取消后保留 `.part`，下次续传。
- **下载进度可视化**：确定进度条 + 已下载/总大小、百分比、实时速度、ETA；慢速时每 5 秒心跳日志。
- **不再复制源视频**：`input_manifest.json` 直接指向源文件，跨盘也零拷贝；源在 `output/` 内时才临时硬链接到 `.input_staging/`。
- 清理入口统一到「设置 → 清理」（转录缓存 / 结果目录）；删除独立的 `Cleanup.bat` / `cleanup.py`。
- 测试从 398 增至 449（ASR 路由、模型管理、计价、原生窗口、原子写等）。

### 变更

- 入口统一为 `run_native.bat` / `run_native.bat` / `python app/main.py`；
  `app/main.py` 改为预检 + 启动原生窗口 + 日志 tee。
- `TaskRunner` 从 `st_components` 移到 `core/task_runner.py`（网页版垫片随后删除）。
- `step1_ytdlp.py → step1_input.py`、`step2_whisperX.py → step2_asr.py`（旧名保留兼容垫片）。
- 计费只保留 `pricing` 台账：删除 `easy_util` 里的 token 计数与按字数估算。
- 音频抽取只生成 `raw.mp3`（不再生成火山专用 `raw.wav`）。
- ASR 缓存键加入后端与模型，切换后端不再误命中旧缓存。

### 移除

- Streamlit 界面（`st.py`、`st_components/`）与 `AudioExtract/`；
- 批处理（`batch/`），由窗口队列取代；
- 火山引擎 ASR 与 TOS 上传（`volcano_asr.py`、`tos_service.py`）；
- yt-dlp URL 下载；
- 配置项 `asr_engine` / `volcano_asr` / `tos` / `youtube` / `ytb_resolution`。

### 修复

- Qwen 强制对齐在长片段上出现「一个词占几十秒」：移植上游分窗（180s）+
  `speech_edges` 语音边界裁剪 + 对齐时间夹紧。
- 半截模型目录被误判为可用（只有 `config.json` 也算完整）：改为逐分片校验。
- 切换 ASR 后端/档位后仍复用旧字幕：缓存键纳入后端与模型。
- 手动改识别语言后提示词/断句仍用旧语种：统一 `get_source_language()` 解析。

### 已知限制

- 仅 Windows 为主要支持平台；没有 PyInstaller 单文件包（便携=整个项目目录）。
- 仅转录 + 关闭 LLM 断句时字幕条可能偏长。
- 价目表默认按 `deepseek-flash` 计价（当前 DeepSeek 只提供 flash）；换用其他模型名且未收录时
  会打印提示，请在 `pricing.models` 补价格。

---

## v3.0.4 及更早

见 Git 历史与上游 [Huanshere/VideoLingo](https://github.com/Huanshere/VideoLingo)。
