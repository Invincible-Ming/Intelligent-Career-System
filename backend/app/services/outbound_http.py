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

ALLOWED_SCHEMES = {"http", "https"}
ALLOWED_PORTS = {80, 443}


class OutboundBlocked(Exception):
    """地址不满足出站策略。"""


def resolve_public_ips(host: str, port: int) -> list[str]:
    """解析域名并要求所有结果都是公网地址，返回去重后的 IP 列表。"""
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise OutboundBlocked("域名无法解析") from exc
    ips: list[str] = []
    for info in infos:
        try:
            address = ipaddress.ip_address(info[4][0])
        except ValueError as exc:   # 例如带 %scope 的 IPv6 链路本地地址
            raise OutboundBlocked("地址无效") from exc
        if not address.is_global:
            raise OutboundBlocked("禁止访问内网或保留地址")
        text = str(address)
        if text not in ips:
            ips.append(text)
    if not ips:
        raise OutboundBlocked("域名无法解析")
    return ips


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


def pinned_variants(url: str) -> list[tuple[str, dict[str, str], dict[str, str]]]:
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
    for ip in resolve_public_ips(host, port):
        netloc = f"[{ip}]" if ":" in ip else ip
        if parts.port is not None:
            netloc = f"{netloc}:{parts.port}"
        target = f"{parts.scheme}://{netloc}{parts.path or '/'}"
        if parts.query:
            target = f"{target}?{parts.query}"
        extensions = {"sni_hostname": host} if parts.scheme == "https" else {}
        variants.append((target, {"Host": authority}, extensions))
    return variants
