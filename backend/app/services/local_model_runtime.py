"""Unload only this project's idle HTTP models before handing memory to another.

The caller must hold the shared native-inference lease. Router health/model
listing do not load weights. Neither process suspension nor model-file deletion
is used: Ollama unloads the embedding model, llama.cpp unloads its model child.
"""
import asyncio

import httpx

from app.core.config import settings

RERANKER_ALIAS = 'career-qwen-reranker'


async def _embedding_loaded(client):
    try:
        response = await client.get(settings.OLLAMA_BASE_URL.rstrip('/') + '/api/ps')
    except httpx.ConnectError:
        return False
    response.raise_for_status()
    return any(row.get('name') in (settings.OLLAMA_EMBEDDING_MODEL,
                                   settings.OLLAMA_EMBEDDING_MODEL + ':latest')
               for row in response.json().get('models', []))


async def unload_embedding(client):
    if settings.EMBEDDING_PROVIDER != 'ollama' or not await _embedding_loaded(client):
        return
    response = await client.post(settings.OLLAMA_BASE_URL.rstrip('/') + '/api/embed', json={
        'model': settings.OLLAMA_EMBEDDING_MODEL, 'input': [], 'keep_alive': 0})
    response.raise_for_status()
    while await _embedding_loaded(client):  # noqa: ASYNC110 - poll external engine's unload acknowledgement
        await asyncio.sleep(.1)


async def _reranker_status(client):
    from app.services.local_models import rerank_headers

    try:
        response = await client.get(settings.QWEN_RERANK_URL.rstrip('/') + '/models', headers=rerank_headers())
    except httpx.ConnectError:
        return 'offline'
    response.raise_for_status()
    for row in response.json().get('data', []):
        if row.get('id') == RERANKER_ALIAS:
            status = row.get('status', {}).get('value')
            if status is None:
                break
            return status
    raise RuntimeError('本地重排服务需要使用新版路由模式启动，请重启项目本地模型服务')


async def unload_reranker(client):
    from app.services.local_models import rerank_headers

    if settings.RERANKER_PROVIDER != 'qwen':
        return
    status = await _reranker_status(client)
    if status in ('offline', 'unloaded', 'sleeping'):
        return
    response = await client.post(settings.QWEN_RERANK_URL.rstrip('/') + '/models/unload',
                                 json={'model': RERANKER_ALIAS}, headers=rerank_headers())
    response.raise_for_status()
    while await _reranker_status(client) not in ('offline', 'unloaded', 'sleeping'):  # noqa: ASYNC110
        await asyncio.sleep(.1)


async def prepare_runtime(kind, *, recovering=False):
    from app.services import asr_resident

    async with asyncio.timeout(settings.LOCAL_INFERENCE_HANDOFF_TIMEOUT):
        # ASR and TTS both keep a resident model; only the other kinds reclaim
        # that memory. Retrieval models are still handed off as before.
        if kind not in ('asr', 'tts') or recovering:
            await asr_resident.unload()
        async with httpx.AsyncClient(trust_env=False, timeout=settings.LOCAL_INFERENCE_HANDOFF_TIMEOUT) as client:
            # Default to one resident model on 8 GB hosts. Larger-memory hosts
            # may opt into keeping both retrieval models warm between searches.
            retrieval = kind in ('embedding', 'rerank') and settings.LOCAL_INFERENCE_KEEP_RETRIEVAL_WARM
            if (kind != 'embedding' and not retrieval) or recovering:
                await unload_embedding(client)
            if (kind != 'rerank' and not retrieval) or recovering:
                await unload_reranker(client)


async def recover_runtime(kind):
    """On timeout/disconnect, confirm the active HTTP model stopped before reuse."""
    async with asyncio.timeout(settings.LOCAL_INFERENCE_HANDOFF_TIMEOUT):
        if kind == 'tts':
            from app.services import tts_resident
            await tts_resident.close()
            return
        async with httpx.AsyncClient(trust_env=False, timeout=settings.LOCAL_INFERENCE_HANDOFF_TIMEOUT) as client:
            if kind == 'asr':
                from app.services import asr_resident
                await asr_resident.unload()
            elif kind == 'embedding':
                await unload_embedding(client)
            elif kind == 'rerank':
                await unload_reranker(client)
