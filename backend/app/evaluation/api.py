"""
评测 API 端点。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from app.core.limits import BudgetExceeded, InvocationBudget, invocation_budget
from app.core.models import User
from app.evaluation.config import ExperimentConfig
from app.evaluation.dataset import TestDataset
from app.evaluation.metrics import ragas_metrics
from app.evaluation.runner import EvaluationRunner
from app.evaluation.scope import EvaluationScope, prepare_evaluation_scope
from app.evaluation.web_checkpoint import WebEvaluationFiles
from app.security.auth import require_admin
from app.services.experiment_store import experiment_store
from app.services.knowledge_index import KnowledgeIndexUnavailable, knowledge_index_service
from app.services.model_cache import (
    effective_cache_policy,
    persist_cache_policy_to_redis,
    update_cache_policy,
)

AdminUser = Annotated[User, Depends(require_admin)]
logger = logging.getLogger(__name__)
router = APIRouter(prefix="/evaluation", tags=["评测"])
_running_tasks: set[asyncio.Task] = set()

# Pause gates. Set = running, cleared = suspended. The experiment task and the
# pause/resume requests are served by the same uvicorn worker, so an in-process
# event is enough and needs no schema change. The visible state still lives in
# experiment_store ("paused"), so the list survives a page reload.
_pause_gates: dict[str, asyncio.Event] = {}


@router.get('/chat-policy')
async def current_chat_policy(user: AdminUser):
    from app.services.chat_prefetch import chat_retrieval_profile
    return chat_retrieval_profile()


class CachePolicyUpdate(BaseModel):
    model_config = ConfigDict(extra='forbid')
    enabled: bool | None = None
    models: str | None = Field(default=None, min_length=1, max_length=500)
    min_prefix_chars: int | None = Field(default=None, ge=512, le=200000)
    clear_rejected: bool = False


@router.get('/cache-policy')
async def current_cache_policy(user: AdminUser):
    return effective_cache_policy()


@router.put('/cache-policy')
async def set_cache_policy(body: CachePolicyUpdate, user: AdminUser):
    try:
        updated = update_cache_policy(
            enabled=body.enabled,
            models=body.models,
            min_prefix_chars=body.min_prefix_chars,
            clear_rejected=body.clear_rejected,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    await persist_cache_policy_to_redis(updated)
    return updated


def pause_gate(experiment_id: str) -> asyncio.Event:
    """Return the gate for an experiment, creating it set (running)."""

    gate = _pause_gates.get(experiment_id)
    if gate is None:
        gate = asyncio.Event()
        gate.set()
        _pause_gates[experiment_id] = gate
    return gate


def release_pause_gate(experiment_id: str) -> None:
    """Drop the gate; a finished experiment can never be resumed."""

    _pause_gates.pop(experiment_id, None)


async def schedule_experiment(**kwargs) -> None:
    # Starlette awaits BackgroundTasks inside the request timeout middleware.
    # Detach the long run so the 180s HTTP budget cannot cancel an experiment.
    lease = kwargs.pop('lease', None)
    owner_id, experiment_id = kwargs.get('owner_id'), kwargs.get('experiment_id')
    name = f"rag-evaluation:{owner_id}:{experiment_id}" if owner_id and experiment_id else "rag-evaluation"
    task = asyncio.create_task(run_experiment_background(**kwargs), name=name)
    _running_tasks.add(task)
    task.add_done_callback(_running_tasks.discard)
    if lease is not None:
        task.add_done_callback(lambda _: lease.close())


async def close_evaluations() -> None:
    tasks = list(_running_tasks)
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


class StartExperimentRequest(BaseModel):
    """启动评测实验请求。"""

    experiment_config: ExperimentConfig


class ExperimentStatus(BaseModel):
    """实验状态。"""

    experiment_id: str
    experiment_name: str | None = None
    billing_mode: str | None = None
    started_at: float | None = None
    status: str = Field(description="running, paused, completed, failed")
    progress: float = Field(default=0.0, ge=0, le=1)
    report_path: str | None = None
    error: str | None = None
    can_retry: bool = False
    success_count: int | None = None
    failure_count: int | None = None
    attempt: int = 1


def files_for(owner_id: str, experiment_id: str) -> WebEvaluationFiles:
    return WebEvaluationFiles(experiment_store.directory, owner_id, experiment_id)


def visible_status(status: dict) -> ExperimentStatus:
    value = dict(status)
    if value.get('checkpoint_enabled'):
        files = files_for(value['owner_id'], value['experiment_id'])
        available = files.available()
        if available and value['status'] in {'running', 'paused'}:
            value.update(status='failed', error='评测进程已结束；已有检查点可用于补算未完成项')
        value['can_retry'] = bool(available and files.request.is_file() and files.progress.is_file()
            and (value['status'] == 'failed' or value.get('failure_count', 0) > 0))
    return ExperimentStatus(**value)


def validate_dataset_path(config: ExperimentConfig):
    dataset_root = Path(__file__).resolve().parent
    path = Path(config.test_dataset_path)
    candidate = (path if path.is_absolute() else dataset_root / path).resolve()
    if candidate.parent != dataset_root or candidate.suffix != '.json' or not candidate.is_file():
        raise HTTPException(400, '评测只允许使用评测目录中的已审核 JSON 数据集')
    if candidate.stat().st_size > 2 * 1024 * 1024:
        raise HTTPException(400, '评测数据集大小超限')
    if len(config.variants) > 3:
        raise HTTPException(400, '最多允许 3 个评测变体')
    config.test_dataset_path = str(candidate)


@router.post(
    "/experiments",
    response_model=ExperimentStatus,
)
async def start_experiment(
        user: AdminUser,
        request: StartExperimentRequest,
        background_tasks: BackgroundTasks,
) -> ExperimentStatus:
    """启动评测实验（异步后台运行）。"""

    validate_dataset_path(request.experiment_config)
    try:
        if not request.experiment_config.citation_comparison:
            ragas_metrics.ensure_available()
        from app.evaluation.llm import evaluation_llm

        evaluation_llm.validate_configuration()
        scope = await prepare_evaluation_scope(
            owner_id=str(user.id), config=request.experiment_config,
        )
        from app.core.database import AsyncSessionLocal

        async with AsyncSessionLocal() as session:
            await knowledge_index_service.prepare_search(
                session, user.id, require_complete=request.experiment_config.document_scope == "owner",
            )
    except KnowledgeIndexUnavailable as exc:
        raise HTTPException(503, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(400, str(exc)) from exc
    experiment_id = str(uuid.uuid4())

    experiment_status = {
        "owner_id": str(user.id),
        "experiment_id": experiment_id,
        "experiment_name": request.experiment_config.experiment_name,
        "billing_mode": "offline_maintenance",
        "status": "running",
        "progress": 0.0,
        "report_path": None,
        "error": None,
        "started_at": time.time(),
        'checkpoint_enabled': True,
    }

    files = files_for(str(user.id), experiment_id)
    lease = files.acquire()
    if lease is None:
        raise HTTPException(409, '实验已在运行')
    try:
        files.save_config(request.experiment_config)
        await experiment_store.save(owner_id=str(user.id), experiment_id=experiment_id, status=experiment_status)
    except BaseException:
        if lease is not None:
            lease.close()
        raise

    # 在后台执行评测
    background_tasks.add_task(
        schedule_experiment,
        owner_id=str(user.id),
        experiment_id=experiment_id,
        experiment_config=request.experiment_config,
        scope=scope,
        lease=lease,
    )

    return ExperimentStatus(**experiment_status)


@router.get(
    "/experiments/{experiment_id}",
    response_model=ExperimentStatus,
)
async def get_experiment_status(
        user: AdminUser,
        experiment_id: str,
) -> ExperimentStatus:
    """查询评测实验状态。"""

    # 状态按 owner_id 命名空间存取，越权访问等同于「不存在」。
    status = await experiment_store.get(
        owner_id=str(user.id),
        experiment_id=experiment_id,
    )

    if status is None:
        raise HTTPException(
            status_code=404,
            detail="实验不存在",
        )

    return visible_status(status)


@router.get(
    "/experiments",
    response_model=list[ExperimentStatus],
)
async def list_experiments(user: AdminUser) -> list[ExperimentStatus]:
    """列出当前管理员名下的所有评测实验。"""

    statuses = await experiment_store.list_for_owner(owner_id=str(user.id))

    return [
        visible_status(status)
        for status in statuses
    ]


@router.post('/experiments/{experiment_id}/retry', response_model=ExperimentStatus)
async def retry_experiment(user: AdminUser, experiment_id: str, background_tasks: BackgroundTasks):
    """Explicitly resume missing work, never automatically repeat paid calls."""
    owner = str(user.id)
    status = await experiment_store.get(owner_id=owner, experiment_id=experiment_id)
    if status is None:
        raise HTTPException(404, '实验不存在')
    if not status.get('checkpoint_enabled'):
        raise HTTPException(409, '旧实验没有保存检查点，请新建实验')
    files = files_for(owner, experiment_id)
    lease = files.acquire()
    if lease is None:
        raise HTTPException(409, '该实验正在运行，请勿重复补算')
    try:
        # Re-read under the cross-process lease: a second request may have
        # completed while this request was authenticating.
        status = await experiment_store.get(owner_id=owner, experiment_id=experiment_id)
        if not status or (status['status'] == 'completed' and not status.get('failure_count')):
            raise HTTPException(409, '该实验没有需要补算的失败项')
        if not files.progress.is_file():
            raise HTTPException(409, '没有可用的评测检查点，请新建实验')
        config = files.read_config()
        validate_dataset_path(config)
        scope = await prepare_evaluation_scope(owner_id=owner, config=config)
        from app.core.database import AsyncSessionLocal
        async with AsyncSessionLocal() as session:
            await knowledge_index_service.prepare_search(session, user.id,
                require_complete=config.document_scope == 'owner')
        status.update(status='running', progress=0, error=None, attempt=status.get('attempt', 1) + 1)
        await experiment_store.save(owner_id=owner, experiment_id=experiment_id, status=status)
        background_tasks.add_task(schedule_experiment, owner_id=owner, experiment_id=experiment_id,
            experiment_config=config, scope=scope, lease=lease, resume_checkpoint=True)
    except BaseException as exc:
        lease.close()
        if isinstance(exc, KnowledgeIndexUnavailable):
            raise HTTPException(503, str(exc)) from None
        if isinstance(exc, (ValueError, OSError, KeyError)):
            raise HTTPException(409, '无法恢复检查点：配置、题库或文档已变化或存档不可用') from None
        raise
    return ExperimentStatus(**status)


@router.post(
    "/experiments/{experiment_id}/pause",
    response_model=ExperimentStatus,
)
async def pause_experiment(
        user: AdminUser,
        experiment_id: str,
) -> ExperimentStatus:
    """暂停一个正在运行的评测实验。

    检查点在每道题完成后：已发出的模型调用不会被中断，当前并发批次跑完
    才挂起。暂停期间不占用总耗时预算，避免长时间暂停把实验拖到超时。
    """

    status = await experiment_store.get(
        owner_id=str(user.id),
        experiment_id=experiment_id,
    )
    if status is None:
        raise HTTPException(status_code=404, detail="实验不存在")
    if status.get("status") != "running":
        raise HTTPException(status_code=409, detail="只有进行中的实验可以暂停")
    gate = _pause_gates.get(experiment_id)
    if gate is None:
        raise HTTPException(status_code=409, detail="实验进程已结束，无法暂停")

    gate.clear()
    # Write "paused" immediately so every client sees the suspended state
    # without waiting for the current test case to finish.
    status["status"] = "paused"
    await experiment_store.save(
        owner_id=str(user.id),
        experiment_id=experiment_id,
        status=status,
    )
    logger.info("评测实验 %s 已请求暂停", experiment_id)
    return ExperimentStatus(**status)


@router.post(
    "/experiments/{experiment_id}/resume",
    response_model=ExperimentStatus,
)
async def resume_experiment(
        user: AdminUser,
        experiment_id: str,
) -> ExperimentStatus:
    """继续一个已暂停的评测实验。"""

    status = await experiment_store.get(
        owner_id=str(user.id),
        experiment_id=experiment_id,
    )
    if status is None:
        raise HTTPException(status_code=404, detail="实验不存在")
    if status.get("status") != "paused":
        raise HTTPException(status_code=409, detail="只有已暂停的实验可以继续")
    gate = _pause_gates.get(experiment_id)
    if gate is None:
        raise HTTPException(status_code=409, detail="实验进程已结束，无法继续")

    gate.set()
    status["status"] = "running"
    await experiment_store.save(
        owner_id=str(user.id),
        experiment_id=experiment_id,
        status=status,
    )
    logger.info("评测实验 %s 已恢复", experiment_id)
    return ExperimentStatus(**status)


@router.delete(
    "/experiments/{experiment_id}",
    response_model=dict[str, str],
)
async def delete_experiment(
        user: AdminUser,
        experiment_id: str,
) -> dict[str, str]:
    """结束已暂停的评测任务，再删除记录和存档。"""
    owner_id = str(user.id)
    status = await experiment_store.get(
        owner_id=owner_id,
        experiment_id=experiment_id,
    )
    if status is None:
        raise HTTPException(status_code=404, detail="实验不存在")
    files = files_for(owner_id, experiment_id) if status.get('checkpoint_enabled') else None
    lease = files.acquire() if files is not None else None
    if status.get("status") == "paused" and (files is None or lease is None):
        gate = _pause_gates.get(experiment_id)
        name = f"rag-evaluation:{owner_id}:{experiment_id}"
        task = next((task for task in _running_tasks if task.get_name() == name and not task.done()), None)
        if gate is None or gate.is_set() or task is None:
            raise HTTPException(409, "暂停状态已变化或任务由另一进程执行，请刷新后重试")
        # Claim the paused task before the next await, so resume cannot reopen it.
        release_pause_gate(experiment_id)
        task.cancel()
        await asyncio.shield(asyncio.gather(task, return_exceptions=True))
        lease = files.acquire() if files is not None else None
    if files is not None and lease is None:
        raise HTTPException(409, '该实验正在运行，不能删除')
    try:
        status = await experiment_store.get(owner_id=owner_id, experiment_id=experiment_id)
        if status is None:
            raise HTTPException(404, "实验不存在")
        return await _delete_finished_experiment(user, experiment_id, status, files)
    finally:
        if lease is not None:
            lease.close()


async def _delete_finished_experiment(user, experiment_id, status, files):
    if files is None and status.get("status") in {"running", "paused"}:
        raise HTTPException(status_code=409, detail="进行中或已暂停的实验不能删除，请先结束它")

    report = status.get("report_path")
    if isinstance(report, str) and report:
        allowed_root = Path("evaluation_reports").resolve()
        candidate = Path(report)
        if not candidate.is_absolute():
            candidate = Path.cwd() / candidate
        candidate = candidate.resolve()
        if candidate.parent == allowed_root and candidate.suffix == ".html":
            try:
                candidate.unlink(missing_ok=True)
            except OSError:
                logger.warning("评测报告文件删除失败：%s", candidate.name)

    await experiment_store.delete(owner_id=str(user.id), experiment_id=experiment_id)
    if files is not None:
        files.delete()
    logger.info("评测实验 %s 已删除", experiment_id)
    return {"status": "deleted"}


@router.get(
    "/datasets",
    response_model=list[dict[str, Any]],
)
async def list_datasets(user: AdminUser) -> list[dict[str, Any]]:
    """列出评测目录中可用的测试数据集。"""

    dataset_root = Path(__file__).resolve().parent
    datasets: list[dict[str, Any]] = []
    for candidate in sorted(dataset_root.glob("*.json")):
        try:
            data = json.loads(candidate.read_text(encoding="utf-8"))
            dataset = TestDataset.model_validate(data)
        except (OSError, ValueError) as exc:
            logger.debug("跳过不可读的评测数据集 %s（%s）", candidate.name, type(exc).__name__)
            continue
        cases = data.get("test_cases") if isinstance(data, dict) else None
        if not isinstance(cases, list) or not cases:
            continue
        datasets.append({
            "filename": candidate.name,
            "name": data.get("name", candidate.stem),
            "description": data.get("description", ""),
            "case_count": len(cases),
            "required_document_scope": dataset.required_document_scope,
            "reference_status": dataset.reference_status,
        })
    return datasets


@router.get(
    "/report",
    response_model=dict[str, str],
)
async def get_report(user: AdminUser, path: str) -> dict[str, str]:
    """读取当前管理员名下的 HTML 报告。"""

    allowed_root = Path("evaluation_reports").resolve()
    candidate = Path(path)
    if not candidate.is_absolute():
        candidate = Path.cwd() / candidate
    candidate = candidate.resolve()
    if candidate.parent != allowed_root or candidate.suffix != ".html" or not candidate.is_file():
        raise HTTPException(400, "仅允许访问评测报告目录中的 HTML 报告")
    statuses = await experiment_store.list_for_owner(owner_id=str(user.id))
    owned_paths = {
        Path(status["report_path"]).resolve()
        for status in statuses
        if status.get("status") == "completed" and status.get("report_path")
    }
    if candidate not in owned_paths:
        raise HTTPException(404, "报告不存在或已过期")
    return {"html": candidate.read_text(encoding="utf-8")}


async def run_experiment_background(
        *,
        owner_id: str,
        scope: EvaluationScope,
        experiment_id: str,
        experiment_config: ExperimentConfig,
        resume_checkpoint: bool = False,
) -> None:
    """后台运行评测实验。"""

    async def update(**fields: Any) -> None:
        """读-改-写当前状态。

        评测进度只有本协程写入，串行更新不会丢字段；
        写入失败已在 store 内部降级，不阻断评测。
        """

        current = await experiment_store.get(
            owner_id=owner_id,
            experiment_id=experiment_id,
        ) or {"owner_id": owner_id, "experiment_id": experiment_id}
        # Progress only moves forward. The setup value used to be 0.1 while the
        # per-case formula starts at 0.05 + 0.9/total, so any run with more than
        # ~18 case-config pairs jumped backwards on the first case (10% to 7%).
        if "progress" in fields:
            try:
                fields["progress"] = max(
                    float(fields["progress"]), float(current.get("progress") or 0.0),
                )
            except (TypeError, ValueError):
                fields.pop("progress", None)
        current.update(fields)
        await experiment_store.save(
            owner_id=owner_id,
            experiment_id=experiment_id,
            status=current,
        )

    from app.services.credits import InsufficientCredits, credit_actor

    # This task is scheduled only by the require_admin-protected route above.
    # Explicitly clear inherited request billing: maintenance does not reserve
    # application points, while provider calls and invocation budgets stay real.
    # No client-controlled billing flag and no change to ordinary chat billing.
    billing_token = credit_actor.set(None)
    budget_token = invocation_budget.set(InvocationBudget(
        time.monotonic() + experiment_config.experiment_timeout_seconds, max_calls=0,
    ))

    # Cooperative pause. The gate is registered before the first test case so a
    # pause request that arrives immediately still finds it. Every worker that
    # reaches a checkpoint parks on gate.wait(); because checkpoints sit inside
    # the per-case semaphore, no new case starts while suspended.
    gate = pause_gate(experiment_id)
    timeout_handle: dict[str, Any] = {"value": None}
    pause_state: dict[str, float | None] = {"started": None, "remaining": None}
    pause_lock = asyncio.Lock()

    async def wait_if_paused() -> None:
        """Park between test cases and stop the experiment clock while parked.

        Suspended time must not count against ``experiment_timeout_seconds``,
        otherwise a long pause would fail the run. The deadline is detached
        (``reschedule(None)``) on suspend and re-armed with the remaining
        budget on resume.
        """
        if gate.is_set():
            return
        async with pause_lock:
            if pause_state["started"] is None:
                pause_state["started"] = time.monotonic()
                handle = timeout_handle.get("value")
                if handle is not None:
                    try:
                        pause_state["remaining"] = max(
                            0.0, handle.when() - asyncio.get_running_loop().time(),
                        )
                        handle.reschedule(None)
                    except RuntimeError:
                        # The overall budget already finished (report phase);
                        # parking is still valid, there is just no clock to stop.
                        pause_state["remaining"] = None
                await update(status="paused")
        await gate.wait()
        async with pause_lock:
            if pause_state["started"] is not None:
                pause_state["started"] = None
                handle = timeout_handle.get("value")
                remaining = pause_state["remaining"]
                if handle is not None and remaining is not None:
                    try:
                        handle.reschedule(asyncio.get_running_loop().time() + remaining)
                    except RuntimeError:
                        pass
                pause_state["remaining"] = None
                await update(status="running")

    try:
        async def on_progress(done, total):
            await wait_if_paused()
            await update(progress=round(.05 + .9 * done / total, 4))

        previous = await experiment_store.get(owner_id=owner_id, experiment_id=experiment_id) or {}
        checkpoint_args = {}
        if previous.get('checkpoint_enabled'):
            checkpoint_args = {'checkpoint_path': files_for(owner_id, experiment_id).progress,
                               'resume_checkpoint': resume_checkpoint}
        runner = EvaluationRunner(experiment_config, owner_id=owner_id, scope=scope,
            on_progress=on_progress, **checkpoint_args)

        # Start where the per-case formula starts, so the bar never steps back
        # when the first test case finishes.
        await update(progress=0.05)

        # 运行评测
        async with asyncio.timeout(experiment_config.experiment_timeout_seconds) as deadline:
            timeout_handle["value"] = deadline
            report_data = await runner.run()

        await update(progress=0.96)

        # 生成报告前也响应暂停：报告阶段很短，但用户可能正好在这里点暂停。
        await wait_if_paused()

        # 生成报告
        output_path = previous.get('report_path') if resume_checkpoint else None
        if output_path:
            candidate = Path(output_path).resolve()
            if candidate.parent != Path('evaluation_reports').resolve() or candidate.suffix != '.html':
                output_path = None
        report_path = (await runner.generate_html_report(output_path) if output_path
                       else await runner.generate_html_report())

        configs = (report_data or {}).get('configs', [])
        await update(status="completed", progress=1.0, report_path=report_path,
            success_count=sum(item['summary']['success'] for item in configs),
            failure_count=sum(item['summary']['failure'] for item in configs))

    except BaseException as exc:
        logger.error("评测实验 %s 结束异常（%s）", experiment_id, type(exc).__name__)
        await update(
            status="failed",
            error=(str(exc) if isinstance(exc, (InsufficientCredits, ValueError)) else
                   "后端重启或实验被取消，请重新启动实验" if isinstance(exc, asyncio.CancelledError) else
                   f"实验超过总耗时上限（{experiment_config.experiment_timeout_seconds} 秒）" if isinstance(exc, TimeoutError) else
                   "评测失败或已达到调用上限，请检查后端日志"),
        )
        if not isinstance(exc, (Exception, BudgetExceeded, InsufficientCredits)):
            raise
    finally:
        # A finished experiment can never be resumed: drop the gate so a late
        # pause/resume request gets a clear 409 instead of a silent no-op.
        release_pause_gate(experiment_id)
        invocation_budget.reset(budget_token)
        credit_actor.reset(billing_token)
