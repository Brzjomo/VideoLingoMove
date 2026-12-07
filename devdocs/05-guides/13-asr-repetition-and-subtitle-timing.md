---
title: ASR 整块复读与字幕时间兜底（v4.3.29）
layer: 05-guides
status: implemented
last_verified: 2026-12-07
---

# ASR 整块复读与字幕时间兜底

2026-12-07 的实拍问题：`5 Texturing in Substance Painter` 前段配音正常，20:48 之后
整体后移，越往后偏得越多（结尾晚了 5 分钟）。复核字幕发现大量 3–20ms 时长的条目。

## 一、症状与定位

- `details/trans.srt` / `src.srt` 里出现成串畸形时长：

  ```
  358  00:20:48,788 --> 00:20:48,798   (10ms)  So I'm also playing around this veins layer...
  359  00:20:48,798 --> 00:20:48,801   ( 3ms)  So I'm changing the scale and orientation...
  ```

- 统计：808 条里 82 条 <0.2s、77 条 <0.05s，最小 0.003s；正常视频这个数量是 0
  （`4 The Texture Blockout` 只有 2 条）。
- `details/dubbing/dubbing.json` 的 `max_drift` 是 **326s**：配音为了把这些“一句也
  放不下”的字幕排开，只能不断顺延，漂移逐句累积。
- 关键判据：**`src.srt`（原文）同样是畸形时间**。说明问题在 ASR 阶段，不是翻译变长、
  也不是字幕切分。

## 二、根因

`details/asr_segments.json` 的第 7 个窗口（1160.5–1323.1s）异常：

| 指标 | 正常窗口 | 事故窗口 |
| --- | --- | --- |
| 字符数 | ~2700–3400 | **9366** |
| 词数 | ~520–650 | **1829** |
| 字符/秒 | 16.7–19.4 | **57.6** |
| 时长 ≤1ms 的词 | 15–50 | **1373** |
| 时间戳与上一个词完全相同的词 | 0–6 | **1219** |

同一段 13 句的内容被 Qwen3-ASR 循环写了 7 遍。ForcedAligner 拿到比音频长 3 倍的
文本，只能把重复部分压到同一批时间戳（`1248.728` 上挂了 248 个词，
`1265.928` 上挂了 708 个词），句子单元于是全部落在几毫秒里。

旧的 `is_repetitive()` 只认“1–40 字符的短单元连续重复 4 次以上”（正则
`(.{1,40}?)\1{3,}`），整块 13 句 ×7 的循环不命中，所以窗口没有被判定为退化，
也就没走 60 秒窗口重试。

## 三、修复

### 3.1 整块复读检测（`core/qwen_asr.py`）

新增句子级判据 `repeated_sentence_share(text)`：同一句（去掉标点、≥8 个字母/数字）
出现 3 次以上时，这些句子覆盖的字符占全文比例；`is_repetitive()` 在短周期正则之外
再判该比例 ≥ 50%。

实测区分度极高：事故窗口 **0.896**，其余 15 个窗口 **0.000**；正常视频里同一句
重复两次（覆盖 <50%）不会误判。

一旦判为退化，复用既有流程 `transcribe_window()`：把该窗口拆成 60 秒小块重转，
仍退化则报错，不再把坏文本交给对齐器。

### 3.2 词时间兜底（`core/utterance_mode.py`）

即使对齐器给了坏时间，也不该产出 10ms 字幕。`_utterance_units()` 现在统计
`end - start ≤ 50ms` 的句子单元：当数量 ≥ max(2, 30%) 时，判定该段词时间失效，
调用 `_retime_units_by_width()` 按文本长度把整段时长重新铺满（单调、不重叠）。
正常词时间完全不受影响。

### 3.3 附带

- 配音缓存命中日志同时显示 `.cache/tts/...` 与结果目录两个来源。

## 四、修复已出问题的视频

不需要整条重跑。以该视频为例：

1. 从原视频截出问题窗口音频（1160.488 起 162.594s，16k 单声道）；
2. `qwen_asr.transcribe_audio(wav, wav, 0, 162.594)` 重转该窗口（本次得到
   3063 字 / 597 词，无复读），时间整体加回 1160.488；
3. 用 `utterance_mode._utterance_units()` + `_translate_units()` 生成该段新的
   句子单元与译文，替换 `utterance_translations.json` 里的第 7 段，
   `write_subtitles()` 重写 SRT/xlsx（其余 15 段的时间与文本不变）；
4. 重新配音：`engine.run_dubbing_task(..., subtitle_path=details/trans.srt,
   result_dir=<结果目录>, overwrite=True)`。TTS 持久缓存/旧 manifest 会复用未变的
   句子，只补新文本的几十组；
5. 视频里已经有旧的配音轨时，要把 `dubbing.track_mode` 临时设为 `replace`、
   `replace_track: 2`，否则 `auto` 会追加第 3 轨、旧配音还留着。

修复后该视频：737 条字幕、0 条 <0.2s（最小 0.64s）；配音 659/729 组直接命中缓存，
排程最大漂移从 **326s** 降到 **2.1s**。

## 五、验证

新增回归用例：

- `tests/test_qwen_fallback.py::TestQwenRepetitionDetection`：整块复读判退化、
  正常文本不误判、同句出现两次不误判；
- `tests/test_utterance_mode.py::TestDegenerateWordTimes`：词时间全塌时按文本重排、
  正常词时间保持原样。

全量 `576` 例测试通过。
