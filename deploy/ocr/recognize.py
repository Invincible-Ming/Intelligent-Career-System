"""OCR worker: one image in, one JSON line out.

Runs as a short-lived subprocess, same contract as deploy/asr/transcribe.py:
the caller keeps model paths and secrets out of the environment, and a crash
or OOM here cannot take the API process down with it.
"""

from __future__ import annotations

import argparse
import json
import sys


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", required=True, help="Local MLX model directory")
    parser.add_argument("--image", required=True, help="Path to the rendered page PNG")
    parser.add_argument("--prompt", default="OCR", help="Trigger word the model expects")
    parser.add_argument("--max-tokens", type=int, default=4096)
    args = parser.parse_args()

    # Imported lazily so a missing dependency fails with a clear message
    # instead of at module import time inside the parent process.
    from mlx_vlm import generate, load
    from mlx_vlm.prompt_utils import apply_chat_template
    from mlx_vlm.utils import load_config

    model, processor = load(args.model)
    config = load_config(args.model)
    prompt = apply_chat_template(processor, config, args.prompt, num_images=1)
    result = generate(
        model,
        processor,
        prompt,
        [args.image],
        max_tokens=args.max_tokens,
        temperature=0.0,
        verbose=False,
    )
    text = getattr(result, "text", None) or str(result)
    print(json.dumps({"text": text.strip()}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
