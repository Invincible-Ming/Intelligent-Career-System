"""Per-answer web allowance and single-flight result reuse, shared by all web tools."""
import asyncio
import unicodedata
from urllib.parse import urlsplit, urlunsplit

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import StructuredTool

from app.core.limits import BudgetExceeded
from app.services.chat_evidence import tool_payload


def query_key(value):
    return ' '.join(unicodedata.normalize('NFKC', str(value)).casefold().split())


class ChatWebBudget:
    def __init__(self, limit=4):
        self.limit = limit
        self.tasks = {}

    async def execute(self, name, args, operation):
        if name == 'search_web':
            # count changes do not permit another outbound request for the same search.
            key = (name, query_key(args.get('query', '')))
        else:
            url = urlsplit(str(args.get('url', '')))
            key = (name, urlunsplit((url.scheme.lower(), url.netloc.lower(), url.path, url.query, '')))
        reused = key in self.tasks
        if not reused:
            if len(self.tasks) >= self.limit:
                return {'error': {'code': 'tool_limit_reached', 'message': f'本轮联网搜索与网页读取已达到{self.limit}次上限，请用已有资料回答'}, 'results': []}
            self.tasks[key] = asyncio.create_task(self._perform(name, operation))
        result = await self.tasks[key]
        return {**result, 'reused': reused}

    async def _perform(self, name, operation):
        try:
            raw = await operation()
            payload = tool_payload(raw)
            if payload:
                return payload
            if name == 'fetch_web_page' and isinstance(raw, str):
                if raw.startswith(('无法读取该网页：', '读取失败：')):
                    return {'error': {'code': 'page_unavailable', 'message': '未能读取该网页正文'}, 'results': []}
                return {'content': raw}
            return {'error': {'code': 'response_invalid', 'message': '搜索返回格式异常'}, 'results': []}
        except BudgetExceeded:
            raise
        except Exception:
            # Tool exceptions can embed transport credentials. Only emit an owned message.
            return {'error': {'code': 'tool_unavailable', 'message': '联网工具暂时不可用'}, 'results': []}


def bounded_web_tool(original, budget):
    async def invoke(config: RunnableConfig, **kwargs):
        return await budget.execute(original.name, kwargs, lambda: original.ainvoke(kwargs, config=config))

    return StructuredTool(name=original.name, description=original.description,
                          args_schema=original.args_schema, coroutine=invoke)
