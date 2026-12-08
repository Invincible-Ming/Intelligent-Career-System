"""Per-answer sources and factual tool activity; never expose raw tool output or reasoning."""
from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import time
from urllib.parse import urlsplit

TOOL_LABELS = {
    'search_career_knowledge': '检索知识库与我的文件',
    'search_web': '搜索公开网页',
    'fetch_web_page': '读取公开网页',
    'read_workspace_artifact': '读取完整资料片段',
    'grep_workspace_artifact': '定位资料关键段落',
    'delegate_research_subagents': '并行分治调研子任务',
    'sandbox_workspace_document': '沙箱排版生成与校验文件',
}
ERROR_LABELS = {
    'upstream_auth_or_access': '搜索来源拒绝访问或账号异常',
    'upstream_rate_limited': '搜索来源限流', 'upstream_redirect': '搜索来源要求跳转',
    'upstream_unavailable': '搜索来源暂时不可用', 'upstream_timeout': '搜索来源响应超时',
    'local_search_timeout': '本机检索超时或仍在处理上一轮请求',
    'local_search_paused': '本轮已暂停知识库检索，相关资料未核实',
    'knowledge_prefetch_sufficient': '使用本轮已有预检索资料',
    'knowledge_search_exhausted': '本轮改写补查已结束',
    'knowledge_query_rewrite_required': '相同关键词未重复检索',
    'upstream_network': '搜索来源连接失败或超时', 'response_invalid': '返回格式异常',
    'challenge_or_layout': '验证页面或页面结构变化', 'search_key_missing': '未配置搜索 API Key',
    'configuration_error': '搜索配置异常', 'broker_unavailable': '搜索代理不可用',
    'tool_limit_reached': '已达到本轮联网次数上限', 'tool_unavailable': '联网工具不可用',
    'page_unavailable': '网页正文读取失败',
    'page_verification_required': '网页需要访问验证',
    'page_access_denied': '目标网站拒绝本次网页读取',
    'page_not_found': '网页已移除或不存在',
    'page_no_body': '网页没有可读取的正文',
    'job_listing_closed': '职位已停止招聘',
    'job_details_missing': '网页缺少可用的职位职责或要求',
    'native_search_failed': '百炼联网搜索未完成', 'search_auth_error': '百炼搜索权限或账号异常',
    'search_not_executed': '本次未实际执行搜索', 'invalid_search_query': '搜索词格式不正确',
}


def public_link(value):
    try:
        url = urlsplit(value)
        host = (url.hostname or '').casefold()
        if url.scheme not in ('https', 'http') or not host or url.username or url.password or url.port not in (None, 80, 443):
            return None
        if host == 'localhost' or host.endswith(('.localhost', '.local', '.internal')) or '.' not in host:
            return None
        try:
            if not ipaddress.ip_address(host).is_global:
                return None
        except ValueError:
            pass
        if any(ord(c) <= 32 for c in value):
            return None
        return value[:2000]
    except (TypeError, ValueError):
        return None


def tool_payload(content):
    """MCP adapters may return a dict, JSON text, or a list of text blocks."""
    if isinstance(content, dict):
        return content
    if isinstance(content, list):
        for part in content[:20]:
            parsed = tool_payload(part.get('text', '') if isinstance(part, dict) else '')
            if parsed:
                return parsed
        return {}
    if isinstance(content, str) and len(content) <= 250000:
        try:
            parsed = json.loads(content)
            return parsed if isinstance(parsed, dict) else {}
        except ValueError:
            pass
    return {}


def has_lookup_tools(tools, gateway=None) -> bool:
    """Return True when tools can search beyond a match/learning public-only KB subset."""
    public_only_kb = bool(getattr(gateway, 'public_knowledge_only', False))
    return any(
        t.name in ('search_web', 'fetch_web_page', 'delegate_research_subagents')
        or (t.name == 'search_career_knowledge' and not public_only_kb)
        for t in (tools or ())
    )


