"""Serve the already-downloaded Ollama GGUF with llama.cpp; loopback only."""
from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from urllib.parse import urlparse

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))
os.chdir(BACKEND)

import httpx

from app.core.config import settings
from app.services.local_model_runtime import RERANKER_ALIAS
from app.services.local_models import rerank_headers


def command():
    binary = shutil.which('llama-server')
    if not binary:
        raise RuntimeError('请先安装本地运行时：brew install llama.cpp')
    url = urlparse(settings.QWEN_RERANK_URL)
    if url.hostname != '127.0.0.1' or url.scheme != 'http':
        raise RuntimeError('自动启动的重排服务只允许 http://127.0.0.1:端口')
    with httpx.Client(trust_env=False, timeout=15) as client:
        response = client.post(settings.OLLAMA_BASE_URL.rstrip('/') + '/api/show',
                               json={'model': settings.QWEN_RERANK_MODEL})
        response.raise_for_status()
    info = response.json()
    # Ollama's generated Modelfile resolves the blob even with a custom model directory.
    path = next((line.removeprefix('FROM ').strip().strip('"')
                 for line in info['modelfile'].splitlines() if line.startswith('FROM ')), '')
    if not Path(path).is_file() or info.get('model_info', {}).get('qwen3.pooling_type') != 4:
        raise RuntimeError('没有找到已下载的 Qwen rank GGUF，请检查 Ollama 模型目录')
    # Router starts without allocating model weights. Native inference is only
    # loaded by the scheduler's /rerank request and can be explicitly unloaded
    # before ASR/TTS. Keep exactly the downloaded GGUF, never download another.
    if any(char in settings.QWEN_RERANK_MODEL for char in '\r\n[]') or '\n' in path:
        raise RuntimeError('本地重排模型名称或路径无效')
    local = Path(__file__).resolve().parents[2] / 'deploy/.local'
    preset = local / 'qwen_reranker.ini'
    preset.write_text('version = 1\n[' + RERANKER_ALIAS + ']\nmodel = ' + path
                      + '\nload-on-startup = false\n')
    preset.chmod(0o600)
    return [binary, '--models-preset', str(preset), '--models-max', '1',
            '--host', '127.0.0.1', '--port', str(url.port or 8091), '--rerank',
            '--ctx-size', '4096', '--batch-size', '2048', '--ubatch-size', '512',
            '--parallel', '1', '--threads', '4', '--no-webui',
            '--sleep-idle-seconds', str(settings.QWEN_RERANK_IDLE_SECONDS),
            '--api-key-file', str(Path(__file__).resolve().parents[2] / 'deploy/.local/qwen_reranker.key')]


if __name__ == '__main__':
    rerank_headers()
    if '--print-command' in sys.argv:
        print(json.dumps(command()))
    else:
        args = command()
        os.execv(args[0], args)
