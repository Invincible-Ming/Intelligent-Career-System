"""受限网页抓取：SSRF 防护 + IP 绑定 + 重定向逐跳校验 + 大小/超时限制 + 正文提取。

仅供 Agent 的网页阅读工具使用；抓取地址可能来自不可信的用户输入，
因此按"不可信外部内容"处理：只允许公网 http/https、禁止携带凭据、
逐跳重校验并把连接固定到已校验 IP、限制大小与超时。
"""
from __future__ import annotations

import asyncio
from urllib.parse import urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

from app.services.outbound_http import (
    ALLOWED_PORTS,
    ALLOWED_SCHEMES,
    OutboundBlocked,
    pinned_variants,
    validate_url,
)

MAX_REDIRECTS = 3
MAX_BYTES = 2_000_000
FETCH_TIMEOUT = 15.0
USER_AGENT = "CareerSystem-Agent/1.0 (personal job-assistant; document reader)"


class FetchBlocked(Exception):
    """地址或内容触发了抓取限制。"""


def _check_url(url: str) -> None:
    """校验 URL：协议、端口、凭据，并确认解析出的 IP 均为公网地址。"""
    try:
        validate_url(url)
    except OutboundBlocked as exc:
        raise FetchBlocked(str(exc)) from exc


async def _send_pinned(client: httpx.AsyncClient, url: str) -> httpx.Response:
    """校验地址并把连接固定到已校验 IP：Host 头与 TLS SNI 仍用原主机名。

    校验与解析都在 pinned_variants 内一次完成，放到线程里跑：
    getaddrinfo 是同步调用，直接放在事件循环里会阻塞其他请求。
    """
    try:
        variants = await asyncio.to_thread(pinned_variants, url)
    except OutboundBlocked as exc:
        raise FetchBlocked(str(exc)) from exc
    last_error: Exception | None = None
    for target, headers, extensions in variants:
        request = client.build_request("GET", target, headers={"User-Agent": USER_AGENT, **headers},
                                       extensions=extensions)
        try:
            return await client.send(request, stream=True)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            last_error = exc
    # Transport failures are retryable; do not misclassify them as policy blocks.
    raise ConnectionError("无法连接目标站点") from last_error


async def fetch_page_text(url: str, *, max_chars: int = 8000) -> str:
    """抓取网页正文（去脚本/样式），超长截断。重定向逐跳重新校验。"""
    current = url
    async with httpx.AsyncClient(
        follow_redirects=False, timeout=FETCH_TIMEOUT, trust_env=False,
    ) as client:
        text = ""
        title = ""
        links: list[str] = []
        html = ""
        for _ in range(MAX_REDIRECTS):
            # 每一跳都在 _send_pinned 内重新校验并固定 IP，重定向目标不会被放过。
            resp = await _send_pinned(client, current)
            try:
                if resp.status_code in (301, 302, 303, 307, 308):
                    location = resp.headers.get("location")
                    if not location:
                        raise FetchBlocked("重定向缺少目标地址")
                    current = urljoin(current, location)
                    continue
                if resp.status_code >= 400:
                    resp.raise_for_status()
                content_type = resp.headers.get("content-type", "").split(";")[0].strip()
                if not content_type.startswith(("text/", "application/json", "application/xml")):
                    raise FetchBlocked(f"不支持的内容类型：{content_type}")
                buffer = bytearray()
                async for chunk in resp.aiter_bytes():
                    buffer.extend(chunk)
                    if len(buffer) >= MAX_BYTES:
                        break
                html = bytes(buffer[:MAX_BYTES]).decode(resp.encoding or "utf-8", errors="replace")
            finally:
                await resp.aclose()

            soup = BeautifulSoup(html, "html.parser")
            for tag in soup(["script", "style", "noscript", "template", "svg"]):
                tag.decompose()
            title = (soup.title.get_text(strip=True) if soup.title else "")[:120]
            for anchor in soup.find_all("a", href=True):
                if len(links) >= 15:
                    break
                absolute = urljoin(current, anchor["href"])
                parts = urlsplit(absolute)
                if parts.scheme in ALLOWED_SCHEMES and parts.hostname:
                    label = anchor.get_text(strip=True)[:60]
                    links.append(f"- {label or absolute}: {absolute}")
            body = soup.body or soup
            lines = [ln.strip() for ln in body.get_text("\n").splitlines()]
            text = "\n".join(ln for ln in lines if ln)
            break
        else:
            raise FetchBlocked("重定向次数过多")

    if len(text) > max_chars:
        text = text[:max_chars] + "\n\n[页面内容过长，已截断]"
    parts_out = []
    if title:
        parts_out.append(f"页面标题：{title}")
    parts_out.append(text or "(页面无可提取正文)")
    if links:
        parts_out.append("页面链接：\n" + "\n".join(links))
    return "\n\n".join(parts_out)


__all__ = ["ALLOWED_PORTS", "FetchBlocked", "fetch_page_text"]
