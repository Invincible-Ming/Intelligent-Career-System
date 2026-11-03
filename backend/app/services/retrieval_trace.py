"""Request-local retrieval timings, without queries, credentials or document text."""
import asyncio
import logging
import time
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar

from app.core.logging_setup import log_event

logger = logging.getLogger(__name__)
_current = ContextVar('retrieval_trace', default=None)
LABELS = {
    'scope': '确认可访问的资料', 'index': '准备关键词索引',
    'embedding': '生成问题向量', 'vector': '查找语义相近的资料',
    'keyword': '查找关键词相关的资料', 'rerank': '比较资料与问题的相关程度',
    'context': '读取命中片段和上下文', 'permissions': '复核资料访问权限',
}


class RetrievalTrace:
    def __init__(self):
        self.rows = []

    @contextmanager
    def capture(self):
        token = _current.set(self)
        try:
            yield self
        finally:
            _current.reset(token)


@asynccontextmanager
async def retrieval_stage(name):
    started = time.monotonic()
    row = {'stage': name, 'label': LABELS[name], 'status': 'running'}
    trace = _current.get()
    if trace is not None and len(trace.rows) < 32:
        trace.rows.append(row)
    log_event(logger, logging.INFO, '检索阶段开始', retrieval_stage=name)
    try:
        yield
        row['status'] = 'completed'
    except asyncio.CancelledError:
        row['status'] = 'interrupted'
        raise
    except Exception:
        row['status'] = 'failed'
        raise
    finally:
        row['duration_ms'] = round((time.monotonic() - started) * 1000)
        log_event(logger, logging.INFO, '检索阶段结束', retrieval_stage=name,
                  stage_status=row['status'], duration_ms=row['duration_ms'])
