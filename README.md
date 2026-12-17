# VideoLingo 4（原生桌面版）

当前版本：**4.3.49**。

把一段视频丢进窗口，自动完成**转录 → 整段翻译（或逐句翻译）→ 字幕切分与时间轴 → 润色（可选）→ 压制 →（可选）配音副音轨**，产出 Netflix 风格的单行字幕与成片。

v4 起是**纯本地桌面应用**：没有网页版、不需要浏览器；语音识别全部在本机跑，只有翻译/断句调用你配置的 LLM（默认 DeepSeek）。

---

## ✨ 主要特性

- **本地 ASR，按语言自动分流（v4.3.42 GPU 加速）**：`asr.backend: auto` 下中文/英文等走 Qwen3-ASR（支持 CUDA Graph + 自适应多并发批处理 + 45s 子窗口并行识别与批量对齐，可在设置页调整并发/子窗口/开关），日语/韩语走 Whisper（实测 CER 更低）；也可强制指定后端。Qwen 分支使用 `qwen3_asr` 模型目录（1.7B / 0.6B + 必装 ForcedAligner），Whisper 分支中文强制带标点的 Belle 模型；ASR 结束后自动回收主进程显存（v4.3.43）。
- **源语言下拉**：窗口右上角直接选（自动/中/日/韩/英…），不用改配置文件。
- **拖拽即用**：文件、多个文件、整个文件夹拖进窗口即入队；递归展开、自然排序（1、2、3…10，不会排成 1、10、11…2）、去重、跳过 `output/`、`results/`，并自动忽略 macOS 复制出来的 `._*` 元数据文件和 `__MACOSX/` 目录；设置里「视频旁已有同名 `.srt` 时跳过」（新装默认开启），批量处理时自动略过已配好字幕的视频。
- **输入格式（v4.3.32）**：mp4/mov/avi/mkv/flv/wmv/webm，以及 TS 家族（`ts`/`m2ts`/`mts`，电视录制、AVCHD 原盘、摄像机素材）。`.ts` 按 MPEG-TS 同步字节判定，代码目录里的 TypeScript 源码不会被误当成视频；旧 `config.yaml` 无需改动。
- **不复制大视频**：工作区清单直接指向源文件，跨盘也只读取不搬运（源文件若在 `output/` 内才临时硬链接）。
- **队列与实时反馈**：状态、进度、**视频时长**、耗时、**处理速度（视频时长 ÷ 处理耗时）**、**预计耗时**、费用逐行显示；表格下方先显示**视频总数 / 视频总时长**，再显示总进度/总花费/总耗时，以及**预计总耗时/预计完成时间**（每秒动态刷新，处理中按实时 elapsed 扣掉暂停时间）；支持暂停 / 停止（**作用于整个队列**，再点「开始」从中断处继续）、删除选中（Ctrl/Shift 多选）、清空已完成、清空列表、重试失败、上移/下移；纯音乐/静音等 ASR 无人声的视频会自动标成「已跳过」（不是失败，也不进入重试），产物归档到 `_skipped` 便于排查；遇到 LLM 账户余额不足（如 HTTP 402）时不会标成失败，而是提醒并自动暂停队列（或按设置/弹窗切换为「仅继续做 ASR」写入本地缓存），充值或换 Key 后点「继续」/「开始」即可命中 ASR 缓存续跑；右键「费用明细…」可查看该视频逐阶段、逐次调用的费用；队列写入 `.state/queue.json`，关窗重开自动恢复（不自动开跑）。
- **处理时长预估（v4.3.25–v4.3.36）**：新增视频后后台自动 ffprobe 读时长，并按**分阶段模型**估算要跑多久：基础链路拆成 ASR（按时长）、翻译/断句/术语（按原文字符）、润色、压制；配音再区分本地 GPU 速率、Colab 各 GPU 规格速率与 1–4 实例并行，并区分冷启动与热池复用。显示在「预计耗时」列；开始处理后真实原文/译文一落盘就用实际字数刷新估算，运行中按配音已合成组数与滑动窗口吞吐实时校正剩余时间，完成后把真实耗时/各步骤耗时/遥测/设置记入 `.state/estimate_history.json`，供后续视频校准。首次使用会自动把 `results/` 里已有成功归档补录成历史样本。
- **重新配音**：右键已完成条目 →「重新配音…」，默认使用 `results/<名>/details/trans.srt`，只重跑配音（不重新转录/翻译）；文本没变的句子复用 TTS 缓存，音轨按当前设置追加或替换，原视频是否覆盖也按设置；同一结果的音轨/片段存在 `details/dubbing/`，重配覆盖。
- **失败也可排查**：失败任务同样归档到 `results/<名>_failed/`，含已有字幕/xlsx 与 `run.log`；双击行可直接打开结果目录，右键打开成片/字幕。
- **模型自动管理**：首次启动缺模型会弹向导，窗口内下载（魔搭优先、断点续传、分片校验）；下载时显示**字节数/总大小、百分比、实时速度、剩余时间**，慢速或卡住每 5 秒也有心跳日志。
- **费用台账**：按 DeepSeek 真实 usage（缓存命中 / 未命中 / 输出、峰谷价）逐次记账，出片后给出按阶段的费用报表；价目表可在 `config.yaml` 里改。
- **字幕质量**：LLM 断句优化（可关）、按译文合并被源文断词切碎的相邻行、术语一致性、逐行润色（可关）、单行长度检查、时间轴对齐。
- **配音副音轨（默认开）**：Ming-3.0-tts 按译文生成配音，支持自动截取原片音色、Ming 32 个内置音色、Studio 上传音色；本地端支持 **CUDA Graph + 自适应多并发热池与跨视频复用**（v4.3.40，含 GPU 突发让出/空闲自动恢复与致命 CUDA 进程隔离，v4.3.46），也可通过 **Google Colab 云端算力**运行（`dubbing.execution_mode`: `local` / `hybrid` / `colab_only`，默认 `local`；在混合/仅 Colab 模式下含数字/符号句优先派往远程 Linux `pynini`、可并发 1–4 个 Colab 实例、自动接管远端活跃实例）。每句都会输出各算力完成进度与推理/传输耗时（WebSocket/HTTP 长连接复用、无损 FLAC 传输）；若使用 Clash/v2rayN 规则模式连接 Colab，请务必将 `colab.dev`（`*.prod.r.colab.dev`）加入代理规则，详见 [Colab 集成与代理规则指南](devdocs/05-guides/14-colab-tts-guide.md)。默认作为第 2 条音轨写入 `<视频名>.mp4`（原视频已有音轨时依次后移，保留原音），也可配置成替换指定音轨。
- **整段翻译（默认开）**：按 ASR 段落保留上下文翻译，但结果逐句锚定到词级时间戳（不会像旧版整段按比例摊时间而漂移/漏译）；失败自动拆批回退，开关 `translation.utterance_mode`；复用术语提取，可选润色。
- **翻译/润色并发**：默认 8 路并发（`api.max_workers`）；实测 3 批翻译 203s→42s、润色 6.3s→2.8s。
- **防破坏**：单实例锁、`config.yaml` 原子写 + `.bak`、安装器自动建桌面快捷方式。

