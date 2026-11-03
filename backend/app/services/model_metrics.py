"""Content-free per-model-call observations for SDK and LangChain paths."""
from __future__ import annotations

import logging
import time

from app.core.logging_setup import log_event

logger = logging.getLogger(__name__)


def _mapping(value):
    if hasattr(value, 'model_dump'):
        value = value.model_dump()
    return value if isinstance(value, dict) else {}


def _count(value):
    return value if type(value) is int and value >= 0 else None


def usage_metrics(usage):
    usage = _mapping(usage)
    details = _mapping(usage.get('prompt_tokens_details') or usage.get('input_token_details') or usage.get('input_tokens_details'))
    inputs = _count(usage.get('prompt_tokens', usage.get('input_tokens')))
    outputs = _count(usage.get('completion_tokens', usage.get('output_tokens')))
    cached = _count(details.get('cached_tokens', details.get('cache_read', usage.get('cache_read_input_tokens'))))
    created = _count(details.get('cache_creation_input_tokens', details.get('cache_creation', usage.get('cache_creation_input_tokens'))))
    return dict(input_tokens=inputs, output_tokens=outputs, cached_input_tokens=cached,
                cache_creation_input_tokens=created,
                cache_hit_ratio=round(cached / inputs, 4) if inputs and cached is not None else None)


class ModelObservation:
    def __init__(self, model, *, transport, cache_mode):
        self.model, self.transport, self.cache_mode = model, transport, cache_mode
        self.started = time.monotonic()
        self.first_token_ms = None
        self.emitted = False

    def token(self, text):
        if text and self.first_token_ms is None:
            self.first_token_ms = round((time.monotonic() - self.started) * 1000, 2)

    def finish(self, *, usage=None, status='completed', finish_reason=None, web_search_requests=None):
        if self.emitted:
            return
        self.emitted = True
        # No request bodies, completions, credentials or raw error strings.
        log_event(logger, logging.INFO, '模型调用观测', model=self.model, transport=self.transport,
                  cache_mode=self.cache_mode, status=status, finish_reason=finish_reason, web_search_requests=web_search_requests, ttft_ms=self.first_token_ms,
                  duration_ms=round((time.monotonic() - self.started) * 1000, 2), **usage_metrics(usage))
