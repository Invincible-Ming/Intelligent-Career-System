"""SSE lifecycle, progress and bounded persistence for owned chat generations."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from contextlib import aclosing

import anyio
from fastapi.responses import StreamingResponse
from httpx import TimeoutException
from openai import APITimeoutError
from starlette.requests import ClientDisconnect

from app.agents.workflow import chat_agent_config, get_chat_agent_tools, get_chat_mcp_agent
from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.execution_context import execution_context
from app.core.limits import BudgetExceeded, invocation_budget
from app.services.bailian import ModelServiceError, bailian_service, public_model_error
from app.services.chat_evidence import ChatEvidence, has_lookup_tools
from app.services.chat_intent import IntentAnalysis
from app.services.chat_lease import ChatLeaseLost
from app.services.chat_stream import stream_agent_reply, stream_with_heartbeats
from app.services.chat_usage import current_summary, reply_metadata
from app.services.conversation_service import conversation_service
from app.services.credits import InsufficientCredits
from app.services.research import append_research_context, blocked_research_reply

logger = logging.getLogger(__name__)

SSE_HEARTBEAT_SECONDS = 5.0
PREPARE_POLL_SECONDS = .25

CHAT_INTERRUPTION_MESSAGES = {
    'lease_lost': '会话状态已变化，本次回复已停止。请重新载入聊天记录后重试。',
    'lease_expired': '会话执行已超时，请重新载入聊天记录后重试。',
    'lease_renewal_failed': '暂时无法确认会话状态，本次回复已停止。请重新载入聊天记录后重试。',
    'total_timeout': '本次回复超过总耗时上限，请稍后重试。',
    'operation_limit': '本次操作已达到调用次数上限，已保留已获取来源，请重试或缩小范围。',
    'insufficient_credits': '当前可用积分不足，本次回复已停止。',
    'upstream_cancelled': '模型或工具调用意外中断，请稍后重试。',
    'client_disconnected': '连接已断开，请查看聊天记录后重试。',
    'request_cancelled': '本次回复已中断，请查看聊天记录后重试。',
}


def cancellation_reason(lease, connection_state):
    if connection_state.get('disconnected'):
        return 'client_disconnected'
    budget = invocation_budget.get()
    if budget is not None and time.monotonic() >= budget.deadline:
        return 'total_timeout'
    if getattr(lease, 'lost', False):
        return getattr(lease, 'failure_code', None) or 'lease_lost'
    task = asyncio.current_task()
    return 'request_cancelled' if task is not None and task.cancelling() else 'upstream_cancelled'


def lease_error(lease):
    code = getattr(lease, 'failure_code', None) or 'lease_lost'
    return {'type': code, 'message': CHAT_INTERRUPTION_MESSAGES.get(code, CHAT_INTERRUPTION_MESSAGES['lease_lost'])}


class ClosingChatResponse(StreamingResponse):
    """Release the conversation even if a disconnected stream never starts."""
    def __init__(self, *args, on_close, connection_state=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.execution_context = execution_context.get()
        self.on_close = on_close
        self.connection_state = connection_state if connection_state is not None else {}

    async def __call__(self, scope, receive, send):
        token = execution_context.set(self.execution_context)
        try:
            await self._call(scope, receive, send)
        finally:
            execution_context.reset(token)

    async def _call(self, scope, receive, send):
        async def watched_receive():
            message = await receive()
            if message['type'] == 'http.disconnect':
                self.connection_state['disconnected'] = True
            return message
        try:
            await super().__call__(scope, watched_receive, send)
        except (ClientDisconnect, OSError):
            self.connection_state['disconnected'] = True
            raise
        finally:
            with anyio.CancelScope(shield=True):
                try:
                    async with asyncio.timeout(3):
                        close = getattr(self.body_iterator, 'aclose', None)
                        if close is not None:
                            await close()
                except (Exception, asyncio.CancelledError) as exc:
                    logger.warning('对话响应流清理未完成 error_type=%s', type(exc).__name__)
                finally:
                    try:
                        async with asyncio.timeout(3):
                            await self.on_close()
                    except (Exception, asyncio.CancelledError) as exc:
                        logger.warning('对话响应租约释放未完成 error_type=%s', type(exc).__name__)
def intent_event(conversation_id, analysis, user_message_id=None):
    payload = {'conversation_id': str(conversation_id), 'intent_analysis': analysis.model_dump(mode='json')}
    if user_message_id:
        payload['user_message_id'] = str(user_message_id)
    return 'data: ' + json.dumps(payload, ensure_ascii=False) + '\n\n'


async def fixed_chat_stream(conversation_id, message_id, content, analysis, user_message_id=None, *, reply_stats=None):
    yield intent_event(conversation_id, analysis, user_message_id)
    yield 'data: ' + json.dumps({'conversation_id': str(conversation_id),
                                'choices': [{'delta': {'content': content}, 'finish_reason': None}]},
                               ensure_ascii=False) + '\n\n'
    yield 'data: ' + json.dumps({'conversation_id': str(conversation_id), 'message_id': str(message_id),
                                'reply_stats': reply_stats,
                                'choices': [{'delta': {}, 'finish_reason': 'stop'}]}) + '\n\n'
    yield 'data: [DONE]\n\n'


def evidence_event(conversation_id, evidence, content, *, snapshot=None):
    return 'data: ' + json.dumps({'conversation_id': str(conversation_id),
                                 'event': 'tool_activity',
                                 **(evidence.snapshot(content) if snapshot is None else snapshot)}, ensure_ascii=False) + '\n\n'


async def stream_chat_with_persistence(*, owner_id, conversation_id, messages, temperature, lease,
                                       evidence: ChatEvidence | None = None,
                                       intent_analysis: IntentAnalysis | None = None, user_message_id=None, release_once=None,
                                       web_search: bool = False, prepare_messages=None, connection_state=None,
                                       started_at=None, billing_summary=None, session_factory=None, tool_factory=None):
    session_factory = session_factory or AsyncSessionLocal
    tool_factory = tool_factory or get_chat_agent_tools
    full_content = ''
    skill_draft = None
    completed = False
    finish_reason = 'stop'
    evidence = evidence or ChatEvidence()
    metadata = {'intent_analysis': intent_analysis.model_dump(mode='json')} if intent_analysis else {}
    metadata['web_search'] = web_search
    started = time.monotonic() if started_at is None else started_at
    billing_summary = billing_summary if billing_summary is not None else current_summary(owner_id)
    processing_steps = []
    preparing = None
    reviewing = None
    connection_state = connection_state if connection_state is not None else {}
    last_activity = None

    def progress(stage, label):
        value = {'stage': stage, 'label': label, 'elapsed_ms': round((time.monotonic() - started) * 1000)}
        if not processing_steps or processing_steps[-1]['stage'] != stage:
            processing_steps.append(value)
            del processing_steps[:-32]
        metadata['processing_steps'] = list(processing_steps)
        return 'data: ' + json.dumps({'event': 'progress', 'progress': value,
            'processing_steps': processing_steps}, ensure_ascii=False) + '\n\n'

    def activity_events():
        nonlocal last_activity
        activity = evidence_event(conversation_id, evidence, full_content)
        if activity != last_activity:
            last_activity = activity
            yield activity
            calls = evidence.gateway.calls if evidence.gateway else []
            active = next((stage for call in reversed(calls)
                           for stage in reversed(call.get('retrieval_stages') or [])
                           if stage.get('status') == 'running'), None)
            if active:
                yield progress('retrieval_' + active['stage'], active['label'] + '…')

    def interrupted(reason):
        metadata['interruption_reason'] = reason
        metadata['interruption_message'] = CHAT_INTERRUPTION_MESSAGES.get(reason)

    async def plain_events():
        finish = {}
        async with aclosing(bailian_service.stream_messages(messages=messages, temperature=temperature,
                max_output_tokens=settings.CHAT_MAX_OUTPUT_TOKENS, cache_reuse=len(messages) >= 2,
                on_finish=lambda reason: finish.update(reason=reason), **settings.chat_model_options)) as tokens:
            async for token in tokens:
                yield {'kind': 'delta', 'text': token}
        yield {'kind': 'finish', 'reason': finish.get('reason') or 'stop'}
    try:
        lease.bind()
        if intent_analysis:
            yield intent_event(conversation_id, intent_analysis, user_message_id)
        yield progress('preparing', '我在梳理问题，准备回答…')
        if prepare_messages is not None:
            # Send headers and observable progress before prefetch. Event-driven wakeup
            # replaces tight polling while preserving SSE heartbeats.
            prepare_wake = asyncio.Event()
            previous_notify = evidence._notify
            evidence._notify = prepare_wake.set
            preparing = asyncio.create_task(prepare_messages())
            heartbeat = time.monotonic()
            try:
                while not preparing.done():
                    lease.check()
                    for frame in activity_events():
                        yield frame
                    if time.monotonic() - heartbeat >= SSE_HEARTBEAT_SECONDS:
                        yield ': keep-alive\n\n'
                        heartbeat = time.monotonic()
                    prepare_wake.clear()
                    wait_for_wake = asyncio.create_task(prepare_wake.wait())
                    try:
                        await asyncio.wait(
                            {preparing, wait_for_wake},
                            timeout=SSE_HEARTBEAT_SECONDS,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                    finally:
                        if not wait_for_wake.done():
                            wait_for_wake.cancel()
                            with anyio.CancelScope(shield=True):
                                await asyncio.gather(wait_for_wake, return_exceptions=True)
            finally:
                evidence._notify = previous_notify
            messages = preparing.result()
            yield evidence_event(conversation_id, evidence, full_content)
            yield progress('organizing', '资料查找已结束，我在整理回答…')
        research_sufficient = False
        if evidence.research_runner is not None:
            yield progress('research', '我在按步骤查找并核对资料…')
            updates = asyncio.Event()
            async def changed(_):
                updates.set()
            research = asyncio.create_task(evidence.research_runner.run(on_update=changed))
            research.add_done_callback(lambda _: updates.set())
            try:
                while not research.done():
                    try:
                        await asyncio.wait_for(updates.wait(), timeout=SSE_HEARTBEAT_SECONDS)
                    except TimeoutError:
                        pass
                    updates.clear()
                    yield evidence_event(conversation_id, evidence, full_content)
                messages, research_sufficient = append_research_context(messages, evidence, research.result())
            finally:
                if not research.done():
                    research.cancel()
                with anyio.CancelScope(shield=True):
                    await asyncio.gather(research, return_exceptions=True)
        prefetch_sufficient = bool(
            getattr(getattr(evidence.gateway, 'knowledge_policy', None), 'prefetch_sufficient', False)
            and not getattr(evidence, 'allow_document_build', False)
            and not (evidence.gateway and evidence.gateway.artifact_store.list_descriptors())
        )
        tools = (tool_factory(owner_id=str(owner_id), evidence=evidence, web_search=web_search)
                 if not research_sufficient and not prefetch_sufficient
                 and (not intent_analysis or intent_analysis.allow_tools) else [])
        stopped_reply = blocked_research_reply(evidence)
        lookup_tools_ready = has_lookup_tools(tools, evidence.gateway)
        user_prompt = ''
        for msg in reversed(messages):
            if msg.get('role') == 'user' and isinstance(msg.get('content'), str):
                user_prompt = msg['content']
                break
        early_reply = (
            evidence.acceptance.early_missing_material_reply(
                has_lookup_tools=lookup_tools_ready,
                reference_sources_count=len(evidence.sources),
                selection=(evidence.skill or {}).get('selection'),
                skill_context_status=getattr(evidence, 'skill_context_status', None),
                web_search=web_search,
                current_message=user_prompt,
            )
            if evidence.acceptance is not None
            else None
        )
        if early_reply and not stopped_reply:
            stopped_reply, evidence.acceptance_receipt = early_reply
        if stopped_reply:
            lease.check()
            full_content = stopped_reply
            yield 'data: ' + json.dumps({'conversation_id': str(conversation_id),
                'choices': [{'delta': {'content': stopped_reply}, 'finish_reason': None}]}, ensure_ascii=False) + '\n\n'
        else:
            if tools:
                agent = get_chat_mcp_agent(temperature=temperature, owner_id=str(owner_id), evidence=evidence, web_search=web_search)
                source = stream_agent_reply(agent, messages, chat_agent_config(), evidence)
            else:
                source = plain_events()
            async with aclosing(stream_with_heartbeats(source)) as answer_events:
                async for event in answer_events:
                    lease.check()
                    if event['kind'] == 'heartbeat':
                        yield ': keep-alive\n\n'
                    elif event['kind'] == 'idle':
                        for frame in activity_events():
                            yield frame
                    elif event['kind'] == 'activity':
                        yield progress(event['stage'], event['label'])
                        yield evidence_event(conversation_id, evidence, full_content, snapshot=event.get('snapshot'))
                    elif event['kind'] == 'finish':
                        finish_reason = event['reason']
                    elif event['kind'] == 'replace':
                        full_content = event['text']
                        yield 'data: ' + json.dumps({'event': 'answer_replace', 'content': full_content}, ensure_ascii=False) + '\n\n'
                    elif event['kind'] == 'delta':
                        if not processing_steps or processing_steps[-1]['stage'] != 'writing':
                            yield progress('writing', '我正在回答…')
                        full_content += event['text']
                        yield 'data: ' + json.dumps({'conversation_id': str(conversation_id),
                            'choices': [{'delta': {'content': event['text']}, 'finish_reason': None}]}, ensure_ascii=False) + '\n\n'
        if not full_content.strip():
            raise ModelServiceError(code='empty_response')
        if evidence.acceptance and evidence.acceptance_receipt is None:
            if not stopped_reply:
                skill_draft = full_content
            yield progress('skill_acceptance', '我在核对原文依据和交付要求…')
            phase_wake = asyncio.Event()
            previous_phase_cb = getattr(evidence.acceptance, 'on_phase_change', None)
            evidence.acceptance.on_phase_change = lambda _: phase_wake.set()
            reviewing = asyncio.create_task(evidence.acceptance.finish(full_content, messages, lease.check,
                                                                       finish_reason=finish_reason))
            phase = 'skill_acceptance'
            heartbeat = time.monotonic()
            try:
                while not reviewing.done():
                    lease.check()
                    if evidence.acceptance.phase != phase:
                        phase = evidence.acceptance.phase
                        yield progress(phase, '我在修正不符合要求的内容…' if phase == 'skill_correction' else '我在复核修正后的回答…')
                    if time.monotonic() - heartbeat >= SSE_HEARTBEAT_SECONDS:
                        yield ': keep-alive\n\n'
                        heartbeat = time.monotonic()
                    phase_wake.clear()
                    wait_for_phase = asyncio.create_task(phase_wake.wait())
                    try:
                        await asyncio.wait(
                            {reviewing, wait_for_phase},
                            timeout=SSE_HEARTBEAT_SECONDS,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                    finally:
                        if not wait_for_phase.done():
                            wait_for_phase.cancel()
                            with anyio.CancelScope(shield=True):
                                await asyncio.gather(wait_for_phase, return_exceptions=True)
            finally:
                evidence.acceptance.on_phase_change = previous_phase_cb
            checked_content, evidence.acceptance_receipt = reviewing.result()
            if checked_content != full_content:
                full_content = checked_content
                yield 'data: ' + json.dumps({'event': 'answer_replace', 'content': full_content}, ensure_ascii=False) + '\n\n'
        complete_event = progress('complete', '回答已完成')
        metadata['finish_reason'] = finish_reason
        metadata.update(evidence.snapshot(full_content))
        metadata.update(reply_metadata(started, billing_summary))
        async with session_factory() as session:
            await lease.guard(session)
            assistant = await conversation_service.add_message(session=session, owner_id=owner_id,
                                                               conversation_id=conversation_id,
                                                               role='assistant', content=full_content, metadata=metadata,
                                                               skill_draft=skill_draft, draft_finish_reason=finish_reason)
        completed = True
        yield complete_event
        yield 'data: ' + json.dumps({'conversation_id': str(conversation_id), 'message_id': str(assistant.id),
                                     **evidence.snapshot(full_content),
                                     'processing_steps': processing_steps,
                                     'reply_stats': metadata['reply_stats'],
                                     'choices': [{'delta': {}, 'finish_reason': finish_reason}]}) + '\n\n'
        yield 'data: [DONE]\n\n'
    except GeneratorExit:
        interrupted('client_disconnected')
        raise
    except asyncio.CancelledError:
        reason = cancellation_reason(lease, connection_state)
        interrupted(reason)
        if reason in ('lease_lost', 'lease_expired', 'lease_renewal_failed', 'upstream_cancelled'):
            evidence.interrupt()
            yield evidence_event(conversation_id, evidence, full_content)
            yield 'data: ' + json.dumps({'error': {'type': reason,
                'message': CHAT_INTERRUPTION_MESSAGES[reason]},
                'reply_stats': reply_metadata(started, billing_summary)['reply_stats']}, ensure_ascii=False) + '\n\n'
            yield 'data: [DONE]\n\n'
        else:
            raise  # Disconnects and outer deadlines belong to the response/middleware.
    except InsufficientCredits as exc:
        interrupted('insufficient_credits')
        metadata['interruption_message'] = str(exc)
        yield 'data: ' + json.dumps({
            'error': {'type': 'insufficient_credits', 'message': str(exc)},
            'reply_stats': reply_metadata(started, billing_summary)['reply_stats'],
        }, ensure_ascii=False) + '\n\n'
        yield 'data: [DONE]\n\n'
    except BudgetExceeded as exc:
        interrupted('operation_limit')
        if str(exc):
            metadata['interruption_message'] = str(exc)
        raise
    except Exception as exc:
        error = lease_error(lease) if isinstance(exc, ChatLeaseLost) else public_model_error(exc)
        if (isinstance(exc, (TimeoutError, TimeoutException, APITimeoutError))
                or getattr(exc, 'code', None) == 'request_timeout' or getattr(exc, 'status_code', None) == 504):
            error = {'type': 'upstream_timeout', 'message': '模型服务响应超时，请稍后重试。'}
        interrupted(error['type'])
        metadata['interruption_message'] = error['message']
        evidence.interrupt('failed')
        yield evidence_event(conversation_id, evidence, full_content)
        yield 'data: ' + json.dumps({'error': error, 'reply_stats': reply_metadata(started, billing_summary)['reply_stats']}, ensure_ascii=False) + '\n\n'
        yield 'data: [DONE]\n\n'
    finally:
        if not completed:
            if not metadata.get('interruption_reason'):
                interrupted(cancellation_reason(lease, connection_state))
            logger.warning('对话生成已中断 conversation_id=%s reason=%s stage=%s elapsed_ms=%s',
                           conversation_id, metadata['interruption_reason'],
                           processing_steps[-1]['stage'] if processing_steps else 'preparing',
                           round((time.monotonic() - started) * 1000))
        # AnyIO also cancels every await after an SSE disconnect. Shield the
        # bounded cleanup scope itself, not just a detached asyncio task.
        with anyio.CancelScope(shield=True):
            try:
                async with asyncio.timeout(3):
                    try:
                        if preparing is not None and not preparing.done():
                            preparing.cancel()
                            await asyncio.gather(preparing, return_exceptions=True)
                        if reviewing is not None and not reviewing.done():
                            reviewing.cancel()
                            await asyncio.gather(reviewing, return_exceptions=True)
                        if not completed and (
                            full_content or evidence.calls
                            or (evidence.gateway and (evidence.gateway.plan or evidence.gateway.calls))
                            or metadata.get('interruption_reason') == 'insufficient_credits'
                        ):
                            if skill_draft is not None and evidence.acceptance_receipt is None:
                                evidence.acceptance_receipt = evidence.acceptance.receipt('not_checked', ['interrupted'])
                            elif evidence.acceptance_receipt and evidence.acceptance_receipt['status'] == 'passed':
                                evidence.acceptance_receipt = {**evidence.acceptance_receipt, 'status': 'not_checked',
                                    'issues': [{'code': 'interrupted', 'label': '执行已中断，验收结果未完成交付'}]}
                            evidence.interrupt()
                            metadata.update(reply_metadata(started, billing_summary))
                            async with session_factory() as session:
                                await lease.guard(session)
                                await conversation_service.add_message(session=session, owner_id=owner_id,
                                                                       conversation_id=conversation_id,
                                                                       role='assistant', content=full_content,
                                                                       metadata={**metadata, **evidence.snapshot(full_content), 'incomplete': True},
                                                                       skill_draft=skill_draft, draft_finish_reason=finish_reason)
                    finally:
                        if release_once:
                            await release_once()
                        else:
                            await lease.close()
            except (Exception, asyncio.CancelledError) as exc:
                logger.warning('对话流清理未完成 conversation_id=%s error_type=%s', conversation_id, type(exc).__name__)


