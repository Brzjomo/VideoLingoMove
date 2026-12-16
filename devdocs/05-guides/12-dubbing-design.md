---
title: 配音（Ming-3.0-tts）设计方案
layer: 05-guides
status: implemented-experimental
last_verified: 2026-12-16
---

# 配音（Ming-3.0-tts）设计方案

> 状态：**已实现（默认开）**。目标：在现有字幕流程后增加可选配音，写入成片音轨（v4.3.24 起出厂默认开）。
> 默认从第 2 轨起找空位插入（原音轨全部保留）；也可配置成替换指定音轨（v4.3.12）。

## 一、目标与已确认决策

- 当前 TTS：`M:\Ming-3.0-tts`，模型用 **0.5b**（RTX 3080 20GB）；
- 配音文本 = 译文，不重新翻译；
- 时间不够时：先裁掉 TTS 首尾静音；仍不够再按“下一句字幕起点”微调语速（≤1.15×），
  不移动字幕、不做段内累积偏移；
- 各句响度标准化到同一目标（默认 -16 LUFS，v4.3.32 起不再参考原音轨），
  整轨再对齐该目标并限幅（true peak ≤-1.5 dBTP）；
- 允许在实在放不下时**轻微缩短译文**（只删冗余语气词/重复词，不改信息）；
- 同一 ASR 段内合并相邻短句再合成，避免逐条读得断断续续；
- 自动从原视频截取合适语音片段作为音色参考；
- 输出 `<视频名>.mp4`，原音轨保留为第 1 轨，配音为第 2 轨；
  用户可在播放器里切换，默认仍用原音。

## 二、总体流程

```
字幕/译文完成（translation_results_for_subtitles.xlsx）
        │
        ▼
[D1] 选择音色参考：从原视频/人声轨截 5–10s 干净语音 + 对应 ASR 文本
        │  output/dubbing/reference.wav / reference.txt
        ▼
[D2] 按 ASR 段 + 短句合并，生成 TTS 任务组
        │
        ▼
[D3] Ming TTS worker：逐组合成 WAV，返回时长
        │  output/dubbing/clips/*.wav
        ▼
[D4] 时间适配：语速微调 + 段内局部挪字幕 + 段边界重同步
        │  output/dubbing/dub.wav
        │  output/dubbing/dub.srt（调整后的字幕）
        ▼
[D5] 混流：原视频/原音 + 配音副音轨
        │  <视频名>.mp4
        ▼
[D6] 可选：用调整后的字幕重新压制（避免字幕与配音错位）
```

D1–D6 只在 `dubbing.enabled=true` 时执行；关闭时现有流程完全不变。

## 三、提供商抽象

未来会接多种 TTS，先定义接口：

```python
class TTSProvider:
    def prepare(self, repo, python, model, device) -> None: ...
    def synthesize(self, text: str, reference_wav: Path, reference_text: str,
                   output_wav: Path) -> float: ...  # 返回秒数
    def close(self) -> None: ...
```

首版实现 `MingTTSProvider`：

- 不把 TTS 依赖装进主程序环境；用 `dubbing.ming_python` 指定的独立 Python
  启动常驻 worker；
- worker 启动时加载一次 `MingTTS`（0.5b），通过 stdin/stdout JSON 行协议接收任务；
- 每任务：`task="TTS"`, `language_id="Chinese"`, `prompt_wav_path=reference.wav`,
  `prompt_text=reference.txt`，输出 16-bit PCM WAV；
- 支持取消：app 关闭 worker；进行中的任务丢弃；
- 模型缺失/环境错误 → 给出明确错误，不静默跳过配音。

配置草案：

```yaml
dubbing:
  enabled: false
  provider: ming
  ming_repo: M:\Ming-3.0-tts
  ming_python: M:\Ming-3.0-tts\venv_tiny\Scripts\python.exe
  model: Ming-3.0-tts-0.5b
  device: cuda:0
  voice_mode: auto          # auto | preset
  voice_preset: ""          # builtin:灵小川 / studio:up_xxx / 参考音色名
  overwrite_source: false   # true=覆盖原视频，不备份
  reference_min_seconds: 5
  reference_max_seconds: 10
  max_speedup: 1.15
  merge_max_gap: 0.35
  # 成片固定为 <视频名>.mp4
```

## 四、音色参考自动截取（D1）

1. 优先使用 Demucs 人声轨（`output/audio/vocal.wav`）；没有则用原音频；
2. 从 ASR 词级时间戳中找候选段：
   - 时长 5–10s；
   - 段内词间停顿 ≤0.35s 的比例高；
   - 不跨 ASR segment/明显静音；
   - 优先单段连续说话，避免笑声/音乐；
3. 用 ffmpeg 截取，做轻量响度归一（不改变音色）；
4. 参考文本 = 该段 ASR 原文（必须与音频逐字对应；不做翻译）；
5. 找不到合格段 → 退而求其次用最长连续段；仍失败则配音任务报错并提示手动提供参考。

首版一个视频只用一个音色（不做说话人分离）。

## 五、TTS 任务分组（D2）

以 ASR segment 为边界，段内把相邻字幕行合并成 TTS 组：