> 配音（Dubbing）为可选链路；开启后给成片追加一条配音音轨（默认第 2 条），原音保留，也可配置成替换指定音轨。

---

## 🚀 快速开始（Windows）

```bat
:: 1) 安装（零提问；会自动准备项目内 .venv、依赖、ffmpeg，并做体检）
Install.bat

:: 2) 启动（也可以双击桌面上的 VideoLingo；带控制台调试用 run_native_debug.bat）
run_native.bat

:: 可选：要使用 Google Colab 云端配音时，双击 SetupColab.bat 安装 Colab 客户端依赖并体检
SetupColab.bat
```

首次启动若本地没有 ASR 模型，会弹出**本地模型管理**向导：

- 下载 `Qwen3-ASR 1.7B`（更准，约 5GB 显存）或 `0.6B`（省显存），以及必装的 `ForcedAligner`；日/韩默认走 Whisper，可一并下载 `whisper-large-v3` / 对应对齐模型；
- 默认走魔搭（ModelScope），断了可续传；也可以稍后在工具栏「本地模型管理…」里再下。

模型齐全后，把视频或文件夹拖进去 → 点「开始」。

### 命令行辅助

```powershell
python -m app.models list              # 看模型状态/占用/路径
python -m app.models download all      # 下载缺失模型（含日/韩 Whisper 与对齐模型）
python -m app.models download whisper-large-v3   # 只装日/韩识别
python -m app.models download align-ja          # 日语对齐（~1.2GB）
python -m app.models switch 0.6b       # 切换默认档位（写回 asr.qwen_model）
python -m app.models offline "D:\models"   # 指定离线模型目录（写 asr.offline_dir）
python -m app.models verify            # 校验 Qwen + ForcedAligner 是否可直接运行
python -m app.models remove 0.6b       # 删除本项目内的模型目录
python installer.py --check            # 环境体检
python installer.py --repair           # 只补缺失依赖（不重装 torch）
python scripts/pack_release.py         # 打 dist/VideoLingo-<版本>.zip + SHA256SUMS
python installer.py --force            # 强制重装依赖
python scripts/setup_colab.py --check  # 检查 Colab 客户端依赖/连通性/余额
```

