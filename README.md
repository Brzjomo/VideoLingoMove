# VideoLingo 4（原生桌面版）

当前版本：**4.3.11**。

把一段视频丢进窗口，自动完成**转录 → 断句 → 术语提取 → 翻译 → 字幕切分 → 润色 → 时间轴对齐 → 压制 →（可选）配音副音轨**，产出 Netflix 风格的单行字幕与成片。

v4 起是**纯本地桌面应用**：没有网页版、不需要浏览器；语音识别全部在本机跑，只有翻译/断句调用你配置的 LLM（默认 DeepSeek）。

---

## ✨ 主要特性

- **本地 ASR，按语言自动分流**：中文/英文等走 Qwen3-ASR；日语/韩语走 Whisper（实测 CER 更低）。可强制指定后端。
- **源语言下拉**：窗口右上角直接选（自动/中/日/韩/英…），不用改配置文件。
- **拖拽即用**：文件、多个文件、整个文件夹拖进窗口即入队；递归展开、去重、跳过 `output/`、`results/`。
- **不复制大视频**：工作区清单直接指向源文件，跨盘也只读取不搬运（源文件若在 `output/` 内才临时硬链接）。
- **队列与实时反馈**：状态、进度、耗时、费用逐行显示；多视频时表格下方显示总进度/总花费/总耗时；支持暂停 / 停止、删除、清空已完成、重试失败、上移/下移；队列写入 `.state/queue.json`，关窗重开自动恢复（不自动开跑）。
- **失败也可排查**：失败任务同样归档到 `results/<名>_failed/`，含已有字幕/xlsx 与 `run.log`；双击行可直接打开结果目录，右键打开成片/字幕。
- **模型自动管理**：首次启动缺模型会弹向导，窗口内下载（魔搭优先、断点续传、分片校验）；下载时显示**字节数/总大小、百分比、实时速度、剩余时间**，慢速或卡住每 5 秒也有心跳日志。
- **费用台账**：按 DeepSeek 真实 usage（缓存命中 / 未命中 / 输出、峰谷价）逐次记账，出片后给出按阶段的费用报表；价目表可在 `config.yaml` 里改。
- **字幕质量**：LLM 断句优化（可关）、按译文合并被源文断词切碎的相邻行、术语一致性、逐行润色（可关）、单行长度检查、时间轴对齐。
- **配音副音轨（实验，默认关）**：Ming-3.0-tts 按译文生成配音，支持自动截取原片音色、Ming 32 个内置音色、Studio 上传音色；作为第二条音轨写入 `<视频名>.mp4`，保留原音。
- **整段翻译（实验，默认关）**：按 ASR segment 整体翻译，再按译文语义切字幕、按译文长度分配时间；开关 `translation.utterance_mode`；复用术语提取，可选润色。
- **翻译/润色并发**：默认 8 路并发（`api.max_workers`）；实测 3 批翻译 203s→42s、润色 6.3s→2.8s。
- **防破坏**：单实例锁、`config.yaml` 原子写 + `.bak`、安装器自动建桌面快捷方式。

> 配音（Dubbing）为可选链路；开启后产出带第二条音轨的视频，原音保留。

---

## 🚀 快速开始（Windows）

```bat
:: 1) 安装（零提问；会自动准备项目内 .venv、依赖、ffmpeg、并做体检）
Install.bat

:: 2) 启动（也可以双击桌面上的 VideoLingo）
run_native.bat
```

首次启动若本地没有 ASR 模型，会弹出**模型管理**向导：

- 下载 `Qwen3-ASR 1.7B`（更准，约 5GB 显存）或 `0.6B`（省显存），以及必装的 `ForcedAligner`；
- 默认走魔搭（ModelScope），断了可续传；也可以稍后在工具栏「模型…」里再下。

模型齐全后，把视频拖进去 → 点「开始」。

### 命令行辅助

```powershell
python -m app.models list              # 看模型状态/占用/路径
python -m app.models download all      # 下载缺失模型（含日/韩 Whisper，约 5.5GB）
python -m app.models download whisper-large-v3   # 只装日/韩识别
python -m app.models download align-ja          # 日语对齐（~1.2GB）
python -m app.models switch 0.6b       # 切换默认档位（写回 asr.qwen_model）
python -m app.models offline "D:\models"   # 指定离线模型目录
python -m app.models verify            # 校验 Qwen 是否可直接运行
python installer.py --check            # 环境体检
python installer.py --repair           # 只补缺失依赖（不重装 torch）
python scripts/pack_release.py         # 打 dist/VideoLingo-<版本>.zip + SHA256SUMS
python installer.py --force            # 修复/重装依赖
```

---

## 整段翻译模式（实验，默认关）

设置页勾选「整段翻译」，或：

```yaml
translation:
  utterance_mode: true
```

与默认逐句模式的区别：