- 相邻两条间隔 ≤ `merge_max_gap`；
- 合并后目标文本总宽不超过 TTS 单次安全长度（约 80–120 字）；
- 组起点/终点 = 首条 start / 末条 end；
- 组内仍保留原字幕行，方便后续调整和显示。

这样避免“就这样。”“一起做。”这种短句被单独读得一顿一顿，同时不会跨段破坏重同步锚点。

## 六、时间适配（D4，核心）

对每个 TTS 组（v4.3.17 实测算法）：

1. **裁掉首尾静音**
   - Ming 每段合成都带 ~0.16s 首静音 + ~0.30–0.40s 尾静音；v4.3.17 裁到只保留
     `dubbing.trim_lead`（默认 0.05s）与 `dubbing.trim_trail`（默认 0.08s），
     并做 8ms 淡入/淡出防爆音；
   - 这一步同时解决“开口晚于字幕”和“每组都多占时间”：实测 286 组累计裁掉 ~110s；
2. **以“下一句字幕起点”为 deadline**
   ```
   start    = max(group.start, prev_end)       # 不早于字幕，也不压上一句
   deadline = next_group.start（最后一组=视频时长）
   available = deadline - start
   ratio    = min(max_speedup, max(1.0, trimmed_duration / available))
   ```
   - 用 ffmpeg `atempo=ratio`（1.0–1.15），不强行放慢；
   - 关键是 deadline 用**下一句起点**而不是本句 window：一句慢了不会把误差传给之后所有句；
   - 不设固定组间缝（旧版每 `0.05s`，286 组累计 14.3s）；相邻组首尾相接。
3. **误差不累积**
   - 上一组晚到时，本组 `available` 变短，自动在 1.15× 内追回；
   - 极密集处若 1.15× 仍不够，允许当前组轻微越过下一句起点，但**只影响这一组**，
     后续组从原始字幕起点重新对齐；
4. **字幕时间**
   - 生成 `dub.srt` 时按实际排期映射组内字幕；原字幕/画面时间不动；
   - 若开启压制，用 `dub.srt` 而不是原 SRT。

实测（这条 15 分钟、286 组、密集讲解的视频）：

| 指标 | 旧实现 | v4.3.17 |
| --- | --- | --- |
| TTS 首尾静音 | 每组 ~0.5s（共 ~148s） | 只留 0.05/0.08s |
| 固定组间缝 | 0.05s × 286 ≈ 14.3s | 0 |
| 平均语速 | 1.09× | **1.06×** |
| 完全自然语速的组 | 0 | **133 / 286** |
| 最大滞后 | **9.6s**（max_drift 14.6s） | **1.4s** |

不改变视频画面速度，避免画面变速造成的明显异常。


## 七、混流（D5）

输入：最终视频（若压制字幕则用压制后的视频，否则原视频）、`dub.wav`。

先用 `ffprobe -select_streams a` 读出原视频的音轨（顺序、编码、语言、
handler_name、default 标记），再由 `dubbing.track_mode` 决定配音占据第几轨：

- `auto`（默认）：从第 2 轨起找空位——只有 1 条音轨时放第 2 轨；已有 N 条音轨时
  继续追加到第 N+1 轨，**不覆盖**原音轨；
- `replace`：替换第 `dubbing.replace_track` 轨（默认 2），丢弃该轨内容；
  指定轨不存在时退回追加，并在日志里说明；
- 原视频没有音轨时配音就是第 1 轨。

输出按“原音轨 1 → … → 配音 → 剩余原音轨”的顺序显式 `-map`，元数据和
default disposition 都落在真正的配音输出轨上（旧实现固定写 `a:1`，源视频有
2 条音轨时会把原第 2 轨误标成“中文配音”）：

```bash
ffmpeg -y -i final.mp4 -i dub.wav \
  -map 0:v:0? -map 0:a:0 -map 0:a:1 -map 1:a:0 \
  -c:v copy -c:a:0 copy -c:a:1 copy -c:a:2 aac -b:a:2 192k \
  -metadata:s:a:0 language=... -disposition:a:0 default \
  -metadata:s:a:1 language=... -disposition:a:1 0 \
  -metadata:s:a:2 title="中文配音" -metadata:s:a:2 handler_name="中文配音" \
  -metadata:s:a:2 language=zho -disposition:a:2 0 \
  output/<name>.mp4
```

- 原音直接 copy（不二次损失）；PCM/Vorbis/DTS 等 MP4 不兼容编码单轨转 AAC，
  整体失败时再退化为全部 AUDIO 转 AAC；
- 配音是可选轨，不设为默认；只有原音轨被整条替换掉（如替换第 1 轨）时才让配音
  成为默认轨；
- MP4 不保存 `title`，播放器里显示的轨名来自 `handler_name`，所以配音同时写
  `title` 和 `handler_name=中文配音`；
- 不再使用 `-shortest`：字幕/配音比画面短时不会把成片裁短；
- 配音轨通过 `-filter:a:<dub> apad=whole_dur=<视频时长>` 兜底补齐末尾静音，并启用 `-movflags +faststart` 将 `moov` 前置，保证末尾无解说段也能正常拖拽 seek；
- 纯音频输入：输出 `<name>.mp4`（只有音轨），不强行造视频；
- 不覆盖原视频文件（`overwrite_source=true` 时除外）。

