---
title: 整段（开口到闭口）翻译模式设计方案
layer: 05-guides
status: implemented-experimental
last_verified: 2026-12-18
---

# 整段（开口到闭口）翻译模式设计方案

> 状态：**已实现（默认开）**。实现见 `core/utterance_mode.py`，开关 `translation.utterance_mode`（v4.3.24 起出厂默认开；旧配置缺键仍按关处理）。
>
> 目标：保留“整段上下文翻译”的质量优势，但把**翻译单元与时间锚点下放到 ASR 句子**：
> 连续若干句作为一批一起翻译（保留上下文），结果一句对一句；时间用句子首尾词的真实时间，
> 避免长段比例映射漂移与超长输出截断。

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

- 新增模式 `translation.utterance_mode`（v4.3.24 起出厂默认 **true**；旧配置缺键按 false 兼容）；
- 仅对本地 ASR（Qwen / Whisper）的词级时间戳生效；
- 先支持“翻译模式”（`transcription_only=false`）；仅转录模式不需要翻译，保持原逻辑；
- 首版优先日/韩→中文，其他语言走同一算法但需样本验收。

### 非目标

- 不做说话人分离（diarization）；
- 不改 ASR 本身；
- 不保证逐词时间精确：v4.3.16 起时间锚定到 **ASR 句子**（取句子首尾词的真实时间），
  句子内部再按译文宽度切行；不再按“整段译文比例”把 2–3 分钟摊开；
- 不在首版做整片一次性翻译（受输出上限与延迟限制）。

## 三、总体流程

```
ASR cleaned_chunks（词 + start/end）
        │
        ▼
[U1] utterance 分组（ASR segment/VAD 边界；仅作为上下文容器）
        │  output/log/utterances.json
        ▼
[U2] 句子单元 + 分批整段上下文翻译（JSON 一句对一句；失败二分回退）
        │  output/log/utterance_translations.json（schema=2，含 units）
        ▼
[U3] 句子译文按标点/宽度切行（不再额外调用 LLM）
        │
        ▼
[U4] 句子锚定时间：首尾词时间；句子内按译文宽度分配
        │  output/log/translation_results_for_subtitles.xlsx
        ▼
[U5] SRT 渲染（带预计算时间，不走 step6 精确匹配）
        │  output/src.srt / trans.srt / src_trans.srt / trans_src.srt
        ▼
[step5.2] 可选润色（对已切好的字幕行，时间不变）
```

新的 U1–U5 全部在 `core/utterance_mode.py` 中，由 `app/engine.py: build_steps` 根据 `translation.utterance_mode` 与 `transcription_only` 选择；
现有 step3/4/5/6 路径保留，作为 `utterance_mode=false` 或 `transcription_only=true` 时的回退链路。

## 四、utterance 分组（U1）

输入：ASR 结果里的 **segment**（带 text/start/end/word 范围），而不是仅用词表自己猜停顿。

原则：

1. **以 ASR 自己的 VAD/segment 边界为准**：Qwen/Whisper 怎么切段就用什么，不再额外设
   0.6s 静音阈值；
2. **一个 ASR segment = 一个 utterance**；不限制单段时长/字数，让说话人把话说完；
3. 段内停顿保留在 utterance 内，`start=first_word.start`、`end=last_word.end`；
4. v4.3.16 起 utterance 只作上下文容器：内部按句子拆成单元，翻译与时间都以句子为单位，
   不再整段一次翻译；`forced_split` 仅保留给“没有词级时间”的兜底路径；
5. 若 ASR 结果没有 segment 信息（老缓存/异常），才退回按词间停顿分组，并在日志告警；
6. step2 需要把 ASR segment 边界写入新产物 `output/log/asr_segments.json`（或
   在 `cleaned_chunks.xlsx` 增加 `segment_id` 列），供 U1 使用。

产物 `output/log/utterances.json`（设计示例；实际字段以 `core/utterance_mode.load_utterances` 为准）：`{"utterances": [{id, text, start, end, words, forced_split?}]}`；没有 ASR segment 时按 0.8s 词间停顿兜底并带 `fallback: true`。

## 五、句子单元与分批翻译（U2，v4.3.16 重写）

utterance 不再整体送模型，而是先拆成**句子单元**（`core/utterance_mode._utterance_units`）：

1. 按句末标点切句：拉丁 `.!?`（要求后接空白/结尾；排除 `3.5` 这类小数）、CJK `。！？`
   （不带空格也切）；
2. 单句超过 `SENTENCE_MAX_CHARS = 240` 字符时（ASR 偶尔缺标点导致超长），在逗号/分号/空格处
   再切短，保证不会把单词拦腰截断；
