# VideoLingo devdocs —— 开发者接手总入口

> 本目录是给**开发者**看的工程文档（与面向用户的 `README.md` 区分开）。
> 目标：读完本文件 + `00-overview/` 即可理解全局；按需跳转到具体模块文档即可动手改代码。

- 项目：VideoLingo（视频翻译 / 本地化字幕工具），app 版本 `4.3.49`（`app/__init__.py`），配置 schema `3.0.4`
- 技术栈：Python 3.10–3.13（推荐 3.11）+ torch 2.8.0 + WhisperX 3.8.6 + Qwen3-ASR + PySide6 原生窗口 + spaCy 3.8 + OpenAI 兼容 LLM API + FFmpeg 4–7（共享库构建）+ 可选 Ming-3.0-tts（独立 Python 环境）+ 可选 Google Colab
- 环境：**uv 建的项目内 `.venv`**（`Install.bat` 一键装，`run_native.bat` 启动）；Colab 客户端依赖用 `SetupColab.bat` 安装
- 入口：`app/main.py`（PySide6 原生窗口，v4 起**没有 Streamlit / 批处理 / yt-dlp 下载**）
- 流水线：字幕链路默认走「整段翻译模式」（`translation.utterance_mode: true`）：step2 转录 → 整段分组 → 术语提取 → 整段翻译 → 字幕切分/时间轴 →（可选压制）→（可选配音）；关闭整段模式时走逐句链路 step2 → step3 → step4 → step5 → step5.2 → step6 → step7 →（可选配音）
- 归档：`results/<视频名>/`（成功）/ `_failed` / `_skipped` / `_asr`（余额不足或仅完成 ASR），详见 `00-overview/02-数据流与中间产物.md`
- 文档基准：源码工作树（当前分支 `native`）；各文档 front-matter 的 `last_verified` 为准

> ℹ️ **配音功能的状态**：上游的旧配音链路（`core/step8_*`~`core/step12_*`、`core/all_tts_functions/`、
> `delete_retry_dubbing.py`）已在重构 Round 1 删除；v4.3.0 起用 **Ming-3.0-tts** 重新实现了配音，
> 作为可选步骤挂在字幕流程之后（v4.3.24 起出厂默认开启）。v4.3.34 起支持 Google Colab 云端配音，
> v4.3.40 起本地多并发热池 + CUDA Graph。设计、音色、混流与音轨落位见
> [`05-guides/12-dubbing-design.md`](05-guides/12-dubbing-design.md)；Colab 见
> [`05-guides/14-colab-tts-guide.md`](05-guides/14-colab-tts-guide.md)。
> 旧配置键 `tts_method` / `dub_volume` / `min_subtitle_duration` / `tolerance`、旧引擎配置 `asr_engine` / `volcano_asr` / `tos` / `youtube` 均不存在。

> ⚠️ **密钥方案**：`config.example.yaml` 是占位符模板（入库），`config.yaml` 是本地文件（不入库，被 `.gitignore` 忽略）。
> 历史提交里曾包含真实密钥，**仍需你轮换密钥并清理 git 历史**，见 [`05-guides/04-已知问题与技术债.md`](05-guides/04-已知问题与技术债.md)。

---

## 一、如果你是第一次接手，按这个顺序读

| 顺序 | 文档 | 你能得到什么 |
| --- | --- | --- |
| 1 | [`00-overview/01-项目总览与架构.md`](00-overview/01-项目总览与架构.md) | 全局分层、线程/进程模型、模块依赖图、目录职责表 |
| 2 | [`00-overview/02-数据流与中间产物.md`](00-overview/02-数据流与中间产物.md) | 从视频到成片的每一步产物文件、字段、格式（最重要的一页） |
| 3 | [`00-overview/03-快速上手与调试.md`](00-overview/03-快速上手与调试.md) | 环境搭建、启动、单步调试、重跑与缓存清理 |
| 4 | [`02-pipeline/00-流水线总览.md`](02-pipeline/00-流水线总览.md) | 整段模式与逐句模式的步骤表、依赖矩阵、跳过条件 |
| 5 | [`06-batch-and-tools/02-安装脚本与依赖.md`](06-batch-and-tools/02-安装脚本与依赖.md) | 新环境怎么装起来：`Install.bat` / uv / 显卡算力→torch 后端矩阵 / FFmpeg 闸门 / Colab 依赖 |
| 6 | [`05-guides/04-已知问题与技术债.md`](05-guides/04-已知问题与技术债.md) | 还剩什么债、**你需要人工处理什么** |
| 7 | 按你要改的功能，进入 `02-pipeline/`、`03-subsystems/`、`04-interfaces/` 具体文档 | 实现细节、参数、扩展点 |

