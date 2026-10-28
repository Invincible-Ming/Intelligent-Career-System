"""出站地址校验与 IP 绑定：解析结果必须公网，连接固定到已校验 IP。"""
import socket

import httpx
import pytest

from app.services import web_fetch
from app.services.outbound_http import OutboundBlocked, pinned_variants, resolve_public_ips

PUBLIC_IP = "93.184.216.34"
# 在打补丁前保存真实客户端：web_fetch.httpx 与全局 httpx 是同一个模块对象。
REAL_CLIENT = httpx.AsyncClient


def addrinfo(ip: str):
    return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, 443))]


def fake_resolver(monkeypatch, ip: str = PUBLIC_IP) -> None:
    def resolve(host, port, **kwargs):
        # 测试里显式写的字面 IP 原样返回，便于验证私网地址被拒。
        if host == "127.0.0.1":
            return addrinfo("127.0.0.1")
        return addrinfo(ip)

    monkeypatch.setattr(socket, "getaddrinfo", resolve)


def test_private_resolution_is_rejected(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: addrinfo("10.0.0.5"))
    with pytest.raises(OutboundBlocked, match="内网"):
        resolve_public_ips("example.com", 443)


def test_unparsable_address_is_rejected(monkeypatch):
    # 解析器返回无法识别的内容时按地址无效处理，不能把 ValueError 漏成 500。
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: addrinfo("300.300.300.300"))
    with pytest.raises(OutboundBlocked, match="地址无效"):
        resolve_public_ips("example.com", 443)


def test_scoped_ipv6_is_rejected(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: addrinfo("fe80::1%en0"))
    with pytest.raises(OutboundBlocked, match="内网"):
        resolve_public_ips("example.com", 443)


def test_pinned_variants_keep_host_header_and_sni(monkeypatch):
    fake_resolver(monkeypatch)
    [(target, headers, extensions)] = pinned_variants("https://example.com/a?b=1")
    assert target == f"https://{PUBLIC_IP}/a?b=1"
    assert headers == {"Host": "example.com"}
    assert extensions == {"sni_hostname": "example.com"}


def test_plain_http_has_no_sni(monkeypatch):
    fake_resolver(monkeypatch)
    [(target, headers, extensions)] = pinned_variants("http://example.com/a")
    assert target == f"http://{PUBLIC_IP}/a"
    assert headers == {"Host": "example.com"}
    assert extensions == {}


@pytest.mark.anyio
async def test_fetch_page_text_connects_to_validated_ip(monkeypatch):
    fake_resolver(monkeypatch)
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["host"] = request.headers["host"]
        seen["sni"] = request.extensions.get("sni_hostname")
        return httpx.Response(200, text="<html><body>岗位详情</body></html>",
                              headers={"content-type": "text/html; charset=utf-8"})

    def factory(*args, **kwargs):
        return REAL_CLIENT(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(web_fetch.httpx, "AsyncClient", factory)
    text = await web_fetch.fetch_page_text("https://example.com/job/1")
    assert seen["url"] == f"https://{PUBLIC_IP}/job/1"   # 实际连接的是已校验 IP
    assert seen["host"] == "example.com"                 # Host 头仍是原主机名
    assert seen["sni"] == "example.com"                  # TLS 仍按原主机名校验
    assert "岗位详情" in text


@pytest.mark.anyio
async def test_fetch_resolves_dns_once_per_hop(monkeypatch):
    calls = []

    def resolve(host, port, **kwargs):
        calls.append(host)
        return addrinfo(PUBLIC_IP)

    def handler(request):
        return httpx.Response(200, text="<html><body>正文</body></html>",
                              headers={"content-type": "text/html"})

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(web_fetch.httpx, "AsyncClient",
                        lambda *args, **kwargs: REAL_CLIENT(transport=httpx.MockTransport(handler)))
    await web_fetch.fetch_page_text("https://example.com/a")
    assert calls == ["example.com"]        # 首跳只解析一次，不再重复校验


@pytest.mark.anyio
async def test_fetch_rejects_non_http_and_credential_urls(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: addrinfo(PUBLIC_IP))
    for url in ("ftp://example.com/a", "https://user:password@example.com/a"):
        with pytest.raises(web_fetch.FetchBlocked):
            await web_fetch.fetch_page_text(url)


@pytest.mark.anyio
async def test_redirect_to_private_literal_ip_is_blocked(monkeypatch):
    fake_resolver(monkeypatch)

    def handler(request):
        if request.url.host == PUBLIC_IP:
            return httpx.Response(302, headers={"location": "http://127.0.0.1/admin"})
        return httpx.Response(200, text="<html><body>内网页面</body></html>",
                              headers={"content-type": "text/html"})

    monkeypatch.setattr(web_fetch.httpx, "AsyncClient",
                        lambda *args, **kwargs: REAL_CLIENT(transport=httpx.MockTransport(handler)))
    with pytest.raises(web_fetch.FetchBlocked, match="内网"):
        await web_fetch.fetch_page_text("https://example.com/redirect")