3. 每个单元带 `text / char_start / char_end / word_start / word_end / start / end`：
   `start`/`end` 直接取该句**第一个词与最后一个词**的 ASR 时间；
4. 文本与词列表通过“去掉空白/标点后的字符位置”对齐（`_word_owner`）；归一化长度不一致
   （>2%）时该 utterance 退回按字符比例给时间，并保留词级映射能力。

翻译按批进行：

- 每批最多 `CALL_MAX_CHARS = 1200` 源文字符、`CALL_MAX_UNITS = 12` 句（连续句子）；
- 一次请求返回**与句子一一对应**的译文数组，要求模型不许合并/拆分/省略/重排；
- 提示词包含：目标语言、术语表（`terminology.json` 的 topic + terms）、上一批最后一句的
  原文/译文作为衔接上下文；
- 输出 JSON：`{"translations": ["第一句", "第二句", ...]}`；`valid_def` 校验：
  - 数组长度必须等于句子数；
  - 每一项非空、单行字符串；
  - 不合法（含被 `max_tokens` 截断导致 JSON 不完整）→ `ask_gpt` 带失败原因重试 3 次；
- 3 次仍失败 → **二分回退**：把这一批劈成两半分别翻译，递归到单句；
- 单句 JSON 仍失败 → 纯文本单句兜底（同样要求非空，且 `ask_gpt` 会拦住 `finish_reason=length`）；
- 用户点“停止”时 `StopTask` 直接向上抛，不参与拆批重试。

产物 `output/log/utterance_translations.json`（schema=2）：

```json
{
  "schema": 2,
  "utterances": [
    {
      "id": 1, "text": "整段原文", "start": 157.8, "end": 328.9,
      "units": [
        {"text": "Easy way to do that is just to draw a mask.",
         "start": 157.79, "end": 159.4, "word_start": 0, "word_end": 7,
         "char_start": 0, "char_end": 44, "translation": "最简单的方式就是直接画一个遮罩。"}
      ]
    }
  ]
}
```

### 术语与润色

- U1 仍把整段文本写进 `sentence_splitbymeaning.txt`，供 step4.1 提取术语；
- 术语表写入每个翻译批次；上一批最后一句作为上下文续接；
- 可选 step5.2 润色只替换 `Translation`，行数与时间不变；行数不一致时保留未润色版本。

## 六、句子译文切行（U3，v4.3.16 起无额外 LLM）

每个句子单元先拿到一条完整译文，再本地切行：

1. 句末标点 `。！？!?`（右引号/右括号归属前一句）；
2. 逗号/分号/顿号/冒号 `，,、；;：:`；
3. 目标宽度：`core/subtitle_limits.resolve_limits()` 的 `tr_limit`；
4. 都切不开时按字符硬切（不会跨句重排或改写译文）。

不再对整段译文调用 LLM 做语义切行：句子本身已是语义单位，本地切分不会丢字，
也避免“切行 JSON 被截断 → 回退”的额外风险与 ~2.5 万 output token 的开销。
切出的行若过短，由 U4c 合并。

## 七、时间映射（U4a，v4.3.16 重写）

时间来自**句子**，不是整段比例：

- 每条字幕行继承所在句子单元的 `start`/`end`；
- 如果一句译文被切成 N 行，则在该句时间区间内按各行译文宽度分配；句子通常 2–10 秒，
  误差最多零点几秒；
- 原文列（bilingual 的 `Source`）按译文宽度在句子内部切片，英文再吸附到最近空格，
  避免从半个单词开始；
- 跨行做单调修正：后一行 `start ≥ 前一行 end`，每行 `end > start`；句间停顿保留；
- 无词级时间（老缓存/异常）时，句子时间按字符比例在 utterance 内退化分配，仍保持单调。

**为什么不再按整段比例**：旧实现把 2–3 分钟 utterance 的译文宽度比例映射到整段，
一旦译文被截断或比原文短，字幕内容就会在段内越走越偏，直到下一个 ASR 段边界才重置；
现在每句都有真实词时间锚点，段内不会累积漂移。

## 八、极短字幕合并（U4c，沿用）

- 时长 < `subtitle.short_cue_min_duration`（默认 0.8s）的 cue，优先并入后一条，其次前一条；
- 间隔 ≤ `subtitle.merge_max_gap`（默认 0.35s），且合并后译文不超过 `tr_limit * 1.15`；
- 时间取并集；跨句合并时时间覆盖两个句子，内容顺序不变。

## 九、SRT 与兼容（U5）

- U4 写 `output/log/translation_results_for_subtitles.xlsx`，列：
  `Source / Translation / start / end / timestamp / duration`；
- 直接写四种 SRT（`src.srt`、`trans.srt`、`src_trans.srt`、`trans_src.srt`），
  不走 step6 的逐句匹配；字幕时间以上表为准；