---

## 整段翻译模式（默认开）

新装默认开启（模板 `translation.utterance_mode: true`；旧 `config.yaml` 缺该键时按关闭处理）；如需关闭，取消勾选或：

```yaml
translation:
  utterance_mode: false
```

与逐句模式的区别：

- 以 ASR segment 作为**上下文容器**（不额外设静音阈值），内部按 ASR 句子拆单元；
- 连续句子按 ≤1200 字/≤12 句分批，整段上下文一次翻译，输出**一句对一句**的 JSON；
- 校验句子数/空行；输出被 `max_tokens` 截断或数量不符时自动**二分回退**，单句再走纯文本兜底，
  不会把半截译文写进字幕；
- 时间直接取每个句子首尾词的 ASR 时间，句子内再按译文宽度切行；
  不再按“整段译文比例”摊 2–3 分钟，因此不会段内越走越偏；
- 原文列在句子内部按译文宽度切片（英文吸附空格），可能略长但不会跨句错位；
- 复用术语提取，可选润色；译文质量与默认模式同等对待（同一模型、术语表、上下文）。

适合：希望保留整段上下文、又要求字幕跟画面对齐的视频。  
不适合：要求逐词精确时间、原文也严格成句的场景。

---


## 配音（默认开）

设置页「生成配音（副音轨，保留原音）」默认开启；如需关闭，取消勾选或：

```yaml
dubbing:
  enabled: false
```

完整的配音配置示例（其余键见 `config.example.yaml`）：

```yaml
dubbing:
  enabled: true
  provider: ming
  ming_repo: 'M:\Ming-3.0-tts'
  ming_python: 'M:\Ming-3.0-tts\venv_tiny\Scripts\python.exe'
  model: 'M:\Ming-3.0-tts\Ming-3.0-tts-0.5b'
  device: cuda:0
  voice_mode: auto          # auto=自动截取；preset=现有 Ming 音色
  voice_preset: ""          # 例如 builtin:灵小川 / studio:up_xxx
  overwrite_source: false   # true=直接覆盖原视频
  track_mode: auto          # auto=从第2轨起找空位（不覆盖原音）；replace=替换指定音轨
  replace_track: 2          # track_mode=replace 时替换第几音轨（1 起）
  max_speedup: 1.15
  trim_lead: 0.05           # 裁掉 TTS 开头静音，只保留 50ms
  trim_trail: 0.08          # 裁掉 TTS 结尾静音，只保留 80ms
  loudness_mode: standard   # standard=标准化到目标响度（默认）；source=对齐原音轨；off=不处理
  loudness_target: -16.0    # standard 模式的目标 integrated LUFS（-30~-14）
  merge_max_gap: 0.35
  drive_wait_seconds: 120   # 外置盘短暂掉线等待秒数
  tts_retry_attempts: 3     # worker 崩溃/超时后重试次数
  tts_timeout_seconds: 300
  start_timeout_seconds: 900
  execution_mode: local     # local=仅本地 | hybrid=本地+Colab 负载均衡 | colab_only=仅 Colab
  local_workers: auto       # auto=按显存/算力自动择优；1~6=固定本地并发 worker
  local_dynamic_scale: true # auto 下按 GPU/显存/队列动态扩缩容
  low_vram_reserve: false   # true=极低显存预留（约 0.25GB），可多开本地 worker
  cuda_graph: true          # 本地 0.5B CUDA Graph + TF32 加速
  colab:
    auth_mode: oauth2            # oauth2 | adc
    proxy: ""                    # 留空跟随系统/环境变量
    model_variant: follow_local  # follow_local | 0.5b | tiny
    accelerator: auto            # auto（默认 T4 优先）| T4 | L4 | A100 | H100 ...
    shape: standard              # standard | highmem
    instance_count: 1            # 并发 Colab 实例数（1–4）
    idle_release_minutes: 5      # 队列结束后空闲自动释放分钟数（0=立刻）
    prefer_numeric_remote: true  # 含数字/符号句优先远程 Linux（pynini）
```

