"""出站地址校验与 IP 绑定。

抓取对象可能来自不可信来源（网页链接、第三方签名地址）。做法是：解析一次域名、
逐个校验解析结果都是公网地址，然后把 URL 的主机名换成已校验的 IP 再连接，
并通过 `Host` 头与 `sni_hostname` 保持原主机名——这样既堵住 DNS 二次解析
（校验后又被解析回内网）的时窗，也不牺牲 HTTPS 证书校验。
"""
from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlsplit

import httpx

ALLOWED_SCHEMES = {"http", "https"}
ALLOWED_PORTS = {80, 443}
_FAKE_IP_RANGES = (ipaddress.ip_network("198.18.0.0/15"), ipaddress.ip_network("2001:2::/48"))


class OutboundBlocked(Exception):
    """地址不满足出站策略。"""


def _fake_ip(address):
    return any(address in network for network in _FAKE_IP_RANGES)


def _resolve_via_https(host: str) -> list[str]:
    # The resolver has a fixed public IP and its certificate is checked
    # against dns.google. The destination is never sent through a URL proxy.
    try:
        with httpx.Client(timeout=4.0, trust_env=False) as client:
            for record_type in (1, 28):
                request = client.build_request(
                    "GET", "https://8.8.8.8/resolve",
                    params={"name": host, "type": record_type},
                    headers={"Host": "dns.google", "Accept": "application/dns-json"},
                    extensions={"sni_hostname": "dns.google"},
                )
                response = client.send(request)
                response.raise_for_status()
                payload = response.json()
                if payload.get("Status") != 0:
                    break
                addresses = [ipaddress.ip_address(row["data"]) for row in payload.get("Answer", [])
                             if row.get("type") == record_type]
                if addresses:
                    if any(not address.is_global for address in addresses):
                        raise OutboundBlocked("禁止访问内网或保留地址")
                    return list(dict.fromkeys(map(str, addresses)))
    except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError):
        pass
    raise ConnectionError("公网 DNS 未返回可连接地址")


def resolve_public_ips(host: str, port: int, *, recover_fake_ip: bool = False) -> list[str]:
    """解析域名并要求所有结果都是公网地址，返回去重后的 IP 列表。"""
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise OutboundBlocked("域名无法解析") from exc
    try:
        addresses = [ipaddress.ip_address(info[4][0]) for info in infos]
    except ValueError as exc:
        raise OutboundBlocked("地址无效") from exc
    if not addresses:
        raise OutboundBlocked("域名无法解析")
    blocked = [address for address in addresses if not address.is_global]
    if blocked:
        name = host.rstrip(".")
        if (recover_fake_ip and all(_fake_ip(address) for address in blocked)
                and "." in name and not name.lower().endswith((".local", ".localhost", ".internal", ".home.arpa"))):
            try:
                ipaddress.ip_address(name)
            except ValueError:
                return _resolve_via_https(name.encode("idna").decode("ascii"))
        raise OutboundBlocked("禁止访问内网或保留地址")
    return list(dict.fromkeys(map(str, addresses)))


def _validate_parts(url: str) -> None:
    """协议、端口、凭据与主机名的静态校验；不做 DNS 查询。"""
    parts = urlsplit(url)
    if parts.scheme not in ALLOWED_SCHEMES:
        raise OutboundBlocked("仅支持 http/https 地址")
    if parts.port is not None and parts.port not in ALLOWED_PORTS:
        raise OutboundBlocked("仅允许 80/443 端口")
    if parts.username or parts.password:
        raise OutboundBlocked("不允许携带凭据的地址")
    if not parts.hostname:
        raise OutboundBlocked("地址无效")


def validate_url(url: str) -> None:
    """协议、端口、凭据与解析结果的基础校验（不建立连接）。"""
    parts = urlsplit(url)
    _validate_parts(url)
    resolve_public_ips(parts.hostname, parts.port or (443 if parts.scheme == "https" else 80))


def pinned_variants(url: str, *, recover_fake_ip: bool = False) -> list[tuple[str, dict[str, str], dict[str, str]]]:
    """校验并把 URL 的主机名换成已校验 IP，返回每个 IP 一个候选。

    单次调用即完成静态校验与一次 DNS 解析，调用方不必再单独 `validate_url`，
    否则同一个域名会被重复解析、平白拉长首跳延迟。
    每项为 `(替换后的 URL, 额外请求头, httpx 扩展)`；扩展里的 `sni_hostname`
    让 TLS 握手与证书校验仍针对原主机名。调用方按顺序尝试，连接失败换下一个 IP。
    """
    _validate_parts(url)
    parts = urlsplit(url)
    host = parts.hostname or ""
    port = parts.port or (443 if parts.scheme == "https" else 80)
    authority = parts.netloc.rsplit("@", 1)[-1]
    variants: list[tuple[str, dict[str, str], dict[str, str]]] = []
    for ip in resolve_public_ips(host, port, recover_fake_ip=recover_fake_ip):
        netloc = f"[{ip}]" if ":" in ip else ip
        if parts.port is not None:
            netloc = f"{netloc}:{parts.port}"
        target = f"{parts.scheme}://{netloc}{parts.path or '/'}"
        if parts.query:
            target = f"{target}?{parts.query}"
        extensions = {"sni_hostname": host} if parts.scheme == "https" else {}
        variants.append((target, {"Host": authority}, extensions))
    return variants
