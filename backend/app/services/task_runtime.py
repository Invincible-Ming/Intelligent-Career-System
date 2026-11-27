"""Reconstruct control flow from fenced, durable node receipts, without replaying completed model calls."""
from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import time

import anyio
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.memory import InMemorySaver

from app.agents import workflow
from app.core.config import settings
from app.core.limits import BudgetExceeded, InvocationBudget, invocation_budget, operation_actor_is_admin
from app.core.logging_setup import actor_var, request_id_var
from app.core.matching_policy import can_continue_unverified
from app.core.schemas import InterviewPlan, LearningPlan
from app.services.credits import DailyModelBudgetExceeded, InsufficientCredits, billing_scope, credit_actor
from app.services.execution_manifest import ExecutionVersionMismatch
from app.services.execution_tracing import trace_span
from app.services.mobile_job_store import MobileCancelRequested, MobileLeaseLost
from app.services.task_acceptance import DeliveryRejected, validate_delivery
from app.services.task_memory import task_memory_context
from app.services.task_store import UncertainStep, task_store

logger = logging.getLogger(__name__)


class TaskRuntime:
    def __init__(self, claim, store=None):
        self.claim = claim
        self.store = store or task_store
        self.identity = (claim["owner"], claim["identifier"], claim["execution"])

    def wrap(self, node, function):
        accepts_config = "config" in inspect.signature(function).parameters

        async def checked(state, config: RunnableConfig):
            async with trace_span(self.claim["owner"], "run:" + str(self.claim["run_id"]), node) as observation:
                return await execute_node(state, config, observation)

        async def execute_node(state, config, observation):
            # The same logical node/input is reused after a worker restart. Hashes
            # cannot grant authority; every access also checks owner/job/lease.
            digest = hashlib.sha256(json.dumps([1, node, state], sort_keys=True, ensure_ascii=False,
                                                allow_nan=False).encode()).hexdigest()
            try:
                hit, result = await self.store.step_begin(*self.identity, node, digest)
                if hit:
                    observation.cache_hit = True
                    return result
                actor = credit_actor.get()
                receipts_before = dict(actor.summary.receipts) if actor else {}
                memory_token = task_memory_context.set(await self.store.memory_context(*self.identity))
                try:
                    result = function(state, config) if accepts_config else function(state)
                    if inspect.isawaitable(result):
                        result = await result
                except InsufficientCredits:
                    # A refusal before any charge is safe to resume. If this node
                    # already called a provider, conservatively retain uncertainty.
                    unchanged = actor is None or actor.summary.receipts == receipts_before
                    await self.store.step_refused(*self.identity, node, digest, safe=unchanged)
                    raise
                finally:
                    task_memory_context.reset(memory_token)
                acceptance = None
                if node in ('interview_agent', 'learning_agent'):
                    acceptance = validate_delivery(self.claim['kind'], result.get('result', {}), self.claim['payload']['request'])
                await self.store.step_finish(*self.identity, node, digest, result, acceptance=acceptance)
                return result
            except (MobileLeaseLost, MobileCancelRequested):
                # Never let the graph's Exception retry policy swallow lost fencing.
                raise asyncio.CancelledError() from None
        return checked

    async def run_graph(self):
        if self.claim["payload"].get("version") != 1:
            raise ValueError("任务检查点版本不兼容")
        kind, run_id = self.claim["kind"], str(self.claim["run_id"])
        await self.store.check_manifest(*self.identity, kind)
        initial = await self.store.context(*self.identity)
        if kind in ("match", "resume"):
            graph = workflow.get_match_workflow_builder(self.wrap).compile(
                checkpointer=InMemorySaver(), interrupt_before=["human_review"])
        else:
            name, function = (("interview_agent", workflow.interview_agent) if kind == "interview"
                              else ("learning_agent", workflow.learning_agent))
            graph = workflow.get_single_agent_builder(name, self.wrap(name, function)).compile(checkpointer=InMemorySaver())
        config = {"configurable": {"thread_id": run_id, "owner_id": str(self.claim["owner"])}}
        if kind == "resume":
            base = self.claim["payload"]["resume_base"]
            # Seed the already-paused state; no extraction/research is repeated.
            await graph.aupdate_state(config, base, as_node="fallback_node")
            await workflow.apply_human_review(config, self.claim["payload"]["request"].get("human_feedback"), graph=graph)
            initial = None
        async for _ in graph.astream(initial, config=config, stream_mode="updates"):
            snapshot = await graph.aget_state(config)
            await self.store.save_state(*self.identity, dict(snapshot.values), list(snapshot.next))
        snapshot = await graph.aget_state(config)
        await self.store.save_state(*self.identity, dict(snapshot.values), list(snapshot.next))
        if kind in ("match", "resume"):
            outcome = workflow.match_outcome(snapshot, run_id)
            report = outcome.get("current_report")
            unverified = outcome.get("verification_nonblocking") and report and can_continue_unverified(report)
            if not report or (outcome["status"] == "completed" and not (
                    outcome.get("is_valid") or outcome.get("manual_accepted") or unverified)):
                raise ValueError("报告没有通过完成条件")
            return {"status": outcome["status"], "result": outcome if outcome["status"] == "paused" else report}
        schema = InterviewPlan if kind == "interview" else LearningPlan
        return {"status": "completed", "result": schema.model_validate(snapshot.values["result"]).model_dump(mode="json")}

    async def execute(self):
        main = asyncio.current_task()
        user_cancelled = False

        async def heartbeat():
            nonlocal user_cancelled
            try:
                while True:
                    await asyncio.sleep(3)
                    await self.store.renew(*self.identity)
            except MobileCancelRequested:
                user_cancelled = True
                main.cancel()
            except Exception:
                main.cancel()

        kind = self.claim["kind"]
        timeout = settings.MATCH_TOTAL_TIMEOUT if kind in ("match", "resume") else settings.PLAN_TOTAL_TIMEOUT
        tokens = [(invocation_budget, invocation_budget.set(InvocationBudget(
                    time.monotonic() + timeout, settings.MAX_MODEL_CALLS_PER_OPERATION, calls=self.claim.get("model_calls", 0),
                    model_timeout=settings.MATCH_MODEL_TIMEOUT if kind in ("match", "resume") else settings.PLAN_MODEL_TIMEOUT))),
                  (operation_actor_is_admin, operation_actor_is_admin.set(self.claim["is_admin"])),
                  (request_id_var, request_id_var.set(str(self.claim["identifier"]))),
                  (actor_var, actor_var.set(str(self.claim["owner"])))]
        watcher = asyncio.create_task(heartbeat())
        try:
            async with asyncio.timeout(timeout):
                with billing_scope(self.claim["owner"], "career_worker:" + kind,
                                   execution_id="run:" + str(self.claim["run_id"])):
                    outcome = await self.run_graph()
                await self.store.complete(*self.identity, outcome)
        except ExecutionVersionMismatch:
            await self.store.version_blocked(*self.identity)
        except (Exception, BudgetExceeded, InsufficientCredits, UncertainStep, asyncio.CancelledError) as exc:
            # No raw prompts, documents, provider errors or secrets in worker logs.
            logger.warning("后台执行中断，保留检查点 job_id=%s reason=%s", self.claim["identifier"], type(exc).__name__)
            if isinstance(exc, asyncio.CancelledError) and not user_cancelled:
                # Worker shutdown/lost heartbeat: do not turn durable work into a
                # user cancellation. The expiry scanner decides safe recovery.
                return
            with anyio.CancelScope(shield=True):
                try:
                    await self.store.failed(*self.identity, cancelled=user_cancelled,
                                            insufficient=isinstance(exc, InsufficientCredits),
                                            capacity=isinstance(exc, DailyModelBudgetExceeded), invalid_output=isinstance(exc, DeliveryRejected))
                except (MobileLeaseLost, MobileCancelRequested):
                    pass  # A newer lease (or the recovery scanner) owns the result now.
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
            for context, token in reversed(tokens):
                context.reset(token)
