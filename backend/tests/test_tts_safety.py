"""TTS regressions. All synthesis is fake; no MLX weights or paid API calls."""
import asyncio
import io
import runpy
import sys
import tempfile
import uuid
import wave
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api.mock_interview_api import _speech_for_connection
from app.core.config import settings
from app.core.limits import operation_timeout
from app.services import tts
from app.services.qwen_tts import WORKER


@pytest.mark.asyncio
async def test_resident_reuses_worker_until_interview_heartbeat_stops(monkeypatch, tmp_path):
    from app.services import tts_resident

    script = tmp_path / 'fake_tts.py'
    script.write_text(
        'import runpy\n'
        f'worker = runpy.run_path({str(WORKER)!r})\n'
        'worker["serve"].__globals__["load_shared"] = lambda args: (None, 24000, 0)\n'
        'worker["serve"].__globals__["iter_audio"] = lambda *args, **kwargs: iter([b"\\x01\\x00"])\n'
        'worker["serve"](worker["build_parser"]().parse_args())\n',
    )
    monkeypatch.setattr(tts_resident, 'WORKER', script)
    monkeypatch.setattr(settings, 'QWEN_TTS_PYTHON', sys.executable)
    monkeypatch.setattr(settings, 'TTS_RESIDENT_ENABLED', True)
    monkeypatch.setattr(settings, 'TTS_RESIDENT_IDLE_SECONDS', 2)
    with tempfile.TemporaryDirectory(prefix='tts-test-', dir='/tmp') as directory:
        path = Path(directory) / 'worker.sock'
        monkeypatch.setattr(settings, 'TTS_WORKER_SOCKET', str(path))
        try:
            await tts_resident.keep_warm()
            assert not path.exists() and tts_resident._worker is None
            await tts_resident.ensure_started()
            worker = tts_resident._worker
            assert (await tts_resident.synthesize('你好', 'serena')).startswith(b'RIFF')
            await asyncio.sleep(1.1)
            await tts_resident.keep_warm()
            await asyncio.sleep(1.1)
            assert worker.returncode is None and path.is_socket()
            await tts_resident.ensure_started()
            assert tts_resident._worker is worker
            assert await asyncio.wait_for(worker.wait(), 3) == 0 and not path.exists()
            await tts_resident.ensure_started()
            assert tts_resident._worker is not worker and path.is_socket()
        finally:
            await tts_resident.close()


@pytest.fixture
def wav():
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(24000)
        audio.writeframes(b"\0\0" * 24)
    return buffer.getvalue()


@pytest.fixture(autouse=True)
def isolated_tts(monkeypatch, tmp_path):
    monkeypatch.setattr(tts, "provider", lambda: "mimo")
    monkeypatch.setattr(settings, "TTS_CACHE_DIR", str(tmp_path))
    tts._AUDIO_CACHE.clear()
    assert not tts._INFLIGHT
    yield
    assert not tts._INFLIGHT
    tts._AUDIO_CACHE.clear()


def test_synthesis_worker_writes_streamed_pcm_to_wav(monkeypatch, tmp_path):
    mlx = ModuleType("mlx")
    core = ModuleType("mlx.core")
    core.get_peak_memory = lambda: 0
    mlx.core = core
    monkeypatch.setitem(sys.modules, "mlx", mlx)
    monkeypatch.setitem(sys.modules, "mlx.core", core)
    speak = runpy.run_path(str(WORKER))["speak"]
    pcm = b"\x01\x00\xff\xff"
    monkeypatch.setitem(speak.__globals__, "iter_audio", lambda *a, **kw: iter([pcm, pcm]))
    path = tmp_path / "speech.wav"
    model = SimpleNamespace(speech_tokenizer=SimpleNamespace(has_encoder=False))
    result = speak(model, {"output": path, "voice": "vivian"}, sample_rate=24000, memorized=0,
                   default_instruct="", default_lang="chinese", mode="optimized",
                   streaming_interval=.48, stream_events=True)
    with wave.open(str(path), "rb") as audio:
        assert audio.getnframes() == result["samples"] == 4
        assert audio.readframes(4) == pcm + pcm


