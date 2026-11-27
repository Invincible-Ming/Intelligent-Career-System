"""Small, independently testable boundaries shared by the MCP services."""
import base64
import ipaddress
from urllib.parse import parse_qs, urlsplit

SEARCH_HOST = "www.bing.com"
DATABASE_ROLE = "career_mcp_reader"
VIEWS = ("knowledge_inventory",)


def public_address(value):
    address = ipaddress.ip_address(value)
    return address.version == 4 and address.is_global and not address.is_multicast and not address.is_reserved


def validate_query(query, count):
    if not isinstance(query, str):
        raise ValueError("搜索词必须是文本")
    if any(ord(c) < 32 for c in query):
        raise ValueError("搜索词不能含控制字符")
    query = query.strip()
    if not query or len(query) > 300 or any(ord(c) < 32 for c in query):
        raise ValueError("搜索词必须为 1–300 字符，不含控制字符")
    if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 5:
        raise ValueError("搜索结果数量必须为 1–5")
    return query


def result_url(value):
    """Unwrap Bing citation links; these URLs are returned, never fetched."""
    try:
        url = urlsplit(value)
        if url.hostname == SEARCH_HOST and url.path == "/ck/a":
            encoded = parse_qs(url.query).get("u", [""])[0]
            if encoded.startswith("a1"):
                value = base64.urlsafe_b64decode(encoded[2:] + "=" * (-len(encoded[2:]) % 4)).decode()
                url = urlsplit(value)
        if url.scheme not in ("http", "https") or not url.hostname or url.username or url.password:
            return None
        hostname = url.hostname.lower()
        if hostname == "localhost" or hostname.endswith((".localhost", ".local", ".internal")) or "." not in hostname:
            return None
        try:
            if not ipaddress.ip_address(hostname).is_global:
                return None
        except ValueError:
            pass
        if url.port not in (None, 80, 443):
            return None
        return value
    except (ValueError, UnicodeError):
        return None
