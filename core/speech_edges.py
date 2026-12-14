"""Conservative speech boundaries; keep pauses and the original sample timeline."""

import importlib.util
import threading

SPEECH_PADDING_SECONDS = 1.0
EDGE_SCAN_BLOCK_SECONDS = 5.0
EDGE_SCAN_OVERLAP_SECONDS = 0.5

_VAD_MODEL_LOCK = threading.Lock()
_VAD_MODEL = None


def _load_vad_model():
    """Load and cache the Silero VAD model, preferring ONNX runtime when available."""
    global _VAD_MODEL
    if _VAD_MODEL is not None:
        return _VAD_MODEL
    with _VAD_MODEL_LOCK:
        if _VAD_MODEL is not None:
            return _VAD_MODEL
        from silero_vad import load_silero_vad

        use_onnx = importlib.util.find_spec("onnxruntime") is not None
        if use_onnx:
            try:
                _VAD_MODEL = load_silero_vad(onnx=True)
                return _VAD_MODEL
            except Exception:
                pass
        _VAD_MODEL = load_silero_vad(onnx=False)
        return _VAD_MODEL


def _speech_regions(audio, sample_rate):
    import torch
    from easy_util import check_cancel

    # Importing silero_vad changes PyTorch's process-wide thread count. Restore it
    # before ASR runs, including when loading or inference fails.
    threads = torch.get_num_threads()
    try:
        torch.set_num_threads(1)
        from silero_vad import get_speech_timestamps

        model = _load_vad_model()
        return get_speech_timestamps(
            torch.from_numpy(audio), model, sampling_rate=sample_rate,
            threshold=0.35, min_speech_duration_ms=100, speech_pad_ms=0,
            progress_tracking_callback=lambda _: check_cancel(),
        )
    finally:
        torch.set_num_threads(threads)


def _detect_regions(audio_slice, model, sample_rate, get_speech_timestamps, check_cancel):
    import torch

    tensor = torch.from_numpy(audio_slice)
    return get_speech_timestamps(
        tensor, model, sampling_rate=sample_rate,
        threshold=0.35, min_speech_duration_ms=100, speech_pad_ms=0,
        progress_tracking_callback=lambda _: check_cancel(),
    )


def trim_speech_windows(audio, windows, sample_rate=16000):
    """Trim only window edges, padding both sides to retain soft/short words.

    Scans inward from each window's left and right edges in short blocks and
    stops as soon as speech is detected at both ends, avoiding full-audio VAD
    when only outer boundaries are needed.

    A window with no detected speech is left intact: VAD missing quiet speech
    must not silently discard it. Internal pauses are never removed. Returned
    indices still refer to the original audio, for both ASR and alignment.
    """
    if not len(audio) or not windows:
        return windows

    import torch
    from easy_util import check_cancel

    threads = torch.get_num_threads()
    try:
        torch.set_num_threads(1)
        from silero_vad import get_speech_timestamps

        model = _load_vad_model()
        padding = round(SPEECH_PADDING_SECONDS * sample_rate)
        block = max(1, round(EDGE_SCAN_BLOCK_SECONDS * sample_rate))
        overlap = min(block - 1, max(0, round(EDGE_SCAN_OVERLAP_SECONDS * sample_rate)))

        trimmed = []
        for start, end in windows:
            if end <= start:
                trimmed.append((start, end))
                continue

            first_start = None
            pos = start
            while pos < end:
                check_cancel()
                seg_end = min(end, pos + block)
                regs = _detect_regions(audio[pos:seg_end], model, sample_rate, get_speech_timestamps, check_cancel)
                if regs:
                    first_start = pos + int(regs[0]["start"])
                    break
                if seg_end >= end:
                    break
                pos = max(pos + 1, seg_end - overlap)

            if first_start is None:
                trimmed.append((start, end))
                continue

            last_end = None
            pos_end = end
            while pos_end > first_start:
                check_cancel()
                seg_start = max(first_start, pos_end - block)
                regs = _detect_regions(audio[seg_start:pos_end], model, sample_rate, get_speech_timestamps, check_cancel)
                if regs:
                    last_end = seg_start + int(regs[-1]["end"])
                    break
                if seg_start <= first_start:
                    break
                pos_end = min(pos_end - 1, seg_start + overlap)

            if last_end is None:
                trimmed.append((start, end))
            else:
                trimmed.append((max(start, first_start - padding), min(end, last_end + padding)))
        return trimmed
    finally:
        torch.set_num_threads(threads)
