"""A fixed-endpoint search broker, reachable only via a mounted Unix socket."""
import asyncio
import http.client
import json
import os
import socket
import ssl
import re
import time
import unicodedata
from html.parser import HTMLParser
from urllib.parse import urlencode, urlsplit

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from policy import result_url, validate_query
from search_config import provider_host, provider_name


class SearchResults(HTMLParser):
    def __init__(self):
        super().__init__()
        self.results = []
        self.item = None
        self.depth = 0
        self.heading = False
        self.paragraph = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "li" and "b_algo" in attrs.get("class", "").split():
            self.item = {"title": "", "snippet": "", "url": ""}
            self.depth = 1
        elif self.item is not None:
            if tag == "li":
                self.depth += 1
            if tag == "h2":
                self.heading = True
            if tag == "p":
                self.paragraph = True
            if tag == "a" and self.heading and not self.item["url"]:
                self.item["url"] = result_url(attrs.get("href", "")) or ""

    def handle_endtag(self, tag):
        if self.item is None:
            return
        if tag == "h2":
            self.heading = False
        if tag == "p":
            self.paragraph = False
        if tag == "li":
            self.depth -= 1
            if self.depth == 0:
                if self.item["url"] and self.item["title"].strip():
                    self.results.append(
                        {k: " ".join(v.split())[:(600 if k == "snippet" else 1500)] for k, v in self.item.items()})
                self.item = None
                self.heading = self.paragraph = False

    def handle_data(self, data):
        if self.item is not None:
            if self.heading:
                self.item["title"] += data
            if self.paragraph:
                self.item["snippet"] += data


class SearchError(ValueError):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


def request_search(method, path, *, headers=None, body=None):
    """Pinned-IP HTTPS, fixed Host/SNI, bounded body/time, no redirect or proxy env."""
    addresses = os.environ.get("MCP_SEARCH_ADDRESSES", "").split(",")
    addresses = [a for a in addresses if a]
    if not addresses:
        raise SearchError("configuration_error", "搜索网络尚未就绪")
    deadline = time.monotonic() + 18
    # A billable API POST is never automatically replayed after an ambiguous failure.
    for address in addresses[:2 if method == 'GET' else 1]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        connection = http.client.HTTPSConnection(provider_host(), timeout=min(8, remaining), context=ssl.create_default_context())
        connection._create_connection = (
            lambda destination, timeout, source_address=None, ip=address: socket.create_connection((ip, 443), timeout)
        )
        try:
            connection.request(method, path, body=body, headers={
                "User-Agent": "Mozilla/5.0", "Accept-Encoding": "identity", **(headers or {})})
            response = connection.getresponse()
            if response.status != 200:
                if response.status in (401, 403):
                    raise SearchError("upstream_auth_or_access", "搜索来源拒绝访问，请检查搜索账号或网络")
                if response.status == 429:
                    raise SearchError("upstream_rate_limited", "搜索来源暂时限流，请稍后重试")
                if 300 <= response.status < 400:
                    raise SearchError("upstream_redirect", "搜索来源要求跳转，已按网络策略停止")
                raise SearchError("upstream_unavailable", "搜索来源暂时不可用")
            parts, size = [], 0
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise SearchError("upstream_timeout", "搜索来源响应超时")
                if connection.sock is not None:
                    connection.sock.settimeout(min(8, remaining))
                part = response.read1(min(65536, 1024 * 1024 + 1 - size))
                if not part:
                    break
                parts.append(part); size += len(part)
                if size > 1024 * 1024:
                    raise SearchError("response_invalid", "搜索响应超过大小限制")
            return b"".join(parts), response.getheader("Content-Type", "")
        except SearchError:
            raise
        except (OSError, http.client.HTTPException):
            continue
        finally:
            connection.close()
    raise SearchError("upstream_network", "搜索来源网络连接失败或超时")