## 八、与现有流程的接入点

- 新步骤放在字幕/时间轴完成之后、压制之前或之后：
  - 若 `output.burn_subtitles=true`：先压制（现有 step7），再给成片加副音轨；
  - 若关闭压制：给原视频加副音轨；
- `app/engine.build_steps()` 按 `dubbing.enabled` 追加：
  `音色参考 → 配音合成 → 时间适配 → 混流`；
- 产物分两层：
  - 工作区 `output/dubbing/`：`clip_*.wav`、`clips/*.wav`（TTS 缓存）、`dub.wav`、`dub.srt`、
    `dubbing.json`、`manifest.json`、`reference.wav`；
  - 成片：`output/<视频名>.mp4`（`overwrite_source=true` 时改为覆盖源视频）；
- 结果归档由 `app/engine.archive_results` 负责：
  - 成片进 `results/<视频名>/details/<视频名>.mp4`；
  - `dub.wav`、`dub.srt`、`dubbing.json`、`manifest.json`、`clips/*.wav` 进
    `results/<视频名>/details/dubbing/`（v4.3.19，重新配音复用/覆盖）；
  - 同一视频重跑时复用已有结果目录（含旧的 `<名>_时间戳`），先清空再写，不再新建 `_时间` 目录；
- GUI：设置页「生成配音（副音轨，保留原音）」开关 + 「配音设置…」窗口（音色、音轨位置）；
  进度按组显示；失败不影响已生成的字幕，只标记配音失败。

## 九、验收

1. 输出视频同时有原音 + 配音两轨，默认原音，可切换；
2. 配音文本来自译文，不重新翻译；
3. 配音能完整播完，不截断（首尾静音裁剪后仍保留 0.05/0.08s 余量）；
4. 每句在**下一句字幕起点**前说完；实测密集讲解最大滞后 ≤1.5s，且误差不跨句累积；
5. 关闭配音时，现有流程、文件、测试完全不变；
6. 单条 TTS 失败/模型缺失有明确错误，不静默产出无声轨；
7. 真实样本（日→中、英→中）试听：可懂、不结巴、语速变化平滑、不同步感可接受。

## 十、待实现/风险

- Ming 0.5b 的跨语言音色克隆需实测（日语参考 → 中文目标）；
- 独立 Python 环境依赖较重，安装器需给出检测/安装提示；
- 长段 TTS 合成慢，需要 worker 常驻 + 进度/取消；
- 多说话人暂不区分，只取一个参考音色；
- 轻微缩短译文需要额外 LLM 调用，首版可先只做时间/语速，保留开关。


## 十一、v4.3.0 实现现状

v4.3.1 追加：

- 配音设置独立窗口；音色来源 `dubbing.voice_mode=auto|preset`，现有音色包含
  32 个 Ming 内置音色（`studio/catalog.py`）、`data/voice_presets/voice_prompts.json`
  和 Studio 上传 `studio/data/uploads/index.json`；
- `dubbing.overwrite_source=true` 时直接覆盖原视频（无备份，UI 有警告）；
  默认 false，生成 `<name>.mp4`；
- 模型 API 设置独立窗口（Base URL / Key / 模型 / max_tokens / 并发）。


v4.3.12 追加：

- 音轨落位策略 `dubbing.track_mode=auto|replace`：
  - `auto`（默认）：从第 2 轨起找空位，已有 N 条音轨时追加到第 N+1 轨，绝不覆盖原音；
  - `replace`：替换 `dubbing.replace_track`（默认 2，可自定义）指定音轨，目标轨不存在时
    退回追加并记录日志；
- 修复源视频本来就带多条音轨时，原第 2 轨被误标成“中文配音”、真正的配音轨反而没有
  标签且被降为非默认的问题；现在逐轨 map 并分别写语言/handler_name/default；
- 原音轨能 copy 就 copy；PCM 等 MP4 不兼容编码单轨转 AAC，避免成片放不出声；
- 去掉 `-shortest`，配音比画面短时不再截短成片；
- 配音设置窗口新增“音轨位置 / 替换第几音轨”，实时提示风险。

已实现：

- `core/dubbing/ming_worker.py`：独立 Python 环境常驻 worker，加载 0.5b；
- `core/dubbing/ming.py`：subprocess JSON 行协议、绝对路径、关闭 worker；
- `core/dubbing/reference.py`：从 ASR segment 选 5–10s 参考，截 WAV + 原文；
- `core/dubbing/timeline.py`：短句分组、TTS、1.15× atempo、局部时间重排、
  `dub.srt`、`dub.wav`、`<name>.mp4` 副音轨混流；
- 设置页开关 + 配音设置窗口；成片 `output/<视频名>.mp4` 由 `archive_results` 归档到
  `results/<视频名>/details/<视频名>.mp4`；配音音轨与 TTS 片段另存
  `results/<视频名>/details/dubbing/`（v4.3.19）；
