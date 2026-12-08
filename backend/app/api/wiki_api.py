"""共享知识库轻量 LLM Wiki 接口：目录、词条阅读、变更日志与管理员编译/Lint。"""
from __future__ import annotations

import time
import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.limits import (
    BudgetExceeded,
    InvocationBudget,
    invocation_budget,
    operation_actor_is_admin,
)
from app.core.schemas import (
    PublicWikiCompileAllRequest,
    PublicWikiCompileAllResponse,
    PublicWikiCompileJobStatus,
    PublicWikiCompileRequest,
    PublicWikiCompileResponse,
    PublicWikiGraph,
    PublicWikiIndexResponse,
    PublicWikiLintRequest,
    PublicWikiLintResponse,
    PublicWikiLogsResponse,
    PublicWikiPageDetail,
    PublicWikiRepairRequest,
    PublicWikiRepairResponse,
    PublicWikiUpdateRequest,
)
from app.security.auth import CurrentUser, require_admin
from app.services import wiki_compile_queue
from app.services.credits import InsufficientCredits, maintenance_no_charge
from app.services.public_wiki import public_wiki_service
from app.services.wiki_maintenance import repair_catalog

router = APIRouter(prefix="/knowledge/wiki", tags=["共享知识库 Wiki"])
DatabaseSession = Annotated[AsyncSession, Depends(get_db)]


@router.get("/index", response_model=PublicWikiIndexResponse)
async def get_public_wiki_index(
    user: CurrentUser,
    session: DatabaseSession,
    query: str = Query(default="", max_length=200),
    category: str = Query(default="", max_length=80),
    page: int = Query(default=1, ge=1),
    page_size: int | None = Query(default=None, ge=1, le=200),
    sort: Literal["default", "updated", "sources", "degree"] = Query(default="default"),
    include_graph: bool = Query(default=True),
    graph_limit: int | None = Query(default=None, ge=1, le=500),
):
    """读取共享知识库 Wiki 目录，支持分页、排序、按正文检索与可选图谱裁剪。"""
    del user
    return await public_wiki_service.get_index(
        session,
        query=query,
        category=category,
        page=page,
        page_size=page_size,
        sort=sort,
        include_graph=include_graph,
        graph_limit=graph_limit,
    )


@router.get("/graph", response_model=PublicWikiGraph)
async def get_public_wiki_graph(
    user: CurrentUser,
    session: DatabaseSession,
    focus_slug: str = Query(default="", max_length=128),
    category: str = Query(default="", max_length=80),
    query: str = Query(default="", max_length=200),
    limit: int = Query(default=24, ge=4, le=500),
):
    """读取共享知识库 Wiki 可扩展关系子图：支持单节点邻域聚焦与枢纽节点视图。"""
    del user
    return await public_wiki_service.get_graph(
        session,
        focus_slug=focus_slug,
        category=category,
        query=query,
        limit=limit,
    )


@router.get("/pages/{slug}", response_model=PublicWikiPageDetail)
async def get_public_wiki_page(
    slug: str,
    user: CurrentUser,
    session: DatabaseSession,
):
    """读取单个共享知识库 Wiki 词条详情、双向链接与可预览原始来源。"""
    del user
    page = await public_wiki_service.get_page(session, slug)
    if page is None:
        raise HTTPException(404, "未找到对应的知识 Wiki 词条")
    return page