---

## 二、目录分层

```
devdocs/
├── README.md ← 你在这里（总入口 / 目录地图）
├── _meta/
│ └── 写作模板.md ← 新增 devdocs 文档时遵守的规范
├── 00-overview/ ← 全局视角（先读这里）
│ ├── 01-项目总览与架构.md
│ ├── 02-数据流与中间产物.md
│ ├── 03-快速上手与调试.md
│ └── 04-术语与概念表.md
├── 01-entrypoints/ ← 进程入口
│ ├── 01-Streamlit主应用入口.md          ← 历史归档（st.py 已删除）
│ ├── 02-批量模式入口.md                  ← 历史归档（batch/ 已删除）
│ └── 03-原生桌面应用入口.md              ← 当前入口（app/main.py）
├── 02-pipeline/ ← 核心流水线
│ ├── 00-流水线总览.md
│ ├── 01-下载与音频提取.md       ← step1 输入/音频（yt-dlp 已删除）
│ ├── 02-语音识别ASR.md          ← step2（Qwen3-ASR + WhisperX）
│ ├── 03-句子切分NLP.md          ← step3（逐句模式）
│ ├── 04-术语总结与翻译.md       ← step4
│ ├── 05-字幕切分与时间轴.md     ← step5/5.2/6（逐句模式）
│ └── 06-字幕压制与成片.md       ← step7 + 配音混流
├── 03-subsystems/ ← 跨步骤的子系统
│ ├── 01-LLM调用与提示词.md
│ ├── 03-ASR引擎适配层.md        ← 路由 / Qwen3-ASR / WhisperX / 缓存
│ └── 04-NLP切分工具.md
├── 04-interfaces/ ← 对外接口与配置
│ ├── 01-配置文件与参数.md
│ ├── 02-Streamlit界面组件.md     ← 历史归档（st_components 已删除）
│ ├── 03-批处理任务系统.md        ← 历史归档（batch 已删除）
│ └── 04-原生队列与入队规则.md    ← 当前队列、持久化、时长估算
├── 05-guides/ ← 动手改代码时的操作手册
│ ├── 02-如何新增一个ASR引擎.md
│ ├── 03-如何新增一个流水线步骤.md
│ ├── 04-已知问题与技术债.md
│ ├── 05-常见故障排查.md
│ ├── 07-症状速查.md
│ ├── 09-上游3.2.0差异与移植清单.md       ← 历史分析
│ ├── 10-v4原生重构方案.md               ← v4 方案与实测依据
│ ├── 11-utterance-translation-design.md ← 整段翻译设计
│ ├── 12-dubbing-design.md               ← Ming-3.0-tts 配音与本地热池
│ ├── 13-asr-repetition-and-subtitle-timing.md ← 复读检测与字幕时间兜底
│ ├── 14-colab-tts-guide.md              ← Google Colab 配音指南
│ └── 15-qwen-asr-cuda-optimization.md   ← Qwen3-ASR CUDA Graph / 批处理
└── 06-batch-and-tools/ ← 周边工具
 ├── 01-批量音频提取工具.md        ← 历史归档（AudioExtract 已删除）
 └── 02-安装脚本与依赖.md
```

> 编号不连续（`03-subsystems/` 缺 02、`05-guides/` 缺 01/06/08）是**有意的**：
> 这些位置原先是 TTS 适配层、TTS 新增指南、上游合并记录、环境升级方案，
> 已随配音链路删除或随升级落地而合并进其它文档，不再保留空壳。

### 文档状态约定

| status | 含义 |
| --- | --- |
| `verified` | 已对照当前源码核验，可直接作为改动依据 |
| `implemented` / `implemented-experimental` | 设计/专题方案，描述对应版本已落地的实现 |
| `partially-obsolete` | 主体仍有效，但夹有历史段落或部分行为已变；阅读时以「现状」提示块为准 |
| `draft` | 历史方案/分析，未逐条对照当前代码 |
| `archived` | 描述的子系统已从仓库删除，仅保留作历史参考，**不要按它施工** |

---

## 三、按任务查找（快速索引）

