"""Ming-3.0-tts worker.

Runs in the Ming Python environment (not the app environment) and keeps the
model loaded between jobs. Protocol: one JSON object per stdin line, one JSON
response per stdout line.

Input:
  {"id": "1", "text": "...", "reference_wav": "...", "reference_text": "...",
   "output": "...", "language": "Chinese"}

Output:
  {"id": "1", "duration": 2.34, "output": "..."}
  {"id": "1", "error": "..."}
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
import traceback
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--device", default="cuda:0")
    args = parser.parse_args()

    os.environ.setdefault("TQDM_DISABLE", "1")
    sys.path.insert(0, args.repo)

    import numpy as np
    import soundfile as sf
    import torch

    model_path = Path(args.model)
    is_tiny = ("tiny" in model_path.name.lower()
               or (model_path / "model.safetensors.index.json").is_file())
    if is_tiny:
        from ming_tiny import MingTinyTTS

        model = MingTinyTTS.from_pretrained(args.model, device=args.device)
    else:
        from ming_tts import MingTTS

        model = MingTTS(args.model, device=args.device, text_normalization=False)
    print(json.dumps({"ready": True, "sample_rate": model.sample_rate}), flush=True)

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            job = json.loads(line)
            if job.get("action") == "quit":
                break
            text = str(job.get("text", "")).strip()
            reference_wav = str(job.get("reference_wav", "") or "")
            reference_text = str(job.get("reference_text", "")).strip()
            output = str(job.get("output", ""))
            if not text or not output:
                raise ValueError("text/output required")
            language = str(job.get("language", "Chinese"))
            task = str(job.get("task", "TTS")).upper()
            # 与 Studio 的参数对齐：固定种子；IP 用内置音色；克隆 TTS 使用参考音频。
            random.seed(1895); np.random.seed(1895)
            torch.manual_seed(1895)
            if torch.cuda.is_available():
                torch.cuda.manual_seed_all(1895)
            Path(output).parent.mkdir(parents=True, exist_ok=True)
            if is_tiny:
                if task == "IP":
                    ip = str(job.get("ip", "")).strip()
                    if not ip:
                        raise ValueError("IP task requires ip")
                    res = model.generate(
                        task="ip",
                        text=text,
                        ip=ip,
                        output_path=output,
                        seed=1895,
                    )
                else:
                    if not reference_wav:
                        raise ValueError("TTS task requires reference_wav")
                    res = model.generate(
                        task="seed",
                        text=text,
                        target_language=language,
                        prompt_wav=reference_wav,
                        prompt_text=reference_text,
                        output_path=output,
                        seed=1895,
                    )
                duration = float(res.waveform.shape[-1]) / float(model.sample_rate)
            else:
                if task == "IP":
                    ip = str(job.get("ip", "")).strip()
                    if not ip:
                        raise ValueError("IP task requires ip")
                    wav = model.synthesize(
                        task="IP", text=text, controls={"ip": ip},
                        use_zero_spk_emb=True, max_length=24,
                    )
                else:
                    if not reference_wav:
                        raise ValueError("TTS task requires reference_wav")
                    wav = model.synthesize(
                        task="TTS",
                        text=text,
                        language_id=language,
                        prompt_wav_path=reference_wav,
                        prompt_text=reference_text,
                        use_spk_emb=True, max_length=24,
                    )
                array = wav.squeeze(0).cpu().numpy().astype(np.float32)
                sf.write(output, array, model.sample_rate)
                duration = float(array.shape[-1]) / float(model.sample_rate)
            print(json.dumps({"id": job.get("id"), "duration": duration,
                              "output": output, "sample_rate": model.sample_rate}),
                  flush=True)
        except Exception as error:  # noqa: BLE001
            traceback.print_exc(file=sys.stderr)
            print(json.dumps({"id": (locals().get("job") or {}).get("id"),
                              "error": f"{type(error).__name__}: {error}"}), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
