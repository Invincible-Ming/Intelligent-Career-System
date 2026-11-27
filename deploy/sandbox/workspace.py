"""Private-socket endpoint, fixed image/operation, no arbitrary Docker arguments."""
import asyncio
import hashlib
import json
import time
import uuid

from deploy.sandbox.admission import ContainerBusy
from deploy.sandbox.audit import _write
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from app.services.mcp_container_config import DOCKER_ENV
from app.services.workspace_protocol import MAX_WIRE_BYTES, verify_export

IMAGE = 'career-task-workspace:1'


class RenderRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    owner_id: uuid.UUID
    run_id: uuid.UUID
    generation: int = Field(ge=1, le=2147483647)
    payload: dict


def router(slots, cleanup, cleanup_tasks=None, queue_timeout=15):
    cleanup_tasks = cleanup_tasks if cleanup_tasks is not None else set()
    routes = APIRouter()

    @routes.post('/workspace/render')
    async def render(request: RenderRequest):
        raw = json.dumps(request.payload, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode() + b'\n'
        if len(raw) > MAX_WIRE_BYTES:
            raise HTTPException(413, 'Workspace request too large')
        name, started = 'career-workspace-' + uuid.uuid4().hex, time.monotonic()
        owner_hash = hashlib.sha256(request.owner_id.bytes).hexdigest()[:24]
        fields = {'run_id': str(request.run_id), 'owner_hash': owner_hash, 'generation': request.generation}
        process, lease = None, None
        try:
            lease = await slots.acquire(str(request.owner_id), queue_timeout)
            async with asyncio.timeout(25):
                _write('workspace_start', fields)
                args = ['docker', 'run', '--rm', '-i', '--pull=never', '--name', name,
                    '--label=career.sandbox=workspace', '--label=career.owner=' + owner_hash,
                    '--label=career.run=' + str(request.run_id), '--network=none', '--read-only',
                    '--user=10001:10001', '--cap-drop=ALL', '--security-opt=no-new-privileges:true',
                    '--memory=128m', '--cpus=0.5', '--pids-limit=32',
                    '--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=16m', '--log-driver=none', IMAGE]
                process = await asyncio.create_subprocess_exec(*args, env=DOCKER_ENV,
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL, limit=MAX_WIRE_BYTES + 1)
                output, _ = await process.communicate(raw)
                if process.returncode or len(output) > MAX_WIRE_BYTES:
                    raise ValueError('Invalid workspace response')
                result = json.loads(output)
                if result.get('version') not in (1, 2):
                    raise ValueError('Unsupported workspace version')
                verify_export(request.payload, result.get('files'))
                _write('workspace_result', {**fields, 'duration_ms': round((time.monotonic() - started) * 1000)})
                return result
        except ContainerBusy:
            raise HTTPException(503, 'Workspace container queue is busy; retry later', headers={'Retry-After': '5'}) from None
        except asyncio.CancelledError:
            _write('workspace_cancel', fields)
            raise
        except Exception as exc:
            _write('workspace_error', {**fields, 'error_type': type(exc).__name__})
            raise HTTPException(503, 'Workspace export unavailable') from None
        finally:
            if lease is not None:
                async def finish():
                    try:
                        await cleanup(name)
                        if process is not None:
                            if process.returncode is None:
                                process.kill()
                            await process.wait()
                    finally:
                        lease.release()
                task = asyncio.create_task(finish())
                cleanup_tasks.add(task)
                task.add_done_callback(cleanup_tasks.discard)
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    pass  # Cleanup retains admission after HTTP disconnect.

    return routes