- 音色来源：自动截取、32 个 Ming 内置音色（`studio/catalog.py`）、
  `data/voice_presets/voice_prompts.json`、Studio 上传 `studio/data/uploads/index.json`；
- 内置音色与 Studio 参数对齐（IP 用 `use_zero_spk_emb=True`、不传 `language_id`；
  克隆 TTS 用 `use_spk_emb=True`），`max_length` 保持 24；
- 502 例测试通过（TTS 模型不进入 CI，2026-12-03）。

## 十二、v4.3.17 时间轴修复（实测）

问题（15 分钟密集讲解视频，286 组）：

- 旧调度 `cursor = end + 0.05`：286 组固定多出 14.3s；
- Ming 每段带 ~0.16s 首静音 + ~0.30–0.40s 尾静音：286 组合计 ~148s；
- 两者叠加后 `dub.wav` 一路被顶晚，最后一句滞后 9.6s（`max_drift` 14.6s），约三句。

修复：

- `_trim_edges`：按 RMS 找首尾语音，只留 `trim_lead=0.05` / `trim_trail=0.08`，8ms 淡入淡出；
- `_schedule_timing`：`start = max(字幕起点, 上一句结束)`，deadline 改为**下一句字幕起点**，
  `ratio = min(max_speedup, max(1, trimmed/available))`，取消固定组间缝；
- 合成与调度拆成两阶段：先全部 TTS+裁剪拿到真实时长，再统一排期、统一变速。

效果（同一批 clip 复算）：

| 指标 | 旧 | 新 |
| --- | --- | --- |
| 平均语速 | 1.09× | 1.06× |
| 自然语速组 | 0 | 133 / 286 |
| 最大滞后 | 9.6s | 1.4s |
| 片尾 | 900.7s（贴片尾） | 891.8s |

## 十三、响度归一化（v4.3.18）

> v4.3.32 起默认改为「标准化到 -16 LUFS、不参考原音轨」，并修掉短句被抬到
> +15dB 的问题；本节保留 v4.3.18 的原始设计，最新行为见第十八节。

问题（同一条视频实测）：

- 逐段 integrated loudness：**-29.5 ~ -22.3 LUFS**，σ≈1.1 dB，跨度 7.2 dB；
- 整条 `dub.wav` -26.7 LUFS，原音轨 **-20.9 LUFS**，切轨时整体音量差约 6 dB。

做法：

1. 每段裁完首尾静音后，用 ffmpeg `ebur128` 测 integrated LUFS；
2. `gain = CLIP_TARGET_LUFS(-23.0) - measured`，clamp ±15 dB；静音/测量失败则 0 dB；
3. 变速时把增益一起做进 filter chain：
   `atempo=ratio, volume=GdB, alimiter=level=false:limit=0.841:attack=5:release=50:latency=true`
   —— limiter 只削 true peak（≈-1.5 dBTP），`level=false` 禁止它自动抬电平；
4. 整轨 `dub.wav` 混完后再测一次，按原音轨 loudness（默认自动测量；可用
   `dubbing.loudness_target` 覆盖为固定 LUFS）补增益并限幅；
5. 配置开关 `dubbing.normalize_loudness`（默认 true），关闭后行为回到 v4.3.17。

效果（同一批 286 段）：

| 指标 | 修复前 | 修复后 |
| --- | --- | --- |
| 逐段 LUFS | -26.7 ± 1.07（-29.5 ~ -22.3） | **-23.0 ± 0.09** |
| 整轨 LUFS | -26.7 | **-20.9（与原音一致）** |
| true peak | -3.4 dBTP | **-1.0 dBTP（不削波）** |

> 短句（1–2s）的 integrated LUFS 测量会有少量门限误差，但实测归一到 ±0.1 dB，
> 听感上句间音量已一致。

## 十四、重新配音（v4.3.19）

入口：队列里右键已完成条目 →「重新配音…」（`app/redub_dialog.py` + `app/engine.run_dubbing_task`）。

数据来源（全自动，不需要选字幕）：

- 视频：`details/task.json` 的 `source`；源文件不在时可改选结果目录里的成片；
- 字幕：默认固定用 `details/trans.srt`（纯译文）；缺失时才回退
  `translation_results_for_subtitles.xlsx` → `trans_src.srt` → `src_trans.srt`；
- 只读字幕，不重新 ASR/翻译；用户手改 `trans.srt` 后重配即可改配音。

排版兼容（`load_subtitle_rows`）：

- `trans.srt`：所有正文行 = 译文；
- `trans_src.srt` / 归档顶层 `<视频名>.srt`：第一行译文、其余原文；
- `src_trans.srt`：第一行原文、其余译文；
- xlsx：直接用 `Source/Translation/start/end` 列。

结果目录与音轨：

- 重新配音复用该条目的**同一个 `results/<名>` 目录**；不做 `_redub_时间` 快照；
- 全流程重跑时 `archive_results` 也复用同名目录（含旧的 `_时间` 目录会优先复用），清空后重写；
- 配音产物收进 `details/dubbing/`：
  `dub.wav`、`dub.srt`、`dubbing.json`、`manifest.json`、`clips/*.wav`；
  重新配音覆盖同一目录；
