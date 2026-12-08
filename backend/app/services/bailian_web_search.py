"""Native Bailian search behind the existing bounded chat tool interface."""
from __future__ import annotations

from urllib.parse import urlsplit

from langchain_core.tools import tool
from openai import APIStatusError

from app.core.config import settings
from app.core.limits import BudgetExceeded, charge_model_call, model_request_timeout, validate_model_input
from app.services.bailian import bailian_service
from app.services.chat_evidence import public_link
from app.services.credits import ModelCharge
from app.services.model_metrics import ModelObservation


def mapping(value):
    if hasattr(value, 'model_dump'):
        value = value.model_dump()
    return value if isinstance(value, dict) else {}


async def native_search(query, count=5):
    if not isinstance(query, str) or not query.strip() or len(query) > 300 or any(ord(c) < 32 for c in query):
        return {'error': {'code': 'invalid_search_query', 'message': '搜索词应为1～300字，不含控制字符'}, 'results': []}
    if type(count) is not int or not 1 <= count <= 5:
        return {'error': {'code': 'invalid_search_query', 'message': '搜索候选数量应为1～5'}, 'results': []}
    messages = [{'role': 'user', 'content': '请实际联网搜索一次，优先中文及官方资料。只搜索，不调用其他工具。'
                 '给出简短资料摘要和来源链接，不超过250字；未找到就明确说明，不编造来源。查询：' + query.strip()}]
    validate_model_input(messages)
    charge_model_call()
    cap = min(settings.CHAT_WEB_SEARCH_MAX_OUTPUT_TOKENS, settings.MODEL_MAX_OUTPUT_TOKENS)
    charge = await ModelCharge.begin(settings.BAILIAN_CHAT_MODEL, messages, cap,
                                     extra_input=settings.CHAT_WEB_SEARCH_INPUT_RESERVE)
    observation = ModelObservation(settings.BAILIAN_CHAT_MODEL, transport='bailian_web_search', cache_mode='default')
    stream, usage, answer, completed, finish_reason = None, None, '', False, None
    calls, sources, search_requests = {}, {}, None
    extra_searches = False
    incomplete_with_sources = False

    def collect(item):
        nonlocal extra_searches
        item = mapping(item)
        if item.get('type') != 'web_search_call':
            return False
        identifier = str(item.get('id') or 'web_search')
        # DashScope can emit two added events before ws_1.done delivers sources; tolerate up to 2 sub-calls
        # and only cut off runaway (>2) calls once sources have arrived.
        if identifier not in calls and len(calls) >= 2:
            extra_searches = True
            return False
        calls[identifier] = item.get('status')
        for source in mapping(item.get('action')).get('sources') or []:
            source = mapping(source)
            url = public_link(source.get('url'))
            if url and url not in sources and len(sources) < 20:
                sources[url] = {'url': url, 'title': str(source.get('title') or urlsplit(url).hostname)[:300]}
        return True

    try:
        stream = await bailian_service.bailian_chat_client.responses.create(
            model=settings.BAILIAN_CHAT_MODEL, input=messages, tools=[{'type': 'web_search'}],
            tool_choice='required', max_tool_calls=1, max_output_tokens=cap, stream=True, store=False,
            extra_body={'enable_thinking': False}, timeout=model_request_timeout(),
        )
        async for event in stream:
            kind = getattr(event, 'type', '')
            if kind == 'response.output_text.delta':
                text = getattr(event, 'delta', '') or ''
                observation.token(text)
                answer += text
                if len(answer.encode()) > cap * 16:
                    answer = answer.encode()[:cap * 16].decode('utf-8', errors='ignore')
                    finish_reason = 'length'
                    break
            elif kind in ('response.output_item.added', 'response.output_item.done'):
                collect(getattr(event, 'item', None))
                if extra_searches and sources:
                    finish_reason = 'truncated'
                    break
            elif kind in ('response.completed', 'response.incomplete', 'response.failed'):
                response = mapping(getattr(event, 'response', None))
                usage = response.get('usage') or usage
                for item in response.get('output') or []:
                    collect(item)
                value = mapping(mapping(usage).get('x_tools')).get('web_search')
                actual = mapping(value).get('count')
                search_requests = actual if type(actual) is int and actual >= 0 else len(calls)
                if search_requests > 2:
                    extra_searches = True
                completed = kind == 'response.completed' and response.get('status') == 'completed'
                if kind == 'response.incomplete' and sources and any(st == 'completed' for st in calls.values()):
                    incomplete_with_sources = True
                finish_reason = 'stop' if completed else 'length' if kind == 'response.incomplete' else 'error'
            elif kind == 'error':
                return {'error': {'code': 'native_search_failed', 'message': '百炼联网搜索未完成'}, 'results': []}
        if (extra_searches or incomplete_with_sources) and sources:
            return {
                'results': list(sources.values())[:count],
                'summary': answer or '已截断多余子检索，返回已获取检索来源；请结合已有来源或使用 fetch_web_page 读取正文。',
                'summary_is_model_generated': True,
                'provider': 'bailian_responses',
                'web_search_requests': search_requests or len(calls),
                'untrusted_content': True,
            }
        if extra_searches:
            return {'error': {'code': 'native_search_failed', 'message': '百炼本次检索拆分子查询过多，已自动停止；请精简检索词后重试'}, 'results': []}
        if not completed:
            return {'error': {'code': 'native_search_failed', 'message': '百炼联网搜索未完成，请稍后重试'}, 'results': []}
        if not calls or not search_requests:
            return {'error': {'code': 'search_not_executed', 'message': '百炼本次未实际执行联网搜索'}, 'results': []}
        if not all(status == 'completed' for status in calls.values()):
            return {'error': {'code': 'native_search_failed', 'message': '百炼搜索步骤未成功完成'}, 'results': []}
        return {'results': list(sources.values())[:count], 'summary': answer,
                'summary_is_model_generated': True, 'provider': 'bailian_responses',
                'web_search_requests': search_requests, 'untrusted_content': True}
    except BudgetExceeded:
        raise
    except APIStatusError as exc:
        code = 'search_auth_error' if exc.status_code in (401, 403) else 'upstream_rate_limited' if exc.status_code == 429 else 'native_search_failed'
        return {'error': {'code': code, 'message': '百炼联网搜索不可用，请检查服务权限、额度或稍后重试'}, 'results': []}
    except Exception:
        return {'error': {'code': 'native_search_failed', 'message': '百炼联网搜索连接中断或服务暂不可用'}, 'results': []}
    finally:
        observation.finish(usage=usage, status='completed' if completed else 'interrupted',
                           finish_reason=finish_reason, web_search_requests=search_requests)
        charge.record(usage=usage, output=answer, completed=completed)
        if search_requests is not None:
            charge.note = f'百炼联网搜索 {search_requests} 次；积分按模型Token结算，搜索服务费未折算积分。'
        try:
            if stream is not None:
                await stream.close()
        finally:
            await charge.finish()


@tool('search_web')
async def bailian_search_web(query: str, count: int = 5) -> dict:
    """通过百炼内置搜索获取公开网页，优先中文及官方来源。返回真实来源链接与模型生成的简短检索摘要，摘要仍需核验。"""
    return {'provider': 'bailian_responses', **await native_search(query, count)}
