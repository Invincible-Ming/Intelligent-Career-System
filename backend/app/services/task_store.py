"""Durable career queue and fenced node checkpoints. PostgreSQL is the authority.

The HTTP process only enqueues. Workers claim with SKIP LOCKED; completed node
receipts survive graph reconstruction. Uncertain model calls need explicit consent.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import timedelta

from fastapi import HTTPException
from sqlalchemy import String, cast, delete, func, or_, select, text

from app.core.config import settings
from app.core.limits import invocation_budget
from app.core.models import (
    AgentRun,
    Document,
    DocumentParse,
    ExecutionSpan,
    MobileJob,
    OperationLease,
    TaskCheckpoint,
    TaskStep,
    User,
)
from app.core.task_contracts import TaskBrief
from app.services.execution_manifest import ExecutionVersionMismatch, capture_manifest, compatible
from app.services.mobile_job_store import LEASE_SECONDS, STOPPED, MobileJobStore, public_job
from app.services.task_events import publish_job_event, publish_worker_wakeup
from app.services.task_workspace import invalidate_workspace, queue_workspace

NODES = {"resume_agent": "分析简历", "jd_agent": "分析岗位", "merge_extraction": "汇总分析",
         "match_agent": "生成匹配报告", "verify_agent": "核对报告", "fallback_node": "整理待确认事项",
         "human_review": "等待人工确认", "interview_agent": "生成面试题库", "learning_agent": "生成学习计划"}
KINDS = {"match": "match", "resume": "match", "interview": "interview", "learning": "learning_plan"}
GOALS = {"match": "根据简历和岗位要求评估匹配程度", "interview": "根据匹配报告生成面试题与回答要点",
         "learning": "根据技能差距生成可执行的学习计划"}


class UncertainStep(BaseException):
    """Must bypass the graph's broad Exception retry/fallback handlers."""


