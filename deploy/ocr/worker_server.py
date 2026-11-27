"""Unix-socket OCR broker. No application credentials or network listener.

Mirrors deploy/asr/worker_server.py: the broker stays light and owns the MLX
child, so load / recognise / unload happen behind one supervised process and
only one child ever holds the weights.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import fcntl
import json
import os
import signal
import socket
import tempfile
import time
import uuid
from pathlib import Path


class OcrWorker:
    def __init__(self, args):
        self.args = args
        self.lock = asyncio.Lock()
        self.eviction = asyncio.Lock()
        self.child = self.directory = self.active = None
        self.loaded = False
        self.expires_at = 0
        self.load_seconds = None
        self.shutting_down = False

    async def stop_child(self):
        child, directory = self.child, self.directory
        self.child = self.directory = None
        self.loaded = False
        if child is not None:
            if child.returncode is None:
                try:
                    child.kill()
                except ProcessLookupError:
                    pass
            await child.wait()
        if directory is not None:
            directory.cleanup()

    async def unload(self):
        async with self.eviction:
            task = self.active
            if task is not None and task is not asyncio.current_task():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            await self.stop_child()

    async def read_event(self, kind):
        while True:
            line = await self.child.stdout.readline()
            if not line:
                raise RuntimeError("OCR child exited")
            try:
                event = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                continue
            if isinstance(event, dict) and event.get("type") == kind:
                return event

    async def ensure_loaded(self):
        if self.child is not None and self.child.returncode is None and self.loaded:
            return True
        await self.stop_child()
        self.directory = tempfile.TemporaryDirectory(prefix="career-ocr-resident-")
        env = {"PATH": os.defpath, "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
               "TOKENIZERS_PARALLELISM": "false", "PYTHONUNBUFFERED": "1", "TMPDIR": self.directory.name}
        self.child = await asyncio.create_subprocess_exec(
            self.args.python, str(Path(__file__).with_name("resident.py")),
            "--model", self.args.model, "--work-dir", self.directory.name,
            "--prompt", self.args.prompt, "--max-tokens", str(self.args.max_tokens),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, env=env, limit=128 * 1024)
        event = await self.read_event("ready")
        self.loaded, self.load_seconds = True, event["load_seconds"]
        return False

    def status(self):
        return {"service": "career-ocr-v1",
                "loaded": bool(self.loaded and self.child and self.child.returncode is None),
                "model_pid": self.child.pid if self.child and self.child.returncode is None else None,
                "busy": self.active is not None, "load_seconds": self.load_seconds}

    async def perform(self, command):
        async with self.lock:
            if self.shutting_down:
                raise RuntimeError("OCR service is shutting down")
            self.active = asyncio.current_task()
            try:
                timeout = self.args.load_timeout if command["cmd"] == "warm" else self.args.timeout
                async with asyncio.timeout(timeout):
                    reused = await self.ensure_loaded()
                    self.expires_at = time.monotonic() + min(
                        900, max(30, float(command.get("keep_alive", self.args.idle))))
                    if command["cmd"] == "warm":
                        return {**self.status(), "reused": reused}
                    data = base64.b64decode(command["image"], validate=True)
                    if not data or len(data) > self.args.max_bytes:
                        raise ValueError("Image size invalid")
                    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
                        raise ValueError("Image must be PNG")
                    name = uuid.uuid4().hex + ".png"
                    path = Path(self.directory.name) / name
                    try:
                        path.write_bytes(data)
                        payload = {"file": name}
                        if command.get("prompt"):
                            payload["prompt"] = command["prompt"]
                        self.child.stdin.write((json.dumps(payload) + "\n").encode())
                        await self.child.stdin.drain()
                        result = await self.read_event("result")
                        self.expires_at = time.monotonic() + self.args.idle
                        return {**result, "reused": reused, "model_pid": self.child.pid}
                    finally:
                        path.unlink(missing_ok=True)
            except BaseException:
                await asyncio.shield(self.stop_child())
                raise
            finally:
                self.active = None

    async def handle(self, reader, writer):
        try:
            async with asyncio.timeout(self.args.timeout + self.args.load_timeout + 10):
                async with asyncio.timeout(5):
                    line = await reader.readline()
                if len(line) > self.args.max_bytes * 4 // 3 + 2048:
                    raise ValueError("Request too large")
                command = json.loads(line)
                if command.get("cmd") == "status":
                    result = self.status()
                elif command.get("cmd") == "unload":
                    await self.unload()
                    result = self.status()
                elif command.get("cmd") in ("warm", "recognize"):
                    result = await self.perform(command)
                else:
                    raise ValueError("Unknown command")
                writer.write((json.dumps({"ok": True, **result}, ensure_ascii=False) + "\n").encode())
                await writer.drain()
        except Exception:
            writer.write(b'{"ok":false,"error":"OCR worker request failed"}\n')
            try:
                await writer.drain()
            except (ConnectionError, OSError):
                pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, OSError):
                pass

    async def reclaim(self):
        while True:
            await asyncio.sleep(1)
            if self.loaded and not self.lock.locked() and time.monotonic() >= self.expires_at:
                async with self.lock:
                    if time.monotonic() >= self.expires_at:
                        await self.stop_child()


async def serve(args):
    path = Path(args.socket)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_fd = os.open(str(path) + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if path.exists():
            with socket.socket(socket.AF_UNIX) as probe:
                probe.settimeout(0.2)
                try:
                    probe.connect(str(path))
                except OSError:
                    path.unlink()
                else:
                    raise RuntimeError("OCR socket is already occupied")
        worker = OcrWorker(args)
        server = await asyncio.start_unix_server(
            worker.handle, path=str(path), limit=args.max_bytes * 4 // 3 + 2048)
        os.chmod(path, 0o600)
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
        reclaim = asyncio.create_task(worker.reclaim())
        try:
            async with server:
                await stop.wait()
        finally:
            worker.shutting_down = True
            reclaim.cancel()
            await asyncio.gather(reclaim, return_exceptions=True)
            await worker.unload()
            path.unlink(missing_ok=True)
    finally:
        os.close(lock_fd)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument("--socket", required=True)
    parser.add_argument("--python", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--prompt", default="OCR")
    parser.add_argument("--max-tokens", type=int, default=4096)
    parser.add_argument("--idle", type=float, default=300)
    parser.add_argument("--timeout", type=float, default=180)
    parser.add_argument("--load-timeout", type=float, default=120)
    parser.add_argument("--max-bytes", type=int, default=8 * 1024**2)
    asyncio.run(serve(parser.parse_args()))


if __name__ == "__main__":
    main()
