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


class ResearchCoordinator:
    def __init__(self, gateway, question, *, include_local=True, public_search_query=None):
        self.gateway, self.question = gateway, question
        self.include_local = include_local
        self.query = public_search_query or public_query(question)
        self.local_references = []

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
            plan = {
                "id": str(g.id),
                "goal_hash": fingerprint,
                "version": 1,
                "status": "running",
                "steps": [],
                "evidence": [],
                "candidates": [],
                "gaps": [],
            }
        g.plan = plan

        async def save():
            plan["updated_at"] = datetime.now(UTC).isoformat()
            await g.store.plan(g.id, g.owner_id, plan, token=token)
            if on_update:
                await on_update(g.public_plan())

        def add(identifier, label, tool, args, criteria, reason=None):
            if len(plan["steps"]) >= settings.RESEARCH_MAX_STEPS or any(s["id"] == identifier for s in plan["steps"]):
                return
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

        def replan(reason):
            plan["version"] += 1
            add(
                "search_alternative",
                "补充其他网站与工程约束",
                "search_web",
                {"query": self.query + " 工程实践 限制 官方资料", "count": 5},
                "补充新来源或解决当前证据缺口",
                reason,
            )

        if plan["status"] in ("completed", "partial", "blocked"):
            return plan
        if not plan["steps"]:
            if self.include_local:
                add(
                    "local", "检索公共与本人知识资料", "search_career_knowledge", {}, "找到直接相关正文或明确本次无结果"
                )
            add(
                "search_primary",
                "查找公开规范与实践来源",
                "search_web",
                {"query": self.query + " 官方文档 实践", "count": 5},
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
            index = 0
            while index < len(plan["steps"]):
                step = plan["steps"][index]
                index += 1
                if step["status"] != "pending":
                    continue
                step["status"] = "running"
                await save()
                args = {"query": self.question[:2000]} if step["id"] == "local" else step["args"]
                before = len(g.calls)
                payload = await g.execute(step["tool"], args)
                step["attempt_ids"] = [call["id"] for call in g.calls[before:]]
                error = (payload.get("error") or {}).get("code")
                step["error_code"] = error
                step["status"] = "failed" if error else "completed"
                if payload.get("terminal"):
                    plan["status"] = "blocked"
                    plan["gaps"] = ["工具执行因权限、认证、审计或预算限制停止，未完成外部核查"]
                    await save()
                    return plan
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
                    if error or not rows:
                        replan("搜索失败或未发现来源，调整为工程约束检索")
                    else:
                        used_hosts = {source_domain(e["url"]) for e in plan["evidence"]}
                        scheduled = {s["args"].get("url") for s in plan["steps"]}
                        for candidate in plan["candidates"]:
                            host = source_domain(candidate["url"])
                            if host in used_hosts or candidate["url"] in scheduled:
                                continue
                            used_hosts.add(host)
                            add(
                                "read_" + hashlib.sha256(candidate["url"].encode()).hexdigest()[:12],
                                "读取其他网站的来源正文",
                                "fetch_web_page",
                                {"url": candidate["url"]},
                                "取得正文，保留出处与内容指纹",
                            )
                            if len(used_hosts) >= 2:
                                break
                else:
                    content = payload.get("content") or ""
                    step["source_count"] = int(isinstance(content, str) and len(content.strip()) >= 80 and not error)
                    if step["source_count"]:
                        candidate = next(c for c in plan["candidates"] if c["url"] == step["args"]["url"])
                        plan["evidence"].append(
                            {
                                **candidate,
                                "excerpt": content[:1800],
                                "fetched_content_sha256": hashlib.sha256(content.encode()).hexdigest(),
                                "fetched_at": datetime.now(UTC).isoformat(),
                                "step_id": step["id"],
                                "attempt_ids": step["attempt_ids"],
                            }
                        )
                    else:
                        step["status"] = "failed"
                        replan("来源正文不可读取，寻找可访问的替代证据")
                await save()
                # Completion criteria are source diversity and readable evidence,
                # not a claim that factual/semantic correctness was proved.
                domains = {source_domain(e["url"]) for e in plan["evidence"]}
                if len(domains) >= 2:
                    break
                if index == len(plan["steps"]) and len(domains) < 2 and g.remaining_web > 0:
                    replan("可读取的网站来源不足，补充检索")
                    await save()
            domains = {source_domain(e["url"]) for e in plan["evidence"]}
            plan["gaps"] = ([] if plan["evidence"] else ["缺少可读取的网页正文"]) + (
                [] if len(domains) >= 2 else ["可读取正文不足两个网站，尚缺交叉核查资料"]
            )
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
    """Fit public evidence as user-role data, preserving original question context."""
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
    if not payload["research_evidence"] and plan.get("evidence"):
        payload["research_gaps"] = payload["research_gaps"] + ["网页证据未能放入本轮上下文，不能声称已提供原文"]
    if len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()) > allowance:
        return messages
    content = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return bound_history(messages[1:-1] + [{"role": "user", "content": content}], system)
