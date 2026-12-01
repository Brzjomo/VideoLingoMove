---
title: 整段（开口到闭口）翻译模式设计方案
layer: 05-guides
status: draft
last_verified: 2026-12-02
---

# 整段（开口到闭口）翻译模式设计方案

> 状态：**设计稿，未实现**。本文件只描述方案与验收标准；实现前需确认此稿。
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
[U1] utterance 分组（静音间隔 + 最大时长/字符）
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

输入：`output/log/cleaned_chunks.xlsx`（列 `text/start/end`，单词级）。

规则：

1. 相邻词 `gap = next.start - prev.end`；
2. `gap >= translation.utterance_gap`（默认 0.6s）→ 切断；
3. 单段达到上限也切断：
   - `utterance_max_seconds` 默认 15s；
   - `utterance_max_chars` 默认 240（按源文显示宽或字符数，取先到者）；
4. 过短段（< `utterance_min_seconds`，默认 0.8s）优先并入前一段（若合并后不超上限）；
5. 段内停顿**不剔除**，整段 `start=first.start`、`end=last.end`，停顿计入时长；
6. 没有任何词/时间戳异常时，退化为按 ASR 段落或固定窗口分组，并记录告警。

产物 `utterances.json`：

```json
{
  "utterances": [
    {
      "id": 0,
      "start": 12.34,
      "end": 27.89,
      "text": "完整原文，含段内停顿处的空格/标点原样",
      "word_start": 120,
      "word_end": 168
    }
  ]
}
```

## 五、整段翻译（U2）

- 每个 utterance 一次请求，输入为**完整原文**，不再按句切；
- 输出纯译文文本（不是逐行 JSON），显著降低输出 token；
- 上下文：可选上一段译文摘要、术语表、目标语言；不传整片；
- 并发：按 `api.max_workers` 并行，但保持结果按 `id` 排序；
- 超长 utterance：由 U1 的 15s/240 字上限控制；仍超模型限制时按上限再切，
  但不切在词中（按词边界）；
- 失败重试：沿用 `ask_gpt` 的 3 次重试；仍失败则该 utterance 走**逐句回退**
  （用现有 step3/4 对该段原文切句翻译），并记录 `fallback=true`；
- 产物 `utterance_translations.json`：`id/source/translation/start/end/fallback`。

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

1. **语义完整**：首版不额外调用 LLM；若后续开启 `utterance.semantic_split`，
   只对超过目标宽度 1.5 倍的句子调用一次轻量切分；
2. **句末标点**：`。！？!?`（含右引号/右括号归属上一句）；
3. **逗号/分号/顿号/冒号**：`，,、；;：:`；
4. **目标宽度**：`core/subtitle_limits.resolve_limits()` 的译文上限；
5. 以上都切不开时按字符硬切，但记录 `hard_split` 计数。

规则：

- 一个译文句 ≤ 目标宽度 → 一行；
- 多个短句可合并到一行，只要总宽不超上限；
- 单句 > 目标宽度 → 先按逗号/分句，再按宽度；
- 不按原文宽度反向压缩译文；原文只做后续映射。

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
- 起点/终点按累计 `d_i` 递推，保证单调、无重叠、总长不变。

词级微调（可选，但建议首版就做）：

1. 对每个行边界，找到最近的原文词边界时间
   （词 start/end，限制在 utterance 内）；
2. 边界时间向该词边界移动，但保持单调，前后至少留 1 帧/10ms；
3. 首行 start=utterance.start，末行 end=utterance.end；
4. 段内长停顿自然落在某行时长里，不单独挖掉；若停顿正好在行边界，
   归前一行（或按配置归后一行），不改变总时长；
5. 无词级时间戳时只用比例分配，仍可产出及格时间轴。

验收：所有 cue 的 `start/end` 单调、不重叠、总覆盖 utterance；
不要求每条与原文逐词对齐。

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
  utterance_mode: false          # 首版默认关，验收后再考虑默认
  utterance_gap: 0.6
  utterance_max_seconds: 15
  utterance_max_chars: 240
  utterance_min_seconds: 0.8
  # utterance_semantic_split: false  # 后续可选的 LLM 语义切行
```

回退策略：

1. 单个 utterance 翻译失败 → 该 utterance 用现有逐句链路翻译，标记 fallback；
2. U3/U4 映射失败 → 该 utterance 内按纯比例切/分配，仍产出字幕；
3. 整个新链路异常 → 任务失败并归档 `run.log`，不静默产出错位字幕；
4. 开关关闭 → 完全走现有 step3/4/5/6，行为不变。

## 十一、性能与 token

- 每个 utterance 一次请求，比“每句一次”请求数少；但单次输出更长；
- 纯译文输出（无逐行 JSON）显著小于当前 expressiveness JSON；
- 6 分钟视频译文约 1–2K 输出 token，8192 上限足够；
- 上下文窗口（如 128K/384K）是输入+输出总量，不等于单次 `max_tokens`；
  首版仍按 15s/240 字切 utterance，避免单次输出接近上限；
- 并发按 `api.max_workers`，结果按 id 排序；停止/暂停仍用 `eu.check_cancel`。

## 十二、测试与验收

### 单元测试

- utterance 分组：静音、最长 15s、240 字、短段并入、无词/异常时间；
- 译文切行：句末标点优先、逗号次之、宽度、单句超宽；
- 原文映射：比例、词边界吸附、空区间/重叠回退；
- 时间分配：总长不变、单调、不重叠、长停顿、无词时间；
- 翻译回退：单 utterance 失败走逐句，任务仍成功。

### 集成测试

- 假 LLM/固定翻译的端到端：U1→U5 产出 SRT，时间轴单调；
- 现有 452 例回归全绿；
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

## 十三、待确认

- 静音阈值 0.6s、最长 15s/240 字是否合适；
- 长停顿归前一行还是后一行；
- 首版是否做 `utterance_semantic_split`（会增加一次 LLM 调用）；
- 原文行允许的最大显示宽度（C 方案已放宽，本模式需定一个上限）；
- 是否需要 GUI 开关（首版可只写配置）。
