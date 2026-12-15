import sys, os
import time
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import pandas as pd
import json
import concurrent.futures
from core.translate_once import translate_lines
from core.step4_1_summarize import search_things_to_note_in_prompt
from core.subtitle_trim import check_len_then_trim
from core.step6_generate_final_timeline import align_timestamp
from core.config_utils import load_key
from core.workers import api_workers
from core.task_runner import InsufficientBalanceError, StopTask
import easy_util as eu
from rich.console import Console
from rich.panel import Panel
from rich.progress import Progress, SpinnerColumn, TextColumn
from difflib import SequenceMatcher

console = Console()

SENTENCE_SPLIT_FILE = "output/log/sentence_splitbymeaning.txt"
TRANSLATION_RESULTS_FILE = "output/log/translation_results.xlsx"
TERMINOLOGY_FILE = "output/log/terminology.json"
CLEANED_CHUNKS_FILE = "output/log/cleaned_chunks.xlsx"

# Function to split text into chunks
def split_chunks_by_chars(chunk_size, max_i):
    """按字符数与行数上限把句子切成翻译块。

    chunk_size 与 max_i 是必填参数（此前有默认值 400/8，但调用处传的是 500/10，
    默认值从不生效且容易误读，见 devdocs 已知问题 P2-4）。
    """
    with open(SENTENCE_SPLIT_FILE, "r", encoding="utf-8") as file:
        sentences = file.read().strip().split('\n')

    chunks = []
    chunk = ''
    sentence_count = 0
    for sentence in sentences:
        if len(chunk) + len(sentence + '\n') > chunk_size or sentence_count == max_i:
            chunks.append(chunk.strip())
            chunk = sentence + '\n'
            sentence_count = 1
        else:
            chunk += sentence + '\n'
            sentence_count += 1
    chunks.append(chunk.strip())
    return chunks

# Get context from surrounding chunks
def get_previous_content(chunks, chunk_index):
    return None if chunk_index == 0 else chunks[chunk_index - 1].split('\n')[-3:] # Get last 3 lines
def get_after_content(chunks, chunk_index):
    return None if chunk_index == len(chunks) - 1 else chunks[chunk_index + 1].split('\n')[:2] # Get first 2 lines

def _translate_lines_resilient(text, previous, after, things, theme, index, depth=0):
    """先整块翻；输出被截断/漏行时把块对半拆开再翻（最多两层）。"""
    try:
        return translate_lines(text, previous, after, things, theme, index)
    except (StopTask, InsufficientBalanceError):
        raise
    except Exception as error:  # noqa: BLE001 - 只有可拆分的块才值得重试
        rows = text.split('\n')
        if depth >= 2 or len(rows) < 2:
            raise
        mid = len(rows) // 2
        console.print(f"[yellow]⚠️ 第 {index} 块翻译失败（{type(error).__name__}），"
                      f"拆成 {len(rows[:mid])}+{len(rows[mid:])} 行重试…[/yellow]")
        translated, english = [], []
        for part in ("\n".join(rows[:mid]), "\n".join(rows[mid:])):
            t, e = _translate_lines_resilient(part, previous, after, things, theme,
                                              index, depth + 1)
            translated.append(t)
            english.append(e)
        return "\n".join(translated), "\n".join(english)


# 🔍 Translate a single chunk
def translate_chunk(chunk, chunks, theme_prompt, i):
    things_to_note_prompt = search_things_to_note_in_prompt(chunk)
    previous_content_prompt = get_previous_content(chunks, i)
    after_content_prompt = get_after_content(chunks, i)
    translation, english_result = _translate_lines_resilient(
        chunk, previous_content_prompt, after_content_prompt,
        things_to_note_prompt, theme_prompt, i)
    return i, english_result, translation

# Add similarity calculation function
def similar(a, b):
    return SequenceMatcher(None, a, b).ratio()