| 我想…… | 去看 |
| --- | --- |
| 搞清楚整个项目怎么跑起来的 | [`00-overview/01-项目总览与架构.md`](00-overview/01-项目总览与架构.md) |
| 知道每一步产出了什么文件 | [`00-overview/02-数据流与中间产物.md`](00-overview/02-数据流与中间产物.md) |
| 本地跑起来并调试 | [`00-overview/03-快速上手与调试.md`](00-overview/03-快速上手与调试.md) |
| 装环境 / 换显卡 / 装不上依赖 | [`06-batch-and-tools/02-安装脚本与依赖.md`](06-batch-and-tools/02-安装脚本与依赖.md) |
| 改原生窗口的拖入 / 队列 / 排序 / 估算 | [`04-interfaces/04-原生队列与入队规则.md`](04-interfaces/04-原生队列与入队规则.md)、[`01-entrypoints/03-原生桌面应用入口.md`](01-entrypoints/03-原生桌面应用入口.md) |
| 改配置键 / 加设置项 | [`04-interfaces/01-配置文件与参数.md`](04-interfaces/01-配置文件与参数.md) |
| 改翻译质量 / 改提示词 / 加模型 | [`03-subsystems/01-LLM调用与提示词.md`](03-subsystems/01-LLM调用与提示词.md) |
| 接入新的语音识别服务 | [`05-guides/02-如何新增一个ASR引擎.md`](05-guides/02-如何新增一个ASR引擎.md) |
| 在流程中间插入一个新步骤 | [`05-guides/03-如何新增一个流水线步骤.md`](05-guides/03-如何新增一个流水线步骤.md) |
| 改整段翻译模式 | [`05-guides/11-utterance-translation-design.md`](05-guides/11-utterance-translation-design.md)、[`02-pipeline/04-术语总结与翻译.md`](02-pipeline/04-术语总结与翻译.md) |
| 改配音（Ming TTS / 音轨落位 / 混流 / 本地热池） | [`05-guides/12-dubbing-design.md`](05-guides/12-dubbing-design.md) |
| 改 Colab 云端配音 / 代理 / 算力调度 | [`05-guides/14-colab-tts-guide.md`](05-guides/14-colab-tts-guide.md) |
| 改 Qwen3-ASR GPU 加速 / 显存 | [`05-guides/15-qwen-asr-cuda-optimization.md`](05-guides/15-qwen-asr-cuda-optimization.md) |
| 出 bug 了不知道从哪查 | [`05-guides/05-常见故障排查.md`](05-guides/05-常见故障排查.md) |
| 行为变了 / 想快速定位某一类症状 | [`05-guides/07-症状速查.md`](05-guides/07-症状速查.md) |
| 想把上游 main（3.1/3.2）的新改进合进来 | [`05-guides/09-上游3.2.0差异与移植清单.md`](05-guides/09-上游3.2.0差异与移植清单.md) |
| 想了解 v4（原生 app + Qwen ASR + 计价）的目标方案 | [`05-guides/10-v4原生重构方案.md`](05-guides/10-v4原生重构方案.md) |
| 跑回归测试 | `.venv\Scripts\python.exe -m unittest discover -s tests -v` |

---

## 四、全部文档索引

下表是当前 `devdocs/` 的完整清单（`规模`为字符数近似值，用于判断深挖程度）。

### 00-overview —— 全局视角（**先读这 4 篇**）

| 文档 | 规模 | 内容 |
| --- | --- | --- |
| [`01-项目总览与架构.md`](00-overview/01-项目总览与架构.md) | ~12K | 技术栈、目录职责、PySide6 线程模型、模块依赖图、两种字幕链路、与上游的关系 |
| [`02-数据流与中间产物.md`](00-overview/02-数据流与中间产物.md) | ~16K | **最重要**：全部产物路径 / 字段 / 消费者表、归档结构、缓存位置、"想重跑删什么" |
| [`03-快速上手与调试.md`](00-overview/03-快速上手与调试.md) | ~12K | 环境要求、安装、启动、单步调试、重跑手法、清缓存、探针脚本 |
| [`04-术语与概念表.md`](00-overview/04-术语与概念表.md) | ~12K | 三种 chunk、整段翻译/utterance、队列状态、TaskRunner、归档与缓存术语 |

### 01-entrypoints —— 进程入口

