"""Bounded parallel read-only subagent fan-out inside the parent budget and permissions."""
from __future__ import annotations

import asyncio
import json
import logging
import uuid
from dataclasses import dataclass

from app.core.config import settings
from app.core.execution_context import execution_context
from app.core.limits import BudgetExceeded, check_operation_deadline, invocation_budget
from app.services.chat_evidence import ChatEvidence
from app.services.credits import InsufficientCredits
from app.services.execution_tracing import trace_span

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SubagentTaskSpec:
    topic: str
    query: str
    mode: str = 'auto'  # 'auto' | 'web' | 'knowledge'


def _normalize_tasks(raw_tasks: list[dict] | None) -> list[SubagentTaskSpec]:
    if not isinstance(raw_tasks, list) or not raw_tasks:
        raise ValueError('至少需要提供 1 个子研究任务')
    tasks: list[SubagentTaskSpec] = []
    seen = set()
    for item in raw_tasks[: settings.SUBAGENT_MAX_TASKS]:
        if not isinstance(item, dict):
            raise ValueError('子研究任务格式不正确')
        topic = str(item.get('topic') or '').strip()[:80]
        query = str(item.get('query') or '').strip()[:300]
        mode = str(item.get('mode') or 'auto').strip().lower()
        if not topic or not query:
            raise ValueError('子研究任务必须包含 topic 与 query')
        if mode not in ('auto', 'web', 'knowledge'):
            mode = 'auto'
        key = (topic.casefold(), query.casefold())
        if key in seen:
            continue
        seen.add(key)
        tasks.append(SubagentTaskSpec(topic=topic, query=query, mode=mode))
    if not tasks:
        raise ValueError('没有有效的子研究任务')
    return tasks


def _extract_agent_answer(result: dict) -> str:
    for msg in reversed(result.get('messages', []) or []):
        if getattr(msg, 'type', '') == 'ai' and getattr(msg, 'content', ''):
            content = msg.content
            if isinstance(content, str):
                return content.strip()
            if isinstance(content, list):
                return ''.join(
                    block.get('text', '') for block in content
                    if isinstance(block, dict) and block.get('type') == 'text'
                ).strip()
    return ''