- 新成片写 `details/<视频名>.mp4`，**直接替换旧文件**（不再保留 `.prev.mp4`）；
- `dubbing.overwrite_source=true`（直接写回原视频）时，结果目录**不保存任何成片**：
  `archive_results` 跳过 `*.mp4`，`_finalize_redub` 删除旧成片并写 `video_stored=false`；
  「打开成片」直接打开源视频，节省磁盘；
- 原视频是否直接写回只看 `dubbing.overwrite_source`（对话框只显示，不再让每次勾选）；
- 音轨追加/替换只看当前 `dubbing.track_mode` / `replace_track`。

增量 TTS（跳过没变的句子）：

- 缓存键 = 音色身份（模型 + ip/参考音频内容 + 参考文本）+ `_tts_text` 后的译文；
- 重配时 `run_dubbing(cache_dir=details/dubbing)` 读取 `manifest.json`：
  文本+音色相同的句子直接复制旧片段，不再调用 TTS；
- 只有改动过/新增的行才合成；`dubbing.json` 的 `tts_cache.hits` 记录复用数；
- 第一次从旧归档重配时没有缓存，仍会全量合成；之后仅合成差异行；
- 换音色/模型会让 `voice_key` 变化，整批缓存失效（安全优先）。

执行步骤：

1. `prepare_workspace(source)` 清空 `output/`，把 `trans.srt`（或回退字幕）写成
   `output/log/translation_results_for_subtitles.xlsx`；
2. `TaskRunner` 只跑一步 `dubbing.run_dubbing(cache_dir=...)`；
3. 成功后 `_finalize_redub` 更新结果目录（视频、`details/dubbing/`、`redub.json`、`redub.log`）；
4. 费用为 0（只有本地 TTS，没有 LLM 调用）；进度/停止复用 `TaskRunner`。

限制：

- 需要结果目录存在（未归档的条目右键项不可用）；
- 默认固定用 `trans.srt`；若它被删掉，才会按 xlsx/trans_src 回退；
- 若源视频本身在结果目录里，不允许覆盖它，只能输出新成片；
- `track_mode=auto` 会一直往末尾追加音轨；反复重配建议用 `replace` 指定固定轨。

当前限制：

- 只实现 Ming provider，多 provider 接口尚未落地；
- 没做说话人分离，一个视频一个音色；
- 没做“轻微缩短译文”的自动兜底；
- 极短/极长 TTS 偶发异常会重试一次，仍异常则任务失败并保留字幕；
- 自动截取音色仍可能因参考片段不干净而影响音质，优先使用内置/Studio 音色；
- 独立环境依赖需要安装（当前 `venv_tiny` 已补 inflect/x_transformers/diffusers）。

## 十五、子进程控制台窗口（v4.3.23）

`run_native.bat` 用 `pythonw.exe` 启动 GUI，进程本身**没有控制台**。Windows 上
每次 `subprocess` 启动 `ffmpeg` / `ffprobe` / 独立 Python worker 时，系统都会给
子进程新建一个黑色控制台窗口；配音阶段每段音频要跑多次 ffmpeg（裁静音、测
响度、变速、重采样、混流），于是会接连闪出大量窗口。

统一处理（`core/subprocess_utils.py`）：

- 自己的代码一律用 `run_hidden()` / `popen_hidden()`（Windows 下带
  `CREATE_NO_WINDOW` + `STARTUPINFO(SW_HIDE)`，其余平台原样透传）；
- 第三方库（`whisperx.audio.load_audio`、`pydub`）自己调 ffmpeg，改不到它们的
  代码，由 `app.main()` 入口的 `install_no_console_default()` 给
  `subprocess.Popen` 装进程级默认值兜底；
- 显式传了 `creationflags` 的调用保持原样（设置页「体检环境 / 修复」要刻意弹出
  控制台，故意用 `CREATE_NEW_CONSOLE`）；
- `step7` 的压制长任务把 stderr 接管道并用 `communicate()` 排空，避免无控制台
  时写管道死锁，同时把 ffmpeg 错误尾部带进失败信息。

新增 ffmpeg/ffprobe 调用时不要再直接写 `subprocess.run`。

## 十六、稳定性：外置盘掉线 / worker 崩溃（v4.3.28）

2026-12-07 的生产事故：6 个视频里 2 个失败，其中

- `6 Texturing the Face`：配音进行到第 198/397 组时 worker 原生崩溃
  （WER `AppCrash python.exe`，异常码 `0xC0000005`，故障模块 `ntdll.dll`，
  调用栈里是 `cublasLt64_11.dll` / `torch_cuda.dll`）；
- `Week 5 - 0 Baking & Texturing G3`：配音步骤 0.18 秒即失败，
  `RuntimeError: Ming 音色不存在：builtin:灵小川`。

