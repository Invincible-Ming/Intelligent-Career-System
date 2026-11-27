"""Bounded, checkpointed research: explicit template plan, evidence-driven replanning.

This is a deterministic planner, not an unconstrained autonomous agent. Only
public query terms are sent outward; original user text remains local.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from datetime import UTC, datetime
from urllib.parse import urlsplit

import anyio

from app.core.config import settings
from app.core.limits import BudgetExceeded, bound_history, message_cost
from app.core.schemas import JobAnalysis
from app.services.chat_evidence import public_link
from app.services.credits import InsufficientCredits

logger = logging.getLogger(__name__)

PUBLIC_TERMS = (
    "LangGraph",
    "LangChain",
    "AutoGen",
    "CrewAI",
    "MCP",
    "RAG",
    "Agent",
    "BGE",
    "Python",
    "Redis",
    "PostgreSQL",
    "B-tree",
    "BRIN",
    "Milvus",
    "Docker",
    "RabbitMQ",
    "Kubernetes",
    "Java",
    "Go",
    "机器学习",
    "简历",
    "实习",
    "求职",
    "面试",
    "岗位",
    "薪酬",
    "职业规划",
    "人工智能",
    "提示注入",
    "沙箱",
    "安全",
    "工程实践",
)

LANGGRAPH_INTERRUPTS = "https://docs.langchain.com/oss/python/langgraph/interrupts"
KUBERNETES_OVERVIEW = "https://kubernetes.io/docs/concepts/overview/"
_OFFICIAL_EXCERPT_STARTS = {
    LANGGRAPH_INTERRUPTS: "The node restarts from the beginning",
    KUBERNETES_OVERVIEW: "Kubernetes provides you with a framework",
}

_JOB_CLOSED = re.compile(
    r"^(?:该|本)?(?:职位|岗位)(?:已|已经)?(?:暂停招聘|停止招聘|停止招募|下线|关闭|失效|过期|不存在)|"
    r"^(?:this (?:job|position) is no longer available|this job is no longer accepting applications)",
    re.I | re.M,
)
_JOB_SECTION = re.compile(
    r"^[ \t]*[【\[]?(?:职位描述|职位介绍|岗位描述|岗位职责|工作职责|工作内容|职责描述|任职要求|岗位要求|"
    r"任职资格|职位要求|应聘条件|job description|job responsibilities|responsibilities|qualifications|requirements)"
    r"[】\]]?[ \t]*(?=[:：\n]|$)[:：]?",
    re.I | re.M,
)


def job_body_excerpt(body: str) -> tuple[str, str | None]:
    if _JOB_CLOSED.search(body):
        return "", "job_listing_closed"
    sections = list(_JOB_SECTION.finditer(body))
    for index, heading in enumerate(sections):
        end = sections[index + 1].start() if index + 1 < len(sections) else len(body)
        lines = body[heading.end():min(end, heading.end() + 600)].splitlines()
        if any(sum(character.isalnum() for character in line) >= 20 for line in lines):
            return body[heading.start():], None
    return "", "job_details_missing"


def source_domain(url):
    parts = (urlsplit(url).hostname or "").split(".")
    suffix = ".".join(parts[-2:])
    return ".".join(parts[-3:]) if suffix in {"com.cn", "org.cn", "net.cn", "co.uk", "com.au", "co.jp"} else suffix


def wants_research(question, *, web_allowed):
    return web_allowed and bool(re.search(r"调研|深入研究|对比|比较|选型|行业趋势|research", question, re.I))


def blocked_research_reply(evidence):
    """An enforced stop is a product outcome, not another model/tool request."""
    gateway = evidence.gateway
    if gateway is None or not gateway.plan or not getattr(gateway, "halted", False):
        return None
    code = next(
        (step.get("error_code") for step in reversed(gateway.plan.get("steps", [])) if step.get("error_code")), None
    )
    code = code or next(
        (row.get("error_code") for row in reversed(gateway.calls) if row.get("error_code")), "execution_stopped"
    )
    reason = {
        "url_blocked": "网页地址未通过公网安全校验",
        "search_auth_error": "搜索服务认证或权限异常",
        "upstream_auth_or_access": "来源拒绝访问或服务认证异常",
        "permission_denied": "工具权限未获授权",
        "insufficient_credits": "可用积分不足",
        "budget_exceeded": "已达到本轮工具预算",
        "audit_unavailable": "执行记录暂时无法保存",
    }.get(code, "本轮工具执行资格已停止")
    text = f"本次联网调研已停止：{reason}。"
    if gateway.plan.get("evidence"):
        text += "已取得的网页片段保留在调研记录中，但尚未完成所需核查，暂不能给出完整调研结论。"
    else:
        text += "未取得可供核验的网页正文，暂不能提供基于这些网页原文的调研结论。"
    if evidence.sources:
        text += f"另有 {len(evidence.sources)} 条已获取的参考资料，可展开查看；资料命中不代表已支持所要求的结论。"
    if code == "url_blocked":
        text += "若目标是正常官网，可检查代理的 DNS/Fake-IP 设置是否把域名解析到了保留地址；系统不会绕过内网访问保护。"
    return text


def public_query(question):
    # Deliberately do not copy names, emails, telephone numbers, API keys or CV
    # contents into a web query. A richer planner can expand this public lexicon.
    terms = [term for term in PUBLIC_TERMS if term.casefold() in question.casefold()]
    return " ".join(terms[:8] or ["AI", "求职", "技术"])[:180]


def _official_sources(question):
    """Stable documentation entry points for explicitly requested official sources."""
    if not re.search(r"官方|官网|official", question, re.I):
        return {}
    topic = question.casefold()
    sources = {}
    if "postgresql" in topic and re.search(r"索引|b-tree|\bbrin\b", topic):
        base = "https://www.postgresql.org/docs/current/"
        sources[base + "indexes-types.html"] = "PostgreSQL Documentation · Index Types"
        if re.search(r"\bbrin\b", topic):
            sources[base + "brin.html"] = "PostgreSQL Documentation · BRIN Indexes"
    if "langgraph" in topic and re.search(r"interrupt|中断|恢复", topic):
        sources[LANGGRAPH_INTERRUPTS] = "LangGraph · Interrupts"
    if "docker" in topic and "kubernetes" in topic and re.search(r"编排|orchestrat", topic):
        sources["https://docs.docker.com/engine/swarm/"] = "Docker Docs · Swarm mode"
        sources[KUBERNETES_OVERVIEW] = "Kubernetes · Overview"
    return sources


def _sufficient_sources(plan, evidence):
    urls = {row["url"] for row in evidence}
    required = plan.get("required_official_urls")
    if required:
        return set(required).issubset(urls)
    return len({source_domain(url) for url in urls}) >= 2


def job_search_queries(job: JobAnalysis) -> tuple[str, str]:
    """Use the role and public technology names without sending JD or CV text."""
    title = re.sub(r"[（(]\s*(?:初级|中级|高级|资深|校招|社招|junior|senior)\s*[）)]", "", job.job_title, flags=re.I)
    title = " ".join(title.split())[:80]
    if re.search(r"(?<![a-z0-9])rag(?![a-z0-9])|检索增强生成", title, re.I):
        return "RAG 工程师 招聘", "检索增强生成 工程师 招聘"
    if title and title != "目标岗位":
        return f"{title} 招聘", f"{title} 岗位职责"
    skills = [*job.required_skills, *(skill for group in job.skill_requirements for skill in group.skills)]
    public_skills = {skill.strip().casefold() for skill in skills}
    anchors = [term for term in PUBLIC_TERMS if term.casefold() in public_skills][:2]
    subject = " ".join(anchors) or "技术开发"
    return f"{subject} 招聘", f"{subject} 岗位职责"


class ResearchCoordinator:
    def __init__(self, gateway, question, *, include_local=True, job_queries=None):
        self.gateway, self.question = gateway, question
        self.include_local = include_local
        self.job_search = job_queries is not None
        if job_queries is None:
            query = public_query(question)
            job_queries = (f"{query} 官方文档 实践", f"{query} 工程实践 限制 官方资料")
        self.primary_query, self.alternative_query = job_queries
        self.local_references = []
        self.prefetch_status = None

    def reuse_prefetch(self, status):
        # The same bounded references are already in the prepared user message.
        self.include_local = False
        self.prefetch_status = dict(status)

    async def run(self, on_update=None):
        await self.gateway.initialize()
        token = await self.gateway.store.claim_plan(self.gateway.id, self.gateway.owner_id)
        try:
            return await self._run(on_update, token)
        finally:
            with anyio.CancelScope(shield=True):
                try:
                    async with asyncio.timeout(3):
                        await self.gateway.store.release_plan(self.gateway.id, token)
                except Exception:
                    logger.warning("调研租约释放未完成，将等待租约过期")

    async def _run(self, on_update, token):
        g = self.gateway
        await g.initialize()
        if not g.web_allowed:
            raise PermissionError("调研需要本轮显式联网授权")
        fingerprint = hashlib.sha256(self.question.encode()).hexdigest()
        plan = await g.store.plan(g.id, g.owner_id)
        if plan and plan.get("goal_hash") != fingerprint:
            raise PermissionError("计划目标与执行上下文不一致")
        if not plan:
            official = {} if self.job_search else _official_sources(self.question)
            plan = {
                "id": str(g.id),
                "goal_hash": fingerprint,
                "version": 1,
                "status": "running",
                "steps": [],
                "evidence": [],
                "candidates": [{"url": url, "title": title, "provider": "official_docs"}
                               for url, title in official.items()],
                "gaps": [],
            }
            if official:
                plan["required_official_urls"] = list(official)
        g.plan = plan

        async def save():
            plan["updated_at"] = datetime.now(UTC).isoformat()
            await g.store.plan(g.id, g.owner_id, plan, token=token)
            if on_update:
                await on_update(g.public_plan())

        def add(identifier, label, tool, args, criteria, reason=None):
            if len(plan["steps"]) >= settings.RESEARCH_MAX_STEPS or any(s["id"] == identifier for s in plan["steps"]):
                return False
            # Only public search terms and public URLs are persisted as args.
            plan["steps"].append(
                {
                    "id": identifier,
                    "label": label,
                    "tool": tool,
                    "args": args,
                    "status": "pending",
                    "criteria": criteria,
                    "replan_reason": reason,
                }
            )
            return True

        def follow_up():
            if g.remaining_web <= 0 or _sufficient_sources(plan, plan["evidence"]):
                return False
            used_hosts = {source_domain(e["url"]) for e in plan["evidence"]}
            tried = {s["args"]["url"] for s in plan["steps"] if s["tool"] == "fetch_web_page"}
            tried_hosts = {source_domain(url) for url in tried}
            required = set(plan.get("required_official_urls") or [])
            official_hosts = {urlsplit(url).hostname for url in required}
            available = (
                candidate for candidate in plan["candidates"]
                if candidate["url"] not in tried
                and (candidate["url"] in required or source_domain(candidate["url"]) not in used_hosts)
            )
            candidate = min(available, key=lambda c: (
                c["url"] not in required,
                urlsplit(c["url"]).hostname not in official_hosts,
                source_domain(c["url"]) in tried_hosts,
            ), default=None)
            if candidate:
                url = candidate["url"]
                return add(
                    "read_" + hashlib.sha256(url.encode()).hexdigest()[:12],
                    "读取职位正文" if self.job_search else "读取公开来源正文",
                    "fetch_web_page",
                    {"url": url},
                    "取得职位职责或要求" if self.job_search else "取得正文，保留出处与内容指纹",
                )
            added = add(
                "search_alternative",
                "换一组关键词补查岗位" if self.job_search else "补充其他网站与工程约束",
                "search_web",
                {"query": self.alternative_query, "count": 5},
                "补充新来源或解决当前证据缺口",
                "当前候选已尝试，可用的独立来源仍不足",
            )
            if added:
                plan["version"] += 1
            return added

        if plan["status"] in ("completed", "partial", "blocked"):
            return plan
        if not plan["steps"]:
            if self.prefetch_status is not None:
                plan["knowledge_prefetch"] = self.prefetch_status
            if self.include_local:
                add(
                    "local", "检索公共与本人知识资料", "search_career_knowledge", {}, "找到直接相关正文或明确本次无结果"
                )
            add(
                "search_primary",
                "查找公开招聘与岗位要求" if self.job_search else "查找公开规范与实践来源",
                "search_web",
                {"query": self.primary_query, "count": 5},
                "获取可核查的公开来源链接",
            )
        # A previous process may have died after issuing a read-only call. It
        # remains in the attempt ledger; recovery is at-least-once and bounded.
        for step in plan["steps"]:
            if step["status"] == "running":
                step["status"] = "pending"
                step["replan_reason"] = "上次执行中断，重新核查只读步骤；旧尝试仍计入预算"
        await save()
        try:
            def _apply_step_result(step, attempt_ids, payload):
                error = (payload.get("error") or {}).get("code")
                step["attempt_ids"] = attempt_ids
                step["error_code"] = error
                step["status"] = "failed" if error else "completed"
                if payload.get("terminal"):
                    plan["status"] = "blocked"
                    plan["gaps"] = ["工具执行因权限、认证、审计或预算限制停止，未完成外部核查"]
                    return "blocked"
                if step["id"] == "local":
                    self.local_references = payload.get("references") or []
                    step["source_count"] = len(self.local_references)
                elif step["tool"] == "search_web":
                    rows = payload.get("results") or []
                    for row in rows:
                        url = public_link(row.get("url"))
                        if url and not any(c["url"] == url for c in plan["candidates"]):
                            plan["candidates"].append(
                                {
                                    "url": url,
                                    "title": str(row.get("title") or "公开来源")[:200],
                                    "provider": payload.get("provider_used", "unknown"),
                                }
                            )
                    step["source_count"] = len(rows)
                else:
                    content = payload.get("content")
                    body = content.strip() if isinstance(content, str) else ""
                    excerpt = body
                    if not error:
                        if self.job_search:
                            excerpt, error = job_body_excerpt(body)
                        elif len(body) < 80:
                            error = "page_no_body"
                    step["error_code"] = error
                    step["source_count"] = int(error is None)
                    if step["source_count"]:
                        candidate = next(c for c in plan["candidates"] if c["url"] == step["args"]["url"])
                        final_url = public_link(payload.get("url")) or candidate["url"]
                        anchor = _OFFICIAL_EXCERPT_STARTS.get(final_url)
                        if anchor and (start := excerpt.find(anchor)) >= 0:
                            excerpt = excerpt[start:]
                        offloaded = payload.get("offloaded") if isinstance(payload.get("offloaded"), dict) else None
                        row = {
                            **candidate,
                            "url": final_url,
                            "title": str(payload.get("title") or candidate["title"])[:200],
                            "excerpt": excerpt[:1800],
                            "fetched_content_sha256": hashlib.sha256(body.encode()).hexdigest(),
                            "fetched_at": datetime.now(UTC).isoformat(),
                            "step_id": step["id"],
                            "attempt_ids": step["attempt_ids"],
                        }
                        if offloaded and offloaded.get("artifact_id"):
                            row["artifact_id"] = offloaded["artifact_id"]
                        plan["evidence"].append(row)
                    else:
                        step["status"] = "failed"
                        step["replan_reason"] = "本页未取得可用正文，尝试其他候选"
                return "ok"

            index = 0
            while index < len(plan["steps"]) or follow_up():
                batch = []
                while index < len(plan["steps"]):
                    step = plan["steps"][index]
                    if step["status"] != "pending":
                        index += 1
                        continue
                    if step["tool"] != "search_career_knowledge" and not g.halted and g.remaining_web <= 0:
                        break
                    index += 1
                    batch.append(step)
                    # Run initial local KB lookup alongside primary web search concurrently, while keeping
                    # candidate fallback ordering deterministic for sequential web fetches.
                    if step["id"] == "local" and index < len(plan["steps"]) and plan["steps"][index]["id"] == "search_primary":
                        continue
                    break
                if not batch:
                    break
                for step in batch:
                    step["status"] = "running"
                await save()

                async def _run_step(step):
                    args = {"query": self.question[:2000]} if step["id"] == "local" else step["args"]
                    before = len(g.calls)
                    payload = await g.execute(step["tool"], args)
                    return step, [call["id"] for call in g.calls[before:]], payload

                results = await asyncio.gather(*(_run_step(step) for step in batch))
                for step, attempt_ids, payload in results:
                    if _apply_step_result(step, attempt_ids, payload) == "blocked":
                        await save()
                        return plan
                await save()
                if _sufficient_sources(plan, plan["evidence"]):
                    break
            missing_body = "缺少可核实的职位正文" if self.job_search else "缺少可读取的网页正文"
            plan["gaps"] = ([] if plan["evidence"] else [missing_body])
            if not _sufficient_sources(plan, plan["evidence"]):
                gap = ("所需官方文档正文未读齐" if plan.get("required_official_urls")
                       else "可用正文不足两个网站，尚缺交叉核查资料")
                plan["gaps"].append(gap)
                if g.remaining_web <= 0:
                    plan["gaps"].append("已用完本轮联网次数")
            plan["status"] = "completed" if not plan["gaps"] else "partial"
            for step in plan["steps"]:
                if step["status"] == "pending":
                    step["status"] = "skipped"
            await save()
            return plan
        except BaseException as exc:
            plan["status"] = "blocked" if isinstance(exc, (BudgetExceeded, InsufficientCredits)) else "interrupted"
            plan["gaps"] = ["执行中断，计划和已消耗预算已保存；不能声称调研完成"]
            with anyio.CancelScope(shield=True):
                try:
                    async with asyncio.timeout(3):
                        await save()
                except Exception:
                    logger.warning("调研中断检查点未完成，旧尝试仍计入预算")
            raise


def append_research_context(messages, evidence, plan):
    """Fit evidence and report whether its cited text is sufficient to answer."""
    system, original = messages[0]["content"], messages[-1]["content"]
    allowance = settings.CHAT_CONTEXT_BUDGET - message_cost({"content": system}) - 32
    payload = {
        "user_context": original,
        "research_evidence": [],
        "research_status": plan.get("status"),
        "research_gaps": (plan.get("gaps") or [])[:6],
    }
    for row in plan.get("evidence", []):
        piece = {k: row[k] for k in ("url", "title", "excerpt", "fetched_content_sha256", "fetched_at")}
        if row.get("artifact_id"):
            piece["artifact_id"] = row["artifact_id"]
        piece["excerpt"] = piece["excerpt"][:900]
        # Reserve enough space for a server-owned numeric citation before adding it.
        piece["citation_id"] = "999"
        candidate = {**payload, "research_evidence": payload["research_evidence"] + [piece]}
        if len(json.dumps(candidate, ensure_ascii=False, separators=(",", ":")).encode()) <= allowance:
            if evidence is not None:
                registered = evidence.references(
                    [
                        {
                            "source": "web",
                            "url": piece["url"],
                            "content": piece["excerpt"],
                            "fetched_at": piece["fetched_at"],
                            "chunk_metadata": {"title": piece["title"]},
                        }
                    ]
                )
                piece["citation_id"] = registered[0].get("citation_id") if registered else None
            else:
                piece.pop("citation_id")
            payload = candidate
    fitted_sources = [row for row in payload["research_evidence"] if row.get("citation_id")]
    can_answer = plan.get("status") == "completed" and _sufficient_sources(plan, fitted_sources)
    if plan.get("status") == "completed" and not can_answer:
        payload["research_status"] = "partial"
        payload["research_gaps"].append("部分网页正文未进入本轮上下文，可引用的来源不足")
    elif not payload["research_evidence"] and plan.get("evidence"):
        payload["research_gaps"].append("网页证据未能放入本轮上下文，不能声称已提供原文")
    if len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()) > allowance:
        return messages, False
    if can_answer:
        prefix, separator, _ = system.rpartition('\n【本轮可用工具名称】')
        system = (prefix if separator else system) + '\n【本轮可用工具名称】{"available_tools":[]}'
    content = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return bound_history(messages[1:-1] + [{"role": "user", "content": content}], system), can_answer