| 文档 | 规模 | 内容 |
| --- | --- | --- |
| [`01-Streamlit主应用入口.md`](01-entrypoints/01-Streamlit主应用入口.md) | ~42K | **历史归档**：v3 的 `st.py` 页面结构、`build_task_steps`、Streamlit `TaskRunner` |
| [`02-批量模式入口.md`](01-entrypoints/02-批量模式入口.md) | ~38K | **历史归档**：`StartBatch.bat` → `gui.py` → `BatchProcessor` |
| [`03-原生桌面应用入口.md`](01-entrypoints/03-原生桌面应用入口.md) | ~8K | **当前**：`run_native.bat` → `app/main.py` → `MainWindow` / `QueueWorker` / `DurationWorker` |

### 02-pipeline —— 核心流水线

| 文档 | 规模 | 对应步骤 |
| --- | --- | --- |
| [`00-流水线总览.md`](02-pipeline/00-流水线总览.md) | ~8K | **索引页**：整段模式 / 逐句模式步骤表、依赖矩阵、跨步骤函数复用表 |
| [`01-下载与音频提取.md`](02-pipeline/01-下载与音频提取.md) | ~18K | step1 输入清单 + 音频抽取（`step1_input` / `whisperX_utils` / `demucs_vl`） |
| [`02-语音识别ASR.md`](02-pipeline/02-语音识别ASR.md) | ~24K | step2：Qwen3-ASR / WhisperX 分流、词级清洗、内容寻址缓存、跳过策略 |
| [`03-句子切分NLP.md`](02-pipeline/03-句子切分NLP.md) | ~32K | step3（逐句模式）：spaCy 四步链 + LLM 语义切分 + `llm_sentence_split` 开关 |
| [`04-术语总结与翻译.md`](02-pipeline/04-术语总结与翻译.md) | ~22K | step4：术语表、三步翻译、并发与回填；含整段翻译入口 |
| [`05-字幕切分与时间轴.md`](02-pipeline/05-字幕切分与时间轴.md) | ~56K | step5/step5.2/step6（逐句模式）：长度切分、润色、词级→句级时间映射、SRT |
| [`06-字幕压制与成片.md`](02-pipeline/06-字幕压制与成片.md) | ~20K | step7：ffmpeg 硬字幕压制、音频输入跳过；可选配音混流 |

### 03-subsystems —— 跨步骤子系统

| 文档 | 规模 | 内容 |
| --- | --- | --- |
| [`01-LLM调用与提示词.md`](03-subsystems/01-LLM调用与提示词.md) | ~39K | `ask_gpt` 全流程、缓存、token 统计与计价、余额不足熔断、提示词函数逐条解析 |
| [`03-ASR引擎适配层.md`](03-subsystems/03-ASR引擎适配层.md) | ~18K | `asr_router` 分流、Qwen3-ASR、WhisperX、`align_model`、转录缓存 |
| [`04-NLP切分工具.md`](03-subsystems/04-NLP切分工具.md) | ~29K | `spacy_utils/` 逐函数、阈值与词表、新增语言清单 |

### 04-interfaces —— 对外接口与配置

| 文档 | 规模 | 内容 |
| --- | --- | --- |
| [`01-配置文件与参数.md`](04-interfaces/01-配置文件与参数.md) | ~24K | `config.example.yaml` 全键表（含 `api.*`、`asr.*`、`dubbing.*`、`dubbing.colab.*`、`output.*` 可选键）、`config_utils` API 语义 |
| [`02-Streamlit界面组件.md`](04-interfaces/02-Streamlit界面组件.md) | ~39K | **历史归档**：`st_components/`（v4 已删） |
| [`03-批处理任务系统.md`](04-interfaces/03-批处理任务系统.md) | ~42K | **历史归档**：旧 batch 模块（v4 已删） |
| [`04-原生队列与入队规则.md`](04-interfaces/04-原生队列与入队规则.md) | ~14K | **当前**：拖入展开、自然排序（1/2/10）、去重、`.state/queue.json`、余额不足状态、估算模型、执行与恢复 |

### 05-guides —— 动手手册

