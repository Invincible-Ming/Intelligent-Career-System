"""Resident ASR lifetime, eviction and background scheduling, without MLX weights."""
import asyncio
import base64
import importlib.util
import io
import json
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.services import asr_resident, local_model_runtime

spec = importlib.util.spec_from_file_location('test_asr_worker_server',
    Path(__file__).resolve().parents[2] / 'deploy/asr/worker_server.py')
worker_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker_module)
AsrWorker = worker_module.AsrWorker

def audio():
    data = io.BytesIO()
    with wave.open(data, 'wb') as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16000)
        wav.writeframes(b'\0\0' * 1600)
    return data.getvalue()


@pytest.fixture
def worker(monkeypatch):
    processes = []
    args = SimpleNamespace(python='test-python', model='test-model', idle=300,
                           timeout=3, load_timeout=3, max_bytes=1024**2, max_seconds=120)
    instance = AsrWorker(args)

    async def spawn(*command, **kwargs):
        assert not any(key.endswith('API_KEY') or key == 'DATABASE_URL' for key in kwargs['env'])
        process = SimpleNamespace(returncode=None, pid=100 + len(processes), stdout=asyncio.StreamReader(), killed=asyncio.Event())
        process.stdout.feed_data(b'{"type":"ready","load_seconds":0.1}\n')

        def write(line):
            request = json.loads(line)
            directory = Path(command[command.index('--work-dir') + 1])
            assert (directory / request['file']).is_file()
            process.stdout.feed_data(b'{"type":"result","text":"test transcript"}\n')

        async def drain():
            pass

        def kill():
            process.returncode = -9
            process.stdout.feed_eof()
            process.killed.set()

        async def wait():
            return process.returncode

        process.stdin = SimpleNamespace(write=write, drain=drain)
        process.kill, process.wait = kill, wait
        processes.append(process)
        return process

    monkeypatch.setattr(worker_module.asyncio, 'create_subprocess_exec', spawn)
    return instance, processes


@pytest.mark.asyncio
async def test_warm_then_transcribe_reuses_one_child_and_evicts_cleanly(worker):
    instance, processes = worker
    warmed = await instance.perform({'cmd': 'warm'})
    assert warmed['loaded'] and not warmed['reused']
    directory = Path(instance.directory.name)
    result = await instance.perform({'cmd': 'transcribe', 'audio': base64.b64encode(audio()).decode()})
    assert result['reused'] and result['model_pid'] == warmed['model_pid']
    assert result['text'] == 'test transcript' and len(processes) == 1
    await instance.unload()
    assert processes[0].returncode == -9 and not directory.exists()
    assert not instance.status()['loaded'] and instance.status()['model_pid'] is None
    again = await instance.perform({'cmd': 'warm'})
    assert not again['reused'] and len(processes) == 2
    await instance.unload()


@pytest.mark.asyncio
async def test_unload_interrupts_loading_and_reaps_child(worker, monkeypatch):
    instance, processes = worker
    entered = asyncio.Event()

    async def blocked(_):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(instance, 'read_event', blocked)
    task = asyncio.create_task(instance.perform({'cmd': 'warm'}))
    await entered.wait()
    await instance.unload()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert processes[0].returncode == -9 and not instance.loaded and instance.active is None


@pytest.mark.asyncio
async def test_idle_reclamation_releases_loaded_weights(worker):
    instance, processes = worker
    await instance.perform({'cmd': 'warm'})
    instance.expires_at = 0
    reclaim = asyncio.create_task(instance.reclaim())
    try:
        await asyncio.wait_for(processes[0].killed.wait(), 2)
        assert processes[0].returncode == -9
    finally:
        reclaim.cancel()
        await asyncio.gather(reclaim, return_exceptions=True)
        await instance.unload()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'kind,recovering,expected',
    [
        ('asr', False, False),
        ('tts', False, False),
        ('tts', True, True),
        ('embedding', False, True),
        ('rerank', False, True),
    ],
)
async def test_scheduler_preserves_asr_for_speech_models(kind, recovering, expected, monkeypatch):
    calls = []

    async def unload():
        calls.append(1)

    async def no_http(*_):
        pass

    monkeypatch.setattr(asr_resident, 'unload', unload)
    monkeypatch.setattr(local_model_runtime, 'unload_embedding', no_http)
    monkeypatch.setattr(local_model_runtime, 'unload_reranker', no_http)
    await local_model_runtime.prepare_runtime(kind, recovering=recovering)
    assert bool(calls) == expected


@pytest.mark.asyncio
async def test_preparation_coalesces_requests_and_app_shutdown_cancels_it(monkeypatch):
    from contextlib import asynccontextmanager

    from app.services import local_inference
    assert asr_resident._warming is None
    calls, entered = [], asyncio.Event()

    @asynccontextmanager
    async def slot(*_, **kwargs):
        yield

    async def request(command, **kwargs):
        calls.append(command)
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(asr_resident, 'available', lambda: True)
    monkeypatch.setattr(settings, 'ASR_PRELOAD_AFTER_TTS', True)
    monkeypatch.setattr(asr_resident, 'request', request)
    monkeypatch.setattr(local_inference, 'local_inference', slot)
    asr_resident.prepare_after_tts(250)
    await entered.wait()
    asr_resident.prepare_after_tts(100)
    assert len(calls) == 1
    assert calls[0]['keep_alive'] >= 250 + settings.ASR_MAX_AUDIO_SECONDS
    await asr_resident.close()
    assert asr_resident._warming is None
