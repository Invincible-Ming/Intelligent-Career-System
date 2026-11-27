"""Read-only search MCP server. No shell, browser JS, SQL, or filesystem tools."""
import os
import stat
import sys

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from policy import validate_query

mcp = FastMCP("career-restricted-tools")
mode = sys.argv[1]
if mode != "search":
    raise SystemExit("Unsupported MCP mode")

if not stat.S_ISSOCK(os.stat("/run/search/search.sock").st_mode):
    raise SystemExit("Search broker socket unavailable")


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=True))
async def search_web(query: str, count: int = 5) -> dict:
    """优先搜索中文地区网页，保留技术名称。返回标题、摘要、链接；不打开网页。结果仍需核验。"""
    query = validate_query(query, count)
    transport = httpx.AsyncHTTPTransport(uds="/run/search/search.sock")
    async with httpx.AsyncClient(transport=transport, timeout=25, trust_env=False) as client:
        try:
            response = await client.post("http://search/search", json={"query": query, "count": count})
            payload = response.json()
        except (httpx.HTTPError, ValueError):
            return {'error': {'code': 'broker_unavailable', 'message': '搜索代理连接失败或超时'}, 'results': []}
        if not isinstance(payload, dict):
            return {'error': {'code': 'response_invalid', 'message': '搜索返回格式异常'}, 'results': []}
        if response.is_error and not payload.get('error'):
            return {'error': {'code': 'broker_unavailable', 'message': '搜索代理暂时不可用'}, 'results': []}
        return payload


if __name__ == "__main__":
    mcp.run(transport="stdio")
