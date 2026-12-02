---
title: 配音（Ming-3.0-tts）设计方案
layer: 05-guides
status: implemented-experimental
last_verified: 2026-12-02
---

# 配音（Ming-3.0-tts）设计方案

> 状态：**实验实现**（默认关）。目标：在现有字幕流程后增加可选配音，作为**副音轨**写入
> 视频，保留原音轨；不在本阶段替换原音。

## 一、目标与已确认决策

- 当前 TTS：`M:\Ming-3.0-tts`，模型用 **0.5b**（RTX 3080 20GB）；
- 配音文本 = 译文，不重新翻译；
- 时间不够时：先微调语速（最多约 15%），再在同一 ASR 段内局部挪字幕，
  到段边界重新对齐，控制累计偏移；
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

对每个 TTS 组：

```
window = group.end - group.start
raw = tts_duration
```

1. **先语速微调**
   - 若 `raw > window`：`ratio = min(max_speedup, raw / window)`，
     用 ffmpeg `atempo=ratio`（1.0–1.15），重新计时；
   - 若 `raw < window`：不强行放慢，尾部补静音到 window（避免拖沓）。
2. **仍放不下：局部延长**
   - 允许 group.end 延伸到下一条开始前的空隙；
   - 若仍不够，在**同一个 ASR 段**内把后续组整体后移；
   - 移动量不超过段内剩余空间，且不超过 `max_shift_seconds`（建议 1.5s/组）。
3. **段边界重同步**
   - 每个 ASR 段结束时，下一段从原始 start（或 `max(original_start, 当前结束+gap)`）
     重新开始；
   - 偏移不跨段累积；这是控制音画不同步的关键。
4. **仍放不下**
   - 允许一次“轻微缩短译文”：只删语气词/重复词，不改信息；记录修改前后；
   - 再不行则保留轻微重叠/延长，记录警告，不静默截断语音。
5. **字幕时间**
   - 组内字幕按原相对比例映射到调整后的组窗口；
   - 生成 `dub.srt`（译文/原文均按新时间）；
   - 若开启压制，用 `dub.srt` 而不是原 SRT。

不改变视频画面速度，避免画面变速造成的明显异常。

## 七、混流（D5）

输入：最终视频（若压制字幕则用压制后的视频，否则原视频）、`dub.wav`。

```bash
ffmpeg -y -i final.mp4 -i dub.wav \
  -map 0:v -map 0:a? -map 1:a \
  -c:v copy -c:a:0 copy -c:a:1 aac -b:a:1 192k \
  -metadata:s:a:0 title="原音" \
  -metadata:s:a:1 title="中文配音" -metadata:s:a:1 language=zho \
  -disposition:a:0 default -disposition:a:1 0 \
  output/<name>.mp4
```

- 原音轨保留；配音是**可选副音轨**，不设为默认；
- 原音编码不兼容 MP4 时，原音也转 AAC，仍保留两条；
- 纯音频输入：输出 `<name>.m4a`（原音 + 配音两轨），不强行造视频；
- 不覆盖原视频文件。

## 八、与现有流程的接入点

- 新步骤放在字幕/时间轴完成之后、压制之前或之后：
  - 若 `output.burn_subtitles=true`：先压制（现有 step7），再给成片加副音轨；
  - 若关闭压制：给原视频加副音轨；
- `app/engine.build_steps()` 按 `dubbing.enabled` 追加：
  `音色参考 → 配音合成 → 时间适配 → 混流`；
- 任务结果增加 `dub_video` 字段；结果目录顶层保留 `<name>.srt`，
  `details/` 增加 `dub.srt`、`dub.wav`、`reference.wav`、`dubbing.json`；
- GUI：设置页“生成配音（副音轨，保留原音）”开关；进度按组显示；
  失败不影响已生成的字幕，只标记配音失败。

## 九、验收

1. 输出视频同时有原音 + 配音两轨，默认原音，可切换；
2. 配音文本来自译文，不重新翻译；
3. 配音能完整播完，不截断；
4. 同一 ASR 段内偏移受控，段边界回到原始时间；
5. 关闭配音时，现有流程、文件、测试完全不变；
6. 单条 TTS 失败/模型缺失有明确错误，不静默产出无声轨；
7. 真实样本（日→中、英→中）试听：可懂、不结巴、不同步感可接受。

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


已实现：

- `core/dubbing/ming_worker.py`：独立 Python 环境常驻 worker，加载 0.5b；
- `core/dubbing/ming.py`：subprocess JSON 行协议、绝对路径、关闭 worker；
- `core/dubbing/reference.py`：从 ASR segment 选 5–10s 参考，截 WAV + 原文；
- `core/dubbing/timeline.py`：短句分组、TTS、1.15× atempo、局部时间重排、
  `dub.srt`、`dub.wav`、`<name>.mp4` 副音轨混流；
- 设置页开关、结果目录顶层 `<视频名>.mp4`、details 中配音产物；
- 音色来源：自动截取、32 个 Ming 内置音色（`studio/catalog.py`）、
  `data/voice_presets/voice_prompts.json`、Studio 上传 `studio/data/uploads/index.json`；
- 内置音色与 Studio 参数对齐（IP 用 `use_zero_spk_emb=True`、不传 `language_id`；
  克隆 TTS 用 `use_spk_emb=True`），`max_length` 保持 24；
- 464 例测试通过（TTS 模型不进入 CI）。

当前限制：

- 只实现 Ming provider，多 provider 接口尚未落地；
- 没做说话人分离，一个视频一个音色；
- 没做“轻微缩短译文”的自动兜底；
- 极短/极长 TTS 偶发异常会重试一次，仍异常则任务失败并保留字幕；
- 自动截取音色仍可能因参考片段不干净而影响音质，优先使用内置/Studio 音色；
- 独立环境依赖需要安装（当前 `venv_tiny` 已补 inflect/x_transformers/diffusers）。
