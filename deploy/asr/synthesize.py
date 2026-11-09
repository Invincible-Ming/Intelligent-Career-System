"""One offline Qwen3-TTS synthesis. Run with the dedicated MLX environment.

The worker has no application credentials, no network and no database access.
It writes a 24 kHz PCM WAV to the path given by the parent process and prints
a single JSON line with the audio metadata.
"""
import argparse
import json
import os
import signal
import time
from pathlib import Path

os.environ["HF_HUB_OFFLINE"] = "1"
os.environ["TRANSFORMERS_OFFLINE"] = "1"
os.environ["TOKENIZERS_PARALLELISM"] = "false"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--text", required=True)
    parser.add_argument("--voice", required=True)
    parser.add_argument("--instruct", default="")
    parser.add_argument("--lang-code", default="chinese")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--timeout", type=int, default=150)
    parser.add_argument("--memory-mode", choices=("optimized", "standard"), default="optimized")
    parser.add_argument("--streaming-interval", type=float, default=1.0)
    args = parser.parse_args()
    if not .32 <= args.streaming_interval <= 2.0:
        parser.error("streaming-interval must be between 0.32 and 2 seconds")

    model_dir = args.model.resolve()
    # LM Studio downloads only the root files; the codec lives in a subdirectory.
    missing = [name for name in ("model.safetensors",
                                 "speech_tokenizer/model.safetensors",
                                 "speech_tokenizer/config.json")
               if not (model_dir / name).is_file()]
    if missing:
        parser.error("Qwen3-TTS model is incomplete, missing: " + ", ".join(missing))
    signal.alarm(max(1, args.timeout - 5))

    import mlx.core as mx
    import numpy as np
    import soundfile as sf
    from qwen_tts_loader import load_preset_model

    mx.set_cache_limit(128 * 1024**2)
    optimized = args.memory_mode == "optimized"
    loading = time.perf_counter()
    model = load_preset_model(model_dir, low_memory=optimized)
    load_seconds = time.perf_counter() - loading
    sample_rate = int(model.sample_rate)
    began = time.perf_counter()
    samples = chunks = 0
    first_chunk_seconds = None
    # Model-generated chunks are decoded incrementally and written as PCM as
    # they arrive. The API still returns one complete WAV, not a live stream.
    with sf.SoundFile(str(args.output), mode="w", samplerate=sample_rate,
                      channels=1, format="WAV", subtype="PCM_16") as output:
        for result in model.generate(
            text=args.text, voice=args.voice, instruct=args.instruct or None,
            lang_code=args.lang_code, verbose=False,
            stream=optimized, streaming_interval=args.streaming_interval,
        ):
            mx.eval(result.audio)
            chunk = np.asarray(result.audio, dtype=np.float32).reshape(-1)
            if not chunk.size:
                continue
            if not np.isfinite(chunk).all():
                raise RuntimeError("Qwen3-TTS produced nonfinite audio")
            if int(getattr(result, "sample_rate", 0) or sample_rate) != sample_rate:
                raise RuntimeError("Qwen3-TTS changed sample rate during synthesis")
            if first_chunk_seconds is None:
                first_chunk_seconds = time.perf_counter() - began
            output.write(chunk)
            samples += chunk.size
            chunks += 1
    if not samples:
        raise SystemExit("Qwen3-TTS produced no audio")
    print(json.dumps({"sample_rate": sample_rate, "samples": int(samples), "chunks": chunks,
                      "voice": args.voice, "memory_mode": args.memory_mode,
                      "has_encoder": model.speech_tokenizer.has_encoder,
                      "load_seconds": round(load_seconds, 3),
                      "generate_seconds": round(time.perf_counter() - began, 3),
                      "first_chunk_seconds": round(first_chunk_seconds, 3),
                      "peak_metal_mib": round(mx.get_peak_memory() / 1024**2, 1)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
