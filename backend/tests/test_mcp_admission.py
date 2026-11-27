"""The trusted runner must not launch MCP containers past the shared limit."""
import asyncio
import base64
import json
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from deploy.sandbox import runner  # noqa: E402
from deploy.sandbox.admission import ContainerPool  # noqa: E402


class Socket:
    closed = False

    async def accept(self):
        pass

    async def receive_text(self):
        return json.dumps({"mode": "search", "owner_id": str(uuid.uuid4()), "run_id": None})

    async def receive_bytes(self):
        await asyncio.Event().wait()

    async def send_bytes(self, _):
        pass

    async def close(self, **kwargs):
        self.closed = True


@pytest.fixture
def admission(monkeypatch):
    monkeypatch.setattr(runner, "container_slots", ContainerPool(1, 1))
    monkeypatch.setattr(runner, "MCP_QUEUE_SECONDS", .05)
    monkeypatch.setattr(runner, "docker_connection", lambda *_, **kwargs: {
        "command": "fake-docker", "args": ["run", "image"], "env": {},
    })
    return runner


@pytest.mark.asyncio
async def test_wait_timeout_does_not_launch_or_release_unowned_slot(admission, monkeypatch):
    launches = []

    async def launch(*args, **kwargs):
        launches.append(args)

    monkeypatch.setattr(runner.asyncio, "create_subprocess_exec", launch)
    held = await runner.container_slots.acquire("other")
    socket = Socket()
    await runner.mcp(socket)
    assert not launches and socket.closed
    assert (runner.container_slots.available == 0) and runner.container_slots.waiting == 0
    held.release()


@pytest.mark.asyncio
async def test_launch_failure_and_cancellation_release_after_cleanup(admission, monkeypatch):
    cleaned = []

    async def launch(*args, **kwargs):
        raise OSError("simulated startup failure")

    async def cleanup(name):
        cleaned.append(name)

    monkeypatch.setattr(runner.asyncio, "create_subprocess_exec", launch)
    monkeypatch.setattr(runner, "cleanup", cleanup)
    await runner.mcp(Socket())
    assert len(cleaned) == 1 and runner.container_slots.available == 1


@pytest.mark.asyncio
async def test_cancelled_container_keeps_slot_until_cleanup_finishes(admission, monkeypatch):
    monkeypatch.setattr(runner, "MCP_QUEUE_SECONDS", 5)
    launches = []
    in_cleanup, finish_cleanup = asyncio.Event(), asyncio.Event()

    async def blocked():
        await asyncio.Event().wait()

    async def waited():
        return 0

    async def launch(*args, **kwargs):
        launches.append(args)
        return SimpleNamespace(stdout=SimpleNamespace(readline=blocked), wait=waited)

    async def cleanup(_):
        in_cleanup.set()
        await finish_cleanup.wait()

    monkeypatch.setattr(runner.asyncio, "create_subprocess_exec", launch)
    monkeypatch.setattr(runner, "cleanup", cleanup)
    first = asyncio.create_task(runner.mcp(Socket()))
    second = None
    try:
        for _ in range(100):
            if launches:
                break
            await asyncio.sleep(.005)
        assert len(launches) == 1
        first.cancel()
        await asyncio.wait_for(in_cleanup.wait(), 1)
        second = asyncio.create_task(runner.mcp(Socket()))
        await asyncio.sleep(.03)
        assert len(launches) == 1 and (runner.container_slots.available == 0)
        finish_cleanup.set()
        for _ in range(100):
            if len(launches) == 2:
                break
            await asyncio.sleep(.005)
        assert len(launches) == 2
    finally:
        finish_cleanup.set()
        first.cancel()
        if second:
            second.cancel()
        await asyncio.gather(*(t for t in (first, second) if t), return_exceptions=True)
        if runner.cleanup_tasks:
            await asyncio.gather(*runner.cleanup_tasks)
    assert runner.container_slots.available == 1 and runner.container_slots.waiting == 0


@pytest.mark.asyncio
async def test_parse_disconnect_keeps_slot_until_detached_cleanup(admission, monkeypatch):
    in_cleanup, finish_cleanup = asyncio.Event(), asyncio.Event()
    process = SimpleNamespace(returncode=0)

    async def noop(*_):
        pass

    async def wait():
        return 0

    process.stdin = SimpleNamespace(write=lambda _: None, drain=noop)
    process.wait = wait

    async def launch(*args, **kwargs):
        return process

    async def cleanup(_):
        in_cleanup.set()
        await finish_cleanup.wait()

    monkeypatch.setattr(runner.asyncio, "create_subprocess_exec", launch)
    monkeypatch.setattr(runner, "cleanup", cleanup)
    response = await runner.parse(runner.ParseRequest(owner_id=uuid.uuid4(), run_id=uuid.uuid4(),
        extension=".md", data=base64.b64encode(b"sample").decode(), max_chars=100))
    assert '"type": "start"' in await response.body_iterator.__anext__()
    closing = asyncio.create_task(response.body_iterator.aclose())
    try:
        await asyncio.wait_for(in_cleanup.wait(), 1)
        closing.cancel()
        await asyncio.gather(closing, return_exceptions=True)
        assert (runner.container_slots.available == 0)
    finally:
        finish_cleanup.set()
        await asyncio.gather(*runner.cleanup_tasks)
    assert runner.container_slots.available == 1


@pytest.mark.asyncio
async def test_docker_unavailable_cannot_be_mistaken_for_completed_cleanup(admission, monkeypatch):
    available = False
    inspected = asyncio.Event()

    async def launch(*args, **kwargs):
        if args[0] == "fake-docker":
            raise OSError("simulated launch failure")
        if args[1] == "rm":
            async def waited():
                return 0 if available else 1
            return SimpleNamespace(wait=waited, returncode=0 if available else 1)
        async def communicate():
            inspected.set()
            return b"", None
        return SimpleNamespace(communicate=communicate, returncode=1)

    monkeypatch.setattr(runner.asyncio, "create_subprocess_exec", launch)
    task = asyncio.create_task(runner.mcp(Socket()))
    try:
        await asyncio.wait_for(inspected.wait(), 1)
        assert (runner.container_slots.available == 0) and not task.done()
    finally:
        available = True
        await asyncio.wait_for(task, 3)
    assert runner.container_slots.available == 1
