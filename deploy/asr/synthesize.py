"""Offline Qwen3-TTS synthesis. Run with the dedicated MLX environment.

The worker has no application credentials, no network and no database access.

Three modes:
  * single   — one WAV to --output, one JSON line on stdout
  * batch    — load once, synthesize every task in --batch tasks.json
  * serve    — long-lived: load once, answer NDJSON commands over a unix socket
               until idle, so voice switching never pays a cold start
"""
import argparse
import base64
import fcntl
import json
import os
import re
import signal
import socket
import time
import wave
from contextlib import nullcontext
from pathlib import Path

os.environ["HF_HUB_OFFLINE"] = "1"
os.environ["TRANSFORMERS_OFFLINE"] = "1"
os.environ["TOKENIZERS_PARALLELISM"] = "false"


def build_parser():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--text", default="")
    parser.add_argument("--voice", default="")
    parser.add_argument("--instruct", default="")
    parser.add_argument("--lang-code", default="auto")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--batch", type=Path, help="JSON array of {text, voice, output, ...}")
    parser.add_argument("--serve", type=Path, help="unix socket to serve requests on")
    parser.add_argument("--idle", type=int, default=1800, help="serve mode: exit after N idle seconds")
    parser.add_argument("--timeout", type=int, default=150)
    parser.add_argument("--memory-mode", choices=("optimized", "standard"), default="optimized")
    parser.add_argument("--streaming-interval", type=float, default=.48)
    parser.add_argument("--stream-events", action="store_true")
    return parser


def check_model(parser, model_dir: Path) -> Path:
    model_dir = model_dir.resolve()
    # LM Studio downloads only the root files; the codec lives in a subdirectory.
    missing = [name for name in ("model.safetensors",
                                 "speech_tokenizer/model.safetensors",
                                 "speech_tokenizer/config.json")
               if not (model_dir / name).is_file()]
    if missing:
        parser.error("Qwen3-TTS model is incomplete, missing: " + ", ".join(missing))
    return model_dir


def load_shared(args):
    """Load the preset model once per process."""
    import mlx.core as mx
    from qwen_tts_loader import load_preset_model

    mx.set_cache_limit(128 * 1024**2)
    started = time.perf_counter()
    model = load_preset_model(args.model.resolve(), low_memory=args.memory_mode == "optimized")
    return model, int(model.sample_rate), time.perf_counter() - started


_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？；!?;\n])")
_CLAUSE_SPLIT_RE = re.compile(r"(?<=[，,、：:])")
_UTTERANCE_MAX_CHARS = 85
_SYNTHESIS_SEED = 42
_SYNTHESIS_TEMPERATURE = 0.35
_SYNTHESIS_TOP_K = 12
_SYNTHESIS_TOP_P = 0.72
_SYNTHESIS_REPETITION_PENALTY = 1.15


def _append_piece(segments: list[str], current: str, piece: str, max_chars: int) -> str:
    if current and len(current) + len(piece) > max_chars:
        segments.append(current.strip())
        current = ""
    while len(piece) > max_chars:
        # Prefer breaking on whitespace near max_chars so English words are not split mid-word.
        cut = piece.rfind(" ", 0, max_chars + 1)
        if cut < max_chars // 2:
            cut = max_chars
        segments.append(piece[:cut].strip())
        piece = piece[cut:].lstrip()
    return current + piece


def split_utterances(text: str, max_chars: int = _UTTERANCE_MAX_CHARS) -> list[str]:
    """Split text into short sentences while merging tiny heading lines so prosody stays steady."""
    merged_lines: list[str] = []
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        # 短标题或无句末标点的短行如果单独合成，模型容易读出夸张播报腔且增加冷首包次数；
        # 在总长度允许时与下一行用逗号平滑衔接。
        if (merged_lines and not re.search(r"[。！？!?；;]$", merged_lines[-1])
                and len(merged_lines[-1]) < 30 and len(merged_lines[-1]) + 1 + len(line) <= max_chars):
            merged_lines[-1] = f"{merged_lines[-1]}，{line}"
        else:
            merged_lines.append(line)

    segments: list[str] = []
    for paragraph in merged_lines:
        current = ""
        for sentence in _SENTENCE_SPLIT_RE.split(paragraph):
            if not sentence or not sentence.strip():
                continue
            if len(sentence) <= max_chars:
                current = _append_piece(segments, current, sentence, max_chars)
                continue
            if current.strip():
                segments.append(current.strip())
                current = ""
            sub_current = ""
            for clause in _CLAUSE_SPLIT_RE.split(sentence):
                if not clause or not clause.strip():
                    continue
                sub_current = _append_piece(segments, sub_current, clause, max_chars)
            if sub_current.strip():
                segments.append(sub_current.strip())
        if current.strip():
            segments.append(current.strip())
    return [seg for seg in segments if seg]