两个现象同一个根因：Ming 的整个运行环境（venv 6GB + 模型 3GB + 音色目录）在
**M:（USB 移动 SSD，HP SSD E X920）**上，而系统电源计划开着
「USB 选择性暂停 = 启用」「20 分钟关闭硬盘」。机器无人值守约 20 分钟后 USB 盘被
挂起/掉线：已加载的 DLL 分页失败 → 进程 `0xC0000005` 崩溃；之后再读
`studio/catalog.py` 失败 → 内置音色列表为空 → 报「音色不存在」。系统日志里
M: 卷直到 08:07:48 才重新挂载（NTFS 事件 98），与 08:16 重新配音成功的时间吻合。

代码侧加固（系统电源设置也要关掉 USB 选择性暂停）：

1. **stderr 留痕**：worker 的 stderr 追加到 `output/dubbing/ming_worker.stderr.log`，
   崩溃信息带退出码（如 `3221225477（0xC0000005）`）和错误尾段；此前是
   `stderr=DEVNULL`，再读 `process.stderr`（永远是 None），任务日志只剩一句
   空白的「配音引擎退出：」。
2. **崩溃自动重启重试**：`MingProvider.synthesize_with_retry()` 只在 worker
   真的崩了（`_crashed`）时重启引擎并重试当前句子，默认 3 次
   （`dubbing.tts_retry_attempts`）；业务错误（JSON error）不重试。
3. **外置盘等待**：`_wait_for_runtime()` 与 `reference.wait_for_ming()` 在
   Python/目录缺失时最多等 `dubbing.drive_wait_seconds`（默认 120s），并把
   「磁盘可能已断开」写进错误信息。
4. **TTS 持久缓存**：`.cache/tts/<voice_key 前 32 位>/` 存 `manifest.json` +
   `clips/*.wav`，每 10 组增量原子落盘；`output/` 会被下一次任务清空，所以缓存
   必须放在外面。失败后重跑只补没合成的句子，重试成本从「整段重来」降到
   「补剩余几组」。旧的 `details/dubbing/manifest.json` 仍会被读取并迁移。
5. **清理不再留孤儿**：venv 里的 `python.exe` 实际是 `py.exe` 启动器，会再拉起
   真正的 python；关闭时用 `taskkill /T` 杀进程树，避免残留进程占显存。
6. **日志进 run.log**：`build_steps(log)` 把任务日志传给配音步骤，
   `results/<视频>/details/run.log` 记录音色、引擎启动、进度、崩溃/重试。

7. **卡死看门狗**：`_readline_with_timeout()` 给「加载模型」和「每句合成」都加了
   定时器（`dubbing.start_timeout_seconds` / `dubbing.tts_timeout_seconds`），
   超时就 `taskkill /T` 结束 worker，让合成走崩溃重试；没有它时，GPU 一旦挂死，
   `stdout.readline()` 会永久阻塞，整晚没有进度也没有错误。
8. **全部命中缓存不启动引擎**：`run_dubbing()` 先算 `need_tts`，整段都命中时跳过
   `provider.start()`（省一次模型加载；盘慢时也能把已合成过的任务直接收尾）。
9. **成功后提升目录名**：`_finalize_redub()` 结束时把 `results/<名>_failed/` 改回
   `results/<名>/`（被占用则保持原名），队列里的 `result_dir` 随之更新。

## 十七、暂停/停止语义（v4.3.30）

配音是最长的一步（40 分钟视频约 1–2 小时），必须能中途暂停。`run_dubbing()`
在下列位置调用 `eu.check_cancel()`：

| 位置 | 作用 |
| --- | --- |
| 启动 TTS 引擎前 | 暂停时连模型都不加载；停止时直接退出 |
| **逐句合成循环开头** | 暂停：等当前这句合成完，然后在下一句前阻塞；停止：抛 `StopTask` |
| 变速/对齐循环开头 | 配音对齐阶段也能暂停（每段检查一次） |
| 拼接整轨前 | 片段全部就绪，暂停/停止不会白等 |
| 写回视频前 | 最后一道闸，暂停后不会改动源文件 |

语义：

- **暂停**：当前句子合成完 → 下一句开头阻塞。界面进度冻结，GPU 空闲，worker
  保持加载（恢复不用重新加载模型）。点「继续」从下一句接着合成。
- **停止**：同样在当前句之后退出；`finally` 会把已完成的片段写进 `.cache/tts`
  并关闭引擎，任务标记「已停止」。重新排队时 ASR 走转录缓存、翻译重跑，
  **配音直接复用已合成片段**，只补没做过的句子，不会从头重配。
- 暂停期间 `TaskRunner` 仍是 active，队列不会开始下一项；整批暂停另有逐项闸门。

修复前的行为（v4.3.29 及更早）：合成循环没有检查点，点暂停只改界面状态，
TTS 会一路合成到整段结束；点停止则引擎线程继续跑，最后还可能被覆盖成「完成」。

> 注意：暂停时 TTS worker 进程仍驻留显存（保持模型加载，恢复更快）；长时间
> 暂停且要用显卡做别的事时，请用「停止」而不是「暂停」。

## 十八、标准响度与短句（v4.3.32）

问题：单字/双字配音（裁完静音常不足 0.4s）明显比长句响，整条音轨里最突兀。

根因（实测）：

