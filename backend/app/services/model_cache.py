"""Provider-side prefix caching; never stores prompts in local/shared caches."""
from __future__ import annotations

from copy import deepcopy
from urllib.parse import urlsplit

from app.core.config import settings

DYNAMIC_CONTEXT_MARKER = '\n【本轮动态上下文】\n'


def cache_eligible(model):
    host = (urlsplit(settings.BAILIAN_BASE_URL).hostname or '').lower()
    allowed = {item.strip() for item in settings.BAILIAN_EXPLICIT_CACHE_MODELS.split(',') if item.strip()}
    return (settings.BAILIAN_EXPLICIT_CACHE_ENABLED and model in allowed
            and (host == 'dashscope.aliyuncs.com' or host.endswith('.maas.aliyuncs.com')))


def cached_messages(messages, *, model, reuse=False):
    if not reuse or not cache_eligible(model) or not messages:
        return messages
    # Only plain text goes through this path. OCR/multimodal requests are unchanged.
    if any(not isinstance(m.get('content'), str) for m in messages):
        return messages
    result = deepcopy(messages)
    minimum = settings.BAILIAN_CACHE_MIN_PREFIX_CHARS
    prefix = 0
    marked = 0
    # Conversation: cache the reused history, not the new question. Document
    # analysis: the single supplied document is a reusable input boundary.
    boundary = len(result) - 2 if len(result) > 2 else len(result) - 1
    for index, message in enumerate(result):
        content = message['content']
        chunks = content.split(DYNAMIC_CONTEXT_MARKER, 1) if index == 0 else [content]
        parts = []
        for part_index, chunk in enumerate(chunks):
            text = chunk if part_index == 0 else DYNAMIC_CONTEXT_MARKER + chunk
            prefix += len(text)
            part = {'type': 'text', 'text': text}
            stable_system = index == 0 and part_index == 0
            history_boundary = index == boundary and part_index == len(chunks) - 1
            if marked < 2 and prefix >= minimum and (stable_system or history_boundary):
                part['cache_control'] = {'type': 'ephemeral'}
                marked += 1
            parts.append(part)
        message['content'] = parts
    return result if marked else messages


def has_cache_markers(messages):
    return any(isinstance(m.get('content'), list) and any('cache_control' in part for part in m['content']) for m in messages)


def cache_parameter_error(exc):
    # Inspect only to classify; raw provider errors are never logged here.
    if getattr(exc, 'status_code', None) not in (400, 422):
        return False
    detail = str(getattr(exc, 'body', None) or exc).lower()
    return any(word in detail for word in ('cache', '缓存'))


def canonical_tools(tools):
    import json
    return sorted((json.loads(json.dumps(tool, sort_keys=True)) for tool in tools),
                  key=lambda item: item.get('function', {}).get('name', item.get('name', '')))
