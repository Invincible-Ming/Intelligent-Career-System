"""One offline MLX transcription. Run with the dedicated ASR environment."""
import argparse
import json
import os
import signal
from pathlib import Path

os.environ["HF_HUB_OFFLINE"] = "1"
os.environ["TRANSFORMERS_OFFLINE"] = "1"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--audio", type=Path, required=True)
    parser.add_argument("--timeout", type=int, default=90)
    args = parser.parse_args()
    if not args.model.is_dir() or not args.audio.is_file():
        parser.error("Local model directory or audio file is missing")
    signal.alarm(max(1, args.timeout))
    import mlx.core as mx
    from mlx_audio.stt.utils import load_model

    mx.set_cache_limit(128 * 1024**2)
    model = load_model(args.model.resolve(), strict=True)
    result = model.generate(str(args.audio.resolve()), language="Chinese", max_tokens=2048,
                            batch_size=1, chunk_duration=30, prefill_step_size=512, verbose=False)
    print(json.dumps({"text": result.text}, ensure_ascii=False))


if __name__ == "__main__":
    main()