- ffmpeg `ebur128` 的 integrated loudness 需要 ≥400ms 的 gated block；
  短于 400ms 的输入**不报错**，而是直接输出绝对门限 **-70 LUFS**
  （0.38s → -70.0，0.40s → -27.8，同一段 0.5 振幅正弦）；
- v4.3.18 的 `gain = CLIP_TARGET_LUFS(-23) - measured` 于是变成
  `-23 - (-70) = +47dB`，被 `_loudness_gain(max_gain=15)` clamp 成 **+15dB**；
- 限幅器只削 true peak，救不回被整体抬高的语音，短句因此成了全场最响。

修复：

1. 新增 `_measure_clip_loudness()`：不足 0.5s 的片段先循环拼到 2s 再测
   integrated loudness。循环不改变同一段语音的电平，只是凑够 gated block；
   实测 0.2s 片段循环后与 2s 长音测得同一值（-27.8 LUFS）。
2. `-70 LUFS` 及更低视为“没测到”（静音/仍过短），增益记 0，不再 +15dB。
3. 响度策略改为配置项 `dubbing.loudness_mode`：
   - `standard`（默认）：逐句与整轨都归一到 `dubbing.loudness_target`
     （默认 **-16 LUFS**，范围 -30~-14），**不再读取原音轨**；
   - `source`：旧行为（整轨对齐原音轨响度；此模式下 `loudness_target` 不生效）；
   - `off`：完全不处理。
4. 逐句目标从固定的 -23 LUFS 改成同一目标响度：整轨补增益趋近 0，
   避免“先压到 -23、整轨再抬 +N dB”两次动电平。
5. 旧配置只有 `dubbing.normalize_loudness` 时映射为 `true`→`standard`、
   `false`→`off`，升级后无需改配置。
6. 设置页「配音设置」新增「响度」「目标响度」；`dubbing.json` 的 `loudness`
   记录 `mode` / `clip_target` / `track_target` / `track_measured`。

为什么 -16 LUFS：多数手机/电脑/电视用默认音量时，-16 LUFS 的语音清晰可懂；
-14（更响，接近流媒体）到 -20（更轻，接近纪录片）都在可选范围内。整轨仍是
单声道 44.1kHz、true peak ≤-1.5 dBTP。

## 十九、配音轨尾部静音补齐与 MP4 拖拽修复（v4.3.38）

- **现象**：视频末尾存在无解说静音段时，切换至中文配音轨后点击/拖拽该时间点之后的进度条，播放器卡顿并跳回 `00:00` 重播；原音轨正常。
- **根因**：`_assemble()` 仅按最后一条配音结束时间 + 0.2s 分配 WAV 缓冲区，混流也未对配音轨补静音，导致 MP4 中配音流时长短于视频流；seek 越过配音流 EOF 后播放器回退重播。
- **修复**：
  1. `_assemble(..., min_duration=...)` 在末尾补齐数字静音至 `max(last_end + 0.2, min_duration)`（不影响 `ebur128` 响度测量，不截断超出视频时长的语音）。
  2. `_mux_command()` / `_mux()` 为配音轨追加 `apad=whole_dur=<duration>`（直接调用 `_mux` 时自动探测源视频时长兜底）并启用 `-movflags +faststart`。
  3. `run_dubbing()` 取输入视频与成片视频的较大时长传给 `_assemble` 和 `_mux`。

## 二十、本地 GPU 加速、自适应多并发与跨视频热池（v4.3.40）

针对单本地 worker 利用率受 Python/PyTorch 调度瓶颈限制的问题，v4.3.40 从「单实例图捕获加速」与「多实例自适应并发」两个维度优化：

1. **单 worker CUDA Graph + TF32 加速（`core/dubbing/ming_worker.py` / `ming.py`）**：
   - 启动时启用 TF32 与 `torch.set_float32_matmul_precision("high")`，将 `loguru` 级别收紧为 `WARNING`；Windows 下跳过不兼容的 `PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True`，并按 `worker_id` 分文件输出 `stderr` 日志。
   - 对 `Ming-3.0-tts-0.5b` 的 CFM DiT 采样与 Aggregator 投影启用懒捕获 `torch.cuda.CUDAGraph`：在捕获记录 `entry` 中持久持有迭代时间张量 `t_buf`（避免跨调用 GC 悬垂）、对输出执行 `.clone()` 隔离并在首次回放时校验有限性与最大误差（`max_diff <= 5e-2`），不通过则自动关闭 CUDA Graph 并无感回退到 Eager 模式。
2. **多并发择优、动态扩缩容与实测显存记忆（`core/dubbing/local_pool.py` / `timeline.py`）**：
   - 新增 `probe_gpu_metrics()`（基于 `nvidia-smi`）与 `compute_vram_reserve_mb()`（8–12 GB 预留 1.5 GB，20 GB+ 上限 2.0 GB），`estimate_worker_vram_mb()` 按权重体积给出合理先验（0.5B 约 `3.6 GB`），`recommend_local_workers()` 结合空闲显存、系统内存、GPU 温度与待合成句数决定初始并发（自动上限 6）。
   - `LocalAutoscaler` 在合成期间按滞后与冷却窗口动态扩容/缩容，默认关闭句尾缩容（`allow_tail_drain=False`），遇到 CUDA OOM 时降低有效上限并将任务重派给其余算力。