def query_terms(query):
    text = unicodedata.normalize('NFKC', query).casefold()
    stop = {'and', 'or', 'the', 'for', 'with', 'vs', 'compare', 'comparison', 'latest',
            'open', 'source', 'tool', 'tools', 'benchmark', 'production', 'site', 'com', 'www',
            'how', 'what', 'which', 'to', 'is', 'in', 'of', 'an', 'on', 'at', 'as'}
    latin = {t for t in re.findall(r'[a-z][a-z0-9+#_.-]+', text) if t not in stop}
    chinese = set()
    for segment in re.findall(r'[\u4e00-\u9fff]+', text):
        chinese.update(segment[i:i+2] for i in range(len(segment)-1))
    chinese -= {'什么', '怎么', '如何', '最新', '介绍', '搜索', '相关', '哪些', '对比'}
    return latin, chinese


JOB_INTENT = re.compile(r'招聘|招募|岗位职责|(?<![a-z0-9])(?:jobs?|hiring|careers?)(?![a-z0-9])')
POSTING_SIGNALS = re.compile(
    JOB_INTENT.pattern + r'|岗位|职位|工作职责|任职要求|薪资|'
    r'(?<![a-z0-9])(?:responsibilities|vacanc(?:y|ies)|job openings?|apply now)(?![a-z0-9])'
)
ROLE_SIGNALS = re.compile(
    r'招聘|招募|岗位|职位|工作职责|任职|求职|实习|工程师|开发人员|'
    r'(?<![a-z0-9])(?:jobs?|hiring|careers?|engineers?|developers?|responsibilities|vacanc(?:y|ies))(?![a-z0-9])'
)
RAG_TERMS = re.compile(r'(?<![a-z0-9])rag(?![a-z0-9])|检索增强生成|retrieval[\s-]+augmented[\s-]+generation')
GENERIC_JOB_TERMS = {'应用', '开发', '技术', '技能', '工作', '要求', '模型'}


def relevant_job_results(query, rows):
    """Keep technology and role evidence together, then prefer title matches."""
    anchors = ROLE_SIGNALS.sub(' ', JOB_INTENT.sub(' ', query))
    rag_query = bool(RAG_TERMS.search(anchors))
    latin, chinese = query_terms(RAG_TERMS.sub(' ', anchors))
    chinese -= GENERIC_JOB_TERMS
    patterns = [
        re.compile(r'(?<![a-z0-9])' + re.escape(term) + r'(?![a-z0-9])')
        for term in sorted(latin)
    ]

    def topic_hits(text):
        if rag_query:
            return int(bool(RAG_TERMS.search(text)))
        latin_hits = sum(bool(pattern.search(text)) for pattern in patterns)
        chinese_hits = sum(term in text for term in chinese)
        return latin_hits + (chinese_hits if chinese_hits >= min(2, len(chinese)) else 0)

    scored = []
    seen = set()
    for row in rows:
        title = unicodedata.normalize('NFKC', row['title']).casefold()
        text = title + ' ' + unicodedata.normalize('NFKC', row['snippet']).casefold()
        hits = topic_hits(text)
        if not POSTING_SIGNALS.search(text) or (not hits and (rag_query or latin or chinese)):
            continue
        # Ignore fragments while preserving distinct query-based listings.
        url = urlsplit(row['url'])
        key = (url.hostname, url.path.rstrip('/'), url.query)
        if key not in seen:
            seen.add(key)
            scored.append(((bool(topic_hits(title)), bool(ROLE_SIGNALS.search(title)), hits), row))
    scored.sort(key=lambda item: item[0], reverse=True)
    return [row for _, row in scored]


def relevant_results(query, rows):
    """A lexical floor, not a semantic correctness score; years alone never qualify."""
    normalized_query = unicodedata.normalize('NFKC', query).casefold()
    if JOB_INTENT.search(normalized_query):
        return relevant_job_results(normalized_query, rows)
    latin, chinese = query_terms(query)
    accepted = []
    for row in rows:
        text = unicodedata.normalize('NFKC', row['title'] + ' ' + row['snippet']).casefold()
        hits = sum(bool(re.search(r'(?<![a-z0-9])' + re.escape(t) + r'(?![a-z0-9])', text)) for t in latin)
        chinese_hits = sum(t in text for t in chinese)
        if not latin and not chinese:
            accepted.append(row)
        elif hits >= (2 if len(latin) >= 4 else 1) or chinese_hits >= min(2, len(chinese) or 2):
            accepted.append(row)
    return accepted


