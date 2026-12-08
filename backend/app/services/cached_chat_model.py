"""Keep cache formatting at the HTTP boundary, after input/billing validation."""
import asyncio
from contextlib import contextmanager
from contextvars import ContextVar

from langchain_openai import ChatOpenAI

from app.core.config import settings
from app.core.limits import charge_model_call
from app.services.model_cache import (
    cache_parameter_error,
    cached_messages,
    canonical_tools,
    has_cache_markers,
    record_cache_unsupported,
)

_cache_disabled = ContextVar('provider_cache_disabled', default=False)
_call_active = ContextVar('provider_cache_call_active', default=None)
_fallback_used = ContextVar('provider_cache_fallback_used', default=False)
_cache_applied = ContextVar('provider_cache_applied', default=False)


@contextmanager
def cache_call():
    # _agenerate(streaming=True) delegates to _astream. They share one fallback
    # allowance; independent concurrent calls get separate context state.
    tokens = []
    state = _call_active.get()
    if state is None or state['closed'] or state['task'] is not asyncio.current_task():
        state = {'task': asyncio.current_task(), 'closed': False}
        for variable, value in ((_call_active, state), (_fallback_used, False),
                                (_cache_applied, False), (_cache_disabled, False)):
            tokens.append((variable, variable.set(value)))
    try:
        yield
    finally:
        if tokens:
            state['closed'] = True
        for variable, token in reversed(tokens):
            reset_context(variable, token)


def reset_context(variable, token):
    try:
        variable.reset(token)
    except ValueError:
        # Async generators may be closed by another task/context. The shared
        # closed marker prevents their abandoned state from affecting a later call.
        pass


def can_fallback(exc):
    return (not _cache_disabled.get() and not _fallback_used.get()
            and _cache_applied.get() and cache_parameter_error(exc))


class CachedChatOpenAI(ChatOpenAI):
    def _get_request_payload(self, input_, *, stop=None, **kwargs):
        payload = super()._get_request_payload(input_, stop=stop, **kwargs)
        if 'tools' in payload:
            payload['tools'] = canonical_tools(payload['tools'])
        if 'messages' in payload and not _cache_disabled.get():
            payload['messages'] = cached_messages(payload['messages'], model=payload['model'],
                                                   reuse=len(payload['messages']) >= 2)
            if has_cache_markers(payload['messages']):
                _cache_applied.set(True)
        return payload

    async def _agenerate(self, *args, **kwargs):
        with cache_call():
            try:
                return await super()._agenerate(*args, **kwargs)
            except Exception as exc:
                if not can_fallback(exc):
                    raise
                record_cache_unsupported(getattr(self, 'model_name', '') or settings.BAILIAN_CHAT_MODEL)
                _fallback_used.set(True)
                token = _cache_disabled.set(True)
                try:
                    charge_model_call()
                    return await super()._agenerate(*args, **kwargs)
                finally:
                    reset_context(_cache_disabled, token)

    async def _astream(self, *args, **kwargs):
        with cache_call():
            emitted = False
            try:
                async for chunk in super()._astream(*args, **kwargs):
                    emitted = True
                    yield chunk
            except Exception as exc:
                if emitted or not can_fallback(exc):
                    raise
                record_cache_unsupported(getattr(self, 'model_name', '') or settings.BAILIAN_CHAT_MODEL)
                _fallback_used.set(True)
                token = _cache_disabled.set(True)
                try:
                    charge_model_call()
                    async for chunk in super()._astream(*args, **kwargs):
                        yield chunk
                finally:
                    reset_context(_cache_disabled, token)
