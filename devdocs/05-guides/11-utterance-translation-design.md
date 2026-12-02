---
title: 整段（开口到闭口）翻译模式设计方案
layer: 05-guides
status: implemented-experimental
last_verified: 2026-12-02
---

# 整段（开口到闭口）翻译模式设计方案

> 状态：**实验实现**（默认关）。实现见 `core/utterance_mode.py`，开关 `translation.utterance_mode`；待真实长视频验收后再考虑默认。
>
> 目标：不再先把 ASR 原文切成句子再逐句翻译，而是把“一次开口到闭口”的
> utterance 作为翻译单元整体翻译，再按译文切字幕、按译文长度分配时间。

## 一、要解决的问题

当前链路：

```
ASR 词级时间戳
 → step3 先按原文切句（可能切在「可能 | 性」这类词中间）
 → step4 按 600 字符/10 行分块逐句翻译
 → step5 按源/译宽度再切字幕
 → step6 用原文句子去词级时间戳里精确匹配
```

问题：

1. 翻译发生在原文切句之后。原文切在词中，两个残句分别送模型，模型各自补全，
   会出现“我大概会用这个黑色”+“也有这个可能”这类语义重复；
2. step6 依赖原文逐字匹配；切点稍有偏差就全部走兜底，甚至时间戳全 0；
3. 字幕切分仍受原文宽度牵制，译文被切碎，需要连看两句才懂。

新方案把翻译单元提升到 utterance，原文只做长度近似映射，时间在整段内按译文分配，
从根源上避免“半句各自翻译”。

## 二、范围与非目标

### 范围

- 新增可选模式 `translation.utterance_mode`，默认 **false**；
- 仅对本地 ASR（Qwen / Whisper）的词级时间戳生效；
- 先支持“翻译模式”（`transcription_only=false`）；仅转录模式不需要翻译，保持原逻辑；
- 首版优先日/韩→中文，其他语言走同一算法但需样本验收。

### 非目标

- 不做说话人分离（diarization）；
- 不改 ASR 本身；
- 不保证逐词时间精确，只保证整段起止与单调、可读；
- 不在首版做整片一次性翻译（受输出上限与延迟限制）。

## 三、总体流程

```
ASR cleaned_chunks（词 + start/end）
        │
        ▼
[U1] utterance 分组（ASR segment/VAD 边界）
        │  output/log/utterances.json
        ▼
[U2] 整段翻译（一个 utterance 一次，纯译文输出）
        │  output/log/utterance_translations.json
        ▼
[U3] 译文切行（语义/句末标点/逗号/宽度）
        │
        ▼
[U4] 原文比例映射 + 时间分配/词边界吸附
        │  output/log/translation_results_for_subtitles.xlsx
        ▼
[U5] SRT 渲染（带预计算时间，不走 step6 精确匹配）
        │  output/src.srt / trans.srt / src_trans.srt / trans_src.srt
        ▼
[step5.2] 可选润色（对已切好的字幕行，时间不变）
```

新的 U1–U5 放在 `core/utterance_*` 模块中，由 `app/engine.py` 根据开关选择；
现有 step3/4/5/6 路径完全保留，作为默认与回退。

## 四、utterance 分组（U1）

输入：ASR 结果里的 **segment**（带 text/start/end/word 范围），而不是仅用词表自己猜停顿。

原则：

1. **以 ASR 自己的 VAD/segment 边界为准**：Qwen/Whisper 怎么切段就用什么，不再额外设
   0.6s 静音阈值；
2. **一个 ASR segment = 一个 utterance**；不限制单段时长/字数，让说话人把话说完；
3. 段内停顿保留在 utterance 内，`start=first_word.start`、`end=last_word.end`；
4. 不在正常路径上按 15s/240 字硬切；只有 ASR segment 大到超过模型安全上下文/输出
   （例如 >2000 字）时，才在该段内部最大停顿或词边界处强制拆一次，标记 `forced_split`；
5. 若 ASR 结果没有 segment 信息（老缓存/异常），才退回按词间停顿分组，并在日志告警；
6. step2 需要把 ASR segment 边界写入新产物 `output/log/asr_segments.json`（或
   在 `cleaned_chunks.xlsx` 增加 `segment_id` 列），供 U1 使用。

产物：

```json
{
  "utterances": [
    {"id": 0, "start": 12.34, "end": 27.89,
     "text": "完整原文（含段内停顿）", "segment_id": 3,
     "word_start": 120, "word_end": 168, "forced_split": false}
  ]
}
```

## 五、整段翻译（U2）