def test_chat_speech_splits_overlong_unpunctuated_sentences():
    text = "简短句。" + "长" * 125 + "。最后一句。"
    segments = tts._segments(text, 60)
    assert "".join(segments) == text
    assert all(len(segment) <= 60 for segment in segments)
    assert segments[0] == "简短句。"


@pytest.mark.asyncio
async def test_identical_concurrent_requests_and_repeat_only_synthesize_once(monkeypatch, wav):
    calls = []

    async def generate(*args):
        calls.append(args)
        await asyncio.sleep(.01)
        return wav

    monkeypatch.setattr(tts.mimo_tts, "synthesize_mimo", generate)
    results = await asyncio.gather(*(tts.synthesize("同一道题", "冰糖") for _ in range(8)))
    assert results == [wav] * 8
    assert await tts.synthesize("同一道题", "冰糖") == wav
    assert len(calls) == 1
    await tts.synthesize("同一道题", "茉莉")
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_cancelled_listener_does_not_cancel_other_listener(monkeypatch, wav):
    entered, release = asyncio.Event(), asyncio.Event()

    async def generate(*_):
        entered.set()
        await release.wait()
        return wav

    monkeypatch.setattr(tts.mimo_tts, "synthesize_mimo", generate)
    first = asyncio.create_task(tts.synthesize("共享题目", "冰糖"))
    await entered.wait()
    second = asyncio.create_task(tts.synthesize("共享题目", "冰糖"))
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert not second.done()
    release.set()
    assert await second == wav


@pytest.mark.asyncio
async def test_last_listener_cancellation_waits_for_cleanup_and_allows_retry(monkeypatch, wav):
    entered, cleanup, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = 0

    async def generate(*_):
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleanup.set()
                await release.wait()
        return wav

    monkeypatch.setattr(tts.mimo_tts, "synthesize_mimo", generate)
    first = asyncio.create_task(tts.synthesize("重试题目", "冰糖"))
    await entered.wait()
    first.cancel()
    await cleanup.wait()
    second = asyncio.create_task(tts.synthesize("重试题目", "冰糖"))
    await asyncio.sleep(0)
    assert calls == 1  # Do not overlap the old worker's cleanup.
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert await second == wav
    assert calls == 2


@pytest.mark.asyncio
async def test_failure_not_cached_and_next_request_can_retry(monkeypatch, wav):
    calls = 0

    async def generate(*_):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise tts.mimo_tts.MimoTtsError("模拟暂时失败")
        return wav

    monkeypatch.setattr(tts.mimo_tts, "synthesize_mimo", generate)
    with pytest.raises(tts.TtsError):
        await tts.synthesize("失败后重试", "冰糖")
    assert await tts.synthesize("失败后重试", "冰糖") == wav
    assert calls == 2


@pytest.mark.asyncio
async def test_disconnect_cancels_unused_synthesis(monkeypatch):
    entered, cleaned = asyncio.Event(), asyncio.Event()

    async def generate(*_):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()

    async def disconnected():
        await entered.wait()
        return True

    monkeypatch.setattr(tts.mimo_tts, "synthesize_mimo", generate)
    with pytest.raises(HTTPException) as failure:
        await _speech_for_connection(SimpleNamespace(is_disconnected=disconnected), "取消题目", "冰糖")
    assert failure.value.status_code == 499
    assert cleaned.is_set()


