"""Credential-free MLX child: load once, then OCR images in its private directory.

Same contract as deploy/asr/resident.py — one process holds the weights and
talks JSON lines over stdin/stdout. The broker in worker_server.py owns the
socket and the lifecycle; this file only knows how to read an image.
"""

import argparse
import json
import os
import threading
import time
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--prompt", default="OCR")
    parser.add_argument("--max-tokens", type=int, default=4096)
    args = parser.parse_args()
    parent = os.getppid()

    def watch_parent():
        while True:
            time.sleep(1)
            if os.getppid() != parent:
                os._exit(1)  # The broker was killed: don't leave GPU weights orphaned.

    threading.Thread(target=watch_parent, daemon=True).start()

    import mlx.core as mx
    from mlx_vlm import generate, load
    from mlx_vlm.prompt_utils import apply_chat_template
    from mlx_vlm.utils import load_config

    mx.set_cache_limit(256 * 1024**2)
    began = time.perf_counter()
    model, processor = load(str(args.model.resolve()))
    config = load_config(str(args.model.resolve()))
    try:
        mx.eval(model.parameters())
    except (AttributeError, TypeError):
        # Some mlx-vlm builds evaluate lazily on the first generate call.
        pass
    print(json.dumps({"type": "ready", "pid": os.getpid(),
                      "load_seconds": round(time.perf_counter() - began, 3)}), flush=True)

    directory = args.work_dir.resolve()
    import sys
    for line in sys.stdin:
        command = json.loads(line)
        image = (directory / command["file"]).resolve()
        if image.parent != directory or image.suffix != ".png" or not image.is_file():
            raise ValueError("Invalid image path")
        began = time.perf_counter()
        prompt = apply_chat_template(
            processor, config, command.get("prompt") or args.prompt, num_images=1
        )
        output = generate(
            model,
            processor,
            prompt,
            [str(image)],
            max_tokens=int(command.get("max_tokens") or args.max_tokens),
            temperature=0.0,
            verbose=False,
        )
        text = getattr(output, "text", None) or str(output)
        print(json.dumps({"type": "result", "text": text,
                          "generate_seconds": round(time.perf_counter() - began, 3)},
                         ensure_ascii=False), flush=True)
        del output, command, image  # Keep weights, not the previous page's text.
        mx.clear_cache()


if __name__ == "__main__":
    main()