@router.get("/logs", response_model=PublicWikiLogsResponse)
async def get_public_wiki_logs(
    user: CurrentUser,
    session: DatabaseSession,
    limit: int = Query(default=40, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    action: str = Query(default="", max_length=40),
    ingestion_status: str = Query(default="", max_length=20),
    ingestion_limit: int = Query(default=40, ge=1, le=200),
    ingestion_offset: int = Query(default=0, ge=0),
):
    """读取共享知识库 Wiki 变更日志；管理员可分页与按状态筛选增量编译队列。"""
    return await public_wiki_service.get_logs(
        session,
        include_ingestions=bool(user.is_admin),
        limit=limit,
        offset=offset,
        action=action,
        ingestion_status=ingestion_status,
        ingestion_limit=ingestion_limit,
        ingestion_offset=ingestion_offset,
    )


@router.post("/compile", response_model=PublicWikiCompileResponse)
async def compile_public_wiki(
    request: PublicWikiCompileRequest,
    session: DatabaseSession,
    user=Depends(require_admin),
):
    """管理员触发增量编译：将待入库公开原始文档编译/融合到 Wiki 层。"""
    budget = InvocationBudget(time.monotonic() + settings.KNOWLEDGE_INDEX_TIMEOUT, 30)
    budget_token = invocation_budget.set(budget)
    actor_token = operation_actor_is_admin.set(True)
    try:
        with maintenance_no_charge():
            result = await public_wiki_service.compile_pending(
                session,
                limit=request.limit,
                document_ids=request.document_ids,
                force=request.force,
                actor_id=user.id,
            )
        await session.commit()
        return result
    except BudgetExceeded:
        await session.rollback()
        raise HTTPException(429, "模型调用达到单次编译预算上限，请分批增量编译") from None
    except wiki_compile_queue.WikiCompileBusy as exc:
        await session.rollback()
        raise HTTPException(409, str(exc)) from None
    except InsufficientCredits as exc:
        await session.rollback()
        raise HTTPException(402, str(exc)) from None
    finally:
        invocation_budget.reset(budget_token)
        operation_actor_is_admin.reset(actor_token)


@router.post("/compile-all", response_model=PublicWikiCompileAllResponse, status_code=202)
async def compile_all_public_wiki(
    request: PublicWikiCompileAllRequest,
    session: DatabaseSession,
    user=Depends(require_admin),
):
    """管理员启动后台全量增量编译，并行处理待编译或失败重试的公开文档。"""
    result = await public_wiki_service.start_full_compile(
        session,
        actor_id=user.id,
        include_failed=request.include_failed,
        force=request.force,
        failed_only=request.failed_only,
    )
    await session.commit()
    return result


@router.get("/compile-status", response_model=PublicWikiCompileJobStatus)
async def get_public_wiki_compile_status(session: DatabaseSession, user=Depends(require_admin)):
    return await wiki_compile_queue.status(session)


@router.post("/compile-stop", response_model=PublicWikiCompileJobStatus)
async def stop_all_public_wiki(session: DatabaseSession, user=Depends(require_admin)):
    """管理员安全暂停正在进行的后台全量编译任务。"""
    del user
    result = await wiki_compile_queue.stop(session)
    await session.commit()
    return result


@router.post("/lint", response_model=PublicWikiLintResponse)
async def lint_public_wiki(
    request: PublicWikiLintRequest,
    session: DatabaseSession,
    user=Depends(require_admin),
):
    """管理员执行共享知识库 Wiki 一致性与健康巡检（断链、孤立页、失效溯源与全库分片语义核查）。"""
    budget = InvocationBudget(time.monotonic() + 120.0, 16)
    budget_token = invocation_budget.set(budget)
    actor_token = operation_actor_is_admin.set(True)
    try:
        with maintenance_no_charge():
            report = await public_wiki_service.lint_wiki(
                session,
                use_llm=request.use_llm,
                actor_id=user.id,
            )
        await session.commit()
        return report
    except InsufficientCredits as exc:
        await session.rollback()
        raise HTTPException(402, str(exc)) from None
    finally:
        invocation_budget.reset(budget_token)
        operation_actor_is_admin.reset(actor_token)


@router.post("/repair", response_model=PublicWikiRepairResponse)
async def repair_public_wiki(
    request: PublicWikiRepairRequest,
    session: DatabaseSession,
    user=Depends(require_admin),
):
    """管理员执行保守目录修复：合并同名词条、修复或解除断链并补全段落原文证据。"""
    try:
        await wiki_compile_queue.check_idle(session)
        result = await repair_catalog(
            session,
            merges=request.merges,
            link_targets=request.link_targets,
            actor_id=user.id,
            merge_duplicates=request.merge_duplicates,
        )
        await session.commit()
        return result
    except wiki_compile_queue.WikiCompileBusy as exc:
        await session.rollback()
        raise HTTPException(409, str(exc)) from None
    except ValueError as exc:
        await session.rollback()
        raise HTTPException(409, str(exc)) from None


@router.put("/pages/{slug}", response_model=PublicWikiPageDetail)
async def update_public_wiki_page(
    slug: str,
    request: PublicWikiUpdateRequest,
    session: DatabaseSession,
    user=Depends(require_admin),
):
    """管理员手工修订 Wiki 词条并记录到只追加日志。"""
    try:
        updated = await public_wiki_service.update_page(
            session,
            slug,
            title=request.title,
            category=request.category,
            summary=request.summary,
            content_md=request.content_md,
            contradictions=request.contradictions,
            actor_id=user.id,
            expected_version=request.expected_version,
        )
    except wiki_compile_queue.WikiCompileConflict as exc:
        raise HTTPException(409, str(exc)) from None
    if updated is None:
        raise HTTPException(404, "未找到对应的知识 Wiki 词条")
    await session.commit()
    return updated


def normalize_wiki_doc_id(doc_id: uuid.UUID) -> str:
    return str(doc_id)