- 以译文生成配音；音色可选自动截取原片、Ming 32 个内置音色（IP）、Studio 上传音色或参考音色；
- 内置/Studio 音色使用与 Ming Studio 一致的推理参数（IP zero speaker embedding），不会吞尾句；
- 输出 `<视频名>.mp4`：原音保留为第一轨，配音**优先放第 2 轨**；原视频本身已有多条音轨时
  依次往后找空位（第 3、4…轨），默认不覆盖任何原音轨；
- 想覆盖某条音轨时，把 `track_mode` 设为 `replace` 并用 `replace_track` 指定第几轨
  （默认 2：原视频有 1 条音轨时正好覆盖上一次的配音轨），设置页「配音（TTS）」里也能改；
- **对齐方式（v4.3.17）**：先裁掉每组 TTS 的首尾静音（Ming 每段约 0.16s + 0.3–0.4s），
  再以“下一句字幕起点”为 deadline 微调语速（≤1.15×），句间不再留固定缝隙；
  误差不会跨句累积，密集讲解也不会越配越滞后；
- **响度（v4.3.32）**：默认把每组片段和整条配音都标准化到 **-16 LUFS**（可在设置页
  「配音（TTS）→ 响度 / 目标响度」改，-30~-14），不再拿原音轨当参考；单字/双字短句
  也走同一目标（短片段先循环补齐再测 integrated loudness），不会比长句更响；
  整轨限幅 true peak ≤-1.5 dBTP。想保留旧行为可选「对齐原音轨响度」；
- **时长对齐与拖拽（v4.3.38）**：拼轨时自动在配音末尾补齐静音至与视频等长，混流阶段追加 `apad=whole_dur` 兜底并启用 `-movflags +faststart`，避免视频尾段无解说时切换中文配音轨拖动进度条触发跳回开头；
- 调试时建议保持 `overwrite_source: false`：覆盖源视频会改变文件哈希，导致 ASR 缓存失效；
- 需要 Ming 的独立 Python 环境；默认 0.5b，RTX 3080 20GB 可跑。

---

## 重新配音（右键已完成条目）

已经生成过字幕的视频，可在列表里右键 →「重新配音…」：

- **默认使用 `details/trans.srt`（纯译文）**，不需要选；缺失时才回退
  `translation_results_for_subtitles.xlsx` / `trans_src.srt` / `src_trans.srt`；
- 只跑配音步骤，不重新转录/翻译，API 费用为 0；音轨按当前 `dubbing.track_mode` /
  `replace_track` 追加或替换；原视频是否覆盖也完全按 `dubbing.overwrite_source` 设置；
- `overwrite_source=true` 时**结果目录不再保存成片**（省空间），「打开成片」会直接打开源视频；
  `false` 时才在 `details/<视频名>.mp4` 保存新成片；
- **文本与音色没变的句子复用上次 TTS**（按文本+音色缓存片段），只合成改动过的句子；
  缓存片段和 `dub.wav` 存在 `results/<名>/details/dubbing/`，重配覆盖同一目录；
  第一次从旧归档重配时还没有缓存，会先全量合成一次；
- 重复处理同一个视频时复用原结果目录并先清理，不再生成 `_时间`/`_redub_时间` 目录；
- 改配音的小技巧：直接编辑结果目录里的字幕（`trans_src.srt` 或顶层 `<视频名>.srt`），
  保存后右键重新配音，只有改动过的行会重新合成；
- 需要原视频仍在原路径；若找不到，对话框里可以重新选视频（也可选结果目录里的成片）。

---

## ⏱️ 处理时长预估（v4.3.25–v4.3.36）

列表新增三列，拖入视频后自动在后台计算，不阻塞窗口：

| 列 | 含义 |
| --- | --- |
| 视频时长 | 源视频/音频总时长（ffprobe；有归档时优先读归档，避免重复读外置盘） |
| 速度(时长/耗时) | `视频时长 ÷ 处理耗时`，`1.00×` = 实时，越大越快；处理完成后显示 |
| 预计耗时 | 按历史数据估算的本次处理耗时，显示为 `≈HH:MM:SS`，鼠标悬停可看区间和依据 |

v4.3.36 起估算改为**分阶段 + 并行算力模型**：

