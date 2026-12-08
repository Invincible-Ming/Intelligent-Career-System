"""Provider-side prefix caching with runtime tuning and per-model adaptation."""
from __future__ import annotations

import json
import logging
from copy import deepcopy
from fnmatch import fnmatchcase
from typing import Any
from urllib.parse import urlsplit

from app.core.config import settings

logger = logging.getLogger(__name__)

DYNAMIC_CONTEXT_MARKER = '\n【本轮动态上下文】\n'
CACHE_POLICY_REDIS_KEY = 'career:runtime:prompt_cache_policy'
_AUTO_MODEL_PATTERNS = ('qwen*', 'deepseek*')

_runtime_override: dict[str, Any] = {}
_unsupported_explicit_models: set[tuple[str, str]] = set()


def _bailian_host() -> str:
    return (urlsplit(settings.BAILIAN_BASE_URL).hostname or '').lower()


def _supported_host(host: str) -> bool:
    return (
        host == 'dashscope.aliyuncs.com'
        or host.endswith('.maas.aliyuncs.com')
        or host.endswith('.dashscope.aliyuncs.com')
    )


def _normalize_model(model: str) -> str:
    return (model or '').strip().casefold()


def effective_cache_policy() -> dict[str, Any]:
    """Return active prompt-cache settings merging runtime overrides over static config."""
    return {
        'enabled': bool(
            _runtime_override['enabled']
            if 'enabled' in _runtime_override
            else settings.BAILIAN_EXPLICIT_CACHE_ENABLED
        ),
        'models': str(
            _runtime_override['models']
            if 'models' in _runtime_override
            else settings.BAILIAN_EXPLICIT_CACHE_MODELS
        ).strip() or 'auto',
        'min_prefix_chars': int(
            _runtime_override['min_prefix_chars']
            if 'min_prefix_chars' in _runtime_override
            else settings.BAILIAN_CACHE_MIN_PREFIX_CHARS
        ),
        'rejected_models': sorted(
            f'{host}/{name}' for host, name in _unsupported_explicit_models
        ),
        'runtime_overridden': bool(_runtime_override),
    }


def update_cache_policy(
    *,
    enabled: bool | None = None,
    models: str | None = None,
    min_prefix_chars: int | None = None,
    clear_rejected: bool = False,
) -> dict[str, Any]:
    """Dynamically update in-process prompt-cache policy without restarting."""
    if min_prefix_chars is not None and not 512 <= min_prefix_chars <= 200000:
        raise ValueError('min_prefix_chars 必须在 512 到 200000 之间')
    if enabled is not None:
        _runtime_override['enabled'] = bool(enabled)
    if models is not None:
        cleaned = models.strip()
        if not cleaned:
            raise ValueError('models 不能为空（可用 auto、* 或逗号分隔的模型/通配符列表）')
        _runtime_override['models'] = cleaned
    if min_prefix_chars is not None:
        _runtime_override['min_prefix_chars'] = int(min_prefix_chars)
    if clear_rejected:
        _unsupported_explicit_models.clear()
    return effective_cache_policy()


def reset_cache_policy() -> None:
    """Restore static settings and clear adaptive circuit-breaker entries (mainly for tests)."""
    _runtime_override.clear()
    _unsupported_explicit_models.clear()


def record_cache_unsupported(model: str) -> None:
    """Remember models whose upstream endpoint rejected explicit cache_control."""
    host = _bailian_host()
    normalized = _normalize_model(model)
    if host and normalized and (host, normalized) not in _unsupported_explicit_models:
        _unsupported_explicit_models.add((host, normalized))
        logger.info('模型不支持显式 cache_control，已动态回退默认前缀缓存：host=%s model=%s', host, model)


async def sync_cache_policy_from_redis() -> dict[str, Any] | None:
    """Best-effort pull of shared runtime cache policy from Redis across workers."""
    from redis.exceptions import RedisError

    from app.services.redis_pool import get_redis

    try:
        raw = await get_redis().get(CACHE_POLICY_REDIS_KEY)
    except RedisError:
        return None
    if not raw:
        return None
    try:
        data = json.loads(raw.decode('utf-8') if isinstance(raw, bytes) else raw)
        if isinstance(data, dict):
            return update_cache_policy(
                enabled=data.get('enabled'),
                models=data.get('models'),
                min_prefix_chars=data.get('min_prefix_chars'),
            )
    except (ValueError, TypeError):
        return None
    return None


async def persist_cache_policy_to_redis(policy: dict[str, Any]) -> None:
    """Best-effort publish of dynamic cache policy so peer processes converge quickly."""
    from redis.exceptions import RedisError

    from app.services.redis_pool import get_redis

    payload = {
        'enabled': bool(policy['enabled']),
        'models': str(policy['models']),
        'min_prefix_chars': int(policy['min_prefix_chars']),
    }
    try:
        await get_redis().set(CACHE_POLICY_REDIS_KEY, json.dumps(payload, ensure_ascii=False))
    except RedisError:
        pass


def _model_matches_spec(model: str, spec: str) -> bool:
    normalized = _normalize_model(model)
    if not normalized:
        return False
    patterns = [item.strip().casefold() for item in spec.split(',') if item.strip()]
    for pattern in patterns:
        if pattern == '*':
            return True
        if pattern == 'auto':
            if any(fnmatchcase(normalized, candidate) for candidate in _AUTO_MODEL_PATTERNS):
                return True
        elif fnmatchcase(normalized, pattern):
            return True
    return False


def cache_eligible(model: str) -> bool:
    host = _bailian_host()
    if not _supported_host(host):
        return False
    policy = effective_cache_policy()
    if not policy['enabled']:
        return False
    if (host, _normalize_model(model)) in _unsupported_explicit_models:
        return False
    return _model_matches_spec(model, policy['models'])


def cached_messages(messages, *, model, reuse=False):
    if not reuse or not cache_eligible(model) or not messages:
        return messages
    # Only plain text goes through this path. OCR/multimodal requests are unchanged.
    if any(not isinstance(m.get('content'), str) for m in messages):
        return messages
    result = deepcopy(messages)
    minimum = effective_cache_policy()['min_prefix_chars']
    prefix = 0
    marked = 0
    boundary = len(result) - 2
    for index, message in enumerate(result):
        content = message['content']
        chunks = content.split(DYNAMIC_CONTEXT_MARKER, 1) if index == 0 else [content]
        parts = []
        for part_index, chunk in enumerate(chunks):
            text = chunk if part_index == 0 else DYNAMIC_CONTEXT_MARKER + chunk
            prefix += len(text)
            part = {'type': 'text', 'text': text}
            stable_system = index == 0 and part_index == 0
            history_boundary = len(result) > 2 and index == boundary and part_index == len(chunks) - 1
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
    return sorted((json.loads(json.dumps(tool, sort_keys=True)) for tool in tools),
                  key=lambda item: item.get('function', {}).get('name', item.get('name', '')))
