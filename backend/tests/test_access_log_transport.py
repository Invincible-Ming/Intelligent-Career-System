"""Exercise real Uvicorn HTTP/WS logging, including its non-propagating handlers."""
import asyncio
import socket
import sys

import httpx
import pytest
import websockets


@pytest.mark.asyncio
async def test_real_uvicorn_never_logs_capability_ticket():
    server = """
import sys
from contextlib import asynccontextmanager
from fastapi import FastAPI, WebSocket
from app.core.access_log import AccessLogMiddleware
from app.core.logging_setup import configure_logging
import uvicorn
@asynccontextmanager
async def lifespan(app):
    configure_logging(json_output=True)
    yield
app = FastAPI(lifespan=lifespan)
app.add_middleware(AccessLogMiddleware)
@app.get('/speech')
async def speech(): return {'ok': True}
@app.websocket('/live')
async def live(ws: WebSocket):
    await ws.accept()
    await ws.send_text('ok')
    await ws.close()
uvicorn.run(app, fd=int(sys.argv[1]), access_log=True)
"""
    ticket = "synthetic_ticket_must_never_appear_in_logs_" + "x" * 300
    with socket.socket() as bound:
        bound.bind(("127.0.0.1", 0))
        bound.listen()
        port = bound.getsockname()[1]
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", server, str(bound.fileno()), pass_fds=(bound.fileno(),),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        try:
            async with httpx.AsyncClient(trust_env=False, timeout=1) as client:
                for attempt in range(100):
                    try:
                        response = await client.get(f"http://127.0.0.1:{port}/speech?ticket={ticket}")
                        break
                    except httpx.TransportError:
                        if attempt == 99:
                            raise
                        await asyncio.sleep(.05)
                assert response.status_code == 200
            async with websockets.connect(f"ws://127.0.0.1:{port}/live?ticket={ticket}") as connection:
                assert await connection.recv() == "ok"
        finally:
            if proc.returncode is None:
                proc.terminate()
            try:
                output, _ = await asyncio.wait_for(proc.communicate(), 10)
            except TimeoutError:
                proc.kill()
                output, _ = await proc.communicate()
        logs = output.decode()
        assert ticket not in logs
        assert "synthetic_ticket" not in logs
        assert '[redacted]' in logs and 'WebSocket' in logs