- **基础流水线**分阶段校准：ASR 按视频时长（区分 ASR 缓存命中样本）、术语/断句/翻译按原文字符、润色/压制按各自耗时比例；不再只用一个「基础 = a×时长 + b×字数 + c」混算；
- **配音**按算力拆解：本地 GPU 按模型档位（0.5b/tiny）的每秒字符速率与首次冷启动耗时；Colab 按 `execution_mode`（local / hybrid / colab_only）、1–4 个实例并行、各 GPU 规格速率与队列热复用（冷/热槽位）联合求解 makespan；并区分数字符号句优先远程的调度权重；
- **设置联动**：仅转录、压制、润色、整段翻译、demucs、ASR 后端、目标/源语言、Colab 实例数与卡型变化都会触发重估；
- **实时校正**：运行中按配音已合成组数（`report_subprogress`）与滑动窗口吞吐动态刷新当前项剩余时间，并把偏差反向用于后续估算。

数据落在 `.state/estimate_history.json`：每个成功任务记录真实耗时、视频时长、原文字数/译文字数、各步骤耗时、配音遥测（本地/Colab 启动与合成耗时、缓存命中）和当时的设置。首次启动会把 `results/` 里已有的成功归档自动补录；没有历史时用一组实测默认系数兜底。视频还没跑 ASR 时，字幕字数按「视频时长 × 历史每秒字数」估算；一旦本次任务的 `src.srt`/`trans.srt` 出现，就用真实字数重新估算并刷新列表，完成后再次校准模型。

表格底部还会显示：

- **视频总数 / 视频总时长**（v4.3.31）：队列里有多少个视频、源时长加起来多久；只累加已经
  探测到的时长，还没探测完时在后面标出「N 项时长待探测」，不会把未知当成 0 算进总时长。
  悬停可看按状态（排队中/运行中/已完成/已跳过/余额不足/失败…）的分布。
- **预计总耗时** = 已完成/失败任务的实际耗时 + 未完成任务的预计耗时；
- **预计完成时间** = 当前时刻 + 预计剩余；处理中的那一项按实时 elapsed（扣掉暂停）计算，
  所以进度正常时完成时间不会每秒往后漂；队列暂停时显示「已暂停」。
- 如果当前项实际已经超过原预估，不会把剩余直接归零：按当前进度外推剩余，并给后续
  未完成项乘一个「实际速度系数」（限幅 2.5×），这样预计总耗时/完成时间仍有参考价值。
- 最后一步「配音」按**已合成组数 / 总组数**（日志里的 `291/715`）和该步骤实际耗时
  单独外推，而不是按整条流水线的步骤进度；悬停总计行可看细进度与步骤已用时间。
- **结束后保留记录**：队列跑完后不再把「预计完成」清成 `—`，而是保留最后一次预测；
  同时显示「完成时间 HH:MM:SS」和实际比预计「早/晚」多久，方便回看偏差。这两个时间
  随队列写入 `.state/queue.json`，重启后仍能看到。

> **清理不会影响估算历史**：设置页的「清理转录缓存」只删 `.cache/asr`，「清空结果目录」
> 只删 `results/`；估算样本在 `.state/estimate_history.json`，两者都不会动它。只有手动删除
> `.state/estimate_history.json`（或整个 `.state/`）才会丢失历史样本。

> 估算依赖历史样本，刚开始可能偏差较大，跑得越多越准；更换配音后端/模型、机器负载
> 变化等也会影响实际耗时，预估区间比单点值更值得参考。

---

## 🎬 输出结构

每个视频归档到 `results/<视频名>/`：顶层只放**一个和视频同名的双语字幕**，其余文件都在 `details/`：

```
<视频名>.srt                  双语字幕（译文在上、原文在下），可直接拖给播放器
details/
  src.srt / trans.srt         原文 / 译文字幕
  src_trans.srt / trans_src.srt 双语字幕（原始顺序各一份）
  output_sub.mp4              压制后的成片（开启压制且未直接写回原视频时）
  <视频名>.mp4                配音成片（开启配音且 overwrite_source=false 时；直接写回原视频时不存）
  translation_results*.xlsx   逐句对照表 / 字幕表
  asr_segments.json           ASR 原始分段（整段翻译模式使用）
  dubbing/                    配音音轨与 TTS 缓存（dub.wav / dub.srt / dubbing.json /
                              manifest.json / clips/*.wav；重新配音复用）
  cost_ledger.json            逐次调用的 token 台账
  cost_report.txt             人读费用报表
  task.json                   源文件、状态、耗时、费用、错误、分步骤耗时与设置画像
  run.log                     本次运行的完整日志（失败时尤其有用）
  redub.json                  仅重新配音时记录的字幕来源、音轨策略与时间
```

