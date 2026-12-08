"""Tests for explicit prompt caching, SkillAcceptance tail latency, rule-first verify_agent, and event wakeups."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient
from redis.exceptions import RedisError

from app.agents import workflow
from app.agents.matching.verification import (
    deterministic_verify_scan,
    select_relevant_verify_sources,
)
from app.core.config import Settings, settings
from app.core.evidence import build_evidence_sources, build_report_claims
from app.core.matching_policy import apply_match_policies
from app.core.schemas import (
    MatchEvaluation,
    MatchScores,
    VerificationIssue,
    VerificationResult,
)
from app.services import chat_prefetch, model_cache, task_events
from app.skills.acceptance import SkillAcceptance, Source
from app.skills.contracts import Anchor, Audit
from app.skills.registry import AcceptanceSpec, Skill


@pytest.fixture(autouse=True)
def _restore_cache_policy():
    model_cache.reset_cache_policy()
    yield
    model_cache.reset_cache_policy()


def test_default_settings_enable_auto_explicit_cache_and_lower_threshold():
    defaults = Settings(_env_file=None)
    assert defaults.BAILIAN_EXPLICIT_CACHE_MODELS == "auto"
    assert defaults.BAILIAN_CACHE_MIN_PREFIX_CHARS == 2048
    assert defaults.SKILL_ACCEPTANCE_MAX_OUTPUT_TOKENS == 768
    assert defaults.SKILL_ACCEPTANCE_MODEL == ""


def test_prompt_cache_marks_turn1_stable_prefix_for_deepseek_and_adapts(monkeypatch):
    monkeypatch.setattr(settings, "BAILIAN_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1")
    monkeypatch.setattr(settings, "BAILIAN_EXPLICIT_CACHE_ENABLED", True)
    monkeypatch.setattr(settings, "BAILIAN_EXPLICIT_CACHE_MODELS", "auto")
    monkeypatch.setattr(settings, "BAILIAN_CACHE_MIN_PREFIX_CHARS", 2048)

    assert model_cache.cache_eligible("deepseek-v4.1-flash")
    assert model_cache.cache_eligible("qwen-plus-latest")
    assert not model_cache.cache_eligible("gpt-4o-mini")

    stable = "稳定的系统说明与关联背景 " * 200
    dynamic = "当前日期与本轮检索状态"
    messages = [
        {"role": "system", "content": stable + model_cache.DYNAMIC_CONTEXT_MARKER + dynamic},
        {"role": "user", "content": "请帮我优化这段项目经历"},
    ]
    cached = model_cache.cached_messages(messages, model="deepseek-v4.1-flash", reuse=True)
    assert cached is not messages
    sys_parts = cached[0]["content"]
    assert len(sys_parts) == 2
    assert sys_parts[0]["cache_control"] == {"type": "ephemeral"}
    assert "cache_control" not in sys_parts[1]
    assert cached[1]["content"] == [{"type": "text", "text": "请帮我优化这段项目经历"}]

    # Runtime rejection blacklists only (host, model) until explicitly cleared.
    model_cache.record_cache_unsupported("deepseek-v4.1-flash")
    assert not model_cache.cache_eligible("deepseek-v4.1-flash")
    assert model_cache.cache_eligible("qwen-plus-latest")
    model_cache.update_cache_policy(clear_rejected=True)
    assert model_cache.cache_eligible("deepseek-v4.1-flash")


@pytest.mark.asyncio
async def test_cache_policy_endpoints_update_runtime_policy_and_enforce_admin(monkeypatch):
    from app.evaluation import api as eval_api
    from app.main import app
    from app.security.auth import require_admin

    persisted: list[dict] = []

    async def fake_persist(policy):
        persisted.append(policy)

    monkeypatch.setattr(eval_api, "persist_cache_policy_to_redis", fake_persist)
    monkeypatch.setattr(settings, "BAILIAN_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1")

    admin_user = SimpleNamespace(id="00000000-0000-0000-0000-000000000001", is_admin=True)
    app.dependency_overrides[require_admin] = lambda: admin_user
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/evaluation/cache-policy")
            assert resp.status_code == 200
            initial = resp.json()
            assert "models" in initial and "min_prefix_chars" in initial

            update_resp = await client.put(
                "/api/evaluation/cache-policy",
                json={"enabled": True, "models": "qwen*,deepseek-*", "min_prefix_chars": 1024, "clear_rejected": True},
            )
            assert update_resp.status_code == 200
            body = update_resp.json()
            assert body["min_prefix_chars"] == 1024
            assert body["models"] == "qwen*,deepseek-*"
            assert body["runtime_overridden"] is True
            assert len(persisted) == 1
    finally:
        app.dependency_overrides.pop(require_admin, None)


def test_deterministic_verify_scan_and_context_pruning():
    resume_text = (
        "教育背景：2024.09-2026.06 某大学 计算机硕士（在读）\n"
        "核心技能：Python、FastAPI、PostgreSQL、RAG、Docker\n"
        "项目经历：构建企业知识库问答系统，使用 BGE 重排将首字延迟降低 30%，支持 50 QPS。\n"
        "补充说明：熟悉 Redis 基础命令；某次黑客松比赛获三等奖。\n"
        + "\n".join(f"无关背景行 {i}：参与日常工程实践与文档编写。" for i in range(15))
    )
    jd_text = (
        "岗位职责：负责 RAG 应用开发，使用 Python 和 FastAPI。\n"
        "任职要求：熟悉 PostgreSQL 或 MySQL；学历不限；有微服务部署经验优先。"
    )
    resume_data = {"skills": ["Python", "FastAPI", "PostgreSQL", "RAG", "Redis"]}
    job_data = {
        "job_title": "RAG 应用开发工程师",
        "skill_requirements": [
            {"mode": "all", "skills": ["Python", "FastAPI"]},
            {"mode": "any", "skills": ["PostgreSQL", "MySQL"]},
        ],
    }

    clean_report = {
        "scores": {"skill": 88, "experience": 82, "responsibility": 85, "education": 92, "bonus": 80},
        "matched_skills": ["Python / FastAPI 后端接口开发", "RAG 检索与首字延迟降低 30%"],
        "missing_skills": ["生产级 Docker 集群治理实践待补充"],
        "strengths": ["具备 Python、FastAPI 与 PostgreSQL 项目实践，实现 50 QPS 支持"],
        "risks": ["微服务大规模上线经验未在简历中具体展开"],
        "suggestions": ["面试时可重点复盘 RAG 重排链路优化"],
    }
    sources = build_evidence_sources(resume_text, jd_text)
    clean_claims = build_report_claims(clean_report)
    suspicious, _ = deterministic_verify_scan(
        clean_report,
        resume_text=resume_text,
        jd_text=jd_text,
        resume_data=resume_data,
        job_data=job_data,
        assessment_date="2026-11-30",
        sources=sources,
        claims=clean_claims,
    )
    assert suspicious == []

    flawed_report = {
        "scores": {"skill": 88, "experience": 82, "responsibility": 85, "education": 70, "bonus": 80},
        "matched_skills": ["精通 Redis 分布式架构", "主导 Kafka 消息队列调优"],
        "missing_skills": ["未提及 FastAPI 开发", "缺少 MySQL 经验"],
        "strengths": ["优化接口吞吐提升 45%"],
        "risks": ["2028 年经历时间超前笔误", "简历缺少目标岗位名称"],
        "suggestions": ["重点补充系统细节"],
    }
    flawed_claims = build_report_claims(flawed_report)
    flagged, kw_locs = deterministic_verify_scan(
        flawed_report,
        resume_text=resume_text,
        jd_text=jd_text,
        resume_data=resume_data,
        job_data=job_data,
        assessment_date="2026-11-30",
        sources=sources,
        claims=flawed_claims,
    )
    flagged_texts = {flawed_claims[cid].text for cid in flagged}
    assert any("精通 Redis" in t for t in flagged_texts)
    assert any("Kafka" in t for t in flagged_texts)
    assert any("FastAPI" in t for t in flagged_texts)
    assert any("MySQL" in t for t in flagged_texts)
    assert any("45%" in t for t in flagged_texts)
    assert any("2028" in t for t in flagged_texts)
    assert "education: 70" in flagged_texts

    trimmed_payload, _ = select_relevant_verify_sources(sources, flawed_claims, flagged, kw_locs)
    all_resume_spans = [s for s in sources.values() if s.source == "resume"]
    assert len(trimmed_payload["resume"]) < len(all_resume_spans)


def test_apply_match_policies_deterministically_cleans_common_false_risks():
    report = {
        "risks": [
            "候选人目前硕士在读，可能与实习兼顾产生冲突。",
            "简历未注明目标岗位名称，存在投递不清晰风险。",
            "存在 2025 年时间超前笔误风险。",
            "2028 年未发生的时间超前风险。",
            "真实核心风险：缺少分布式高并发实战经验。",
        ],
        "suggestions": [],
    }
    cleaned, corrections = apply_match_policies(
        report,
        resume_text="2024.09-2026.06 计算机硕士在读\n2025.06-2025.12 某公司后端实习",
        jd_text="要求每周实习4天以上，熟悉 Python。",
        assessment_date="2026-11-30",
    )
    assert cleaned["risks"] == [
        "2028 年未发生的时间超前风险。",
        "真实核心风险：缺少分布式高并发实战经验。",
    ]
    assert len(corrections) == 3


@pytest.mark.asyncio
async def test_verify_agent_skips_llm_on_clean_report_and_rechecks_by_rules_after_round1(monkeypatch):
    resume_text = "核心技能：Python、FastAPI、RAG\n项目经历：构建知识库系统，延迟降低 30%。"
    jd_text = "岗位职责：使用 Python 与 FastAPI 开发 RAG 后端接口。"
    clean_report = {
        "total_score": 88,
        "match_level": "良好",
        "scores": {"skill": 88, "experience": 85, "responsibility": 88, "education": 92, "bonus": 82},
        "matched_skills": ["Python / FastAPI 后端开发", "RAG 系统延迟降低 30%"],
        "missing_skills": [],
        "strengths": ["拥有扎实的 Python 与 RAG 实战"],
        "risks": [],
        "suggestions": ["面试可重点介绍 RAG 架构取舍"],
        "resume_analysis": {"skills": ["Python", "FastAPI", "RAG"]},
        "job_analysis": {
            "job_title": "RAG 工程师",
            "skill_requirements": [
                {"mode": "all", "skills": ["Python"], "source_quote": "使用 Python 与 FastAPI 开发 RAG 后端接口。"}
            ],
        },
    }
    calls: list[dict] = []

    async def unexpected_llm(**kwargs):
        calls.append(kwargs)
        raise AssertionError("Clean report must not call verify_agent LLM")

    monkeypatch.setattr(workflow.bailian_service, "structured_chat", unexpected_llm)
    monkeypatch.setattr(workflow, "current_assessment_date", lambda: "2026-11-30")

    res = await workflow.verify_agent(
        {
            "resume_text": resume_text,
            "jd_text": jd_text,
            "resume_analysis": clean_report["resume_analysis"],
            "job_analysis": clean_report["job_analysis"],
            "match_report": clean_report,
        },
        config={"configurable": {}},
    )
    assert res["is_valid"] is True
    assert res["retry_count"] == 0
    assert res["match_report"]["verification"]["rounds"] == 0
    assert calls == []

    # Round 1 fixes an unanchored metric; round 2 rule scan passes immediately without calling LLM again.
    flawed_report = dict(clean_report, strengths=["将吞吐量提升 45%"])
    fixed_eval = MatchEvaluation(
        scores=MatchScores(**clean_report["scores"]),
        matched_skills=clean_report["matched_skills"],
        missing_skills=[],
        strengths=["将查询延迟降低 30%"],
        risks=[],
        suggestions=clean_report["suggestions"],
    )

    async def round1_repair(**kwargs):
        calls.append(kwargs)
        payload = json.loads(kwargs["user_prompt"])
        assert payload["已通过规则初筛条目数"] > 0
        assert len(payload["待核对可疑条目"]) == 1
        assert "45%" in payload["待核对可疑条目"][0]["text"]
        return VerificationResult(
            is_faithful=False,
            reason="删除未在简历出现的 45% 指标",
            issues=[
                VerificationIssue(
                    kind="unsupported_claim",
                    field="strengths",
                    claim_id=payload["待核对可疑条目"][0]["id"],
                    claim="将吞吐量提升 45%",
                    source="resume",
                    evidence_id=payload["简历相关原文片段"][0]["id"],
                    evidence="",
                    problem="45% 未在简历中出现",
                    suggested_fix="改为简历中真实记录的延迟降低 30%",
                )
            ],
            corrected_evaluation=fixed_eval,
        )

    monkeypatch.setattr(workflow.bailian_service, "structured_chat", round1_repair)
    res2 = await workflow.verify_agent(
        {
            "resume_text": resume_text,
            "jd_text": jd_text,
            "resume_analysis": clean_report["resume_analysis"],
            "job_analysis": clean_report["job_analysis"],
            "match_report": flawed_report,
        },
        config={"configurable": {}},
    )
    assert len(calls) == 1
    assert res2["is_valid"] is True
    assert res2["verification_corrected"] is True
    assert res2["retry_count"] == 1
    assert res2["match_report"]["verification"]["status"] == "passed"


@pytest.mark.asyncio
async def test_skill_acceptance_dedup_phase_callback_model_and_cache(monkeypatch):
    from app.skills import acceptance as acc_mod

    monkeypatch.setattr(settings, "SKILL_ACCEPTANCE_ENABLED", True)
    monkeypatch.setattr(settings, "SKILL_ACCEPTANCE_MODEL", "qwen-turbo-latest")
    monkeypatch.setattr(settings, "SKILL_ACCEPTANCE_MAX_OUTPUT_TOKENS", 640)

    contract = AcceptanceSpec(
        version="v1",
        profile="career-delivery-v1",
        sections=("调整说明",),
        criteria=("只使用原文依据",),
    )
    skill = Skill(
        name="resume-polish",
        title="简历优化",
        description="desc",
        version="1.0",
        tools=frozenset(),
        instructions="prompt",
        acceptance=contract,
    )
    phases: list[str] = []
    acc = SkillAcceptance(skill, execution_id="exec-1", on_phase_change=phases.append)
    full_resume = "主导企业知识库检索优化，使用 Hybrid + BGE 重排将首字延迟降低 30%，支撑日常研发查询。"
    acc.sources = [Source("document:doc-1", "我的简历.pdf", full_resume, False, "user_statement")]
    acc.reference_sources = [
        {"citation_id": "c1", "source": "local", "document_id": "doc-1", "title": "片段1",
         "excerpt": "使用 Hybrid + BGE 重排将首字延迟降低 30%"},
        {"citation_id": "c2", "source": "local", "document_id": "doc-1", "title": "片段2",
         "excerpt": "补充项目明细：完成 Docker Compose 一键部署与健康检查。"},
    ]

    structured_calls: list[dict] = []
    chat_calls: list[dict] = []

    async def fake_structured(**kwargs):
        structured_calls.append(kwargs)
        if len(structured_calls) == 1:
            return Audit(material_sufficient=True, issues=["invented_metrics"], evidence=[], stories=[])
        return Audit(
            material_sufficient=True,
            issues=[],
            evidence=[
                Anchor(
                    claim="延迟降低 30%",
                    source_id="document:doc-1",
                    quote="使用 Hybrid + BGE 重排将首字延迟降低 30%",
                )
            ],
            stories=[],
        )

    async def fake_chat(**kwargs):
        chat_calls.append(kwargs)
        return "# 调整说明\n使用 Hybrid + BGE 重排将首字延迟降低 30%，其余待补充。"

    monkeypatch.setattr(acc_mod.bailian_service, "structured_chat", fake_structured)
    monkeypatch.setattr(acc_mod.bailian_service, "chat", fake_chat)

    reply, receipt = await acc.finish(
        "# 调整说明\n初稿夸大为提升 90%",
        [{"role": "user", "content": "优化简历"}],
        lambda: None,
    )
    assert receipt["status"] == "passed"
    assert receipt["corrections"] == 1
    assert "skill_correction" in phases
    assert "待补充" in reply
    assert structured_calls[0]["model"] == "qwen-turbo-latest"
    assert structured_calls[0]["max_output_tokens"] == 640
    assert structured_calls[0]["cache_reuse"] is True
    assert chat_calls[0]["cache_reuse"] is True
    source_ids = [s.id for s in acc.sources]
    assert "slice:c1" not in source_ids
    assert "slice:c2" in source_ids


def test_fit_reference_message_fast_path(monkeypatch):
    calls = 0
    real_window = chat_prefetch.window_reference

    def counted_window(row, question, *, max_chars=chat_prefetch.MAX_REFERENCE_CHARS, window="query"):
        nonlocal calls
        calls += 1
        return real_window(row, question, max_chars=max_chars, window=window)

    monkeypatch.setattr(chat_prefetch, "window_reference", counted_window)
    rows = [
        {
            "document_id": "d1",
            "title": "RAG 检索资料",
            "source": "hybrid_reranked",
            "content": "使用 Hybrid 检索与 BGE 重排将首字延迟降低，并在评测集上提升 Top-K 召回质量。" * 3,
        }
    ]
    evidence = SimpleNamespace(references=lambda items: [{**item, "citation_id": str(i + 1)} for i, item in enumerate(items)])
    _, registered = chat_prefetch.fit_reference_message("如何优化检索", rows, evidence, max_bytes=4096)
    assert len(registered) == 1
    assert calls == 2


@pytest.mark.asyncio
async def test_task_events_stream_and_worker_wakeup_with_and_without_redis(monkeypatch):
    # 1. With working fake Redis pubsub: instant SSE delivery + immediate worker wakeup
    class FakePubSub:
        def __init__(self, messages):
            self._messages = list(messages)
            self.closed = False

        async def subscribe(self, channel):
            return None

        async def get_message(self, ignore_subscribe_messages=True, **kwargs):
            if self._messages and float(kwargs.get("timeout", 0)) > 0:
                return self._messages.pop(0)
            return None

        async def aclose(self):
            self.closed = True

    pubsub = FakePubSub([{"type": "message", "data": "1"}])
    fake_client = SimpleNamespace(
        pubsub=lambda ignore_subscribe_messages=True: pubsub,
        aclose=AsyncMock(),
    )
    monkeypatch.setattr(task_events, "get_redis", lambda: fake_client)

    states = iter([{"status": "running", "step": 1}, {"status": "completed", "step": 2}])
    frames = []
    async for chunk in task_events.stream_state_events(
        "career:events:test",
        lambda: asyncio.sleep(0, result=next(states)),
        lambda item: item["status"] == "completed",
        heartbeat_seconds=5.0,
        fallback_seconds=1.5,
    ):
        frames.append(json.loads(chunk.removeprefix("data: ").strip()))

    assert frames == [{"status": "running", "step": 1}, {"status": "completed", "step": 2}]
    assert pubsub.closed is True

    # WorkerWakeupListener returns immediately when a wakeup message is waiting.
    wakeup_pubsub = FakePubSub([{"type": "message", "data": "wake"}])
    fake_wakeup_client = SimpleNamespace(
        pubsub=lambda ignore_subscribe_messages=True: wakeup_pubsub,
        aclose=AsyncMock(),
    )
    monkeypatch.setattr(task_events, "get_redis", lambda: fake_wakeup_client)
    stopped = asyncio.Event()
    async with task_events.WorkerWakeupListener() as listener:
        await asyncio.wait_for(listener.wait(stopped, 10.0), timeout=0.5)
    assert wakeup_pubsub.closed is True

    # 2. When Redis raises RedisError: degrades gracefully to fallback polling
    class BrokenRedis:
        def pubsub(self, ignore_subscribe_messages=True):
            raise RedisError("redis unavailable")

        async def publish(self, channel, data):
            raise RedisError("redis unavailable")

    monkeypatch.setattr(task_events, "get_redis", lambda: BrokenRedis())
    await task_events.publish_worker_wakeup()
    degraded_states = iter([{"status": "running"}, {"status": "completed"}])
    degraded_frames = []
    async for chunk in task_events.stream_state_events(
        "career:events:test",
        lambda: asyncio.sleep(0, result=next(degraded_states)),
        lambda item: item["status"] == "completed",
        heartbeat_seconds=1.0,
        fallback_seconds=0.01,
    ):
        degraded_frames.append(json.loads(chunk.removeprefix("data: ").strip()))
    assert degraded_frames == [{"status": "running"}, {"status": "completed"}]

    # Consumers with their own fallback get the initial snapshot, then EOF.
    browser_frames = [frame async for frame in task_events.stream_state_events(
        "career:events:test",
        lambda: asyncio.sleep(0, result={"status": "running"}),
        lambda _: False,
        fallback_seconds=None,
    )]
    assert browser_frames == ['data: {"status":"running"}\n\n']


def test_research_delivery_uses_research_issue_labels_and_web_off_early_gate(monkeypatch):
    from app.skills.registry import get_skill

    monkeypatch.setattr(settings, "SKILL_ACCEPTANCE_ENABLED", True)
    research_skill = get_skill("company-research")
    acc = SkillAcceptance(research_skill, execution_id="chat:test-research")

    fallback = acc.safe_fallback(["missing_material", "unsupported_facts"])
    receipt = acc.receipt("needs_input", ["missing_material", "unsupported_facts"])
    assert "联网搜索" in fallback
    assert "原始经历" not in fallback
    assert "经历表述" not in fallback
    assert all("经历" not in item["label"] for item in receipt["issues"])

    # Even when a match context is attached, asking to look up a company without web_search
    # and without pasted reference text must short-circuit at zero cost with a clear web prompt.
    early = acc.early_missing_material_reply(
        has_lookup_tools=False,
        reference_sources_count=0,
        selection="entry",
        skill_context_status="found",
        web_search=False,
        current_message="你能帮我查询下这个公司吗",
    )
    assert early is not None
    early_text, early_receipt = early
    assert "联网搜索" in early_text
    assert early_receipt["status"] == "needs_input"

    assert (
        acc.early_missing_material_reply(
            has_lookup_tools=False,
            reference_sources_count=0,
            selection="entry",
            skill_context_status="found",
            web_search=True,
            current_message="你能帮我查询下这个公司吗",
        )
        is None
    )
    assert (
        acc.early_missing_material_reply(
            has_lookup_tools=False,
            reference_sources_count=0,
            selection="entry",
            skill_context_status="found",
            web_search=False,
            current_message="https://example.com/about 上海文枢信息科技成立于2023年，聚焦 RAG 与智能体平台。",
        )
        is None
    )


def test_skill_execution_title_prefers_turn_topic_over_conversation_title():
    import uuid

    from app.services.executions import _skill_execution_title

    turn_id = uuid.uuid4()
    meta_with_topic = {"skill": {"title": "企业与岗位调研", "topic": "你能帮我查询下这个公司吗"}}
    assert (
        _skill_execution_title(meta_with_topic, "请结合本次岗位匹配报告...", {})
        == "企业与岗位调研 · 你能帮我查询下这个公司吗"
    )

    legacy_meta = {
        "skill": {"title": "企业与岗位调研"},
        "skill_acceptance": {"execution_id": f"chat:{turn_id}"},
    }
    assert (
        _skill_execution_title(legacy_meta, "请结合本次岗位匹配报告...", {turn_id: "你能帮我查询下这个公司吗"})
        == "企业与岗位调研 · 你能帮我查询下这个公司吗"
    )


@pytest.mark.asyncio
async def test_bailian_web_search_truncates_extra_upstream_searches_without_aborting(monkeypatch):
    from app.services import bailian_web_search

    closed = False
    finished = False

    class FakeCharge:
        note = ""

        def record(self, **kwargs):
            pass

        async def finish(self):
            nonlocal finished
            finished = True

    class FakeStream:
        def __init__(self, events):
            self._events = iter(events)

        def __aiter__(self):
            return self

        async def __anext__(self):
            try:
                return next(self._events)
            except StopIteration:
                raise StopAsyncIteration from None

        async def close(self):
            nonlocal closed
            closed = True

    events = [
        SimpleNamespace(
            type="response.output_item.added",
            item={"type": "web_search_call", "id": "ws_1", "status": "in_progress", "action": {}},
        ),
        SimpleNamespace(
            type="response.output_item.added",
            item={"type": "web_search_call", "id": "ws_2", "status": "in_progress", "action": {}},
        ),
        SimpleNamespace(
            type="response.output_item.done",
            item={
                "type": "web_search_call",
                "id": "ws_1",
                "status": "completed",
                "action": {"sources": [{"url": "https://m.qcc.com/firm/1.html", "title": "m.qcc.com"}]},
            },
        ),
        SimpleNamespace(type="response.output_text.delta", delta="杭州知序科技有限公司公开检索摘要"),
        SimpleNamespace(
            type="response.output_item.added",
            item={"type": "web_search_call", "id": "ws_3", "status": "in_progress", "action": {}},
        ),
    ]

    monkeypatch.setattr(bailian_web_search.ModelCharge, "begin", AsyncMock(return_value=FakeCharge()))
    fake_client = SimpleNamespace(
        responses=SimpleNamespace(create=AsyncMock(return_value=FakeStream(events)))
    )
    monkeypatch.setattr(
        bailian_web_search,
        "bailian_service",
        SimpleNamespace(bailian_chat_client=fake_client),
    )

    res = await bailian_web_search.native_search("知序AI Seek 官网", count=5)
    assert closed is True
    assert finished is True
    assert "error" not in res
    assert res["results"] == [{"url": "https://m.qcc.com/firm/1.html", "title": "m.qcc.com"}]
    assert "杭州知序" in res["summary"]


@pytest.mark.asyncio
async def test_tool_gateway_clamps_search_web_count_instead_of_rejecting():
    import uuid

    from langchain_core.tools import tool

    from app.services.tool_gateway import ToolGateway

    received: list[dict] = []

    class InMemoryStore:
        async def ensure(self, *_):
            return None

        async def reserve(self, *_, **__):
            return uuid.uuid4()

        async def finish(self, *_, **__):
            pass

        async def reject(self, *_, **__):
            raise AssertionError("clamped count should not trigger reject()")

    @tool("search_web")
    async def search_web(query: str, count: int = 5) -> dict:
        """search"""
        received.append({"query": query, "count": count})
        return {"results": [{"url": "https://m.qcc.com/firm/1.html", "title": "qcc"}]}

    gateway = ToolGateway(uuid.uuid4(), web_allowed=True, store=InMemoryStore())
    wrapped = gateway.register(search_web, provider="bailian")
    out = await wrapped.ainvoke({"query": "杭州知序科技有限公司", "count": 10})
    assert received == [{"query": "杭州知序科技有限公司", "count": 5}]
    assert "error" not in out
    assert len(out["results"]) == 1