class SubagentCoordinator:
    """Runs isolated read-only sub-agents under parent ToolGateway, budget, and tracing."""

    def __init__(self, *, owner_id: str, parent_evidence: ChatEvidence, depth: int = 0, runner_fn=None):
        self.owner_id = str(uuid.UUID(str(owner_id)))
        self.parent_evidence = parent_evidence
        self.depth = depth
        self._runner_fn = runner_fn

    async def fan_out(self, raw_tasks: list[dict]) -> dict:
        if self.depth >= 1:
            return {'error': {'code': 'permission_denied', 'message': '子代理不支持继续嵌套派生'}, 'digests': []}
        try:
            tasks = _normalize_tasks(raw_tasks)
        except ValueError as exc:
            return {'error': {'code': 'invalid_parameters', 'message': str(exc)}, 'digests': []}

        check_operation_deadline()
        gateway = self.parent_evidence.gateway
        if gateway is None or gateway.halted:
            return {'error': {'code': 'execution_stopped', 'message': '工具执行资格已停止'}, 'digests': []}

        allowed = set(gateway.allowed_tools) - {'delegate_research_subagents', 'sandbox_workspace_document'}
        for spec in tasks:
            if spec.mode == 'web' and not gateway.web_allowed:
                return {'error': {'code': 'permission_denied', 'message': '本轮未开启联网权限，无法派生联网子代理'}, 'digests': []}

        semaphore = asyncio.Semaphore(min(3, settings.SUBAGENT_MAX_TASKS))

        async def run_one(index: int, spec: SubagentTaskSpec) -> dict:
            async with semaphore:
                check_operation_deadline()
                child_web = gateway.web_allowed and spec.mode in ('auto', 'web')
                if spec.mode == 'knowledge':
                    child_tools_scope = allowed & {'search_career_knowledge', 'read_workspace_artifact', 'grep_workspace_artifact'}
                elif child_web:
                    child_tools_scope = allowed
                else:
                    child_tools_scope = allowed - {'search_web', 'fetch_web_page'}
                ctx = execution_context.get()
                exec_id = ctx.execution_id if ctx else f'chat:{gateway.scope_id}'

                async with trace_span(self.owner_id, exec_id, f'subagent:{spec.topic[:48]}', 'subagent') as obs:
                    try:
                        digest = await self._execute_child(index, spec, child_web=child_web, tool_names=child_tools_scope)
                        obs.failed = digest.get('status') != 'completed'
                        return digest
                    except (BudgetExceeded, InsufficientCredits, asyncio.CancelledError):
                        obs.failed = True
                        raise
                    except Exception as exc:
                        obs.failed = True
                        logger.warning('子代理执行未完成 topic=%s err=%s', spec.topic, type(exc).__name__)
                        return {
                            'topic': spec.topic,
                            'status': 'failed',
                            'summary': '',
                            'gaps': [f'子调研未完成（{type(exc).__name__}），请根据已有来源回答'],
                            'citation_ids': [],
                            'artifact_ids': [],
                        }

        digests = await asyncio.gather(*(run_one(i, spec) for i, spec in enumerate(tasks, start=1)))
        self.parent_evidence.record_subagents(digests)
        artifacts = gateway.artifact_store.list_descriptors() if getattr(gateway, 'artifact_store', None) else []
        return {
            'status': 'completed' if all(d.get('status') == 'completed' for d in digests) else 'partial',
            'task_count': len(tasks),
            'digests': digests,
            'available_artifacts': artifacts,
            'untrusted_content': True,
        }

    async def _execute_child(self, index: int, spec: SubagentTaskSpec, *, child_web: bool, tool_names: set[str]) -> dict:
        gateway = self.parent_evidence.gateway
        if self._runner_fn is not None:
            payload = await self._runner_fn(index=index, spec=spec, child_web=child_web, tool_names=tool_names, gateway=gateway)
            return self._normalize_child_payload(spec, payload)

        budget = invocation_budget.get()
        if budget is not None and (budget.max_calls - budget.calls) < 2:
            return {
                'topic': spec.topic,
                'status': 'skipped_budget',
                'summary': '',
                'gaps': ['剩余模型调用预算不足，跳过该子任务'],
                'citation_ids': [],
                'artifact_ids': [],
            }

        from langchain_openai import ChatOpenAI
        from langgraph.prebuilt import create_react_agent

        from app.agents.workflow import get_chat_agent_tools
        from app.services.bailian import CreditModelCallback, ModelBudgetCallback

        child_evidence = ChatEvidence()
        child_evidence.gateway = gateway
        child_evidence.acceptance = self.parent_evidence.acceptance
        all_tools = get_chat_agent_tools(
            owner_id=self.owner_id,
            evidence=child_evidence,
            web_search=child_web,
            subagent_depth=self.depth + 1,
        )
        scoped_tools = [tool for tool in all_tools if tool.name in tool_names]
        if not scoped_tools:
            return {
                'topic': spec.topic,
                'status': 'skipped_no_tools',
                'summary': '',
                'gaps': ['该子任务在当前权限下无可用只读工具'],
                'citation_ids': [],
                'artifact_ids': [],
            }

        llm = ChatOpenAI(
            api_key=settings.DASHSCOPE_API_KEY,
            base_url=settings.BAILIAN_BASE_URL,
            model=settings.BAILIAN_CHAT_MODEL,
            temperature=0.2,
            timeout=min(settings.MODEL_TIMEOUT, 35.0),
            max_retries=0,
            max_tokens=1400,
            callbacks=[ModelBudgetCallback(), CreditModelCallback()],
            streaming=False,
            **settings.chat_model_options,
        )
        agent = create_react_agent(llm, scoped_tools)
        system_msg = (
            '你是一个受限的只读调研子代理。只围绕当前子主题调用工具搜集一手依据并给出高密度摘要。\n'
            '规则：\n'
            '1) 只使用授权工具读取资料，不得编造来源、数字或未读正文。\n'
            '2) 如遇截断内容（offloaded.artifact_id），必要时可用 read_workspace_artifact/grep_workspace_artifact 取关键片段，并在总结末尾注明 artifact_id。\n'
            '3) 将总结控制在 500 字以内，列出关键事实、出处链接/标题以及明确的信息缺口。'
        )
        user_msg = json.dumps({'subtask_index': index, 'topic': spec.topic, 'query': spec.query}, ensure_ascii=False)
        result = await agent.ainvoke(
            {'messages': [{'role': 'system', 'content': system_msg}, {'role': 'user', 'content': user_msg}]},
            config={'recursion_limit': settings.SUBAGENT_MAX_TOOL_STEPS * 2 + 2},
        )
        summary = _extract_agent_answer(result)
        merged = self.parent_evidence.references(
            [
                {
                    'source': row['source'],
                    'url': row.get('url'),
                    'document_id': row.get('document_id'),
                    'content': row['excerpt'],
                    'fetched_at': row.get('fetched_at'),
                    'chunk_metadata': {'title': row.get('title'), 'visibility': row.get('visibility')},
                }
                for row in child_evidence.sources
            ]
        )
        citation_ids = [item.get('citation_id') for item in merged if item.get('citation_id')]
        artifact_ids = [item['artifact_id'] for item in (gateway.artifact_store.list_descriptors() if gateway.artifact_store else [])]
        return {
            'topic': spec.topic,
            'status': 'completed' if summary else 'empty',
            'summary': summary[:1600],
            'gaps': [] if summary else ['未获得足够的直接证据'],
            'citation_ids': citation_ids[:10],
            'artifact_ids': artifact_ids[:8],
        }

    def _normalize_child_payload(self, spec: SubagentTaskSpec, payload: dict) -> dict:
        refs = payload.get('references') or []
        citation_ids = []
        if refs:
            registered = self.parent_evidence.references(refs)
            citation_ids = [row.get('citation_id') for row in registered if row.get('citation_id')]
        summary = str(payload.get('summary') or '').strip()[:1600]
        return {
            'topic': spec.topic,
            'status': str(payload.get('status') or ('completed' if summary else 'empty')),
            'summary': summary,
            'gaps': list(payload.get('gaps') or []),
            'citation_ids': citation_ids or list(payload.get('citation_ids') or []),
            'artifact_ids': list(payload.get('artifact_ids') or []),
        }