> 配音产物随结果归档：`details/dubbing/` 下有 `dub.wav`、`dub.srt`、`dubbing.json`、
> `manifest.json` 和 `clips/*.wav`（TTS 缓存）。重新配音直接复用/覆盖该目录；`output/dubbing/`
> 仍是运行期工作区，下一条任务会清空。`details/` 里的日志/表格文件由 `output/log/` 平铺归档，
> 所以文件名不带 `log/` 前缀。

失败任务同样按这个结构归档到 `results/<视频名>_failed/`；无人声/纯音乐视频归档到
`results/<视频名>_skipped/`；因 LLM 余额不足中断或只完成 ASR 的任务归档到
`results/<视频名>_asr/`（不当作失败，充值后点「开始」可命中 ASR 缓存续跑，完整成功后自动清理），
这三类归档都不计入估算历史。

也可以在「设置 → 常规与字幕」勾选**「把字幕复制到视频原目录」**：处理完成后会在视频旁生成同名 `.srt`（可选译文在上、原文在上或只有译文），播放器可直接加载。

处理过程中的工作目录是 `output/`（下一个视频会清空）。不同视频的结果目录互不影响；同一视频重跑/重配会复用并先清理它自己的结果目录。

---

## 🗣️ ASR 选择（默认 `asr.backend: auto`）

| 识别语言 | 默认后端 | 依据（课程字幕 CER，越低越准） |
|---|---|---|
| 中文 | Qwen3-ASR 1.7B | 9.02% vs Whisper 9.84%，且标点齐全 |
| 日语 | Whisper large-v3 | 1.03–1.06% vs Qwen 7–17% |
| 韩语 | Whisper large-v3 | 5.77% vs Qwen 6.62% |
| 其他/未知 | Qwen3-ASR 1.7B | — |

可在设置里强制 `qwen` 或 `whisper`；语言为 `auto` 时会先用 Qwen 探测一次再分流。
Whisper 输出通常没有标点，日语/韩语建议保持「LLM 断句优化」开启。

---

## 💰 费用

- 每次调用从 API 的 `usage` 读取 **缓存命中 / 未命中 / 输出** 三类 token；
- 按**北京时间峰谷**计价：峰时段 `09:00–12:00`、`14:00–18:00`（工作日），其余（午休、夜间、周末、法定节假日、调休周末）为空闲价，空闲价 = 高峰价的一半；
- 价目表在 `config.yaml` 的 `pricing.models` 下，用户可自行修改；
- 本地 ASR/对齐不产生 API 费用（报表里显示耗时、金额 0）。

对账脚本：

```powershell
python scripts\verify_billing.py            # 真实发两次极短请求，核对 usage/金额
python scripts\verify_billing.py --dry-run  # 只检查 key 与价目表
```

---

## 🖥️ 环境要求

- Windows 10/11（当前主要支持平台），Python 3.10–3.13（安装器默认 3.11）
- NVIDIA GPU（CUDA）强烈建议：Qwen 1.7B 约 5GB 显存；本地 Ming 配音需要 Ming-3.0-tts 独立 Python 环境；CPU 也能跑 ASR 但很慢
- 可选 Google Colab 账号（Pro / 有计算单元余额）用于云端配音：先运行 `SetupColab.bat` 安装客户端依赖，再在主窗口「Colab 算力…」登录
- 安装器会把 Python、依赖、ffmpeg、模型都放在**项目目录内**，不写系统盘
- 翻译需要可用的 LLM API（默认 DeepSeek）；`config.yaml` 的 `api.key` 或环境变量 `VIDEOLINGO_API_KEY`
- Windows 上的 FFmpeg 必须是 4–7 的**共享库构建**（torchcodec 依赖 `avcodec-*.dll`），安装器会自动处理

---

## ⚙️ 关键配置（`config.yaml`）

