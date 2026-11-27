"""Deterministic offline export, independently retryable without any model call."""
import asyncio
import json
import logging

import httpx

from app.core.config import settings
from app.services.mobile_job_store import MobileLeaseLost
from app.services.task_workspace import workspace_store
from app.services.workspace_protocol import MAX_WIRE_BYTES

logger = logging.getLogger(__name__)


async def render_workspace(claim):
    transport = httpx.AsyncHTTPTransport(uds=settings.SANDBOX_RUNNER_SOCKET)
    async with asyncio.timeout(settings.WORKSPACE_EXPORT_TIMEOUT), httpx.AsyncClient(transport=transport,
            base_url='http://sandbox', timeout=settings.WORKSPACE_EXPORT_TIMEOUT) as client:
        async with client.stream('POST', '/workspace/render', json={'owner_id': str(claim['owner']),
                'run_id': str(claim['run_id']), 'generation': claim['generation'], 'payload': claim['payload']}) as response:
            response.raise_for_status()
            data = bytearray()
            async for chunk in response.aiter_bytes():
                data.extend(chunk)
                if len(data) > MAX_WIRE_BYTES:
                    raise ValueError('Workspace response exceeded limit')
            return json.loads(data)['files']


async def export_workspace(claim, store=None):
    store = store or workspace_store
    try:
        files = await render_workspace(claim)
        await store.publish(claim, files)
    except MobileLeaseLost:
        pass  # A newer generation or task deletion won. Never publish old files.
    except asyncio.CancelledError:
        raise  # Expired export leases are safe to retry: no paid model was invoked.
    except Exception as exc:
        logger.warning('任务文件导出未完成 run_id=%s reason=%s', claim['run_id'], type(exc).__name__)
        try:
            await store.failed(claim)
        except MobileLeaseLost:
            pass