def iter_audio(model, task, *, sample_rate: int, default_instruct: str,
               default_lang: str, mode: str, interval: float):
    """Yield PCM16 chunks for one task. Single source for every output mode."""
    import mlx.core as mx
    import numpy as np

    optimized = mode == "optimized"
    utterances = split_utterances(task["text"])
    pause_samples = int(sample_rate * 0.12)
    pause_pcm = b"\x00\x00" * pause_samples if pause_samples > 0 else b""
    instruct = task.get("instruct") or default_instruct or None
    lang_code = task.get("lang_code") or default_lang

    for index, utterance in enumerate(utterances):
        if index > 0 and pause_pcm:
            yield pause_pcm
        # Fix the per-segment seed and use conservative sampling so timbre and
        # speaking rate stay consistent across consecutive sentences.
        seed_fn = getattr(getattr(mx, "random", None), "seed", None)
        if callable(seed_fn):
            seed_fn(_SYNTHESIS_SEED)
        # Bound per-utterance generation (~12.5 codec tokens/sec; normal Chinese is ~3.5-4.5 chars/s
        # so 5 tokens/char already leaves ~40%+ headroom) and apply a repetition penalty.
        max_tokens = min(600, max(96, len(utterance) * 5 + 32))
        for result in model.generate(
            text=utterance, voice=task["voice"],
            instruct=instruct,
            lang_code=lang_code, verbose=False,
            stream=optimized, streaming_interval=interval,
            temperature=_SYNTHESIS_TEMPERATURE,
            top_k=_SYNTHESIS_TOP_K,
            top_p=_SYNTHESIS_TOP_P,
            max_tokens=max_tokens,
            repetition_penalty=_SYNTHESIS_REPETITION_PENALTY,
        ):
            mx.eval(result.audio)
            chunk = np.asarray(result.audio, dtype=np.float32).reshape(-1)
            if not chunk.size:
                continue
            if not np.isfinite(chunk).all():
                raise RuntimeError("Qwen3-TTS produced nonfinite audio")
            if int(getattr(result, "sample_rate", 0) or sample_rate) != sample_rate:
                raise RuntimeError("Qwen3-TTS changed sample rate during synthesis")
            yield (np.clip(chunk, -1, 1 - 1 / 32768) * 32768).astype('<i2').tobytes()


def speak(model, task, *, sample_rate: int, memorized, default_instruct: str,
          default_lang: str, mode: str, streaming_interval: float,
          stream_events: bool, write_file: bool = True) -> dict:
    """Synthesize one task. Emits NDJSON audio lines when stream_events is set."""
    import mlx.core as mx

    started = time.perf_counter()
    samples = chunks = 0
    first_chunk_seconds = None
    target = nullcontext()
    if write_file:
        output = Path(task["output"])
        output.parent.mkdir(parents=True, exist_ok=True)
        target = wave.open(str(output), "wb")
    with target as handle:
        if handle is not None:
            handle.setnchannels(1)
            handle.setsampwidth(2)
            handle.setframerate(sample_rate)
        for pcm in iter_audio(model, task, sample_rate=sample_rate,
                              default_instruct=default_instruct, default_lang=default_lang,
                              mode=mode, interval=streaming_interval):
            if first_chunk_seconds is None:
                first_chunk_seconds = time.perf_counter() - started
            if handle is not None:
                handle.writeframesraw(pcm)
            if stream_events:
                print(json.dumps({'type': 'audio', 'sample_rate': sample_rate,
                                  'pcm': base64.b64encode(pcm).decode('ascii')}), flush=True)
            samples += len(pcm) // 2
            chunks += 1
    if not samples:
        raise RuntimeError("Qwen3-TTS produced no audio")
    return {"type": "complete", "sample_rate": sample_rate, "samples": int(samples),
            "chunks": chunks, "voice": task["voice"], "memory_mode": mode,
            "has_encoder": model.speech_tokenizer.has_encoder,
            "load_seconds": round(memorized, 3),
            "generate_seconds": round(time.perf_counter() - started, 3),
            "first_chunk_seconds": round(first_chunk_seconds or 0, 3),
            "peak_metal_mib": round(mx.get_peak_memory() / 1024**2, 1)}