```yaml
asr:
  backend: auto             # auto | qwen | whisper
  qwen_model: 1.7b          # 1.7b | 0.6b
  model_dir: ./_model_cache/qwen3_asr
  offline_dir: ''           # 指定后优先只读使用
  qwen_batch_size: auto     # auto 或 1–32
  qwen_cuda_graph: true
  qwen_window_seconds: 45   # CUDA 子窗口秒数（15–180）

whisper:
  model: large-v3
  language: auto            # 默认自动探测；也可 zh/ja/ko…
  initial_prompt: ''        # 留空按语种给中性标点示例；填任意非空值则原样作为提示词

transcription_only: false   # true = 只出原文字幕，不做翻译
translation:
  utterance_mode: true      # 整段翻译（默认开）
llm_sentence_split: true    # 断句优化
subtitle:
  polish_translation: false
  merge_translation_fragments: true   # 按译文合并被源文断词切碎的相邻行
  copy_to_source_dir: true            # 输出后把选定的字幕复制回视频目录
  copy_to_source_which: trans         # trans=只有译文（默认）/ trans_src=译文在上 / src_trans=原文在上
  skip_if_source_has_subtitle: true   # 视频旁已有同名 .srt 时跳过

pricing: { ... }            # 价目表（峰谷/节假日/模型单价）
api:
  base_url: https://api.deepseek.com
  key: YOUR_API_KEY
  model: deepseek-flash
  max_workers: 8            # LLM 并发
  max_tokens: 8192          # 单次输出上限
  on_insufficient_balance: pause   # pause=暂停队列 | asr_only=只继续做 ASR 缓存
output:
  burn_subtitles: false     # 关闭=只出字幕；旧键 resolution != '0x0' 也可开启
  results_dir: ./results
```

完整键与默认值见 [`config.example.yaml`](config.example.yaml)。设置页（窗口右上「设置…」）是左侧 6 页导航：

- **常规与字幕**：源/目标语言、仅转录、压制字幕、已有字幕跳过、字幕复制回原目录、配音总开关；
- **大模型与计费**：API 接口（Base URL / Key / 模型 / 最大 Token / 并发）、断句优化 / 字幕润色 / 整段翻译、余额不足处理策略、Token 价目表；
- **语音识别（ASR）**：后端与 Qwen 档位、离线模型目录、Qwen GPU 加速（批处理并发 / CUDA Graph / 子窗口）；
- **配音（TTS）**：Ming 目录/Python/模型、设备、执行模式（仅本地 / 混合 / 仅 Colab）、本地并发与动态扩缩容、极低显存预留、CUDA Graph、音色、响度、音轨与覆盖策略；
- **Colab 算力（TTS）**：Google 登录/凭证、代理、模型权重变体、GPU 规格与内存规格、实例数、空闲释放、数字符号优先远程、实例状态表；
- **输出与维护**：结果目录、清理转录缓存 / 清空结果目录、环境体检与修复。

---

## 🧪 开发

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests    # 全量用例
.\.venv\Scripts\python.exe app\main.py                      # 带控制台启动窗口
.\.venv\Scripts\python.exe -m app.models list               # 模型状态
```

设计文档在 [devdocs/](devdocs/README.md)，其中
[10-v4原生重构方案.md](devdocs/05-guides/10-v4原生重构方案.md) 记录了 v4 目标方案与 ASR 实测数据，
[15-qwen-asr-cuda-optimization.md](devdocs/05-guides/15-qwen-asr-cuda-optimization.md) 记录了 Qwen3-ASR CUDA 加速实测。

---

## ⚠️ 已知限制

- 只支持本地文件/文件夹拖入，**不支持 URL 下载**（yt-dlp 已移除）；
- 仅转录 + 关闭 LLM 断句时，字幕按 spaCy 结果 + 字幕宽度机械切分，断行会比 LLM 语义切分生硬（但时间轴正常）；
- 单文件打包未做：程序、`.venv` 与模型都在项目目录内，整个目录拷走即可便携使用；
- 价目表未内置的模型名会按同表唯一模型计费并打印提示，请在 `pricing.models` 补价格。

---

## 📄 许可证

Apache 2.0。感谢以下开源项目：

[whisperX](https://github.com/m-bain/whisperX)、[Qwen3-ASR](https://github.com/QwenLM/Qwen3-ASR)、[json_repair](https://github.com/mangiucugna/json_repair)、[BELLE](https://github.com/LianjiaTech/BELLE)

## 📬 联系方式

- Discord: https://discord.gg/9F2G92CWPp
- Issues / PRs: https://github.com/Huanshere/VideoLingo
- Email: team@videolingo.io
