"""Credential-free MLX child: load once, then transcribe WAVs in its private directory."""
import argparse
import json
import os
import threading
import time
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--model', type=Path, required=True)
    parser.add_argument('--work-dir', type=Path, required=True)
    args = parser.parse_args()
    parent = os.getppid()

    def watch_parent():
        while True:
            time.sleep(1)
            if os.getppid() != parent:
                os._exit(1)  # The broker was killed: don't leave GPU weights orphaned.

    threading.Thread(target=watch_parent, daemon=True).start()
    import mlx.core as mx
    from mlx_audio.stt.utils import load_model

    mx.set_cache_limit(128 * 1024**2)
    began = time.perf_counter()
    model = load_model(args.model.resolve(), strict=True)
    mx.eval(model.parameters())
    print(json.dumps({'type': 'ready', 'pid': os.getpid(),
                      'load_seconds': round(time.perf_counter() - began, 3)}), flush=True)
    directory = args.work_dir.resolve()
    import sys
    for line in sys.stdin:
        command = json.loads(line)
        audio = (directory / command['file']).resolve()
        if audio.parent != directory or audio.suffix != '.wav' or not audio.is_file():
            raise ValueError('Invalid audio path')
        began = time.perf_counter()
        result = model.generate(str(audio), language='Chinese', max_tokens=2048,
                                batch_size=1, chunk_duration=30, prefill_step_size=512, verbose=False)
        print(json.dumps({'type': 'result', 'text': result.text,
                          'generate_seconds': round(time.perf_counter() - began, 3)}, ensure_ascii=False), flush=True)
        del result, command, audio  # Keep weights, not the previous user's transcript/result.
        mx.clear_cache()


if __name__ == '__main__':
    main()