# 🚀 Main function to translate all chunks (or copy source when transcription_only is True)
def translate_all():
    # Check if the file exists
    if os.path.exists(TRANSLATION_RESULTS_FILE):
        console.print(Panel("🚨 File `translation_results.xlsx` already exists, skipping TRANSLATE ALL.", title="Warning", border_style="yellow"))
        return

    # Check if we should skip translation (transcription_only mode)
    transcription_only = load_key("transcription_only")

    if transcription_only:
        console.print("[bold green]⏩ Transcription-only mode: Skipping translation, using source text as translation...[/bold green]")

        # Read the split sentences
        with open(SENTENCE_SPLIT_FILE, "r", encoding="utf-8") as file:
            sentences = file.read().strip().split('\n')

        # Create src_text and trans_text (same)
        src_text = sentences
        trans_text = sentences.copy()  # Use source as translation

        # Read cleaned chunks for alignment
        df_text = pd.read_excel(CLEANED_CHUNKS_FILE)
        df_text['text'] = df_text['text'].str.strip('"').str.strip()

        # Create translation dataframe with source copied to translation
        df_translate = pd.DataFrame({'Source': src_text, 'Translation': trans_text})

        # Save to Excel
        df_translate.to_excel(TRANSLATION_RESULTS_FILE, index=False)
        console.print("[bold green]✅ Transcription-only mode: Results saved (source text used as translation).[/bold green]")
        return

    # Original translation logic below
    console.print("[bold green]Start Translating All...[/bold green]")
    chunks = split_chunks_by_chars(chunk_size=600, max_i=10)
    # 键名与提示词保持一致：get_summary_prompt 要求输出 "topic"
    # （此前读的是 'theme'，导致主题上下文恒为 None，见 devdocs 已知问题 P1-6）
    with open(TERMINOLOGY_FILE, 'r', encoding='utf-8') as file:
        theme_prompt = json.load(file).get('topic')

    # 🔄 Use concurrent execution for translation
    _started = time.time()
    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        transient=True,
    ) as progress:
        task = progress.add_task("[cyan]Translating chunks...", total=len(chunks))
        with concurrent.futures.ThreadPoolExecutor(max_workers=api_workers()) as executor:
            futures = []
            for i, chunk in enumerate(chunks):
                future = executor.submit(translate_chunk, chunk, chunks, theme_prompt, i)
                futures.append(future)

            results = []
            try:
                for future in concurrent.futures.as_completed(futures):
                    # 暂停时阻塞、停止时抛 StopTask 提前脱身
                    eu.check_cancel()
                    results.append(future.result())
                    progress.update(task, advance=1)
            except BaseException:
                # 撤掉**尚未开始**的任务。
                # 只跳出收集循环是不够的：with ThreadPoolExecutor 退出时会
                # shutdown(wait=True)，仍在排队的 chunk 会照跑完。max_workers
                # 可达上千（dev 的默认值是 1000），不取消的话"停止"要等很久。
                # 已经开始执行的那些无法中断，数量上界是 max_workers。
                for pending in futures:
                    pending.cancel()
                raise

    # 按 chunk 下标还原顺序。as_completed 的返回顺序随机，而下面的回配依赖
    # 相似度取 max：内容完全相同的重复 chunk 会因为顺序不同而选到不同的那一份。
    results.sort(key=lambda x: x[0])
    console.print(f"[cyan]⏱️ 翻译耗时 {time.time() - _started:.1f}s（{len(chunks)} 块，并发 {api_workers()}）[/cyan]")

    # 💾 Save results to lists and Excel file
    src_text, trans_text = [], []
    for i, chunk in enumerate(chunks):
        chunk_lines = chunk.split('\n')
        src_text.extend(chunk_lines)

        # 把并发返回的结果匹配回原 chunk。
        # 注意：translate_lines() 的第二个返回值就是传入的 chunk 本身
        # （core/translate_once.py:67/:90），因此这里本质上是自匹配（ratio 恒为 1.0）。
        # 真正的作用只剩下"内容完全相同的重复 chunk 会被任选其一"这一种风险；
        # 保留它是为了在 translate_lines 未来改为返回不同文本时仍能对齐。
        chunk_text = ''.join(chunk_lines).lower()
        matching_results = [(r, similar(''.join(r[1].split('\n')).lower(), chunk_text))
                          for r in results]
        best_match = max(matching_results, key=lambda x: x[1])

        # Check similarity and handle exceptions
        if best_match[1] < 0.9:
            console.print(f"[yellow]Warning: No matching translation found for chunk {i}[/yellow]")
            raise ValueError(f"Translation matching failed (chunk {i})")
        elif best_match[1] < 1.0:
            console.print(f"[yellow]Warning: Similar match found (chunk {i}, similarity: {best_match[1]:.3f})[/yellow]")

        trans_text.extend(best_match[0][2].split('\n'))

    # Trim long translation text
    df_text = pd.read_excel(CLEANED_CHUNKS_FILE)
    df_text['text'] = df_text['text'].str.strip('"').str.strip()
    df_translate = pd.DataFrame({'Source': src_text, 'Translation': trans_text})
    subtitle_output_configs = [('trans_subs_for_audio.srt', ['Translation'])]
    df_time = align_timestamp(df_text, df_translate, subtitle_output_configs, output_dir=None, for_display=False)
    console.print(df_time)
    # apply check_len_then_trim to df_time['Translation'], only when duration > MIN_TRIM_DURATION.
    df_time['Translation'] = df_time.apply(lambda x: check_len_then_trim(x['Translation'], x['duration']) if x['duration'] > load_key("min_trim_duration") else x['Translation'], axis=1)
    console.print(df_time)

    df_time.to_excel(TRANSLATION_RESULTS_FILE, index=False)
    console.print("[bold green]✅ Translation completed and results saved.[/bold green]")

if __name__ == '__main__':
    # Windows 控制台默认是 GBK，本模块会打印 emoji 与中文，直接运行会抛
    # UnicodeEncodeError（实测 `python -m core.step2_asr` 会崩）。
    # rich 的终端编码是首次打印时才决定的，因此在入口处补一次即可修复。
    try:
        import easy_util as _eu
        _eu.ensure_utf8_console()
    except Exception:
        pass
    translate_all()