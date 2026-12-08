"""One policy boundary for local tools, SDKs and MCP transports.

Only explicitly registered read-only tools can be retried. Every outbound
attempt (including a fallback) reserves a durable allowance before execution.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import unicodedata
import uuid
from datetime import UTC, datetime, timedelta

import anyio
import httpx
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import StructuredTool
from openai import APIStatusError

from app.core.config import settings
from app.core.execution_context import execution_context
from app.core.limits import BudgetExceeded, charge_model_call, check_operation_deadline, invocation_budget
from app.services.chat_evidence import ERROR_LABELS, public_link, tool_payload
from app.services.context_offload import ContextArtifactStore
from app.services.credits import InsufficientCredits
from app.services.execution_tracing import record_timings, trace_span
from app.services.knowledge_search_policy import KnowledgeSearchPolicy
from app.services.retrieval_trace import RetrievalTrace
from app.services.tool_store import ToolQuotaExceeded, ToolStore

logger = logging.getLogger(__name__)

MAP_TOOLS = frozenset(
    {
        "map_directions",
        "map_directions_matrix",
        "map_district_search",
        "map_geocode",
        "map_geoconv",
        "map_ip_location",
        "map_mark",
        "map_place_details",
        "map_reverse_geocode",
        "map_road_traffic",
        "map_search_places",
        "map_search_pro",
        "map_uri",
        "map_weather",
    }
)
WORKSPACE_READ_TOOLS = frozenset({"read_workspace_artifact", "grep_workspace_artifact"})
SUBAGENT_TOOLS = frozenset({"delegate_research_subagents"})
WORKSPACE_WRITE_TOOLS = frozenset({"sandbox_workspace_document"})
ALLOWED_TOOLS = (
    MAP_TOOLS
    | WORKSPACE_READ_TOOLS
    | SUBAGENT_TOOLS
    | WORKSPACE_WRITE_TOOLS
    | {"search_web", "fetch_web_page", "search_career_knowledge"}
)
NETWORK_TOOLS = MAP_TOOLS | {"search_web", "fetch_web_page"}
TRANSIENT = frozenset(
    {
        "upstream_timeout",
        "upstream_network",
        "upstream_unavailable",
        "upstream_rate_limited",
        "tool_unavailable",
        "broker_unavailable",
        "native_search_failed",
        "page_unavailable",
    }
)
TERMINAL = frozenset(
    {
        "search_auth_error",
        "upstream_auth_or_access",
        "permission_denied",
        "unauthorized",
        "insufficient_credits",
        "budget_exceeded",
        "url_blocked",
        "execution_stopped",
        "audit_unavailable",
    }
)
PERMANENT = frozenset(
    {
        "invalid_search_query",
        "invalid_parameters",
        "search_key_missing",
        "configuration_error",
        "challenge_or_layout",
        "page_verification_required",
        "page_access_denied",
        "page_not_found",
        "page_no_body",
        "upstream_redirect",
        "response_invalid",
        "search_not_executed",
        "tool_error",
        "output_budget_exceeded",
        "local_search_timeout",
        "local_search_paused",
        "knowledge_search_exhausted",
        "knowledge_query_rewrite_required",
    }
)


def failure(code):
    messages = {
        'local_search_timeout': '本轮本地检索超时，资料尚未核实；停止更换关键词重复检索，依据已有资料或通用知识有条件地回答。',
        'local_search_paused': '本轮知识库检索已因超时暂停，不再重试；回答须说明相关信息未能通过本次资料检索核实。',
        'knowledge_prefetch_sufficient': '已提供与问题相关的参考资料，请依据能支持结论的正文回答。',
        'knowledge_search_exhausted': '一次改写补查已用完，请依据已有资料回答；仍无相关正文则说明本次检索证据不足，不代表整库没有内容。',
        'knowledge_query_rewrite_required': '相同关键词不会再发起新检索；请改写关键词补查一次，保留专业、技能和就业方向等关键信息。',
    }
    return {
        "error": {"code": code, "message": messages.get(code) or ERROR_LABELS.get(code)
                  or "工具未能完成，请依据已有资料回答或说明证据不足"},
        "terminal": code in TERMINAL,
        "results": [],
    }


def normalize(name, raw):
    result = tool_payload(raw)
    if not result and isinstance(raw, str):
        if raw.startswith("无法读取该网页："):
            return failure("url_blocked")
        if raw.startswith("读取失败："):
            return failure("page_unavailable")
        result = {"content": raw[:8000], "untrusted_content": True}
    if not result:
        return failure("response_invalid")
    if result.get("isError") and not result.get("error"):
        return failure("tool_unavailable")
    if result.get("error"):
        error = result["error"]
        code = error.get("code") if isinstance(error, dict) else "tool_unavailable"
        # Unknown provider messages may contain credentials. Never forward them.
        return failure(code if code in TRANSIENT | TERMINAL | PERMANENT else "tool_error")
    result = {**result, "untrusted_content": True}
    if isinstance(result.get("content"), str):
        encoded = result["content"].encode()
        if len(encoded) > settings.TOOL_RESULT_MAX_BYTES // 2:
            result["content"] = encoded[: settings.TOOL_RESULT_MAX_BYTES // 2].decode("utf-8", errors="ignore")
            result["truncated"] = True
    if len(json.dumps(result, ensure_ascii=False, default=str).encode()) > settings.TOOL_RESULT_MAX_BYTES:
        return failure("output_budget_exceeded")
    return result


class ToolGateway:
    async def _settle_interruption(self, receipt, *, status, error_code, terminal=False):
        # Cancellation/credit/deadline errors must survive an unavailable ledger.
        # A failed write leaves an uncertain attempt that recovery can reconcile.
        with anyio.CancelScope(shield=True):
            try:
                async with asyncio.timeout(3):
                    await self.store.finish(receipt, status=status, error_code=error_code, terminal=terminal)
            except Exception:
                logger.warning("工具中断记录未完成，将保留未确认的执行尝试")

    def __init__(self, owner_id, *, scope_id=None, scope_type="chat", web_allowed=False, store=None, guard=None,
                 allowed_tools=None, artifact_store=None, public_knowledge_only=False):
        self.owner_id = uuid.UUID(str(owner_id))
        self.scope_id = uuid.UUID(str(scope_id)) if scope_id else uuid.uuid4()
        self.id = uuid.uuid5(self.owner_id, f"{scope_type}:{self.scope_id}")
        self.scope_type, self.web_allowed = scope_type, bool(web_allowed)
        self.allowed_tools = ALLOWED_TOOLS if allowed_tools is None else ALLOWED_TOOLS.intersection(allowed_tools)
        self.public_knowledge_only = bool(public_knowledge_only)
        self.store, self.guard = store or ToolStore(), guard
        self.artifact_store = artifact_store or ContextArtifactStore(self.owner_id, self.scope_id)
        self.handlers = {}
        self.fallbacks = {}
        self.cache = {}
        self.calls = []
        self.ready = False
        self.lock = asyncio.Lock()
        self.plan = {}
        self.flight_locks = {}
        self.halted = False
        self.retry_safety = {}
        self.knowledge_policy = KnowledgeSearchPolicy() if scope_type == 'chat' else None
        self.capacity = {
            "attempts": 0,
            "web_attempts": 0,
            "max_attempts": settings.TOOL_MAX_ATTEMPTS,
            "max_web_attempts": settings.TOOL_WEB_MAX_ATTEMPTS,
        }

    @property
    def remaining_web(self):
        return 0 if self.halted else max(0, self.capacity["max_web_attempts"] - self.capacity["web_attempts"])

    def public_plan(self):
        return {
            "id": str(self.id),
            "status": self.plan.get("status"),
            "version": self.plan.get("version"),
            "gaps": list(self.plan.get("gaps") or []),
            "remaining_web_attempts": self.remaining_web,
            "updated_at": self.plan.get("updated_at"),
            "sources": [
                {k: row.get(k) for k in ("url", "title", "fetched_at", "fetched_content_sha256", "attempt_ids")}
                for row in self.plan.get("evidence", [])
            ],
            "steps": [
                {
                    k: step.get(k)
                    for k in (
                        "id",
                        "label",
                        "status",
                        "criteria",
                        "error_code",
                        "source_count",
                        "replan_reason",
                        "attempt_ids",
                    )
                }
                for step in self.plan.get("steps", [])
            ],
        }

    async def initialize(self):
        if self.ready:
            return
        async with self.lock:
            if self.ready:
                return
            budget = invocation_budget.get()
            seconds = max(0, budget.deadline - time.monotonic()) if budget else settings.CHAT_TOTAL_TIMEOUT
            capacity = await self.store.ensure(
                {
                    "id": self.id,
                    "owner_id": self.owner_id,
                    "scope_id": self.scope_id,
                    "scope_type": self.scope_type,
                    "web_authorized": self.web_allowed,
                    "deadline": datetime.now(UTC) + timedelta(seconds=seconds),
                    "max_attempts": settings.TOOL_MAX_ATTEMPTS,
                    "max_web_attempts": settings.TOOL_WEB_MAX_ATTEMPTS,
                }
            )
            if capacity:
                self.capacity = capacity
                self.halted = capacity.get("blocked", False)
            self.ready = True

    def register(self, tool, *, provider, fallback=False, retry_safe=True):
        if tool.name not in self.allowed_tools:
            return None  # Remote inventories cannot broaden capabilities.
        target = self.fallbacks if fallback else self.handlers
        target[tool.name] = (tool, provider)
        self.retry_safety[(tool.name, provider)] = retry_safe
        return self.wrap(tool) if not fallback else None

    def wrap(self, original):
        async def invoke(config: RunnableConfig, **kwargs):
            result = await self.execute(original.name, kwargs, config=config)
            return json.dumps(result, ensure_ascii=False) if original.name == "search_career_knowledge" else result

        return StructuredTool(
            name=original.name, description=original.description, args_schema=original.args_schema, coroutine=invoke
        )

    async def execute(self, name, args, *, config=None):
        context = execution_context.get()
        if context and context.owner_id == self.owner_id:
            async with trace_span(self.owner_id, context.execution_id,
                                  name if name in ALLOWED_TOOLS else 'unregistered_tool', 'tool') as observation:
                result = await self._execute(name, args, config=config)
                observation.cache_hit = result.get('reused') is True
                observation.failed = bool(result.get('error'))
                return result
        return await self._execute(name, args, config=config)

    async def _execute(self, name, args, *, config=None):
        check_operation_deadline()
        if self.guard:
            self.guard()
        if self.public_knowledge_only and name == "search_career_knowledge":
            args = {**args, "document_type": "knowledge"}
        canonical = json.dumps(args, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
        digest = hashlib.sha256(canonical.encode()).hexdigest()
        if self.halted:
            return failure("execution_stopped")
        try:
            await self.initialize()
            denied = (
                "permission_denied"
                if name not in self.handlers
                or name not in self.allowed_tools
                or (name in NETWORK_TOOLS and not self.web_allowed)
                else "url_blocked"
                if name == "fetch_web_page" and not public_link(args.get("url"))
                else None
            )
            if denied:
                await self.store.reject(self.id, tool=name, args_hash=digest, error_code=denied)
                self.halted = True
                return failure(denied)
            if name == "search_web":
                raw_count = args.get("count", 5)
                if type(raw_count) is int:
                    clamped = max(1, min(5, raw_count))
                    if clamped != raw_count:
                        args = {**args, "count": clamped}
                else:
                    await self.store.reject(
                        self.id, tool=name, args_hash=digest, error_code="invalid_parameters", terminal=False
                    )
                    return failure("invalid_parameters")
                if not isinstance(args.get("query"), str) or not args["query"].strip() or len(args["query"]) > 300:
                    await self.store.reject(
                        self.id, tool=name, args_hash=digest, error_code="invalid_parameters", terminal=False
                    )
                    return failure("invalid_parameters")
        except Exception:
            self.halted = True
            return failure("audit_unavailable")
        cache_key = (
            (name, " ".join(unicodedata.normalize("NFKC", str(args.get("query", ""))).casefold().split()))
            if name == "search_web"
            else (name, digest)
        )
        # Different KB queries share one policy lock, so parallel tool calls
        # cannot all start before the first timeout/empty result is observed.
        policy = self.knowledge_policy if name == 'search_career_knowledge' else None
        lock_key = (name, '__knowledge_policy__') if policy is not None else cache_key
        async with self.flight_locks.setdefault(lock_key, asyncio.Lock()):
            if policy is not None:
                denied = policy.check(args, self.cache.get(cache_key))
                if denied:
                    try:
                        receipt = await self.store.reject(self.id, tool=name, args_hash=digest,
                                                          error_code=denied, terminal=False)
                    except Exception:
                        self.halted = True
                        return failure('audit_unavailable')
                    self.calls.append({'id': str(receipt or uuid.uuid4()), 'tool': name, 'provider': 'policy',
                                       'status': 'blocked', 'error_code': denied})
                    return {**failure(denied), 'knowledge_search': policy.snapshot()}
            result = await self._perform(name, args, digest, cache_key, config)
            if policy is not None:
                policy.observe(args, result)
                result = {**result, 'knowledge_search': policy.snapshot()}
            return result

    async def _normalize_output(self, name, args, raw):
        result = tool_payload(raw)
        if not result and isinstance(raw, str):
            if raw.startswith("无法读取该网页："):
                return failure("url_blocked")
            if raw.startswith("读取失败："):
                return failure("page_unavailable")
            result = {"content": raw, "untrusted_content": True}
        if not result:
            return failure("response_invalid")
        if result.get("isError") and not result.get("error"):
            return failure("tool_unavailable")
        if result.get("error"):
            error = result["error"]
            code = error.get("code") if isinstance(error, dict) else "tool_unavailable"
            return failure(code if code in TRANSIENT | TERMINAL | PERMANENT else "tool_error")
        result = {**result, "untrusted_content": True}
        can_offload = name not in WORKSPACE_READ_TOOLS | WORKSPACE_WRITE_TOOLS | SUBAGENT_TOOLS
        if can_offload and isinstance(result.get("content"), str):
            raw_text = result["content"]
            encoded = raw_text.encode("utf-8")
            inline_limit = min(settings.TOOL_OFFLOAD_INLINE_BYTES, settings.TOOL_RESULT_MAX_BYTES // 2)
            if len(encoded) > inline_limit and self.artifact_store is not None:
                title = result.get("title") or args.get("url") or args.get("query") or name
                descriptor = await self.artifact_store.offload(
                    title=str(title),
                    content=raw_text,
                    source="web" if name in ("fetch_web_page", "search_web") else "tool",
                    url=result.get("url") or args.get("url"),
                )
                result["content"] = encoded[:inline_limit].decode("utf-8", errors="ignore")
                result["truncated"] = True
                result["offloaded"] = {
                    **descriptor,
                    "hint": "完整正文已保存到本轮工作区，请使用 read_workspace_artifact 或 grep_workspace_artifact 分段读取。",
                }
        if can_offload and self.artifact_store is not None:
            await self._offload_list_items(name, result)
        return normalize(name, result)

    async def _offload_list_items(self, name, result):
        serialized = json.dumps(result, ensure_ascii=False, default=str).encode("utf-8")
        if len(serialized) <= settings.TOOL_RESULT_MAX_BYTES:
            return
        for field, text_key in (("references", "content"), ("results", "snippet")):
            rows = result.get(field)
            if not isinstance(rows, list):
                continue
            updated = []
            for item in rows:
                if not isinstance(item, dict):
                    updated.append(item)
                    continue
                body = item.get(text_key) or (item.get("content") if field == "results" else "")
                if isinstance(body, str) and len(body.encode("utf-8")) > 900:
                    meta = item.get("chunk_metadata") or {}
                    title = item.get("title") or meta.get("title") or item.get("url") or name
                    descriptor = await self.artifact_store.offload(
                        title=str(title),
                        content=body,
                        source=str(item.get("source") or ("web" if field == "results" else "local")),
                        url=item.get("url"),
                        document_id=item.get("document_id"),
                    )
                    preview = body.encode("utf-8")[:600].decode("utf-8", errors="ignore")
                    row = {**item, text_key: preview, "truncated": True, "offloaded": descriptor}
                    if field == "results" and "content" in row and len(str(row["content"]).encode("utf-8")) > 900:
                        row["content"] = preview
                    updated.append(row)
                else:
                    updated.append(item)
            result[field] = updated

    async def _perform(self, name, args, digest, cache_key, config):
        # Nonempty KB results always revisit SQL read permissions. Empty
        # results contain no private text and may reuse the negative result
        # after the durable session/owner check, without repeating inference.
        cached = self.cache.get(cache_key)
        empty_knowledge = (name == 'search_career_knowledge' and cached is not None
                           and not cached.get('error') and cached.get('references') == [])
        if cache_key in self.cache and (name != "search_career_knowledge" or empty_knowledge):
            cached = self.cache[cache_key]
            rows = cached.get("references", cached.get("results"))
            try:
                await self.store.reuse(
                    self.id,
                    self.owner_id,
                    tool=name,
                    args_hash=digest,
                    web=name in NETWORK_TOOLS,
                    result_count=len(rows) if isinstance(rows, list) else None,
                )
            except PermissionError:
                return failure("execution_stopped")
            except Exception:
                return failure("audit_unavailable")
            reused = {**self.cache[cache_key], "reused": True}
            if name == "search_web" and isinstance(reused.get("results"), list):
                reused["results"] = reused["results"][: args.get("count", 5)]
            return reused
        routes = [self.handlers[name]]
        if name in self.fallbacks:
            routes.append(self.fallbacks[name])
        last = failure("tool_unavailable")
        for route_index, (tool, provider) in enumerate(routes):
            for attempt in range(settings.TOOL_RETRY_LIMIT + 1):
                check_operation_deadline()
                if self.guard:
                    self.guard()
                # Ledger failures are not provider failures and must not trigger a replay.
                try:
                    receipt = await self.store.reserve(
                        self.id,
                        self.owner_id,
                        tool=name,
                        provider=provider,
                        args_hash=digest,
                        web=name in NETWORK_TOOLS,
                    )
                except PermissionError:
                    self.halted = True
                    return failure("execution_stopped")
                except ToolQuotaExceeded:
                    self.halted = True
                    return failure("budget_exceeded")
                except Exception:
                    self.halted = True
                    return failure("audit_unavailable")
                started = time.monotonic()
                self.capacity["attempts"] += 1
                self.capacity["web_attempts"] += int(name in NETWORK_TOOLS)
                trace = RetrievalTrace()
                call_record = {'id': str(receipt), 'tool': name, 'provider': provider,
                               'status': 'running', 'fallback': route_index > 0}
                if name == 'search_career_knowledge':
                    call_record['retrieval_stages'] = trace.rows
                self.calls.append(call_record)
                try:
                    charge_model_call()
                    budget = invocation_budget.get()
                    timeout = (settings.TOOL_LOCAL_SEARCH_TIMEOUT if name == 'search_career_knowledge'
                               and provider == 'local' else settings.TOOL_CALL_TIMEOUT)
                    remaining = budget.deadline - time.monotonic() if budget else timeout
                    with trace.capture():
                        async with asyncio.timeout(min(timeout, max(0.001, remaining))):
                            raw = await tool.ainvoke(args, config={**(config or {}), "callbacks": []})
                    last = await self._normalize_output(name, args, raw)
                except (BudgetExceeded, InsufficientCredits) as exc:
                    call_record.update(status='blocked', error_code='insufficient_credits'
                                       if isinstance(exc, InsufficientCredits) else 'budget_exceeded')
                    self.halted = True
                    await self._settle_interruption(
                        receipt,
                        status="blocked",
                        terminal=True,
                        error_code="insufficient_credits"
                        if isinstance(exc, InsufficientCredits)
                        else "budget_exceeded",
                    )
                    raise
                except asyncio.CancelledError:
                    call_record.update(status='interrupted', error_code='cancelled')
                    await self._settle_interruption(receipt, status="interrupted", error_code="cancelled")
                    raise
                except (APIStatusError, httpx.HTTPStatusError) as exc:
                    status = getattr(exc, "status_code", None) or exc.response.status_code
                    last = failure(
                        "upstream_auth_or_access"
                        if status in (401, 403)
                        else "upstream_rate_limited"
                        if status == 429
                        else "upstream_unavailable"
                        if status >= 500
                        else "invalid_parameters"
                    )
                except (TimeoutError, ConnectionError, httpx.TransportError):
                    # A timed-out local forward can still be running in its
                    # native thread. Immediate retries amplify memory pressure.
                    last = failure("local_search_timeout" if name == 'search_career_knowledge'
                                   and provider == 'local' else "upstream_timeout")
                except (ValueError, TypeError):
                    last = failure("invalid_parameters")
                except Exception:
                    last = failure("tool_error")
                finally:
                    context = execution_context.get()
                    if context and context.owner_id == self.owner_id:
                        await record_timings(context, trace.timings)
                code = (last.get("error") or {}).get("code")
                rows = last.get("references", last.get("results"))
                count = len(rows) if isinstance(rows, list) else None
                duration = round((time.monotonic() - started) * 1000)
                try:
                    await self.store.finish(
                        receipt,
                        status="failed" if code else "completed",
                        error_code=code,
                        duration_ms=duration,
                        result_count=count,
                        terminal=code in TERMINAL,
                    )
                except Exception:
                    call_record.update(status='failed', error_code='audit_unavailable')
                    self.halted = True
                    return failure("audit_unavailable")
                call_record.update(
                    {
                        "id": str(receipt),
                        "tool": name,
                        "provider": provider,
                        "status": "failed" if code else "completed",
                        "error_code": code,
                        "duration_ms": duration,
                        "result_count": count,
                        "fallback": route_index > 0,
                    }
                )
                if not code:
                    value = {
                        **last,
                        "provider_used": provider,
                        "reused": bool(last.get("reused")) if name == "search_career_knowledge" else False,
                    }
                    self.cache[cache_key] = value
                    return value
                if code in TERMINAL or code not in TRANSIENT:
                    self.halted = code in TERMINAL
                    return last
                if attempt < settings.TOOL_RETRY_LIMIT:
                    if not self.retry_safety.get((name, provider), True) and code != "upstream_rate_limited":
                        break  # Ambiguous billable search POST: do not replay it.
                    # Read-only retries only. This is still charged as a new attempt.
                    await asyncio.sleep(0.25 * 2**attempt)
        self.cache[cache_key] = last
        return last