- 以 ASR 自己的 segment 为翻译单元（不额外设静音阈值，正常段不限时长/字数）；
- 整段一次翻译，输出纯译文；复用术语提取，可选润色；
- 译文按语义 → 句末标点 → 逗号 → 目标宽度切行；
- 原文只按译文宽度比例映射，所以原文行可能偏长或断在词中；
- 时间按整段时长和译文长度分配，再做词边界吸附；段内停顿归后一行。

适合：希望译文上下文更连贯、能接受原文列近似和时间轴估算的视频。  
不适合：要求逐词精确时间、原文也严格成句的场景。

---


## 配音（实验，默认关）

设置页勾选「生成配音（副音轨，保留原音）」，或：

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
  max_speedup: 1.15
  merge_max_gap: 0.35
```

- 以译文生成配音；音色可选自动截取原片、Ming 32 个内置音色（IP）、Studio 上传音色或参考音色；
- 内置/Studio 音色使用与 Ming Studio 一致的推理参数（IP zero speaker embedding），不会吞尾句；
- 输出 `<视频名>.mp4`：原音保留为第一轨，配音为第二轨，播放器可切换；
- 时间不够时先加速（≤1.15×），再局部挪字幕；最后几组会向前借空隙，避免截断；
- 需要 Ming 的独立 Python 环境；默认 0.5b，RTX 3080 20GB 可跑。

---
## 🎬 输出结构

每个视频归档到 `results/<视频名>/`，顶层放和视频同名的双语字幕；开启配音时还会放 `<视频名>.mp4`，其余文件都在 `details/`：

```
<视频名>.srt                  双语字幕（译文在上、原文在下），可直接拖给播放器
<视频名>.mp4                  开启配音时的成片（原音 + 配音两条音轨）
details/
  src.srt / trans.srt         原文 / 译文字幕
  src_trans.srt / trans_src.srt 双语字幕（原始顺序各一份）
  output_sub.mp4              压制后的成片（开启压制时）
  translation_results*.xlsx   逐句对照表
  cost_ledger.json            逐次调用的 token 台账
  cost_report.txt             人读费用报表
  task.json                   源文件、状态、耗时、费用、错误信息
  dub.srt / dub.wav           配音字幕 / 配音轨（开启配音时）
  dubbing.json                配音分组、时长、偏移记录
  reference.wav               自动截取或选中的音色参考
  run.log                     本次运行的完整日志（失败时尤其有用）
```

失败任务同样按这个结构归档到 `results/<视频名>_failed/`。

也可以在「设置 → 语言与字幕」勾选**「把字幕复制到视频原目录」**：处理完成后会在视频旁生成同名 `.srt`（可选译文在上、原文在上或只有译文），播放器可直接加载。

处理过程中的工作目录是 `output/`（下一个视频会清空），结果目录不会被动。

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
- NVIDIA GPU（CUDA）强烈建议：Qwen 1.7B 约 5GB 显存；CPU 也能跑但很慢
- 安装器会把 Python、依赖、ffmpeg、模型都放在**项目目录内**，不写系统盘
- 翻译需要可用的 LLM API（默认 DeepSeek）；`config.yaml` 的 `api.key` 或环境变量 `VIDEOLINGO_API_KEY`

---

## ⚙️ 关键配置（`config.yaml`）

```yaml
asr:
  backend: auto           # auto | qwen | whisper
  qwen_model: 1.7b        # 1.7b | 0.6b
  model_dir: ./_model_cache/qwen3_asr
  offline_dir: ''         # 指定后优先只读使用

whisper:
  model: large-v3
  language: auto          # 默认自动探测；也可 zh/ja/ko…

transcription_only: false # true = 只出原文字幕，不做翻译
translation:
  utterance_mode: false   # 实验：整段翻译（默认关）
llm_sentence_split: true  # 断句优化
subtitle:
  polish_translation: false
  merge_translation_fragments: true   # 按译文合并被源文断词切碎的相邻行
  copy_to_source_dir: false           # 输出后把双语字幕复制回视频目录
  copy_to_source_which: trans_src     # trans_src=译文在上 / src_trans=原文在上 / trans=只有译文

pricing: { ... }          # 价目表（峰谷/节假日/模型单价）
api: { base_url, key, model, max_workers: 8, max_tokens: 8192 }
```

设置页（窗口右上「设置…」）覆盖 ASR、语言、断句、润色、压制、字幕复制回视频目录、结果目录等；**配音**和**模型 API**分别有独立设置窗口：

- 「配音设置…」：后端、Ming 目录/Python/模型、设备、音色来源（自动截取或 Ming 现有音色）、最大加速、直接写回原视频；
- 「模型 API 设置…」：Base URL、API Key、模型、最大输出 token、翻译并发。

---

## 🧪 开发

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests    # 全量用例
.\.venv\Scripts\python.exe app\main.py                      # 带控制台启动窗口
.\.venv\Scripts\python.exe -m app.models list               # 模型状态
```

设计文档在 [devdocs/](devdocs/README.md)，其中
[10-v4原生重构方案.md](devdocs/05-guides/10-v4原生重构方案.md) 记录了 ASR 实测数据、
价格方案、施工顺序与验收标准。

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
