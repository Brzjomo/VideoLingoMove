# 更新日志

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