- 每个 utterance 一次请求，输入为**完整原文**，不再按句切；
- 输出纯译文文本（不是逐行 JSON），显著降低输出 token；
- 提示词要求意译而非逐词、短句自足，避免直译日式插入语；
- 上下文：复用 step4.1 的 `terminology.json`（topic + terms）写入提示词；目标语言必带；不传整片；
- 并发：按 `api.max_workers` 并行，但保持结果按 `id` 排序；
- 超长 utterance：仅当 ASR segment 超过 `utterance_safety_chars` 时 forced split；正常段落不设固定上限，
  但不切在词中（按词边界）；
- 失败重试：沿用 `ask_gpt` 的 3 次重试；仍失败则该 utterance 走**逐句回退**
  （用现有 step3/4 对该段原文切句翻译），并记录 `fallback=true`；
- 产物 `utterance_translations.json`：`id/source/translation/start/end/fallback`。

### 术语与润色

- U1 会把 utterance 文本写入 `sentence_splitbymeaning.txt`，随后执行现有 step4.1 术语提取；
- U2 把所有术语以 `src => tgt` 形式写入翻译提示；
- 可选 step5.2 润色：只替换 `Translation`，保留 `start/end`；行数不一致时保留未润色版本。

### 输出 schema

```json
{
  "translation": "整段译文（可含标点，不含逐行编号）"
}
```

不使用 `origin/direct/reflection/free` 的大 JSON；润色是独立可选步骤，
避免单次输出膨胀到 8192 token 上限。

## 六、译文切行（U3）

优先级从高到低：

1. **语义切分（必须）**：对“多句或超宽”的整段译文调用一次 LLM，要求只按语义切成
   若干完整行，不许改写/增删；输出 JSON 行数组；
2. **句末标点**：`。！？!?`（含右引号/右括号归属上一句）；
3. **逗号/分号/顿号/冒号**：`，,、；;：:`；
4. **目标宽度**：`core/subtitle_limits.resolve_limits()` 的译文上限；
5. 都切不开时按字符硬切，记录 `hard_split` 计数。

语义切分的约束：

- 输入：整段译文 + 目标宽度；输出：`{"lines": ["第一行", "第二行", ...]}`；
- 校验：`"".join(lines)` 与原文译文在去空白/标点后必须一致；任一行不得为空；
- 每行尽量 ≤ 目标宽度；若模型给出超宽行，进入第 2–4 级本地切分；
- 单行短于约 6 显示宽（3–4 个汉字）视为碎片，合并到相邻行或重试；
- 失败/超时 → 回退第 2–4 级本地切分，不阻塞整条视频；
- 只有“单句且 ≤ 目标宽度”的译文可以跳过语义切分，直接一行。

不按原文宽度反向压缩译文；原文只做后续映射。

## 七、原文映射（U4a）

目标：给每条译文行一个近似的原文区间，供时间分配与显示。

1. 计算每行译文显示宽度 `w_i`，累计比例
   `ratio_i = sum(w_1..w_i) / sum(w)`；
2. 原文按字符位置比例切：
   `cut_i = round(len(source_text) * ratio_i)`；
3. 把 `cut_i` 吸附到最近的**原文词边界**（由 `cleaned_chunks` 的 word index 提供），
   避免明显切在词中；
4. 每行原文 = 对应词区间拼接；允许与译文语义不完全对应；
5. 若吸附后区间为空/重叠/越界，退回纯比例切分并记录告警。

说明：这就是“原文可以稍微不准确”的具体实现；不再要求逐字匹配。

## 八、时间分配与微调（U4b）

基准（及格线）：

- utterance 总时长 `T = end - start`（含段内停顿）；
- 第 i 行基础时长 `d_i = T * w_i / sum(w)`；
- 起点/终点按累计 `d_i` 递推，保证单调、不重叠、总长不变。

长停顿归属：

- 段内明显停顿**不切分 utterance**：大概率是话没说完，仍整体翻译；
- 时间分配时，停顿归**后一行**（继续说话的那一行）：
  该行起点提前到停顿开始，终点仍在它最后一个词；
- 若停顿落在最后一行之后（后面没有内容），归前一行；
- 少数“语气词/改口/不说了”的停顿，交给语义切行判断；即使切成两行，停顿仍归后一行，
  总时长不丢。

词级微调：

1. 每个行边界找最近的原文词边界时间（词 start/end，限制在 utterance 内）；
2. 边界向词边界移动，但保持单调，前后至少留 10ms；
3. 首行 start=utterance.start，末行 end=utterance.end；
4. 无词级时间戳时只用比例分配，仍可产出及格时间轴。

验收：所有 cue 的 `start/end` 单调、不重叠、总覆盖 utterance；
不要求每条与原文逐词对齐。

### U4c 极短字幕合并

- 切行/映射后，时长 < `subtitle.short_cue_min_duration`（默认 0.8s）的 cue，
  优先并入后一条，其次前一条；
- 要求间隔 ≤ `subtitle.merge_max_gap`（默认 0.35s），且合并后译文不超宽；
- 时间取并集；避免 0.2–0.3 秒的“就这样”一闪而过。

