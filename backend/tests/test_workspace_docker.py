"""Opt-in real Docker path: RUN_WORKSPACE_DOCKER_TEST=1 pytest -q tests/test_workspace_docker.py."""
import asyncio
import json
import os
import uuid
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from test_task_workspace import seed

from app.services import workspace_runtime
from app.services.mcp_container_config import DOCKER_ENV
from app.services.task_workspace import WorkspaceStore, workspace_view


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv('RUN_WORKSPACE_DOCKER_TEST') != '1', reason='Requires built workspace image and Docker')
async def test_real_container_export_persist_restart_and_download(db, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    from deploy.sandbox.admission import ContainerPool
    from deploy.sandbox.workspace import router
    store, owner, _, run_id = await seed(db)
    await store.enqueue(owner, run_id)
    claim = await store.claim_next()
    args_seen = []
    real_exec = asyncio.create_subprocess_exec
    async def tracked(*args, **kwargs):
        args_seen.append(args)
        return await real_exec(*args, **kwargs)
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', tracked)
    async def cleanup(name):
        process = await real_exec('docker', 'rm', '-f', name, env=DOCKER_ENV,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        await process.wait()
    app = FastAPI()
    app.include_router(router(ContainerPool(1, 1), cleanup))
    transport = httpx.ASGITransport(app=app)
    monkeypatch.setattr(workspace_runtime.httpx, 'AsyncHTTPTransport', lambda **_: transport)
    await workspace_runtime.export_workspace(claim, store)
    async with db() as session:
        result = await workspace_view(session, owner, run_id)
        assert result['status'] == 'ready', result
        assert len(result['files']) == 4
    assert await WorkspaceStore(db).claim_next() is None
    args = next(args for args in args_seen if args[:2] == ('docker', 'run'))
    for flag in ('--network=none', '--read-only', '--user=10001:10001', '--memory=128m',
                 '--cap-drop=ALL', '--pids-limit=32', '--security-opt=no-new-privileges:true'):
        assert flag in args
    assert '--volume' not in args and '-v' not in args and '--mount' not in args and '-e' not in args
    name = args[args.index('--name') + 1]
    check = await real_exec('docker', 'ps', '-aq', '--filter', 'name=' + name, env=DOCKER_ENV,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    output, _ = await check.communicate()
    assert output.strip() == b''
    print(json.dumps({'status': result['status'], 'files': len(result['files']), 'container_removed': True}))


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv('RUN_WORKSPACE_DOCKER_TEST') != '1', reason='Requires built workspace image and Docker')
async def test_real_parallel_containers_queue_and_release(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    from deploy.sandbox.admission import ContainerPool
    from deploy.sandbox.workspace import router
    from test_task_workspace import payload
    pool = ContainerPool(2, 1)
    real_exec = asyncio.create_subprocess_exec
    launches, peaks = [], []

    async def tracked(*args, **kwargs):
        if args[:2] == ('docker', 'run'):
            launches.append(args[args.index('--name') + 1])
            peaks.append(pool.total - pool.available)
            assert max(pool._active.values()) <= 1
        return await real_exec(*args, **kwargs)

    async def cleanup(name):
        process = await real_exec('docker', 'rm', '-f', name, env=DOCKER_ENV,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        await process.wait()

    monkeypatch.setattr(asyncio, 'create_subprocess_exec', tracked)
    app = FastAPI()
    app.include_router(router(pool, cleanup))
    a, b, c = (str(uuid.uuid4()) for _ in range(3))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test', timeout=30) as client:
        responses = await asyncio.gather(*(client.post('/workspace/render', json={
            'owner_id': owner, 'run_id': str(uuid.uuid4()), 'generation': 1, 'payload': payload(),
        }) for owner in (a, a, a, b, b, c)))
    assert all(response.status_code == 200 for response in responses)
    assert len(launches) == 6 and max(peaks) == 2
    assert pool.available == 2 and pool.waiting == 0
    for name in launches:
        check = await real_exec('docker', 'ps', '-aq', '--filter', 'name=' + name, env=DOCKER_ENV,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        output, _ = await check.communicate()
        assert check.returncode == 0 and not output.strip()