def test_ticket_rejects_expiry_tampering_other_text_and_other_practice(monkeypatch):
    owner, practice = uuid.uuid4(), uuid.uuid4()
    monkeypatch.setattr(tts.time, "time", lambda: 1000)
    ticket = tts.issue_ticket(user_id=owner, session_id=practice, text="题目", voice="冰糖")
    assert tts.verify_ticket(ticket, session_id=practice, text="题目") == (str(owner), "冰糖")
    for candidate, target, text in [(ticket + "x", practice, "题目"),
                                    (ticket, uuid.uuid4(), "题目"), (ticket, practice, "其他题目")]:
        with pytest.raises(tts.TtsError):
            tts.verify_ticket(candidate, session_id=target, text=text)
    monkeypatch.setattr(tts.time, "time", lambda: 1001 + settings.TTS_TICKET_TTL)
    with pytest.raises(tts.TtsError):
        tts.verify_ticket(ticket, session_id=practice, text="题目")


def test_speech_deadline_matches_provider_not_answer_deadline(monkeypatch):
    monkeypatch.setattr(settings, "TTS_PROVIDER", "qwen")
    monkeypatch.setattr(settings, "QWEN_TTS_TIMEOUT", 300)
    assert operation_timeout("/api/interview-sessions/demo/speech") == (
        315 + settings.LOCAL_INFERENCE_QUEUE_TIMEOUT + settings.LOCAL_INFERENCE_HANDOFF_TIMEOUT)
    assert operation_timeout("/api/chat/speech") == operation_timeout("/api/interview-sessions/demo/speech")
    assert operation_timeout("/api/chat/transcribe") == operation_timeout("/api/interview-sessions/demo/transcribe")
    assert operation_timeout("/api/interview-sessions/demo/answers") == settings.MOCK_INTERVIEW_TIMEOUT
    monkeypatch.setattr(settings, "TTS_PROVIDER", "mimo")
    assert operation_timeout("/api/interview-sessions/demo/speech") == settings.MIMO_TTS_TIMEOUT + 15


@pytest.mark.asyncio
async def test_live_chunks_arrive_before_completion_and_replay_uses_cache(monkeypatch, wav):
    monkeypatch.setattr(tts, 'provider', lambda: 'qwen')
    release = asyncio.Event()
    calls = []

    async def generate(*_, on_chunk):
        calls.append(1)
        await on_chunk(wav)
        await release.wait()
        return wav

    monkeypatch.setattr(tts.qwen_tts, 'synthesize_local', generate)
    chunks = tts.stream('流式题目', 'uncle_fu')
    assert await anext(chunks) == wav
    assert not release.is_set()  # First audio is available before generation ends.
    ordinary = asyncio.create_task(tts.synthesize('流式题目', 'uncle_fu'))
    await asyncio.sleep(0)
    release.set()
    assert await ordinary == wav
    assert [part async for part in chunks] == []
    assert [part async for part in tts.stream('流式题目', 'uncle_fu')] == [wav]
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_stream_disconnect_reaps_producer_and_does_not_cache_partial(monkeypatch, wav):
    monkeypatch.setattr(tts, 'provider', lambda: 'qwen')
    cleaned = asyncio.Event()

    async def generate(*_, on_chunk):
        try:
            await on_chunk(wav)
            await asyncio.Event().wait()
        finally:
            cleaned.set()

    monkeypatch.setattr(tts.qwen_tts, 'synthesize_local', generate)
    chunks = tts.stream('取消题目', 'uncle_fu')
    assert await anext(chunks) == wav
    await chunks.aclose()
    assert cleaned.is_set() and not tts._AUDIO_CACHE and not tts._INFLIGHT


@pytest.mark.asyncio
async def test_stream_failure_sends_error_without_done_or_cache(monkeypatch, wav):
    import json

    from app.api.mock_interview_api import _speech_events
    monkeypatch.setattr(tts, 'provider', lambda: 'qwen')

    async def generate(*_, on_chunk):
        await on_chunk(wav)
        raise tts.qwen_tts.QwenTtsError('模拟合成失败')

    monkeypatch.setattr(tts.qwen_tts, 'synthesize_local', generate)
    events = [json.loads(part) async for part in _speech_events('失败题目', 'uncle_fu')]
    assert [event['type'] for event in events] == ['start', 'audio', 'error']
    assert not tts._AUDIO_CACHE