def serve(args):
    """Load on demand in a dedicated process and exit after genuine inactivity."""
    path = Path(args.serve)
    lock_fd = os.open(f"{path}.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if path.exists():
            with socket.socket(socket.AF_UNIX) as probe:
                probe.settimeout(.2)
                try:
                    probe.connect(str(path))
                except ConnectionRefusedError:
                    path.unlink(missing_ok=True)
                else:
                    raise RuntimeError("TTS socket is already occupied")
        _serve_loaded(args, path)
    finally:
        os.close(lock_fd)


def _serve_loaded(args, path):
    model, sample_rate, load_seconds = load_shared(args)
    # os._exit skips finally blocks, so the socket must be removed here or a
    # stale file would make clients think the worker is still alive.
    def _stop(*_):
        try:
            path.unlink()
        except OSError:
            pass
        os._exit(0)

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(path))
    os.chmod(str(path), 0o600)
    listener.listen(8)

    print(json.dumps({"type": "ready", "model": str(args.model), "sample_rate": sample_rate,
                      "load_seconds": round(load_seconds, 3)}), flush=True)
    deadline = time.monotonic() + args.idle
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            listener.settimeout(remaining)
            try:
                conn, _ = listener.accept()
            except TimeoutError:
                break  # idle: let the supervisor reclaim the memory
            except OSError:
                break
            try:
                if handle(conn, model, sample_rate, load_seconds, args):
                    deadline = time.monotonic() + args.idle
            except Exception:
                pass  # a broken client must not take the worker down
            finally:
                try:
                    conn.close()
                except OSError:
                    pass
    finally:
        listener.close()
        try:
            path.unlink()
        except OSError:
            pass


def handle(conn, model, sample_rate, load_seconds, args):
    import base64 as b64

    conn.settimeout(args.timeout)
    buffer = b""
    while b"\n" not in buffer:
        part = conn.recv(65536)
        if not part:
            return
        buffer += part
    try:
        command = json.loads(buffer.split(b"\n", 1)[0].decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        conn.sendall(b'{"type":"error","message":"bad_request"}\n')
        return

    if command.get("cmd") in ("status", "keepalive"):
        conn.sendall(json.dumps({"ok": True, "ready": True,
                                 "sample_rate": sample_rate}).encode() + b"\n")
        return command["cmd"] == "keepalive"

    text = str(command.get("text") or "").strip()
    voice = str(command.get("voice") or "").strip()
    if not text or not voice:
        conn.sendall(b'{"type":"error","message":"missing_text_or_voice"}\n')
        return

    started = time.perf_counter()
    samples = chunks = 0
    task = {"text": text, "voice": voice}
    if command.get("instruct") is not None:
        task["instruct"] = str(command["instruct"])
    if command.get("lang_code") is not None:
        task["lang_code"] = str(command["lang_code"])
    for pcm in iter_audio(model, task,
                          sample_rate=sample_rate, default_instruct=args.instruct,
                          default_lang=args.lang_code, mode=args.memory_mode,
                          interval=args.streaming_interval):
        conn.sendall(json.dumps({"type": "audio", "sample_rate": sample_rate,
                                 "pcm": b64.b64encode(pcm).decode("ascii")}).encode() + b"\n")
        samples += len(pcm) // 2
        chunks += 1
    if not samples:
        conn.sendall(b'{"type":"error","message":"no_audio"}\n')
        return
    conn.sendall(json.dumps({"type": "complete", "sample_rate": sample_rate,
                             "samples": samples, "chunks": chunks,
                             "generate_seconds": round(time.perf_counter() - started, 3),
                             "load_seconds": round(load_seconds, 3)}).encode() + b"\n")
    return True


def main():
    parser = build_parser()
    args = parser.parse_args()
    if not .32 <= args.streaming_interval <= 2.0:
        parser.error("streaming-interval must be between 0.32 and 2 seconds")
    if not args.serve and not args.batch and not (args.text and args.voice and args.output):
        parser.error("either --serve, --batch or --text/--voice/--output is required")

    args.model = check_model(parser, args.model)
    if args.serve:
        serve(args)
        return

    signal.alarm(max(1, args.timeout - 5))
    model, sample_rate, load_seconds = load_shared(args)

    if args.batch:
        tasks = json.loads(Path(args.batch).read_text(encoding="utf-8"))
        started = time.perf_counter()
        done = 0
        for task in tasks:
            try:
                speak(model, task, sample_rate=sample_rate, memorized=load_seconds,
                      default_instruct=args.instruct, default_lang=args.lang_code,
                      mode=args.memory_mode, streaming_interval=args.streaming_interval,
                      stream_events=False)
                done += 1
            except Exception as exc:  # one bad voice must not sink the batch
                print(json.dumps({"type": "task_error", "voice": task.get("voice"),
                                  "error": type(exc).__name__}), flush=True)
        print(json.dumps({"type": "batch", "done": done, "total": len(tasks),
                          "load_seconds": round(load_seconds, 3),
                          "seconds": round(time.perf_counter() - started, 3)},
                         ensure_ascii=False), flush=True)
        return

    result = speak(model, {"text": args.text, "voice": args.voice, "output": args.output},
                   sample_rate=sample_rate, memorized=load_seconds,
                   default_instruct=args.instruct, default_lang=args.lang_code,
                   mode=args.memory_mode, streaming_interval=args.streaming_interval,
                   stream_events=args.stream_events)
    print(json.dumps(result, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