| 文档 | 规模 | 内容 |
| --- | --- | --- |
| [`02-如何新增一个ASR引擎.md`](05-guides/02-如何新增一个ASR引擎.md) | ~7K | 返回结构契约、改动清单（`asr_router` / `step2_asr`）、整段处理引擎注意事项 |
| [`03-如何新增一个流水线步骤.md`](05-guides/03-如何新增一个流水线步骤.md) | ~6K | 设计前 4 问、5 步改动、`app/engine.build_steps` 接入点与产物契约 |
| [`04-已知问题与技术债.md`](05-guides/04-已知问题与技术债.md) | ~28K | 历史修复记录、剩余技术债与验证盲区、**待人工处理项** |
| [`05-常见故障排查.md`](05-guides/05-常见故障排查.md) | ~15K | 按报错字符串检索的处置手册 + 诊断脚本 |
| [`07-症状速查.md`](05-guides/07-症状速查.md) | ~10K | 症状 → 原因 → 确认 → 处置；含缓存与状态位置的区分 |
| [`09-上游3.2.0差异与移植清单.md`](05-guides/09-上游3.2.0差异与移植清单.md) | ~14K | 历史分析：上游 3.0.4→3.2.0 的逐项评估与移植清单 |
| [`10-v4原生重构方案.md`](05-guides/10-v4原生重构方案.md) | ~14K | v4 锁定决策、ASR 实测、价目与报表、模型管理、安装器、施工顺序 |
| [`11-utterance-translation-design.md`](05-guides/11-utterance-translation-design.md) | ~8K | 整段翻译模式（默认开）：保留整段上下文、逐句锚定词级时间轴 |
| [`12-dubbing-design.md`](05-guides/12-dubbing-design.md) | ~36K | Ming-3.0-tts 配音：音色来源、时间适配、响度、`dub.srt`/`dub.wav`、混流、本地热池、GPU 让出 |
| [`13-asr-repetition-and-subtitle-timing.md`](05-guides/13-asr-repetition-and-subtitle-timing.md) | ~5K | ASR 整块复读检测与字幕时间兜底（v4.3.29） |
| [`14-colab-tts-guide.md`](05-guides/14-colab-tts-guide.md) | ~16K | Google Colab 登录/代理规则、GPU 规格、实例生命周期、调度与断链重连 |
| [`15-qwen-asr-cuda-optimization.md`](05-guides/15-qwen-asr-cuda-optimization.md) | ~9K | Qwen3-ASR CUDA Graph、StaticCache 批处理、45s 子窗口、VAD 边缘扫描与实测 |

### 06-batch-and-tools —— 周边工具

| 文档 | 规模 | 内容 |
| --- | --- | --- |
| [`01-批量音频提取工具.md`](06-batch-and-tools/01-批量音频提取工具.md) | ~16K | **历史归档**：`AudioExtract/` 独立工具（已删除） |
| [`02-安装脚本与依赖.md`](06-batch-and-tools/02-安装脚本与依赖.md) | ~14K | `Install.bat` / `scripts/setup_env.py` / `installer.py` / `SetupColab.bat` / FFmpeg 闸门 / `runtime_libraries.py` / 依赖说明 |

---

## 五、阅读路径推荐（按角色）

| 角色 | 建议路径 |
| --- | --- |
| **接手者（第一天）** | [`00-overview/01`](00-overview/01-项目总览与架构.md) → [`00-overview/02`](00-overview/02-数据流与中间产物.md) → [`00-overview/03`](00-overview/03-快速上手与调试.md) → [`06-batch-and-tools/02`](06-batch-and-tools/02-安装脚本与依赖.md)（把环境装起来） |
| **想提高翻译质量** | [`03-subsystems/01`](03-subsystems/01-LLM调用与提示词.md) → [`02-pipeline/04`](02-pipeline/04-术语总结与翻译.md) → [`05-guides/11`](05-guides/11-utterance-translation-design.md) |
| **想换 ASR** | [`02-pipeline/02`](02-pipeline/02-语音识别ASR.md) → [`03-subsystems/03`](03-subsystems/03-ASR引擎适配层.md) → [`05-guides/02`](05-guides/02-如何新增一个ASR引擎.md) |
| **想改 UI / 队列** | [`01-entrypoints/03`](01-entrypoints/03-原生桌面应用入口.md) → [`04-interfaces/04`](04-interfaces/04-原生队列与入队规则.md) |
| **想改配音 / 音轨** | [`05-guides/12`](05-guides/12-dubbing-design.md) → [`05-guides/14`](05-guides/14-colab-tts-guide.md) → [`04-interfaces/01`](04-interfaces/01-配置文件与参数.md) 的 `dubbing.*` |
| **要修 bug** | [`05-guides/05`](05-guides/05-常见故障排查.md) → [`05-guides/07`](05-guides/07-症状速查.md) → [`05-guides/04`](05-guides/04-已知问题与技术债.md) |

---