class ChatEvidence:
    def __init__(self):
        self.sources = []
        self.manifest = None
        self.calls = {}
        self._source_keys = {}
        self._started = {}
        # Request-local only: never share another user's retrieval or evidence.
        self.knowledge_cache = {}
        self.prefetch_status = None
        self.gateway = None
        self.defer_references = False
        self.research_runner = None
        self.skill = None
        self.acceptance = None
        self.acceptance_receipt = None
        self.conversation_id = None
        self.allow_document_build = False
        self.skill_context_status = None
        self.subagent_runs = []
        self.generated_artifacts = []
        self._notify = None

    def touch(self):
        if self._notify is not None:
            self._notify()

    def record_subagents(self, digests):
        for row in digests or []:
            self.subagent_runs.append({
                'topic': str(row.get('topic') or '')[:80],
                'status': str(row.get('status') or 'unknown')[:32],
                'citation_ids': list(row.get('citation_ids') or [])[:10],
                'artifact_ids': list(row.get('artifact_ids') or [])[:8],
                'gaps': list(row.get('gaps') or [])[:4],
            })
        del self.subagent_runs[:-16]

    def references(self, rows):
        """Attach server-assigned IDs only to actual retrieved text, with bounded snapshots."""
        output = []
        for row in rows:
            content = row.get('content')
            if not isinstance(content, str) or not content.strip():
                continue
            identifier = str(row.get('document_id') or '')
            webpage = public_link(row.get('url')) if row.get('source') == 'web' else None
            if row.get('source') == 'web' and not webpage:
                continue
            key = (webpage or identifier, hashlib.sha256(content.encode()).hexdigest())
            citation_id = self._source_keys.get(key)
            meta = row.get('chunk_metadata') or {}
            if not citation_id and len(self.sources) < 30:
                citation_id = str(len(self.sources) + 1)
                source = {
                    'citation_id': citation_id, 'document_id': identifier,
                    'title': str(meta.get('source_filename') or meta.get('title') or '未命名资料')[:300],
                    'source': 'web' if webpage else 'local',
                    'visibility': 'public' if meta.get('visibility') == 'public' else 'private',
                    'document_type': str(row.get('document_type') or 'knowledge'),
                    'excerpt': content[:800], 'excerpt_truncated': len(content) > 800 or bool(meta.get('truncated')),
                    'content_sha256': hashlib.sha256(content.encode()).hexdigest(),
                    'section': str(meta.get('section_title') or meta.get('section') or '')[:200],
                }
                if webpage:
                    source.update(url=webpage, fetched_at=row.get('fetched_at'), visibility='public')
                for field in ('page_start', 'page_end'):
                    value = meta.get(field, meta.get('page'))
                    if type(value) is int and value > 0:
                        source[field] = value
                self.sources.append(source)
                self._source_keys[key] = citation_id
            if citation_id and meta.get('wiki_slug'):
                # Hybrid retrieval can register the same document and excerpt first.
                source = self.sources[int(citation_id) - 1]
                if meta.get('source_filename'):
                    source['title'] = str(meta['source_filename'])[:300]
                source.setdefault('wiki_slug', str(meta['wiki_slug'])[:128])
                if meta.get('wiki_title') and source['wiki_slug'] == meta['wiki_slug']:
                    source.setdefault('wiki_title', str(meta['wiki_title'])[:200])
            clean = {k: v for k, v in row.items() if k != 'citation_id'}
            output.append({**clean, **({'citation_id': citation_id} if citation_id else {})})
        self.touch()
        return output

    def observe(self, message, *, measure_time=True):
        kind = getattr(message, 'type', '')
        if kind == 'ai':
            for call in (getattr(message, 'tool_calls', None) or []):
                identifier = str(call.get('id') or '')
                if not identifier or identifier in self.calls or len(self.calls) >= 64:
                    continue
                name = str(call.get('name') or '')[:100]
                args = call.get('args') or {}
                query = args.get('query') if isinstance(args, dict) else None
                self.calls[identifier] = {
                    'id': identifier, 'name': name, 'label': TOOL_LABELS.get(name, '查询公开信息'),
                    'query': query[:160] if isinstance(query, str) and name in TOOL_LABELS else '',
                    'status': 'running', 'result_count': None, 'duration_ms': None,
                }
                self._started[identifier] = time.monotonic() if measure_time else None
        elif kind == 'tool':
            identifier = str(getattr(message, 'tool_call_id', '') or '')
            call = self.calls.get(identifier)
            if not call or call['status'] != 'running':
                return
            payload = tool_payload(getattr(message, 'content', ''))
            failed = getattr(message, 'status', '') == 'error' or bool(payload.get('error')) or payload.get('isError') is True
            field = {'search_career_knowledge': 'references', 'search_web': 'results'}.get(call['name'])
            rows = payload.get(field) if field else None
            count = len(rows) if isinstance(rows, list) else None
            started = self._started[identifier]
            call.update(status='failed' if failed else 'empty' if count == 0 else 'completed',
                        result_count=count, duration_ms=round((time.monotonic() - started) * 1000) if started is not None else None)
            error = payload.get('error')
            code = error.get('code') if isinstance(error, dict) else payload.get('error_code')
            if isinstance(code, str) and code in ERROR_LABELS:
                call.update(error_code=code, error_label=ERROR_LABELS[code])
            call['reused'] = payload.get('reused') is True
            if payload.get('provider') == 'bailian_responses':
                call['label'] = '百炼联网搜索'
                if type(payload.get('web_search_requests')) is int:
                    call['web_search_requests'] = max(0, payload['web_search_requests'])
            if type(payload.get('filtered_count')) is int:
                call['filtered_count'] = max(0, payload['filtered_count'])
            if call['name'] == 'search_web' and isinstance(rows, list):
                call['web_results'] = [{'title': str(row.get('title') or '网页来源')[:300], 'url': public_link(row.get('url'))}
                                       for row in rows[:5] if isinstance(row, dict) and public_link(row.get('url'))]
        self.touch()

    def interrupt(self, status='interrupted'):
        for identifier, call in self.calls.items():
            if call['status'] == 'running':
                started = self._started[identifier]
                call.update(status=status, duration_ms=round((time.monotonic() - started) * 1000) if started is not None else None)

    def snapshot(self, content=''):
        cited = set(re.findall(r'\[S?([1-9]\d*)\]', content))
        # Diagnostic only: an existing ID does not prove the claim is supported.
        prose = re.sub(r'```[\s\S]*?```|`[^`\n]*`', '', content)
        referenced = set(re.findall(r'\[S?([1-9]\d*)\]', prose))
        known = {str(item['citation_id']).removeprefix('S') for item in self.sources}
        result = {'sources': [{**item, 'cited': str(item['citation_id']).removeprefix('S') in cited} for item in self.sources],
                  'tool_calls': [dict(item) for item in self.calls.values()]}
        if self.manifest is not None:
            result['execution_manifest'] = self.manifest
        if self.skill is not None:
            result['skill'] = dict(self.skill)
        if self.acceptance_receipt is not None:
            result['skill_acceptance'] = self.acceptance_receipt
        if self.subagent_runs:
            result['subagents'] = list(self.subagent_runs)
        if self.generated_artifacts:
            result['generated_artifacts'] = list(self.generated_artifacts)
        if referenced - known:
            result['citation_validation'] = {'invalid_ids': sorted(referenced - known, key=int)}
        if self.prefetch_status is not None:
            result['knowledge_prefetch'] = dict(self.prefetch_status)
        if self.gateway is not None:
            result['tool_session_id'] = str(self.gateway.id)
            result['tool_execution'] = [dict(call) for call in self.gateway.calls]
            artifacts = getattr(self.gateway, 'artifact_store', None)
            if artifacts is not None:
                items = artifacts.list_descriptors()
                if items:
                    result['offloaded_artifacts'] = items
            policy = getattr(self.gateway, 'knowledge_policy', None)
            if policy is not None and policy.status != 'not_requested':
                result['knowledge_search'] = policy.snapshot()
            if self.gateway.plan:
                result['research_plan'] = self.gateway.public_plan()
        return result
