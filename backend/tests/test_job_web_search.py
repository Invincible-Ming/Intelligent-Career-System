import importlib
import socket
import uuid
from pathlib import Path

import httpx
import pytest
from langchain_core.tools import tool

from app.agents import workflow
from app.core.config import settings
from app.core.schemas import JobAnalysis
from app.services import outbound_http
from app.services.chat_evidence import ChatEvidence
from app.services.research import (
    ResearchCoordinator,
    _official_sources,
    _sufficient_sources,
    job_body_excerpt,
    job_search_queries,
)
from app.services.tool_gateway import ToolGateway, normalize
from app.services.web_fetch import PageUnavailable, extract_page


@pytest.mark.parametrize(
    ("model", "web_allowed", "provider", "fallback"),
    [
        ("glm-5.3", True, "mcp_search", False),
        ("zhipu/GLM-5.3", True, "mcp_search", False),
        ("qwen3.8-flash", True, "bailian", True),
        ("glm-5.3", False, None, False),
    ],
)
def test_public_search_provider(monkeypatch, model, web_allowed, provider, fallback):
    monkeypatch.setattr(settings, "BAILIAN_CHAT_MODEL", model)
    monkeypatch.setattr(settings, "CHAT_WEB_SEARCH_PROVIDER", "bailian")
    monkeypatch.setattr(settings, "MCP_ENABLED", True)
    monkeypatch.setattr(workflow.mcp_service, "get_tools", lambda kind: [object()] if kind == "search" else [])
    owner = uuid.uuid4()
    evidence = ChatEvidence()
    evidence.gateway = ToolGateway(owner, web_allowed=web_allowed)

    workflow.get_chat_agent_tools(owner_id=str(owner), evidence=evidence, web_search=web_allowed)

    assert evidence.gateway.handlers.get("search_web", (None, None))[1] == provider
    assert ("search_web" in evidence.gateway.fallbacks) == fallback
    if web_allowed:
        assert not evidence.gateway.retry_safety[("fetch_web_page", "http")]


def test_rag_job_search_keywords_and_filters(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "deploy" / "mcp"))
    broker = importlib.import_module("broker")
    queries = job_search_queries(JobAnalysis(job_title="RAG 应用开发工程师（初级）"))
    assert queries == ("RAG 工程师 招聘", "检索增强生成 工程师 招聘")

    def result(title, path, snippet=""):
        return {"title": title, "url": f"https://careers.example.com/{path}", "snippet": snippet}

    rows = [
        result("算法工程师招聘", "algo", "工作职责包括检索增强生成"),
        result("大模型工程师招聘", "llm", "应用开发、模型部署、系统优化"),
        result("RAG 工程师实战教程", "tutorial"),
        result("RAG 工程师招聘", "rag", "岗位职责包括 Python 和向量数据库"),
        result("RAG 工程师招聘", "rag#details"),
    ]
    for query in queries:
        assert broker.relevant_results(query, rows) == [rows[3], rows[0]]


def test_search_layout_error_keeps_its_diagnostic_code():
    result = normalize("search_web", {"error": {"code": "challenge_or_layout"}, "results": []})
    assert result["error"]["code"] == "challenge_or_layout"
    assert result["terminal"] is False


def test_web_fetch_re_resolves_fake_ip_and_pins_the_verified_public_ip(monkeypatch):
    def resolve(*args, **kwargs):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("28.0.0.39", 443)),
            (socket.AF_INET6, socket.SOCK_STREAM, 0, "", ("2001:2::21", 443, 0, 0)),
        ]

    monkeypatch.setattr(outbound_http.socket, "getaddrinfo", resolve)
    monkeypatch.setattr(outbound_http, "_resolve_via_https", lambda host: ["87.238.57.232"])
    url = "https://www.postgresql.org/docs/current/brin.html"
    assert outbound_http.pinned_variants(url, recover_fake_ip=True) == [
        ("https://87.238.57.232/docs/current/brin.html", {"Host": "www.postgresql.org"},
         {"sni_hostname": "www.postgresql.org"}),
    ]
    with pytest.raises(outbound_http.OutboundBlocked):
        outbound_http.pinned_variants(url)


@pytest.mark.parametrize("address", ["127.0.0.1", "192.168.1.10", "169.254.169.254"])
def test_web_fetch_does_not_re_resolve_private_addresses(monkeypatch, address):
    monkeypatch.setattr(outbound_http.socket, "getaddrinfo", lambda *args, **kwargs: [
        (socket.AF_INET, socket.SOCK_STREAM, 0, "", (address, 443)),
    ])
    monkeypatch.setattr(outbound_http, "_resolve_via_https", lambda _: pytest.fail("Unexpected DNS fallback"))
    with pytest.raises(outbound_http.OutboundBlocked):
        outbound_http.pinned_variants("https://outside.example/path", recover_fake_ip=True)