def fetch_search(query, count):
    provider = provider_name()
    if provider == 'bocha':
        key = os.environ.get('MCP_SEARCH_API_KEY', '').strip()
        if not key:
            raise SearchError('search_key_missing', '尚未配置独立的搜索服务 API Key')
        if len(key) > 4096 or any(ord(c) < 33 or ord(c) > 126 for c in key):
            raise SearchError('configuration_error', '搜索 API Key 格式不正确，请检查复制内容')
        body, content_type = request_search('POST', '/v1/web-search', headers={
            'Accept': 'application/json', 'Content-Type': 'application/json', 'Authorization': 'Bearer ' + key},
            body=json.dumps({'query': query, 'freshness': 'noLimit', 'summary': True, 'count': count}, ensure_ascii=False).encode())
        try:
            data = json.loads(body)
            if data.get('code', 200) != 200:
                raise SearchError('upstream_unavailable', '搜索 API 返回业务错误，请检查搜索账号额度及状态')
            items = (data.get('data') or {}).get('webPages', {}).get('value', [])
            if not isinstance(items, list):
                raise ValueError()
            rows = []
            for item in items[:20]:
                if not isinstance(item, dict):
                    continue
                url = result_url(str(item.get('url', '')))
                if url and item.get('name'):
                    rows.append({'title': str(item['name'])[:1500], 'url': url,
                                 'snippet': str(item.get('summary') or item.get('snippet') or '')[:600]})
        except (ValueError, TypeError, AttributeError) as exc:
            if isinstance(exc, SearchError):
                raise
            raise SearchError('response_invalid', '搜索 API 返回格式不支持') from None
    else:
        path = '/search?' + urlencode({'q': query, 'count': count, 'mkt': 'zh-CN', 'setlang': 'zh-Hans'})
        body, content_type = request_search('GET', path, headers={'Accept': 'text/html'})
        if 'text/html' not in content_type:
            raise SearchError('response_invalid', '搜索响应格式不支持')
        parser = SearchResults()
        parser.feed(body.decode('utf-8', errors='replace'))
        rows = parser.results
        if not rows:
            raise SearchError('challenge_or_layout', '未解析到搜索结果，可能是验证页面或页面结构变化')
    relevant = relevant_results(query, rows)
    accepted = relevant[:count]
    return {'results': accepted, 'provider': provider, 'language': 'zh-CN', 'market': 'zh-CN',
            'candidate_count': len(rows), 'filtered_count': len(rows) - len(relevant),
            'result_note': '候选经过基础关键词筛选，仍需核对原文' if accepted else '未获得与查询相关的搜索候选',
            'untrusted_content': True}


slots = asyncio.Semaphore(4)


async def search(request: Request):
    try:
        body = await request.body()
        if len(body) > 4096:
            return JSONResponse({"error": "请求过大"}, status_code=413)
        payload = json.loads(body)
        if not isinstance(payload, dict) or set(payload) - {"query", "count"}:
            raise ValueError("仅接受搜索词与结果数量，不接受 URL")
        count = payload.get("count", 5)
        query = validate_query(payload.get("query", ""), count)
    except (ValueError, TypeError, AttributeError):
        return JSONResponse({"error": "非法搜索参数"}, status_code=400)
    started = time.monotonic()
    try:
        async with slots:
            result = await asyncio.to_thread(fetch_search, query, count)
        print(json.dumps({'event': 'search_result', 'provider': result['provider'],
                          'result_count': len(result['results']), 'filtered_count': result['filtered_count'],
                          'duration_ms': round((time.monotonic()-started)*1000)}), flush=True)
        return JSONResponse(result)
    except SearchError as exc:
        print(json.dumps({'event': 'search_error', 'code': exc.code,
                          'duration_ms': round((time.monotonic()-started)*1000)}), flush=True)
        return JSONResponse({'error': {'code': exc.code, 'message': str(exc)}, 'error_code': exc.code, 'results': []}, status_code=502)


app = Starlette(routes=[Route("/search", search, methods=["POST"])])

if __name__ == "__main__":
    os.chmod("/run/search", 0o700)
    try:
        os.unlink("/run/search/search.sock")
    except FileNotFoundError:
        pass
    uvicorn.run(app, uds="/run/search/search.sock", log_level="warning", access_log=False)
