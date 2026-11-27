"""Bounded container queue, owner fairness and cancelled grants."""
import asyncio
import base64
import sys
import uuid
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from deploy.sandbox import runner  # noqa: E402
from deploy.sandbox.admission import ContainerBusy, ContainerPool  # noqa: E402
from deploy.sandbox.workspace import router  # noqa: E402
from test_mcp_admission import Socket  # noqa: E402


@pytest.mark.asyncio
async def test_same_user_waiter_does_not_block_another_user():
    pool = ContainerPool(2, 1)
    a = await pool.acquire("a")
    waiting = asyncio.create_task(pool.acquire("a"))
    await asyncio.sleep(0)
    assert pool.waiting == 1
    b = await pool.acquire("b", .1)
    assert pool.available == 0 and not waiting.done()
    b.release()
    assert not waiting.done()
    a.release()
    next_a = await waiting
    next_a.release()
    next_a.release()  # Defensive idempotency cannot add an extra global slot.
    assert pool.available == 2 and pool.waiting == 0


@pytest.mark.asyncio
async def test_queue_has_global_and_per_user_bounds_and_cancel_frees_waiter():
    pool = ContainerPool(1, 1, 2, 1)
    active = await pool.acquire("a")
    a = asyncio.create_task(pool.acquire("a"))
    await asyncio.sleep(0)
    with pytest.raises(ContainerBusy):
        await pool.acquire("a")
    b = asyncio.create_task(pool.acquire("b"))
    await asyncio.sleep(0)
    with pytest.raises(ContainerBusy):
        await pool.acquire("c")
    assert pool.waiting == 2
    a.cancel()
    await asyncio.gather(a, return_exceptions=True)
    assert pool.waiting == 1
    active.release()
    (await b).release()
    assert pool.available == 1 and pool.waiting == 0


@pytest.mark.asyncio
async def test_timeout_and_cancel_racing_with_grant_do_not_leak_slots():
    pool = ContainerPool(1, 1)
    active = await pool.acquire("a")
    with pytest.raises(ContainerBusy):
        await pool.acquire("b", .01)
    assert pool.waiting == 0 and pool.available == 0
    waiting = asyncio.create_task(pool.acquire("b"))
    await asyncio.sleep(0)
    active.release()
    waiting.cancel()
    await asyncio.gather(waiting, return_exceptions=True)
    assert pool.available == 1 and pool.waiting == 0


@pytest.mark.asyncio
async def test_parse_mcp_and_workspace_share_the_same_bounded_pool(monkeypatch):
    pool = ContainerPool(1, 1)
    held = await pool.acquire("occupant")
    monkeypatch.setattr(runner, "container_slots", pool)
    monkeypatch.setattr(runner, "QUEUE_SECONDS", .01)
    monkeypatch.setattr(runner, "MCP_QUEUE_SECONDS", .01)
    monkeypatch.setattr(runner, "docker_connection", lambda *_, **kwargs: {"command": "fake", "args": ["run"], "env": {}})

    async def forbidden(*_, **kwargs):
        pytest.fail("No Docker launch or cleanup is allowed without a lease")

    monkeypatch.setattr(runner.asyncio, "create_subprocess_exec", forbidden)
    app = FastAPI()
    app.include_router(router(pool, forbidden, queue_timeout=.01))
    owner, run_id = str(uuid.uuid4()), str(uuid.uuid4())
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as client:
            response = await client.post("/workspace/render", json={"owner_id": owner, "run_id": run_id,
                                                                     "generation": 1, "payload": {}})
        assert response.status_code == 503
        parsed = await runner.parse(runner.ParseRequest(owner_id=owner, run_id=run_id, extension=".md",
                                        data=base64.b64encode(b"test").decode(), max_chars=100))
        result = "".join([part async for part in parsed.body_iterator])
        assert '"type": "busy"' in result
        socket = Socket()
        await runner.mcp(socket)
        assert socket.closed
        assert pool.available == 0 and pool.waiting == 0
    finally:
        held.release()


@pytest.mark.asyncio
async def test_workspace_cancellation_retains_lease_until_cleanup(monkeypatch):
    from types import SimpleNamespace
    pool = ContainerPool(1, 1)
    started, cleaning, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()
    cleanup_tasks = set()

    async def communicate(_):
        started.set()
        await asyncio.Event().wait()

    async def wait():
        return 0

    async def launch(*_, **kwargs):
        return SimpleNamespace(communicate=communicate, wait=wait, returncode=0)

    async def cleanup(_):
        cleaning.set()
        await finish.wait()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    app = FastAPI()
    app.include_router(router(pool, cleanup, cleanup_tasks))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as client:
        request = asyncio.create_task(client.post("/workspace/render", json={"owner_id": str(uuid.uuid4()),
            "run_id": str(uuid.uuid4()), "generation": 1, "payload": {}}))
        try:
            await asyncio.wait_for(started.wait(), 1)
            request.cancel()
            await asyncio.wait_for(cleaning.wait(), 1)
            request.cancel()
            await asyncio.gather(request, return_exceptions=True)
            assert pool.available == 0
        finally:
            finish.set()
            await asyncio.gather(*cleanup_tasks)
    assert pool.available == 1
