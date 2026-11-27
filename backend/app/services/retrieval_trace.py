"""Request-local retrieval timings, without queries, credentials or document text."""
import asyncio
import logging
import time
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime

from app.core.logging_setup import log_event
from app.services.retrieval_selection import chunk_identity

logger = logging.getLogger(__name__)
_current = ContextVar('retrieval_trace', default=None)
LABELS = {
    'scope': '确认可访问的资料', 'index': '准备关键词索引',
    'embedding': '生成问题向量', 'vector': '查找语义相近的资料',
    'keyword': '查找关键词相关的资料', 'rerank': '比较资料与问题的相关程度',
    'context': '读取命中片段和上下文', 'permissions': '复核资料访问权限',
    'fusion': '合并两路查找结果', 'selection': '整理不同的参考片段',
}


def record_candidates(stage, results):
    """Bounded rank identities for diagnostics; never log query/document text."""
    row = {'stage': stage, 'label': LABELS[stage], 'status': 'completed',
           'result_count': len(results), 'candidates': [chunk_identity(r) for r in results[:100]]}
    trace = _current.get()
    if trace is not None:
        existing = next((r for r in reversed(trace.rows) if r['stage'] == stage and 'candidates' not in r), None)
        if existing is not None:
            existing['result_count'] = row['result_count']
            if trace.include_candidates:
                existing['candidates'] = row['candidates']
        elif len(trace.rows) < 32:
            trace.rows.append(row if trace.include_candidates else
                              {k: v for k, v in row.items() if k != 'candidates'})
    log_event(logger, logging.INFO, '检索候选记录', retrieval_stage=stage,
              result_count=len(results), candidates=row['candidates'])


class RetrievalTrace:
    def __init__(self, *, include_candidates=False):
        self.rows = []
        self.timings = []  # Private batch; never put datetime objects into SSE rows.
        # Chat progress is sent repeatedly over SSE: keep it compact. Full
        # identities remain in logs and opt-in offline evaluation traces.
        self.include_candidates = include_candidates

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
    began_at = datetime.now(UTC)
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
        if trace is not None and len(trace.timings) < 32:
            trace.timings.append({'name': 'retrieval_' + name, 'kind': 'retrieval',
                'status': row['status'], 'duration_ms': row['duration_ms'],
                'started_at': began_at, 'ended_at': datetime.now(UTC)})
        log_event(logger, logging.INFO, '检索阶段结束', retrieval_stage=name,
                  stage_status=row['status'], duration_ms=row['duration_ms'])