- 兼容旧 `utterance_translations.json`（没有 `units` 只有整段 `translation`）：
  `_legacy_units` 会把整段包成一个单元继续渲染；
- step5.2 润色可选；step7 压制、结果归档（`results/<名>/details`、视频同名双语字幕）不变。

## 十、开关与回退

```yaml
translation:
  utterance_mode: true   # 默认开（v4.3.24 起）；关闭后走逐句链路
```

批大小是模块常量（`CALL_MAX_CHARS=1200`、`CALL_MAX_UNITS=12`、`SENTENCE_MAX_CHARS=240`），
不额外暴露配置键；要调可直接改 `core/utterance_mode.py`。

回退顺序：

1. 一批 JSON 翻译失败（含截断、数量不符、空行）→ 二分拆批重试，直到单句；
2. 单句 JSON 仍失败 → 纯文本单句翻译；
3. `ask_gpt` 对纯文本响应新增 `finish_reason=length` 拦截：重试 3 次仍截断则抛错，
   不再把半截译文当成功；JSON 响应本来就在解析/校验阶段被拦截；
4. 用户停止 → `StopTask` 直接上抛，任务标记“已停止”；
5. 开关关闭 → 完全走 step3/4/5/6，行为不变。

## 十一、性能与 token（本次实测）

以出问题的 15 分钟视频（6 个 ASR 段、253 个句子）为例：

| 项目 | 旧实现 | v4.3.16 |
| --- | --- | --- |
| 翻译请求数 | 6（整段）+ 6（语义切行） | 24（每批 ≤12 句，无切行调用） |
| 单次最大输出 | 3 次撞 8192 上限并截断 | 1838 tokens |
| 译文完整性 | 3 段截断（内容丢失） | 253/253 句全部有译文，均以句末标点结束* |
| 费用 | 0.259 元 | 0.086 元 |
| 字幕行数 | 173（段内高度错位） | 284（按句锚定） |

\* 唯一例外是源文本身在段边界断掉（`So for that, you want`），译文也如实保留为半句。

## 十二、验证

### 单元测试（`tests/test_utterance_mode.py`）

- 句子切分：CJK 无空格、拉丁小数、右引号归属；
- 单元时间：句子首尾与词级时间一致、单调；
- 超长句在逗号/空格处切短且总覆盖不变；
- 分批上限；二分回退；单句纯文本回退；
- `_build_rows`：时间落在句子区间内、单调、旧 schema 兼容；
- `ask_gpt`：纯文本响应 `finish_reason=length` 必须抛错（`tests/test_ask_gpt_pricing.py`）。

### 集成实测（2026-12-03，出问题的视频）

- 用真实 ASR 数据在临时目录跑 `translate_utterances()` + `write_subtitles()`：
  24 次请求、20.5 秒、0.086 元、284 条字幕；
- 抽查 2:37–3:10：字幕逐句对齐到对应语音（旧实现在这里开始漂移）；
- 抽查 8:15–8:45（旧实现截断段）：译文完整，内容与画面对应；
- 14:50 结尾与源文一致。

## 十三、已知限制

- 逐句翻译会把“跨句重组语序”的自由度限制在句子内；换来的是时间精确与不丢内容。
  批次上下文（上一句原文/译文）能缓解衔接问题；
- 模型仍可能把某句翻译得偏短/偏意译（数量校验抓不到语义压缩）；本版靠提示词与
  逐句粒度降低概率，未做二次审校；
- 二分回退时，后半批会丢失前半批的上下文（只在异常路径发生）；
- 无词级时间的旧缓存只能按比例退化，精度不如正常路径。

## 十四、版本记录：v4.2.0 → v4.3.16

v4.2.0 首版：

- 一个 ASR segment = 一个 utterance，整段纯文本翻译；
- LLM 语义切行 + 比例映射原文/时间；
- 已知缺陷（本次修复）：
  - 整段翻译被 `max_tokens=8192` 截断后不报错，直接产出缺失字幕；
  - 时间按译文宽度摊满 2–3 分钟，段内漂移、到段边界才重置；
  - `utterance_safety_chars` / 逐句回退写在设计里但未实现。

v4.3.16 修复：

- utterance 仅作上下文容器，翻译/时间锚定到 ASR 句子；
- 分批 JSON 翻译 + 数量/非空校验 + 二分回退 + 单句纯文本兜底；
- `ask_gpt` 对纯文本响应拦截 `finish_reason=length`；
- 移除 LLM 语义切行，改本地标点/宽度切分；
- 时间取句子首尾词时间，句子内按宽度分配；`Source` 切点吸附空格；
- 实测完整性与同步恢复，费用反而下降。
