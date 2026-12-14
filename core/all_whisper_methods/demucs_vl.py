import os, sys
sys.path.append(os.path.join(os.path.dirname(__file__), '..', '..'))
import torch
from rich.console import Console
from rich import print as rprint
from demucs.pretrained import get_model
from demucs.audio import save_audio
from torch.cuda import is_available as is_cuda_available
from typing import Optional
from demucs.api import Separator
from demucs.apply import BagOfModels
import gc
from core.vram_utils import reclaim_torch_cuda_vram

AUDIO_DIR = "output/audio"
RAW_AUDIO_FILE = os.path.join(AUDIO_DIR, "raw.mp3")
BACKGROUND_AUDIO_FILE = os.path.join(AUDIO_DIR, "background.mp3")
VOCAL_AUDIO_FILE = os.path.join(AUDIO_DIR, "vocal.mp3")

class PreloadedSeparator(Separator):
    def __init__(self, model: BagOfModels, shifts: int = 1, overlap: float = 0.25,
                 split: bool = True, segment: Optional[int] = None, jobs: int = 0):
        self._model, self._audio_channels, self._samplerate = model, model.audio_channels, model.samplerate
        device = "cuda" if is_cuda_available() else "mps" if torch.backends.mps.is_available() else "cpu"
        self.update_parameter(device=device, shifts=shifts, overlap=overlap, split=split,
                            segment=segment, jobs=jobs, progress=True, callback=None, callback_arg=None)

def demucs_main():
    if os.path.exists(VOCAL_AUDIO_FILE) and os.path.exists(BACKGROUND_AUDIO_FILE):
        rprint(f"[yellow]⚠️ {VOCAL_AUDIO_FILE} and {BACKGROUND_AUDIO_FILE} already exist, skip Demucs processing.[/yellow]")
        return
    
    console = Console()
    os.makedirs(AUDIO_DIR, exist_ok=True)
    
    model = None
    separator = None
    outputs = None
    background = None
    try:
        console.print("🤖 Loading <htdemucs> model...")
        model = get_model('htdemucs')
        separator = PreloadedSeparator(model=model, shifts=1, overlap=0.25)
        
        console.print("🎵 Separating audio...")
        _, outputs = separator.separate_audio_file(RAW_AUDIO_FILE)
        
        # bitrate 128（原为 64）：vocal.mp3 既是强制对齐的参考，在 demucs=true 时
        # 还是 Whisper 的识别输入，64kbps 会抹掉强制对齐所依赖的瞬态细节。
        kwargs = {"samplerate": model.samplerate, "bitrate": 128, "preset": 2, 
                 "clip": "rescale", "as_float": False, "bits_per_sample": 16}
        
        console.print("🎤 Saving vocals track...")
        save_audio(outputs['vocals'].cpu(), VOCAL_AUDIO_FILE, **kwargs)
        
        console.print("🎹 Saving background music...")
        background = sum(audio for source, audio in outputs.items() if source != 'vocals')
        save_audio(background.cpu(), BACKGROUND_AUDIO_FILE, **kwargs)
        
        console.print("[green]✨ Audio separation completed![/green]")
    finally:
        outputs = None
        background = None
        model = None
        separator = None
        gc.collect()
        reclaim_torch_cuda_vram(clear_cublas=True)

if __name__ == "__main__":
    # Windows 控制台默认是 GBK，本模块会打印 emoji 与中文，直接运行会抛
    # UnicodeEncodeError（实测 `python -m core.step2_asr` 会崩）。
    # rich 的终端编码是首次打印时才决定的，因此在入口处补一次即可修复。
    try:
        import easy_util as _eu
        _eu.ensure_utf8_console()
    except Exception:
        pass
    demucs_main()