class TaskStore(MobileJobStore):
    async def _expire(self, session, row):
        if row.payload is None:
            await super()._expire(session, row)

    async def load(self, owner, identifier, *, cancel=False):
        if not cancel:
            return await self.read_status(owner, identifier)
        async with self.transaction() as s:
            row = await self._row(s, owner, identifier)
            await self._expire(s, row)
            if cancel and row.status in ("queued", "running"):
                row.cancel_requested = True
                if row.status == "queued" and row.payload is not None:
                    await self._stop(s, row, "cancelled", STOPPED)
            state = public_job(row)
        await publish_job_event(owner, identifier, state)
        return state

    async def enqueue(self, owner, identifier, kind, payload):
        signature = hashlib.sha256(json.dumps([kind, payload], sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        async with self.transaction() as s:
            await s.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('mobile-job-admission',0))"))
            existing = await s.get(MobileJob, (owner, identifier))
            if existing:
                if existing.request_signature != signature:
                    raise HTTPException(409, "同一请求编号不能用于不同操作")
                return public_job(existing)
            user = await s.get(User, owner)
            if user is None or not user.is_active:
                raise HTTPException(403, "账户不可用")
            await self._check_capacity(s, owner)
            if not user.is_admin:
                from app.security.auth import consume_limits
                await consume_limits([(f"generation-minute:{owner}", 60, settings.GENERATION_REQUESTS_PER_MINUTE),
                    (f"generation-day:{owner}", 86400, settings.GENERATION_REQUESTS_PER_DAY),
                    ("generation-global-day", 86400, settings.GLOBAL_GENERATION_REQUESTS_PER_DAY)])
            run, checkpoint, base = await self._prepare(s, owner, identifier, kind, payload)
            if kind == "resume":
                decisions = [*checkpoint.memory.get("decisions", []), {
                    "job_id": str(identifier), "kind": "human_review", "feedback": payload.get("human_feedback") or "接受当前报告",
                }][-20:]
                checkpoint.memory = {**checkpoint.memory, "decisions": decisions, "next_step": "执行人工确认的后续步骤"}
            row = MobileJob(owner_id=owner, client_request_id=identifier, request_signature=signature, kind=kind,
                status="queued", run_id=str(run.id), message="已排队，等待后台 Worker", error="",
                payload={"request": payload, "resume_base": base, "version": 1})
            s.add(row)
            await s.flush()
            state = public_job(row)
        await publish_job_event(owner, identifier, state)
        await publish_worker_wakeup()
        return state

    async def _check_capacity(self, session, owner):
        active = MobileJob.status.in_(("queued", "running"))
        total = await session.scalar(select(func.count()).select_from(MobileJob).where(active))
        if total >= settings.TASK_MAX_OUTSTANDING:
            raise HTTPException(429, "后台任务队列已满，请稍后提交", headers={"Retry-After": "5"})
        own = await session.scalar(select(func.count()).select_from(MobileJob).where(active, MobileJob.owner_id == owner))
        if own >= settings.TASK_MAX_OUTSTANDING_PER_USER:
            raise HTTPException(429, "你的待处理任务较多，请等待已有任务完成", headers={"Retry-After": "5"})

    async def _prepare(self, s, owner, identifier, kind, payload):
        from app.agents import workflow
        if kind == "resume":
            target = uuid.UUID(payload.get("run_id") or payload["thread_id"])
            run = await s.scalar(select(AgentRun).where(
                AgentRun.owner_id == owner, AgentRun.id == target).with_for_update())
            if run is None:
                raise HTTPException(404, "匹配任务不存在")
            if str(target) != payload["thread_id"] or run.task_type != "match" or run.status != "paused":
                raise HTTPException(409, "只有暂停的匹配任务可以确认后继续")
            checkpoint = await s.get(TaskCheckpoint, run.id)
            if checkpoint is None:
                # Upgrade a paused pre-worker graph without generating anything.
                snapshot = await workflow.match_workflow.aget_state({"configurable": {"thread_id": str(target)}})
                if "human_review" not in snapshot.next:
                    raise HTTPException(409, "没有可继续的人工审核检查点")
                checkpoint = TaskCheckpoint(run_id=run.id, owner_id=owner, initial_state=dict(snapshot.values),
                    state=dict(snapshot.values), memory=self.memory("match", run.input_data))
                s.add(checkpoint)
            base = checkpoint.state
            if not base:
                raise HTTPException(409, "审核检查点不完整，请查看报告")
            run.status = "running"
            await invalidate_workspace(s, run)
            return run, checkpoint, base
        initial = {}
        if kind == "match":
            async def document(identifier, expected):
                row = (await s.execute(select(Document, DocumentParse.text).join(
                    DocumentParse, DocumentParse.document_id == Document.id).where(
                    Document.owner_id == owner, Document.id == uuid.UUID(identifier),
                    Document.document_type == expected, Document.status == "ready"))).first()
                if row is None or not row[1].strip():
                    raise HTTPException(409, "文档不存在、尚未解析完成或类型不匹配")
                return row[1]
            initial = {"resume_text": await document(payload["resume_document_id"], "resume"),
                "jd_text": payload.get("jd_text") or await document(payload["jd_document_id"], "job_description"),
                "assessment_date": workflow.current_assessment_date(), "retry_count": 0, "is_valid": False,
                "verification_feedback": "", "verification_history": [], "human_reviewed": False,
                "manual_accepted": False, "research_approved": bool(payload.get("research_approved")),
                "research_context": "", "research_completed": False, "is_degraded": False}
        else:
            source = await s.scalar(select(AgentRun).where(
                AgentRun.owner_id == owner, AgentRun.id == uuid.UUID(payload["match_run_id"])).with_for_update())
            if source is None or source.task_type != "match" or source.status != "completed" or not source.result_data:
                raise HTTPException(409, "请先完成岗位匹配，再生成题库或学习计划")
            initial = {"match_report": source.result_data, **{k: payload[k] for k in
                ("difficulty", "question_count", "available_weeks", "hours_per_week") if k in payload}}
        run = AgentRun(id=uuid.uuid5(owner, f"career-task:{identifier}"), owner_id=owner, task_type=KINDS[kind],
                       status="running", input_data=payload)
        s.add(run)
        await s.flush()
        checkpoint = TaskCheckpoint(run_id=run.id, owner_id=owner, initial_state=initial, state={},
                                    memory=self.memory(kind, payload), manifest=capture_manifest(kind))
        s.add(checkpoint)
        return run, checkpoint, None

    @staticmethod
    def memory(kind, payload):
        brief = TaskBrief.model_validate(payload["task_brief"]).model_dump() if payload.get("task_brief") else {
            "goal": GOALS.get(kind, GOALS["match"]), "constraints": [], "success_criteria": []}
        return {"schema_version": 1, "goal": brief["goal"], "task_brief": brief,
            "brief_version": 1, "brief_source": "user" if payload.get("task_brief") else "task_template",
            "constraints": {k: v for k, v in payload.items() if k in (
                "resume_document_id", "jd_document_id", "match_run_id", "research_approved", "difficulty",
                "question_count", "available_weeks", "hours_per_week")}, "decisions": [],
            "completed_steps": [], "open_questions": [], "next_step": "等待后台执行", "artifacts": []}

    async def recover(self):
        async with self.transaction() as s:
            rows = (await s.scalars(select(MobileJob).where(MobileJob.payload.is_not(None),
                MobileJob.status == "running", or_(MobileJob.lease_until.is_(None),
                MobileJob.lease_until <= func.clock_timestamp())).with_for_update(skip_locked=True).limit(32))).all()
            for row in rows:
                uncertain = await s.scalar(select(TaskStep.node).where(TaskStep.job_id == row.client_request_id,
                    TaskStep.run_id == uuid.UUID(row.run_id),
                    TaskStep.lease_token == row.lease_token, TaskStep.status == "running").limit(1))
                if row.cancel_requested:
                    await self._stop(s, row, "cancelled", STOPPED)
                    continue
                row.recovery_failures += 1
                if uncertain or row.recovery_failures >= settings.TASK_RECOVERY_MAX_ATTEMPTS:
                    row.failure_code = "uncertain" if uncertain else ""
                    row.retry_required = bool(uncertain) and row.recovery_failures < settings.TASK_RECOVERY_MAX_ATTEMPTS
                    await self._stop(s, row, "failed", "上次调用结果未确认，请检查已保存的进度，确认可能重复计费后再继续。"
                                     if uncertain else "后台恢复次数已达上限，请查看执行记录")
                else:
                    row.status, row.message = "queued", "已从检查点恢复排队，已完成步骤会复用"
                    row.queued_at = func.clock_timestamp()
                    if row.lease_token:
                        await s.execute(delete(OperationLease).where(OperationLease.id == row.lease_token))
                    row.lease_token = row.lease_until = None
            return len(rows)

    async def claim_next(self):
        claim = None
        state = None
        async with self.transaction() as s:
            await s.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('mobile-job-admission',0))"))
            active = await s.scalar(select(func.count()).select_from(MobileJob).where(
                MobileJob.status == "running", MobileJob.lease_until > func.clock_timestamp()))
            if active >= settings.MOBILE_JOB_MAX_WORKERS:
                return None
            # Filter saturated owners before LIMIT; their old queued jobs must
            # not hide another user's eligible work outside the first page.
            owner_active = select(func.count()).select_from(OperationLease).where(
                OperationLease.owner_id == MobileJob.owner_id,
                OperationLease.expires_at > func.clock_timestamp()).correlate(MobileJob).scalar_subquery()
            rows = (await s.scalars(select(MobileJob).where(MobileJob.payload.is_not(None), MobileJob.status == "queued",
                owner_active < settings.MAX_CONCURRENT_OPERATIONS)
                .order_by(MobileJob.created_at, MobileJob.client_request_id).with_for_update(skip_locked=True).limit(32))).all()
            for row in rows:
                if row.cancel_requested:
                    await self._stop(s, row, "cancelled", STOPPED)
                    continue
                user = await s.get(User, row.owner_id)
                if user is None or not user.is_active:
                    await self._stop(s, row, "failed", "账户不可用，后台任务已停止")
                    continue
                await s.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"), {"key": str(row.owner_id)})
                count = await s.scalar(select(func.count()).select_from(OperationLease).where(
                    OperationLease.owner_id == row.owner_id, OperationLease.expires_at > func.clock_timestamp()))
                if count >= settings.MAX_CONCURRENT_OPERATIONS:
                    continue
                now = await s.scalar(select(func.clock_timestamp()))
                if row.queued_at is not None:
                    s.add(ExecutionSpan(owner_id=row.owner_id, execution_id='run:' + row.run_id,
                        name='worker_queue', kind='queue', status='completed', started_at=row.queued_at,
                        ended_at=now, duration_ms=max(0, round((now - row.queued_at).total_seconds() * 1000))))
                row.status, row.message = "running", "后台 Worker 已接管，正在读取检查点"
                row.attempt_count += 1
                row.lease_token = uuid.uuid4()
                row.lease_until = func.clock_timestamp() + timedelta(seconds=LEASE_SECONDS)
                s.add(OperationLease(id=row.lease_token, owner_id=row.owner_id, expires_at=row.lease_until))
                await s.flush()
                claim = {"owner": row.owner_id, "identifier": row.client_request_id, "execution": row.lease_token,
                         "run_id": uuid.UUID(row.run_id), "kind": row.kind, "payload": row.payload,
                         "is_admin": user.is_admin, "model_calls": row.model_calls}
                state = public_job(row)
                break
        if claim is None:
            return None
        await publish_job_event(claim["owner"], claim["identifier"], state)
        return claim

    async def renew(self, owner, identifier, token):
        async with self.transaction() as s:
            row, now = await self._guard(s, owner, identifier, token)
            user = await s.get(User, owner)
            if user is None or not user.is_active:
                raise PermissionError("账户不可用")
            row.lease_until = now + timedelta(seconds=LEASE_SECONDS)
            self._save_budget(row)
            lease = await s.get(OperationLease, token)
            if lease is None:
                raise PermissionError("执行租约已丢失")
            lease.expires_at = row.lease_until

    async def context(self, owner, identifier, token):
        async with self.transaction() as s:
            row, _ = await self._guard(s, owner, identifier, token)
            checkpoint = await s.get(TaskCheckpoint, uuid.UUID(row.run_id))
            if checkpoint is None or checkpoint.owner_id != owner:
                raise ValueError("任务上下文已不存在")
            return checkpoint.initial_state

    async def check_manifest(self, owner, identifier, token, kind):
        async with self.transaction() as s:
            row, _ = await self._guard(s, owner, identifier, token)
            checkpoint = await s.get(TaskCheckpoint, uuid.UUID(row.run_id))
            current = capture_manifest(kind)
            if not checkpoint.manifest:
                # Legacy receipts have no reproducible runtime. Adopt only if
                # no work has started; otherwise ask before mixing versions.
                completed = await s.scalar(select(TaskStep.node).where(TaskStep.run_id == checkpoint.run_id).limit(1))
                if not completed and not checkpoint.state:
                    checkpoint.manifest = current
                    return
            if not compatible(checkpoint.manifest, current):
                raise ExecutionVersionMismatch()

    async def version_blocked(self, owner, identifier, token):
        async with self.transaction() as s:
            row, _ = await self._guard(s, owner, identifier, token, allow_cancel=True)
            row.failure_code, row.retry_required = "configuration_changed", not row.cancel_requested
            await self._stop(s, row, "cancelled" if row.cancel_requested else "failed",
                STOPPED if row.cancel_requested else "运行版本已变化，任务已暂停；确认采用新版本后再继续，已完成步骤会保留。")
            state = public_job(row)
        await publish_job_event(owner, identifier, state)

    async def memory_context(self, owner, identifier, token):
        async with self.transaction() as s:
            row, _ = await self._guard(s, owner, identifier, token)
            checkpoint = await s.get(TaskCheckpoint, uuid.UUID(row.run_id))
            if checkpoint is None or checkpoint.owner_id != owner:
                raise ValueError("任务记忆不存在")
            return checkpoint.memory

    async def step_begin(self, owner, identifier, token, node, digest):
        async with self.transaction() as s:
            row, _ = await self._guard(s, owner, identifier, token)
            key = (uuid.UUID(row.run_id), node, digest)
            step = await s.get(TaskStep, key)
            if step and step.status == "completed":
                return True, step.result
            if step and step.status != "pending":
                raise UncertainStep()
            if step is None:
                s.add(TaskStep(run_id=key[0], node=node, input_hash=digest, status="running", job_id=identifier,
                               lease_token=token))
            else:
                step.status, step.job_id, step.lease_token = "running", identifier, token
            row.message = NODES.get(node, "执行任务步骤")
            checkpoint = await s.get(TaskCheckpoint, key[0])
            checkpoint.memory = {**checkpoint.memory, "next_step": row.message}
            state = public_job(row)
        await publish_job_event(owner, identifier, state)
        return False, None

    async def step_refused(self, owner, identifier, token, node, digest, *, safe):
        async with self.transaction() as s:
            row, _ = await self._guard(s, owner, identifier, token, allow_cancel=True)
            step = await s.get(TaskStep, (uuid.UUID(row.run_id), node, digest))
            if step and step.lease_token == token and step.status == "running" and safe:
                step.status = "pending"

    async def step_finish(self, owner, identifier, token, node, digest, result, *, acceptance=None):
        async with self.transaction() as s:
            row, _ = await self._guard(s, owner, identifier, token)
            self._save_budget(row)
            step = await s.get(TaskStep, (uuid.UUID(row.run_id), node, digest))
            if step is None or step.lease_token != token or step.status != "running":
                raise UncertainStep()
            step.status, step.result = "completed", result
            checkpoint = await s.get(TaskCheckpoint, step.run_id)
            done = list(checkpoint.memory.get("completed_steps", []))
            if node not in done:
                done.append(node)
            checkpoint.memory = {**checkpoint.memory, "completed_steps": done, "next_step": "继续后续步骤"}
            if acceptance:
                checkpoint.memory = {**checkpoint.memory, 'delivery_checks': {
                    **checkpoint.memory.get('delivery_checks', {}), node: acceptance}}
            checkpoint.version += 1

    async def save_state(self, owner, identifier, token, state, next_nodes):
        async with self.transaction() as s:
            row, _ = await self._guard(s, owner, identifier, token)
            checkpoint = await s.get(TaskCheckpoint, uuid.UUID(row.run_id))
            checkpoint.state = state
            checkpoint.memory = {**checkpoint.memory, "next_step": "、".join(NODES.get(n, n) for n in next_nodes) or "保存执行结果"}

    async def complete(self, owner, identifier, token, outcome):
        async with self.transaction() as s:
            row, _ = await self._guard(s, owner, identifier, token)
            self._save_budget(row)
            run = await s.scalar(select(AgentRun).where(
                AgentRun.owner_id == owner, AgentRun.id == uuid.UUID(row.run_id)).with_for_update())
            if run is None:
                raise ValueError("执行记录已不存在")
            result, status = outcome["result"], outcome["status"]
            run.status, run.result_data, run.error_message = status, result, None
            checkpoint = await s.get(TaskCheckpoint, run.id)
            checkpoint.memory = {**checkpoint.memory, "next_step": "等待人工确认" if status == "paused" else "已完成",
                "open_questions": ["请核对报告并确认是否继续"] if status == "paused" else [],
                "artifacts": [{"kind": run.task_type, "run_id": str(run.id), "status": status}]}
            row.status, row.message, row.error = status, "等待人工确认" if status == "paused" else "结果已保存", ""
            row.result = {"run_id": str(run.id), "status": status, "result": result}
            row.retry_required = False
            await queue_workspace(s, run)
            await s.execute(delete(OperationLease).where(OperationLease.id == token))
            row.lease_token = row.lease_until = None
            state = public_job(row)
        await publish_job_event(owner, identifier, state)
        await publish_worker_wakeup()

    async def _stop(self, s, row, status, message):
        token = row.lease_token
        row.status, row.error, row.message = status, message, message
        row.lease_token = row.lease_until = None
        if token:
            await s.execute(delete(OperationLease).where(OperationLease.id == token))
        if row.run_id:
            run = await s.scalar(select(AgentRun).where(
                AgentRun.owner_id == row.owner_id, cast(AgentRun.id, String) == row.run_id))
            if run and run.status != "completed":
                run.status, run.error_message = "failed", message
            checkpoint = await s.get(TaskCheckpoint, uuid.UUID(row.run_id))
            if checkpoint:
                checkpoint.memory = {**checkpoint.memory, "next_step": "等待确认后重试" if row.retry_required else "任务已停止",
                                     "open_questions": [message]}

    async def failed(self, owner, identifier, token, *, cancelled=False, insufficient=False, capacity=False, invalid_output=False):
        async with self.transaction() as s:
            row, _ = await self._guard(s, owner, identifier, token, allow_cancel=True)
            self._save_budget(row)
            uncertain = await s.scalar(select(TaskStep.node).where(TaskStep.job_id == identifier,
                TaskStep.run_id == uuid.UUID(row.run_id),
                TaskStep.lease_token == token, TaskStep.status == "running").limit(1))
            row.failure_code = ("daily_budget" if capacity else "insufficient_credits") if insufficient and not uncertain else "uncertain" if uncertain else ""
            if invalid_output:
                row.failure_code = "invalid_output"
            safe_retry = row.failure_code in ("insufficient_credits", "daily_budget")
            stopped = cancelled or row.cancel_requested
            if not safe_retry and not stopped:
                row.recovery_failures += 1
            row.retry_required = not stopped and (safe_retry or
                bool(uncertain) and row.recovery_failures < settings.TASK_RECOVERY_MAX_ATTEMPTS)
            await self._stop(s, row, "cancelled" if cancelled or row.cancel_requested else "failed",
                STOPPED if cancelled or row.cancel_requested else
                "积分不足，未发起本步骤的模型调用；补充积分后可继续，已完成步骤会复用。"
                if row.failure_code == "insufficient_credits" else
                "全站今日模型预算已用完，未发起本步骤的模型调用；明日或管理员调整预算后可继续。"
                if row.failure_code == "daily_budget" else
                "生成内容没有通过交付校验，已保留进度；确认可能再次计费后可重试此阶段。"
                if invalid_output else "本次执行未完成，已保存节点结果；可能重复计费的步骤需确认后重试")
            state = public_job(row)
        await publish_job_event(owner, identifier, state)
        await publish_worker_wakeup()

    async def retry(self, owner, identifier, *, accept_repeat_cost=False, accept_configuration_change=False):
        async with self.transaction() as s:
            await s.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('mobile-job-admission',0))"))
            row = await self._row(s, owner, identifier)
            safe_retry = row.failure_code in ("insufficient_credits", "daily_budget")
            if (not (row.retry_required or safe_retry) or row.status != "failed"
                    or row.payload is None or row.cancel_requested):
                raise HTTPException(409, "当前任务不可从该入口重试")
            version_change = row.failure_code == "configuration_changed"
            if version_change and not accept_configuration_change:
                raise HTTPException(409, "请先确认采用新运行版本；已完成阶段保留原版本结果")
            if not safe_retry and not version_change and row.recovery_failures >= settings.TASK_RECOVERY_MAX_ATTEMPTS:
                raise HTTPException(409, "恢复次数已达上限")
            if not safe_retry and not version_change and not accept_repeat_cost:
                raise HTTPException(409, "请先确认可能重复计费后再重试")
            await self._check_capacity(s, owner)
            user = await s.get(User, owner)
            if user is None or not user.is_active:
                raise HTTPException(403, "账户不可用")
            if not user.is_admin:
                from app.security.auth import consume_limits
                await consume_limits([(f"generation-minute:{owner}", 60, settings.GENERATION_REQUESTS_PER_MINUTE),
                    (f"generation-day:{owner}", 86400, settings.GENERATION_REQUESTS_PER_DAY),
                    ("generation-global-day", 86400, settings.GLOBAL_GENERATION_REQUESTS_PER_DAY)])
            # Keep all completed receipts; only explicit consent reopens uncertain steps.
            steps = (await s.scalars(select(TaskStep).where(TaskStep.job_id == identifier,
                TaskStep.run_id == uuid.UUID(row.run_id),
                TaskStep.status == "running"))).all()
            if steps and not accept_repeat_cost:
                raise HTTPException(409, "存在未确认的调用，请同时确认可能重复计费")
            if safe_retry and steps:
                # Never reopen an uncertain receipt under a safe-refusal label.
                raise HTTPException(409, "发现未确认的模型调用，请先检查执行记录")
            for step in steps:
                step.status = "pending"
            row.status, row.error, row.message = "queued", "", "继续复用已完成步骤"
            row.queued_at = func.clock_timestamp()
            row.failure_code = ""
            row.cancel_requested, row.retry_required = False, False
            row.model_calls = 0  # Explicit retry is a newly rate-limited generation.
            run = await s.get(AgentRun, uuid.UUID(row.run_id))
            if run is None or run.owner_id != owner:
                raise HTTPException(404, "原任务已不存在")
            run.status, run.error_message = "running", None
            checkpoint = await s.get(TaskCheckpoint, run.id)
            checkpoint.memory = {**checkpoint.memory, "next_step": "已确认重试，等待后台 Worker", "open_questions": [],
                "decisions": [*checkpoint.memory.get("decisions", []), {"id": f"{identifier}:{row.attempt_count}",
                    "job_id": str(identifier), "kind": "retry", "feedback": "补充积分后继续未完成步骤" if safe_retry else "已确认可能重复计费，继续未完成步骤"}][-20:]}
            if version_change:
                previous = checkpoint.manifest
                current = capture_manifest(row.kind)
                checkpoint.manifest = {**current, "adoptions": [*previous.get("adoptions", []), {
                    "previous_fingerprint": previous.get("fingerprint", "legacy"),
                    "at_attempt": row.attempt_count, "completed_steps_preserved": True}][-10:]}
            checkpoint.version += 1
            state = public_job(row)
        await publish_job_event(owner, identifier, state)
        await publish_worker_wakeup()
        return state

    @staticmethod
    def _save_budget(row):
        budget = invocation_budget.get()
        if budget:
            row.model_calls = max(row.model_calls, budget.calls)


task_store = TaskStore()