## 九、SRT 与兼容（U5）

- U4 输出 `translation_results_for_subtitles.xlsx`，列：
  `Source / Translation / start / end / duration / utterance_id / hard_split / fallback`；
- 新增 `render_srt_from_rows()`（或给 step6 增加 `precomputed_times=true` 参数），
  直接用已计算时间写 4 种 SRT；**不走** `get_sentence_timestamps` 的精确匹配；
- `output/log/translation_results.xlsx` 仍写出，便于现有面板/调试；
- step5.2 润色可选：只改 `Translation` 文本，不改时间与行数；润色失败保持原译文；
- step7 压制、结果归档（`results/<名>/details`、视频同名双语字幕）不变。

## 十、开关与回退

```yaml
translation:
  utterance_mode: false        # 首版默认关，验收后再考虑默认
  utterance_semantic_split: true   # U3 的 LLM 语义切行
  # 仅模型安全阈值，不是正常分段规则；超过才 forced split
  utterance_safety_chars: 2000
```

回退策略：

1. 单个 utterance 翻译失败 → 该 utterance 用现有逐句链路翻译，标记 fallback；
2. 语义切行失败 → 该 utterance 回退句末标点 → 逗号 → 宽度；
3. 整个新链路异常 → 任务失败并归档 `run.log`，不静默产出错位字幕；
4. 开关关闭 → 完全走现有 step3/4/5/6，行为不变。

## 十一、性能与 token

- 每个 utterance 一次请求，比“每句一次”请求数少；但单次输出更长；
- 纯译文输出（无逐行 JSON）显著小于当前 expressiveness JSON；
- 6 分钟视频译文约 1–2K 输出 token，8192 上限足够；
- 上下文窗口（如 128K/384K）是输入+输出总量，不等于单次 `max_tokens`；
  正常段落不设固定 15s/240 字上限；只有超过 `utterance_safety_chars` 的安全阈值才 forced split；
- 并发按 `api.max_workers`，结果按 id 排序；停止/暂停仍用 `eu.check_cancel`。

## 十二、测试与验收

### 单元测试

- utterance 分组：ASR segment 边界、forced_split、无 segment 回退、短段/异常时间；
- 译文切行：句末标点优先、逗号次之、宽度、单句超宽；
- 原文映射：比例、词边界吸附、空区间/重叠回退；
- 时间分配：总长不变、单调、不重叠、长停顿、无词时间；
- 翻译回退：单 utterance 失败走逐句，任务仍成功。

### 集成测试

- 假 LLM/固定翻译的端到端：U1→U5 产出 SRT，时间轴单调；
- 现有 457 例回归全绿；
- 真实样本（日文 6 分钟 + 韩文 100 秒）对比：
  - 译文完整句比例；
  - 时间轴单调/覆盖率；
  - 费用、耗时；
  - 与当前模式的主观抽查。

### 验收线

1. 不再出现“原文词中被切开导致上下句语义重复”；
2. 所有 cue 时间单调、无重叠，首尾落在 utterance 内；
3. 目标行 95% 以上不超过目标宽度（允许宽容量）；
4. 同一视频的翻译费用不高于现模式 1.5 倍，耗时不超过 2 倍；
5. 开关关闭时现有测试与行为不变。

## 十三、已确认与剩余决策

已确认：

- 以 ASR 自己的 VAD/segment 为 utterance 边界，不额外设静音阈值；
- 正常路径不限制单段时长/字数，让说话人说完；
- 段内长停顿不切段，归后一行；
- 必须做语义切分。

实现时自行确定、记录在实现日志：

- 语义切分的 batch/并发与 max_tokens；
- forced_split 的安全阈值（默认 2000 字，可按上下文调整）；
- 原文行允许的最大显示宽度（用于断言，不反向压缩译文）。


## 十四、v4.2.0 实现现状

已实现：

- U1：读 `asr_segments.json`，一个 ASR segment 一个 utterance；无 segment 时按停顿兜底；
- U2：整段纯文本翻译，提示词要求意译/短句；复用 step4.1 术语；
- U3：LLM 语义切行 + 标点/宽度回退；合并不超宽的悬空逗号行；
- U4：译文宽度比例映射原文 + 时间分配 + 词边界吸附；源文切点卡住时退回字符比例，绝不整段复制；
- U4c：极短字幕合并；
- U5：直接写 4 种 SRT；可选 step5.2 润色（保留时间）；
- 设置页开关；默认关闭。

尚未实现（后续）：

- `utterance_safety_chars` 的 forced_split（当前 ASR segment 原样使用）；
- 单 utterance 翻译失败自动回退旧逐句链路（当前会让任务失败）；
- 说话人分离；
- 逐词精确对齐。