## 六、维护约定（**重要**）

1. **引用代码请用「文件 + 符号名」，不要写行号。**
 本项目曾经在 devdocs 里写了 2000+ 处 `文件:行号`，一次环境升级就让几乎每一处引用都失效，
 而文档表面仍写着 `status: verified`。现在的约定是：写 `core/step2_asr.py 的 transcribe`，
 不写 `core/step2_asr.py:123`。同理，**不要**在文件清单表里写"这个文件有多少行"，改记字符数量级。

 自查命令：

 ```powershell
 # 应无输出（只允许出现在 git 历史说明里）
 Select-String -Path devdocs\**\*.md -Pattern '\.(py|bat|yaml|toml|json|txt):\d'
 ```

2. 改代码时同步改文档：`source_files` 里列出的文件一旦行为变化，更新对应小节并刷新 `last_verified`。
3. 新增文档必须遵守 [`_meta/写作模板.md`](_meta/写作模板.md)。
4. 最容易过期的内容依次是：**中间产物路径 / config 键名 / 函数名 / 默认值**。review 时优先核对这四类。
5. front-matter 的 `status` 语义见上文「文档状态约定」；`archived` 文档只作历史参考，
 不要在描述现状时引用其中的 `st.py` / `batch/` / `AudioExtract/` / `volcano_asr.py` 等已删除路径。
6. 当前代码里仍然存在、但仅作兼容垫片的旧模块名：`core/step1_ytdlp.py` → `core/step1_input.py`，
 `core/step2_whisperX.py` → `core/step2_asr.py`。新代码请直接引用后者。

---

## 七、git 跟踪状态

| 路径 | 状态 | 说明 |
| --- | --- | --- |
| `devdocs/**/*.md` | ✅ 会被跟踪 | `.gitignore` 在 `*.md` 之后追加了 `!devdocs/` 与 `!devdocs/**/*.md` |
| `config.yaml` | ✅ 已移出跟踪并被忽略 | 配合 `.gitignore` 的 `config.yaml` 规则。⚠️ 历史中的密钥仍需轮换并清理 |
| `config.yaml.bak` / `config.yaml.*.tmp` | ✅ 已忽略 | `config_utils._write_config` 原子写留下的备份/临时文件 |
| `config.example.yaml` | ✅ 会被跟踪 | 密钥为占位符的模板，供新环境自举 |
| `.state/` | ✅ 已忽略 | 队列 `.state/queue.json`、估算历史 `.state/estimate_history.json`、Colab 凭证与账号缓存 |
| `.cache/` | ✅ 已忽略 | ASR 缓存 `.cache/asr/`、TTS 缓存 `.cache/tts/` |
| `results/`、`output/`、`_model_cache/`、`_downloads/`、`ffmpeg/`、`.venv/`、`.python/` | ✅ 已忽略 | 运行产物/模型/环境，整体可搬移 |
| `st.py`、`st_components/`、`batch/`、`AudioExtract/`、`docs/`、`Dockerfile`、`VideoLingo_colab.ipynb` | ❌ 已删除 | v4 只保留 Windows 原生桌面应用，网页版/批处理/独立音频工具/容器产物不再存在 |

---

## 八、文档基准与已知偏差

1. **基准是「工作树」而非某个 commit**。每份文档的 `last_verified` 指做核验那天的源码状态；
 该日期之后的改动可能尚未同步，以源码为准并顺手更新。
2. 文档由多轮「读源码 → 写文档 → 交叉核验」产出。发现不一致时以源码为准。
3. **跑验证脚本请用项目环境**：`Install.bat` 会建出 `<项目>\.venv`，用它跑：
 `.venv\Scripts\python.exe <script>`。
4. `config.yaml` 是本机文件，处于**调优状态**而非通用默认值 —— 所以文档里一律引用键名
 （并用 `grep -n '键名' config.yaml` 定位），不引用行号。
5. **Windows 控制台编码**：直接 `python -m core.step2_asr` 等需要 UTF-8 输出，`core/__init__.py`
 在包入口已调用 `easy_util.ensure_utf8_console()`；手工跑脚本若仍报 `UnicodeEncodeError`，
 先设 `$env:PYTHONIOENCODING='utf-8'`。
6. 带 `archived` / `partially-obsolete` 状态的历史文档中仍可能残留旧路径或行号，仅作历史追溯；
 现状描述以本 README、`00-overview/` 与标注 `verified` 的文档为准。
