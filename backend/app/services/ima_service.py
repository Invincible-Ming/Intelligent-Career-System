"""Official ima OpenAPI adapter. Only the configured shared library is accessible.

This is document/content search, not a claim that ima exposes a vector/RAG API.
Credentials stay in the trusted backend. No writes, cookies or private API routes.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from bs4 import BeautifulSoup

from app.core.config import settings
from app.services.outbound_http import pinned_variants
from app.services.web_fetch import FetchBlocked, _check_url

logger = logging.getLogger(__name__)


class ImaUnavailable(Exception):
    """Safe, actionable error, without upstream credentials or signed URLs."""


@dataclass
class HydrationBudget:
    """初选与补位共用的原文获取预算；失败尝试同样消耗次数。"""

    remaining_sources: int = field(default_factory=lambda: settings.IMA_MAX_SOURCES)
    deadline: float = field(default_factory=lambda: (
        asyncio.get_running_loop().time() + settings.IMA_SEARCH_TIMEOUT
    ))


def plain_text(value: str) -> str:
    return BeautifulSoup(value, "html.parser").get_text(" ", strip=True)


def relevant_excerpt(text: str, query: str) -> str:
    """Keep the matching part of long originals rather than always their first page."""
    import jieba

    limit = settings.IMA_MAX_CONTENT_CHARS
    if len(text) <= limit:
        return text
    terms = [word.casefold() for word in jieba.lcut(query)
             if len(word.strip()) > 1 and re.search(r"\w", word)]
    folded = text.casefold()
    hits = [folded.find(word) for word in terms]
    positions = [position for position in hits if position >= 0]
    start = max(0, min(positions) - limit // 4) if positions else 0
    return text[start:start + limit]


def _trusted_media_url(url: str) -> None:
    """来源白名单与协议/端口校验，不做 DNS 查询。"""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    trusted = host.endswith((".myqcloud.com", ".qq.com"))
    if parts.scheme != "https" or not trusted or parts.port not in (None, 443):
        raise FetchBlocked("ima 原文地址不属于受信内容域名")
    if parts.username or parts.password:
        raise FetchBlocked("不允许携带凭据的地址")


def validate_media_url(url: str) -> None:
    """独立校验入口（脚本、测试用）：白名单 + 解析结果必须为公网地址。"""
    _trusted_media_url(url)
    _check_url(url)


def media_targets(url: str) -> list[tuple[str, dict[str, str], dict[str, str]]]:
    """校验来源后返回按已校验 IP 绑定的请求候选；HTTPS 证书仍按原主机名校验。

    解析只做一次：`pinned_variants` 内部同时完成静态校验与公网地址校验，
    这里不必再调用 `validate_media_url`，否则同一域名会被解析两次。
    """
    _trusted_media_url(url)
    return pinned_variants(url)


class ImaService:
    def __init__(self) -> None:
        self._client: httpx.AsyncClient | None = None
        # 知识库元信息缓存：成功与失败都缓存，避免状态接口每次都等一次远端。
        self._library_cache: tuple[float, dict] | None = None
        self._library_failure: tuple[float, str] | None = None

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                trust_env=False, follow_redirects=False, timeout=settings.IMA_TIMEOUT,
                limits=httpx.Limits(max_connections=10, max_keepalive_connections=5),
            )
        return self._client

    def _headers(self) -> dict[str, str]:
        try:
            client_id = Path(settings.IMA_CLIENT_ID_FILE).expanduser().read_text(encoding="utf-8").strip()
            key = Path(settings.IMA_API_KEY_FILE).expanduser().read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError) as exc:
            raise ImaUnavailable("无法读取 ima 凭证文件，请检查后端配置与文件权限") from exc
        if not client_id or not key or any(c in client_id + key for c in "\r\n"):
            raise ImaUnavailable("ima 凭证为空或格式错误")
        return {"ima-openapi-clientid": client_id, "ima-openapi-apikey": key,
                "ima-openapi-ctx": "skill_version=1.1.10"}

    def _library_id(self) -> str:
        if not settings.IMA_KNOWLEDGE_BASE_ID.strip():
            raise ImaUnavailable("尚未配置供系统共享的 ima 知识库")
        return settings.IMA_KNOWLEDGE_BASE_ID.strip()

    async def _post(self, endpoint: str, body: dict, *, note: bool = False) -> dict:
        # The model and caller cannot supply arbitrary endpoints or a base URL.
        allowed = {"get_knowledge_base", "get_knowledge_list", "search_knowledge", "get_media_info"}
        if endpoint not in allowed and not (note and endpoint == "get_doc_content"):
            raise ImaUnavailable("不支持的 ima 操作")
        base = ("https://ima.qq.com/openapi/note/v1" if note else settings.IMA_BASE_URL)
        if base not in {"https://ima.qq.com/openapi/wiki/v1", "https://ima.qq.com/openapi/note/v1"}:
            raise ImaUnavailable("ima 接口地址必须为官方地址")
        try:
            response = await self.client.post(f"{base}/{endpoint}", headers=self._headers(), json=body)
            if response.status_code in (401, 403):
                raise ImaUnavailable("ima 认证或权限校验失败，请检查凭证及知识库权限")
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict):
                raise ValueError("invalid response")
            code = payload.get("code", payload.get("retcode"))
            if code != 0:
                if code == 220004:
                    raise ImaUnavailable("配置的 ima 知识库 ID 无效，请更新后端 IMA_KNOWLEDGE_BASE_ID")
                if code in (110030, 220030):
                    raise ImaUnavailable("当前 ima 凭证没有读取该资料的权限")
                if code == 110021:
                    raise ImaUnavailable("ima 请求频率受限，请稍后重试")
                raise ImaUnavailable("ima 未能完成请求，请检查知识库状态或稍后重试")
            data = payload.get("data")
            if not isinstance(data, dict):
                raise ValueError("invalid data")
            return data
        except (httpx.HTTPError, ValueError, TypeError) as exc:
            raise ImaUnavailable("ima 服务暂时不可用，请稍后重试") from exc

    async def library_info(self, *, refresh: bool = False) -> dict:
        """知识库元信息，缓存 IMA_LIBRARY_CACHE_TTL 秒，失败结果同样缓存。

        启动自检与 /api/knowledge/status 共用这份缓存：进入知识库设置页不会每次都
        承担一次最长 IMA_TIMEOUT 的远端等待，ima 抖动时也快速返回同一原因。
        """
        now = time.monotonic()
        ttl = settings.IMA_LIBRARY_CACHE_TTL
        if not refresh and ttl > 0:
            if self._library_cache and now - self._library_cache[0] < ttl:
                return dict(self._library_cache[1])
            if self._library_failure and now - self._library_failure[0] < ttl:
                raise ImaUnavailable(self._library_failure[1])
        try:
            info = await self._fetch_library_info()
        except ImaUnavailable as exc:
            self._library_cache = None
            self._library_failure = (now, str(exc))
            raise
        self._library_cache = (now, info)
        self._library_failure = None
        return dict(info)

    async def _fetch_library_info(self) -> dict:
        identifier = self._library_id()
        data = await self._post("get_knowledge_base", {"ids": [identifier]})
        infos = data.get("infos") or {}
        # Official docs use id/name; live endpoints also use kb_id/kb_name.
        if isinstance(infos, dict):
            item = infos.get(identifier, {})
        elif isinstance(infos, list):
            item = next((x for x in infos if x.get("kb_id", x.get("id")) == identifier), {})
        else:
            item = {}
        if not isinstance(item, dict) or not item:
            raise ImaUnavailable("ima 未返回配置的知识库，请检查访问权限")
        return {"name": item.get("name", item.get("kb_name", "ima 知识库")),
                "description": item.get("description", "")}

    async def list_items(self, *, cursor: str = "") -> dict:
        data = await self._post("get_knowledge_list", {
            "knowledge_base_id": self._library_id(), "cursor": cursor, "limit": 20,
        })
        return {"items": [{"title": str(x.get("title", x.get("name", "未命名资料")))[:300]}
                          for x in data.get("knowledge_list", []) if isinstance(x, dict)],
                "is_end": bool(data.get("is_end", True)), "next_cursor": data.get("next_cursor", "")}

    async def search(self, *, query: str, owner_id: str, top_k: int) -> list[dict[str, Any]]:
        """只返回候选与搜索摘要，不下载原文；入选名单确定后再调用 hydrate()。"""
        # A valid application user is mandatory even though this library is shared.
        owner_id = str(uuid.UUID(owner_id))
        query = query.strip()
        if not query or len(query) > 2000:
            raise ValueError("检索问题应为 1～2000 字符")
        async with asyncio.timeout(settings.IMA_SEARCH_TIMEOUT):
            return await self._search(query=query, owner_id=owner_id, top_k=max(1, min(top_k, 20)))

    async def _search(self, *, query: str, owner_id: str, top_k: int) -> list[dict]:
        results: list[dict] = []
        seen: set[str] = set()
        cursor = ""
        for _ in range(2):
            data = await self._post("search_knowledge", {
                "query": query, "knowledge_base_id": self._library_id(), "cursor": cursor,
            })
            for item in data.get("info_list", [])[:20]:
                media_id = item.get("media_id")
                if not media_id or media_id in seen:
                    continue
                seen.add(media_id)
                title = str(item.get("title", "未命名资料"))[:300]
                content = plain_text(str(item.get("highlight_content") or ""))
                rank = len(results) + 1
                # 没有摘要的条目先保留为候选：是否值得下载原文由合并后的入选名单决定，
                # 否则会出现“解析了却没有出现在最终结果里”的浪费。
                results.append({
                    "document_id": f"ima:{media_id}", "document_type": "knowledge",
                    "content": f"资料标题：{title}\n{content[:settings.IMA_MAX_CONTENT_CHARS]}",
                    "score": 1.0 / rank, "source": "ima",
                    "chunk_metadata": {"title": title,
                                       "evidence": "search_excerpt" if content.strip() else "pending",
                                       "score_kind": "rank", "shared_knowledge": True,
                                       "search_query": query,
                                       "media_id": media_id,
                                       "needs_hydration": not content.strip()},
                })
                if len(results) >= top_k:
                    return results
            next_cursor = data.get("next_cursor", "")
            if data.get("is_end", True) or not next_cursor or next_cursor == cursor:
                break
            cursor = next_cursor
        return results

    async def hydrate(self, results: list[dict], *, query: str, owner_id: str,
                      budget: HydrationBudget | None = None) -> list[dict]:
        """为最终入选的条目补正文：已有摘要的直接采用，缺摘要的按预算取原文。

        A title is not evidence. 取不到正文的条目直接丢弃，绝不把标题当事实喂给模型。
        下载次数受 IMA_MAX_SOURCES 限制，初选与补位传入同一预算，不重置次数或截止时间。
        """
        if not results:
            return results
        owner_id = str(uuid.UUID(owner_id))
        if budget is None:
            budget = HydrationBudget()
        # 整批补正文共用一个时间预算，避免 N 条原文各自超时把一次问答拖到一分钟。
        hydrated: list[dict] = []
        for item in results:
            metadata = dict(item.get("chunk_metadata") or {})
            needs = metadata.pop("needs_hydration", False)
            media_id = metadata.pop("media_id", "")
            if needs:
                remaining = budget.deadline - asyncio.get_running_loop().time()
                if not media_id or budget.remaining_sources <= 0 or remaining <= 0:
                    continue
                budget.remaining_sources -= 1
                try:
                    async with asyncio.timeout(remaining):
                        content = await self._media_content(media_id=media_id, owner_id=owner_id, query=query)
                except Exception as exc:
                    logger.info("ima 原文不可读取（%s），跳过无正文资料", type(exc).__name__)
                    content = ""
                if not content.strip():
                    continue
                metadata["evidence"] = "original_excerpt"
                item = {**item, "content": f"资料标题：{metadata.get('title', '未命名资料')}\n"
                                           f"{content[:settings.IMA_MAX_CONTENT_CHARS]}"}
            if "chunk_metadata" in item or metadata:
                item = {**item, "chunk_metadata": metadata}
            hydrated.append(item)
        return hydrated

    async def source_preview(self, *, document_id: str, query: str, owner_id: str) -> dict:
        """重新确认资料属于配置的共享库，再读取正文；不向浏览器传下载凭据。"""
        async with asyncio.timeout(settings.IMA_SEARCH_TIMEOUT):
            candidates = await self.search(query=query, owner_id=owner_id, top_k=20)
            candidate = next((item for item in candidates if item["document_id"] == document_id), None)
            if candidate is None:
                raise LookupError("来源已不在当前知识库的检索结果中，请重新检索")
            media_id = candidate["chunk_metadata"]["media_id"]
            try:
                content = await self._media_content(media_id=media_id, owner_id=owner_id, query=query)
            except (httpx.HTTPError, FetchBlocked, ValueError) as exc:
                raise ImaUnavailable("来源原文暂时不可读取，请稍后重试") from exc
            if not content.strip():
                raise LookupError("暂时无法读取该资料的原文，请在 ima 客户端按标题查看")
            return {"document_id": document_id, "title": candidate["chunk_metadata"]["title"],
                    "content": content, "excerpt": True}

    async def _media_content(self, *, media_id: str, owner_id: str, query: str) -> str:
        # Called only for media returned by search in the configured library.
        data = await self._post("get_media_info", {"media_id": media_id})
        note_id = (data.get("notebook_ext_info") or {}).get("notebook_id")
        if data.get("media_type") == 11 and note_id:
            note = await self._post("get_doc_content", {"note_id": note_id, "target_content_format": 0}, note=True)
            return relevant_excerpt(str(note.get("content") or ""), query)
        url_info = data.get("url_info") or {}
        url = url_info.get("url", "")
        if not url:
            return ""
        # 校验来源后把连接固定到已校验 IP：Host 头与 TLS SNI 仍是原主机名。
        targets = await asyncio.to_thread(media_targets, url)
        # A separate request prevents ima API headers from reaching object storage.
        headers = {k: str(v) for k, v in (url_info.get("headers") or {}).items()
                   if k.lower() in {"authorization", "x-cos-security-token"}}
        buffer = bytearray()
        for target, pinned_headers, extensions in targets:
            try:
                async with self.client.stream("GET", target, headers={**headers, **pinned_headers},
                                              extensions=extensions) as response:
                    if response.status_code != 200:
                        return ""
                    async for block in response.aiter_bytes():
                        buffer.extend(block)
                        if len(buffer) > settings.max_upload_size_bytes:
                            raise ValueError("ima 原文超过读取大小限制")
                break
            except (httpx.ConnectError, httpx.ConnectTimeout):
                buffer.clear()   # 换个 IP 重来，不保留半个响应体
        else:
            return ""
        extension = {1: ".pdf", 3: ".docx", 5: ".xlsx", 7: ".md", 13: ".txt"}.get(data.get("media_type"))
        if extension:
            from app.services.sandbox_client import parse_document

            async def no_ocr(*args, **kwargs):
                # Retrieval must not unexpectedly spend a model call on every scanned page.
                return ""

            blocks = await parse_document(owner_id=uuid.UUID(owner_id), run_id=uuid.uuid4(),
                                          data=bytes(buffer), extension=extension, ocr=no_ocr,
                                          max_chars=settings.MAX_PARSED_DOCUMENT_CHARS)
            return relevant_excerpt("\n\n".join(block.text for block in blocks), query)
        if data.get("media_type") in (2, 6, 20):
            soup = BeautifulSoup(bytes(buffer), "html.parser")
            for tag in soup(["script", "style", "noscript", "template"]):
                tag.decompose()
            return relevant_excerpt(soup.get_text("\n", strip=True), query)
        return ""

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None


ima_service = ImaService()