3. **跨视频热池与 ASR 显存协调（`LocalRuntimePool` / `core/step2_asr.py` / `app/main.py`）**：
   - `LocalRuntimePool` 在批量队列期间跨视频复用已加载模型与 CUDA Graph 的本地 worker，并通过 `record_measured_vram()` / `get_measured_vram()` 在会话内记住实测单实例显存占用；即使下一视频在 ASR 缓存未命中前调用 `ensure_vram_headroom(needed_mb=6500)` 让出了 1 个 worker，再次进入配音时也能按实测显存与统一预留立即补齐并发。
   - 队列全部完成后触发 `mark_idle()`，按空闲超时自动释放显存；窗口关闭时 `release_all()` 兜底清理。
4. **相关配置键**：`dubbing.local_workers`（`auto` 或 `1..6`）、`dubbing.local_dynamic_scale`（默认 `true`）、`dubbing.cuda_graph`（默认 `true`）、`dubbing.local_idle_release_minutes`（默认 `3`）。

## 二十一、主进程显存自动回收与极低显存预留模式（v4.3.43）

针对 ASR 完成后主进程残留 PyTorch/cuBLAS 显存导致后续本地 TTS 少开 worker，以及独占 GPU 场景下默认 1.5–2.0 GB 显存预留偏保守的问题，v4.3.43 补充以下机制：

1. **主进程显存自动检测与回收（`core/vram_utils.py` / `local_pool.py` / `timeline.py`）**：
   - `core/vram_utils.py` 提供 `reclaim_torch_cuda_vram()` 与 `detect_and_reclaim_main_process_vram()`（惰性检查 `sys.modules.get("torch")`，避免 GUI 启动提前导入 PyTorch），在主进程无活动模型时释放遗留 Qwen 缓存并清理 cuBLAS workspace 与 CUDA allocator segment；若回收后仍保留 `>= 512 MB` 则打印检测告警。
   - `LocalRuntimePool.ensure_vram_headroom()` 在卸载空闲配音 worker 前先调用 `detect_and_reclaim_main_process_vram()` 回收主进程显存；`timeline.py` 在 `run_dubbing()` 进入配音前、`run_local_scaler()` 启动前以及动态扩缩容探测到空闲显存不足时自动执行检测回收并刷新快照。
2. **极低显存预留模式（`dubbing.low_vram_reserve`，默认 `false`）**：
   - 配置入口位于「配音（TTS）→ 基础与运行环境 → 本地并发」下的「极低显存预留」复选框（`app/dubbing_settings.py`）与 `config.example.yaml`。
   - 开启后，`compute_vram_reserve_mb(..., low_reserve=True)` 将预留由默认的 `1.5–2.0 GB` 降至 `256 MB`（约 `0.25 GB`）；`LocalAutoscaler(low_vram_reserve=True)` 将持续降容门槛从 `1536 MB` 降至 `256 MB`、紧急降容门槛从 `1024 MB` 降至 `128 MB`（防止刚扩容出的 worker 立刻被降容回收，若仍触发 OOM 则由既有 OOM 降上限重派兜底）；同步放宽 Qwen ASR 批处理预留（`384 MB`）与 `step2_asr` 转录前 `ensure_vram_headroom` 门槛。

## 二十二、CUDA 致命错误隔离、GPU 突发让出与空闲自动恢复（v4.3.46）

- **事故根因**：后台高显存/算力抢占导致个别 worker 触发粘性 `CUDA error: an illegal memory access was encountered` 后，旧逻辑仅将该错误当成普通 `TTSError` 返回 JSON 错误，子进程未退出且仍被 `LocalRuntimePool.checkin()` 归还热池，进而污染后续所有视频。
- **四层防护**：
  1. **worker 自退（`ming_worker.py`）**：识别不可恢复 CUDA 上下文异常后删除半成品 WAV、回报 `fatal_cuda: true` 并立即退出子进程释放显存；OOM 时清理 CUDA 缓存。
  2. **毒化强杀（`ming.py`）**：`MingProvider` 新增 `_poisoned`、`is_healthy()` 与 `defer_cuda_error_recovery`，致命 CUDA 错误立即强杀进程并由调度器统筹恢复。
  3. **热池健康守卫（`local_pool.py`）**：`LocalRuntimePool` 统一通过 `_is_provider_healthy()` 校验 `checkin` / `checkout` / `warm_count` / `mark_idle`，毒化或崩溃实例绝不入池/出池。
  4. **无损重派与突发让出恢复（`scheduler.py` / `timeline.py` / `LocalAutoscaler`）**：GPU 故障通过 `requeue_on_infra_error()` 无损重派（不扣减 `attempts`）；突发低显存按缺口多实例缩容甚至退至 0 本地 worker 待机（混合模式下由 Colab 继续），待 `nvidia-smi` 空闲恢复后自动重建并回升并发；显存充裕下连续致命异常时临时降级关闭 CUDA Graph（仅内存级生效、作用域限当前视频且不回流热池，下一视频或重启自动恢复 `config.yaml` 原设置）。
