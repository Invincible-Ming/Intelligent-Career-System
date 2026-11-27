"""Bounded read-write document rendering & layout verification in the Docker workspace."""
from __future__ import annotations

import asyncio
import json
import logging
import uuid

import httpx
from fastapi import HTTPException
from sqlalchemy import delete, select

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.models import ChatArtifact
from app.services.workspace_protocol import (
    MAX_WIRE_BYTES,
    VERSION_RICH,
    validate_document_spec,
    verify_export,
)

logger = logging.getLogger(__name__)


async def _render_in_sandbox(owner_id: uuid.UUID, scope_id: uuid.UUID, payload: dict) -> dict:
    transport = httpx.AsyncHTTPTransport(uds=settings.SANDBOX_RUNNER_SOCKET)
    async with asyncio.timeout(settings.WORKSPACE_EXPORT_TIMEOUT), httpx.AsyncClient(
        transport=transport, base_url='http://sandbox', timeout=settings.WORKSPACE_EXPORT_TIMEOUT
    ) as client:
        async with client.stream(
            'POST',
            '/workspace/render',
            json={
                'owner_id': str(owner_id),
                'run_id': str(scope_id),
                'generation': 1,
                'payload': payload,
            },
        ) as response:
            response.raise_for_status()
            data = bytearray()
            async for chunk in response.aiter_bytes():
                data.extend(chunk)
                if len(data) > MAX_WIRE_BYTES:
                    raise ValueError('Workspace response exceeded limit')
            return json.loads(data)


async def build_and_verify_document(
    *,
    owner_id: str | uuid.UUID,
    conversation_id: str | uuid.UUID,
    scope_id: str | uuid.UUID,
    spec: dict,
    session_factory=AsyncSessionLocal,
    render_fn=None,
) -> tuple[dict, list[dict]]:
    """Render DOCX/PDF inside career-task-workspace:1, verify bytes/pages, and persist downloads."""
    owner_uuid = uuid.UUID(str(owner_id))
    conv_uuid = uuid.UUID(str(conversation_id))
    scope_uuid = uuid.UUID(str(scope_id))
    clean_spec = validate_document_spec(spec)
    payload = {'version': VERSION_RICH, 'action': 'build_document', 'spec': clean_spec}
    runner = render_fn or _render_in_sandbox
    raw_result = await runner(owner_uuid, scope_uuid, payload)
    encoded_files = raw_result.get('files')
    decoded = verify_export(payload, encoded_files)
    by_path = {item['path']: item for item in decoded}
    verification = json.loads(by_path['artifacts/verification.json']['data'])

    downloadables = [
        item for item in decoded
        if item['path'] in ('artifacts/document.docx', 'artifacts/document.pdf', 'artifacts/document.md')
    ]
    artifact_rows = []
    async with session_factory() as session:
        # Keep only the latest revision for this turn/scope so retries replace stale layouts cleanly.
        await session.execute(
            delete(ChatArtifact).where(
                ChatArtifact.owner_id == owner_uuid,
                ChatArtifact.conversation_id == conv_uuid,
                ChatArtifact.scope_id == scope_uuid,
            )
        )
        for item in downloadables:
            artifact_id = uuid.uuid5(scope_uuid, f"{conv_uuid}:{item['path']}")
            row = ChatArtifact(
                id=artifact_id,
                owner_id=owner_uuid,
                conversation_id=conv_uuid,
                scope_id=scope_uuid,
                title=clean_spec['title'],
                path=item['path'],
                media_type=item['media_type'],
                sha256=item['sha256'],
                size=item['size'],
                verification=verification,
                data=item['data'],
            )
            session.add(row)
            filename = clean_spec['title'][:40].replace('/', '_') + '.' + item['path'].rsplit('.', 1)[-1]
            artifact_rows.append({
                'id': str(artifact_id),
                'path': item['path'],
                'filename': filename,
                'title': clean_spec['title'],
                'media_type': item['media_type'],
                'size': item['size'],
                'sha256': item['sha256'],
                'verification': verification,
            })
        await session.commit()

    status = str(verification.get('status') or 'passed')
    tool_output = {
        'status': status,
        'title': clean_spec['title'],
        'verification': verification,
        'artifacts': [
            {k: v for k, v in row.items() if k in ('id', 'path', 'filename', 'size', 'sha256')}
            for row in artifact_rows
        ],
    }
    if status == 'layout_overflow':
        tool_output['hint'] = (
            '生成的 PDF 超出目标页数限制，请精简经历要点或合并重复表述后再次调用 '
            'sandbox_workspace_document 重新排版。'
        )
    elif status == 'passed':
        tool_output['hint'] = '文件已在无网沙箱生成并通过校验，用户可在消息下方直接下载 Word / PDF。'
    return tool_output, artifact_rows


async def download_chat_artifact(session, owner_id: uuid.UUID, artifact_id: uuid.UUID):
    row = (
        await session.execute(
            select(
                ChatArtifact.path,
                ChatArtifact.title,
                ChatArtifact.media_type,
                ChatArtifact.sha256,
                ChatArtifact.data,
            ).where(ChatArtifact.id == artifact_id, ChatArtifact.owner_id == owner_id)
        )
    ).one_or_none()
    if row is None:
        raise HTTPException(404, '生成的沙箱文件不存在或不可访问')
    return row