def test_audio_cache_also_has_byte_budget(monkeypatch, wav):
    monkeypatch.setattr(tts, '_AUDIO_CACHE_MAX_BYTES', len(wav) * 2)
    for key in ('one', 'two', 'three'):
        tts._cache_put(key, wav)
    assert list(tts._AUDIO_CACHE) == ['two', 'three']


@pytest.mark.asyncio
async def test_v2_stream_has_contiguous_sample_offsets_and_identical_pcm(monkeypatch, wav):
    import base64
    import json

    from app.api.mock_interview_api import _speech_events

    async def chunks(*_):
        yield wav
        yield wav

    monkeypatch.setattr(tts, 'stream', chunks)
    events = [json.loads(frame) async for frame in _speech_events('题目', 'uncle_fu', version=2)]
    assert events[0] == {'type': 'start', 'version': 2, 'encoding': 'pcm_s16le',
                         'sample_rate': 24000, 'channels': 1}
    assert [(frame['seq'], frame['offset'], frame['samples']) for frame in events[1:-1]] == [(0, 0, 24), (1, 24, 24)]
    assert b''.join(base64.b64decode(frame['data']) for frame in events[1:-1]) == b'\0\0' * 48
    assert events[-1] == {'type': 'done', 'chunks': 2, 'samples': 48}


def test_sanitize_speech_text_strips_markdown_citations_and_symbols():
    raw = (
        "### **文枢 RAG 岗（初级）**[1][2]\n"
        "- 熟悉agent开发！掌握 `Milvus` + `BM25`、BGE、Qdrant 和 **SHA-256** [3]，误差 -5%，详情见[岗位说明](https://example.com/jd)\n"
        "```python\nprint('ok')\n```\n"
        "参考链接 https://example.com/ref"
    )
    cleaned = tts.sanitize_speech_text(raw)
    assert "[1]" not in cleaned and "[2]" not in cleaned and "[3]" not in cleaned
    assert "**" not in cleaned and "###" not in cleaned and "`" not in cleaned
    assert "！" not in cleaned and "!" not in cleaned
    assert "https://example.com" not in cleaned
    assert "文枢 RAG 岗，初级" in cleaned
    assert "Agent 开发。掌握" in cleaned
    assert "Milvus 加 BM25， B G E， Qdrant" in cleaned
    assert "S H A 256" in cleaned
    assert "-5%" in cleaned
    assert "岗位说明" in cleaned
    assert "代码片段请查看文字内容。" in cleaned
    with pytest.raises(tts.TtsError):
        tts.clean_text("### [1] ---")