def test_postgresql_official_research_requires_its_selected_docs():
    question = "比较 PostgreSQL B-tree 和 BRIN 索引，给官方文档"
    coordinator = ResearchCoordinator(None, question)
    assert "B-tree BRIN" in coordinator.primary_query
    sources = _official_sources(question)
    assert len(sources) == 2
    required = {"required_official_urls": list(sources)}
    evidence = [{"url": url} for url in sources]
    assert not _sufficient_sources(required, evidence[:1])
    assert _sufficient_sources(required, evidence)
    assert not _sufficient_sources({}, evidence)


@pytest.mark.parametrize(
    ("html", "code"),
    [
        ('{"_waf_challenge":"opaque-payload"}', "page_verification_required"),
        ("<title>请稍候 - 招聘网站</title><body>正在加载中</body>", "page_verification_required"),
        ("<title>RAG 工程师</title><body><nav>岗位职责</nav><footer>网站页脚</footer></body>", "page_no_body"),
        ("<title>RAG 工程师招聘</title>", "page_no_body"),
    ],
)
def test_fetch_rejects_verification_or_navigation_only(html, code):
    with pytest.raises(PageUnavailable) as exc:
        extract_page(html, "https://example.org/job", max_chars=8000)
    assert exc.value.code == code


@pytest.mark.asyncio
async def test_denied_page_keeps_other_reads_available(monkeypatch):
    async def blocked(_client, _url):
        return httpx.Response(403)

    monkeypatch.setattr("app.services.web_fetch._send_pinned", blocked)
    result = await workflow.fetch_web_page.ainvoke({"url": "https://example.org/job"})
    normalized = normalize("fetch_web_page", result)
    assert normalized["error"]["code"] == "page_access_denied"
    assert normalized["terminal"] is False


JOB_DETAILS = "岗位职责\n负责企业知识库的检索增强生成链路设计、评估以及线上服务性能优化。"


def test_job_excerpt_uses_real_section_and_ignores_closed_listing():
    page = extract_page(
        "<title>RAG 工程师</title><nav>首页 职位</nav><main><p>岗位职责</p>"
        "<p>负责企业知识库的检索增强生成链路设计、评估以及线上服务性能优化。</p></main>",
        "https://example.org/job",
        max_chars=8000,
    )
    assert job_body_excerpt(page.body) == (JOB_DETAILS, None)
    assert job_body_excerpt("该职位已暂停招聘\n" + JOB_DETAILS) == ("", "job_listing_closed")
    assert job_body_excerpt("RAG 工程师\n首页\n登录\n" * 20) == ("", "job_details_missing")


@pytest.mark.asyncio
@pytest.mark.parametrize(("budget", "status", "verified"), [(4, "partial", 1), (5, "completed", 2)])
@pytest.mark.parametrize(("job_search", "first_error"), [(True, "page_verification_required"), (False, "upstream_timeout")])
async def test_research_reads_next_candidate_before_searching_again(monkeypatch, budget, status, verified, job_search, first_error):
    monkeypatch.setattr(settings, "TOOL_WEB_MAX_ATTEMPTS", budget)
    monkeypatch.setattr(settings, "TOOL_RETRY_LIMIT", 1)
    candidates = [
        "https://careers.example.com/verification",
        "https://listing.example.org/no-details",
        "https://jobs.example.net/one",
        "https://careers.example.com/two",
    ]
    requested = []

    class InMemoryStore:
        saved = None

        async def ensure(self, *_):
            return None

        async def claim_plan(self, *_):
            return uuid.uuid4()

        async def release_plan(self, *_):
            pass

        async def plan(self, _id, _owner, plan=None, *, token=None):
            if plan is not None:
                self.saved = plan
            return self.saved

        async def reserve(self, *_, **__):
            return uuid.uuid4()

        async def finish(self, *_, **__):
            pass

    @tool
    async def search_web(query: str, count: int = 5) -> dict:
        """Search fixture job listings."""
        requested.append(query)
        return {"results": [{"url": url, "title": "RAG 工程师"} for url in candidates]}

    @tool
    async def fetch_web_page(url: str) -> dict:
        """Read a fixture job listing."""
        requested.append(url)
        if url == candidates[0]:
            if not job_search:
                raise TimeoutError
            return {"error": {"code": "page_verification_required"}}
        if url == candidates[1]:
            return {"title": "RAG 工程师", "content": "首页\n登录\n推荐岗位\n" * (30 if job_search else 1)}
        return {"title": "RAG 工程师", "content": JOB_DETAILS * 3, "url": url}

    gateway = ToolGateway(uuid.uuid4(), scope_type="match", web_allowed=True, store=InMemoryStore())
    gateway.register(search_web, provider="mcp_search", retry_safe=False)
    gateway.register(fetch_web_page, provider="http", retry_safe=False)
    question = "RAG 应用开发工程师（初级）"
    queries = job_search_queries(JobAnalysis(job_title=question)) if job_search else None
    coordinator = ResearchCoordinator(gateway, question, include_local=False, job_queries=queries)
    plan = await coordinator.run()

    assert requested == [coordinator.primary_query, *candidates[:budget - 1]]
    assert plan["status"] == status
    assert [row["url"] for row in plan["evidence"]] == candidates[2:2 + verified]
    assert [step["error_code"] for step in plan["steps"][1:3]] == [
        first_error, "job_details_missing" if job_search else "page_no_body",
    ]