def test_synthesis_worker_splits_long_text_and_caps_max_tokens(monkeypatch):
    import numpy as np

    seeds = []
    mlx = ModuleType("mlx")
    core = ModuleType("mlx.core")
    core.eval = lambda *a, **kw: None
    core.random = SimpleNamespace(seed=lambda value: seeds.append(value))
    mlx.core = core
    monkeypatch.setitem(sys.modules, "mlx", mlx)
    monkeypatch.setitem(sys.modules, "mlx.core", core)
    monkeypatch.setitem(sys.modules, "numpy", np)

    worker_ns = runpy.run_path(str(WORKER))
    split_utterances = worker_ns["split_utterances"]
    iter_audio = worker_ns["iter_audio"]

    long_text = (
        "第一句介绍简历和岗位情况，内容稍微长一些，包含多个逗号分句，用来确认会按句号和逗号切分。"
        "第二句接着对比技能要求，确保不会一次性塞几百字进模型导致对齐丢失。"
        "第三句补充说明项目经历里的具体量化指标与线上稳定性保障方案，同样超过八十五个字符时会继续沿着逗号安全切开。"
        "第四句总结整体匹配优势并提出可落地的面试准备建议，确保语音节奏前后连贯均匀且不失真。"
    )
    parts = split_utterances(long_text, max_chars=40)
    assert len(parts) >= 5
    assert all(len(part) <= 40 for part in parts)

    calls = []

    class FakeModel:
        def generate(self, **kwargs):
            calls.append(kwargs)
            yield SimpleNamespace(audio=np.zeros(240, dtype=np.float32), sample_rate=24000)

    chunks = list(iter_audio(
        FakeModel(),
        {"text": long_text, "voice": "uncle_fu"},
        sample_rate=24000,
        default_instruct="",
        default_lang="auto",
        mode="optimized",
        interval=0.48,
    ))
    assert len(calls) >= 3
    assert all(len(c["text"]) <= 85 for c in calls)
    assert all(96 <= c["max_tokens"] <= 900 for c in calls)
    assert all(c["temperature"] == 0.35 and c["top_k"] == 12 and c["top_p"] == 0.72 for c in calls)
    assert all(c["repetition_penalty"] == 1.15 for c in calls)
    assert len(seeds) == len(calls)
    # Multi-utterance output includes 0.12s pause frames between utterances.
    assert len(chunks) == len(calls) + (len(calls) - 1)

    # Short headings without terminal punctuation merge smoothly with the next line.
    merged = split_utterances("核心结论\n这个岗位最看重检索链路稳定性。", max_chars=85)
    assert merged == ["核心结论，这个岗位最看重检索链路稳定性。"]


@pytest.mark.asyncio
async def test_tts_resident_forwards_instruct_and_worker_applies_it(monkeypatch):
    import json

    from app.services import tts_resident

    sent_payloads = []

    class FakeReader:
        def __init__(self, lines):
            self._lines = list(lines)

        async def readline(self):
            return self._lines.pop(0) if self._lines else b""

    class FakeWriter:
        def write(self, data):
            sent_payloads.append(json.loads(data.decode()))

        async def drain(self):
            pass

        def close(self):
            pass

        async def wait_closed(self):
            pass

    async def fake_connect(path, limit=0):
        reader = FakeReader([
            (json.dumps({"type": "audio", "sample_rate": 24000, "pcm": "AAAA"}) + "\n").encode(),
            (json.dumps({"type": "complete", "sample_rate": 24000}) + "\n").encode(),
        ])
        return reader, FakeWriter()

    monkeypatch.setattr(asyncio, "open_unix_connection", fake_connect)
    monkeypatch.setattr(settings, "QWEN_TTS_INSTRUCTION", "平稳克制语气")
    monkeypatch.setattr(settings, "QWEN_TTS_LANG_CODE", "auto")
    await tts_resident.synthesize("你好", "uncle_fu")
    assert sent_payloads[0] == {
        "text": "你好",
        "voice": "uncle_fu",
        "instruct": "平稳克制语气",
        "lang_code": "auto",
    }

    worker_ns = runpy.run_path(str(WORKER))
    seen_tasks = []
    monkeypatch.setitem(worker_ns["handle"].__globals__, "iter_audio",
                        lambda _m, task, **_: (seen_tasks.append(task) or iter([b"\x01\x00"])))

    class FakeConn:
        def __init__(self, req):
            self._chunks = [req, b""]

        def settimeout(self, _):
            pass

        def recv(self, _):
            return self._chunks.pop(0)

        def sendall(self, _):
            pass

    req_bytes = (json.dumps(sent_payloads[0]) + "\n").encode()
    args = SimpleNamespace(timeout=30, instruct="", lang_code="auto", memory_mode="optimized", streaming_interval=0.48)
    worker_ns["handle"](FakeConn(req_bytes), object(), 24000, 0.1, args)
    assert seen_tasks == [{
        "text": "你好",
        "voice": "uncle_fu",
        "instruct": "平稳克制语气",
        "lang_code": "auto",
    }]
