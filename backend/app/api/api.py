"""
智能求职系统 API (支持持久化状态、人机协同中断、流式恢复与历史任务回溯)。
"""

from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import quote

import anyio
from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    UploadFile,
)
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import bindparam, delete, desc, func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.workflow import (
    resume_match,
    resume_match_stream,
    run_interview,
    run_learning_plan,
    run_match,
    run_match_stream,
)
from app.core.config import settings
from app.core.database import AsyncSessionLocal, get_db
from app.core.logging_setup import log_event
from app.core.matching_policy import can_continue_unverified
from app.core.models import (
    AgentRun,
    AnalysisResult,
    Document,
    DocumentParse,
    DocumentSearchIndex,
    ToolAttempt,
    ToolSession,
    UserKnowledgePreference,
)
from app.core.schemas import (
    DocumentDetailResponse,
    DocumentResponse,
    DocumentStatusResponse,
    DocumentTextResponse,
    InterviewRequest,
    JobDescriptionCreate,
    LearningRequest,
    MatchRequest,
    PublishDocumentRequest,
    RenameDocumentRequest,
    RunResponse,
    SearchRequest,
    SearchResult,
    UploadDocumentResponse,
)
from app.security.auth import CurrentUser, owned_record, require_admin
from app.services.bailian import ModelServiceError, OcrServiceError, bailian_service
from app.services.bm25_service import bm25_service
from app.services.document_access import public_document_clause, readable_document
from app.services.document_service import DocumentConflict, DocumentNotFound, document_service
from app.services.hybrid_search import hybrid_search_service
from app.services.ima_service import ImaUnavailable, ima_service
from app.services.knowledge_index import KnowledgeIndexUnavailable, knowledge_index_service
from app.services.knowledge_policy import knowledge_provider_for
from app.services.knowledge_service import knowledge_service
from app.services.milvus_service import milvus_service
from app.services.minio_service import minio_service
from app.services.run_labels import run_display_titles
from app.services.sandbox_client import SandboxUnavailable
from app.services.web_fetch import FetchBlocked

router = APIRouter()
DatabaseSession = Annotated[
    AsyncSession,
    Depends(get_db, scope="request"),
]
logger = logging.getLogger(__name__)


async def has_ready_document(
        *,
        session: AsyncSession,
        owner_id: uuid.UUID,
) -> bool:
    """判断用户是否存在已就绪文档。

    仅用于避免无意义的向量检索与模型调用；真正的数据隔离由
    Milvus / BM25 的 owner_id 过滤和返回前的归属复核完成，不拉取全量 document_id。
    """

    document_id = (await session.execute(
        select(Document.id).where(
            Document.owner_id == owner_id,
            Document.status == "ready",
        ).limit(1)
    )).scalar_one_or_none()

    return document_id is not None


async def owned_search_results(session, owner_id, results, document_type=None):
    """仅复核已召回的少量文档，防止过期/错误索引返回越权内容。

    召回前仍使用 owner_id 索引过滤；此处不加载用户的全量文档 ID。
    """
    candidates = set()
    for item in results:
        try:
            identifier = uuid.UUID(str(item.get("document_id", "")))
        except (ValueError, TypeError, AttributeError):
            continue
        candidates.add(identifier)
    if not candidates:
        return []
    query = select(Document.id).where(
        Document.id.in_(candidates), Document.owner_id == owner_id,
        Document.status == "ready",
    )
    if document_type is not None:
        query = query.where(Document.document_type == document_type)
    allowed = {str(identifier) for identifier in (await session.execute(query)).scalars()}
    return [SearchResult.model_validate(item) for item in results
            if str(item.get("document_id")) in allowed]


# ----------------------------------------------------------------------
# 接口请求模型
# ----------------------------------------------------------------------


class MatchResumeRequest(BaseModel):
    """恢复/人工干预岗位匹配任务的请求体。"""

    model_config = ConfigDict(extra="forbid")
    thread_id: uuid.UUID = Field(..., description="工作流线程 ID (通常对应任务的 run_id)")
    run_id: uuid.UUID | None = Field(None, description="任务记录 ID (可选，不填默认取 thread_id)")
    human_feedback: str | None = Field(
        None,
        max_length=2000,
        description="修改意见；为空表示人工接受当前报告，不代表 AI 已校验通过",
    )


async def persist_match_outcome(session: AsyncSession, run: AgentRun, outcome: dict) -> None:
    """Persist both automatic completion and repeated human-review pauses consistently."""
    status = outcome["status"]
    report = outcome.get("current_report")
    if not report:
        raise RuntimeError("工作流没有返回匹配报告")
    if status not in ("paused", "completed"):
        raise RuntimeError("工作流返回了无效的终态")
    unverified = (
        outcome.get("verification_nonblocking")
        and (report.get("verification") or {}).get("nonblocking")
        and can_continue_unverified(report)
    )
    if status == "completed" and not (outcome.get("is_valid") or outcome.get("manual_accepted") or unverified):
        raise RuntimeError("报告既未通过自动校验，也未经人工确认")
    run.status = status
    run.error_message = None
    run.result_data = outcome if status == "paused" else report
    run.input_data = {
        **(run.input_data or {}),
        "review_status": "needs_review" if status == "paused" else (
            "manual_accepted" if outcome.get("manual_accepted") else "unverified" if unverified else "auto_passed"
        ),
    }
    if status == "completed":
        session.add(AnalysisResult(
            run_id=run.id, resume_analysis=report.get("resume_analysis", {}),
            job_analysis=report.get("job_analysis", {}), match_report=report,
        ))
    await session.commit()
    # onupdate 的数据库时间戳会在 flush 后过期，显式刷新以免响应序列化触发异步懒加载。
    await session.refresh(run)


def match_sse_outcome(chunk: str) -> dict | None:
    if not chunk.startswith(("event: complete\n", "event: interrupt\n")):
        return None
    payload = json.loads(next(line[5:].strip() for line in chunk.splitlines() if line.startswith("data:")))
    return {
        **payload,
        "status": "paused" if chunk.startswith("event: interrupt") else "completed",
        "current_report": payload.get("current_report") or payload.get("report"),
    }


# ----------------------------------------------------------------------
# 文档管理
# ----------------------------------------------------------------------


@router.post("/documents/job-description", response_model=UploadDocumentResponse, tags=["文档"])
async def create_job_description(request: JobDescriptionCreate, user: CurrentUser,
                                 session: DatabaseSession, response: Response):
    """Save pasted job requirements as a private document, using the same durable queue as file uploads."""
    try:
        document, deduplicated = await document_service.create_job_description(
            session=session, owner_id=user.id, company_name=request.company_name,
            job_title=request.job_title, content=request.content)
        if document.status == "processing" and settings.DOCUMENT_QUEUE_ENABLED:
            response.status_code = 202
        return UploadDocumentResponse(document=DocumentResponse.model_validate(document), deduplicated=deduplicated)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    except (SandboxUnavailable, OcrServiceError) as exc:
        raise HTTPException(503, str(exc)) from None
    except Exception as exc:
        logger.error("岗位文本保存失败（%s）", type(exc).__name__)
        raise HTTPException(503, "岗位描述暂时无法保存，请保留正文后重试") from None


@router.put("/documents/{document_id}/content", response_model=UploadDocumentResponse, tags=["文档"])
async def revise_job_description(document_id: uuid.UUID, request: JobDescriptionCreate,
                                 user: CurrentUser, session: DatabaseSession, response: Response):
    """编辑已上传的岗位描述：另存为新版本，原文档与其历史匹配记录保持不变。"""
    try:
        document, deduplicated = await document_service.revise_job_description(
            session=session, owner_id=user.id, document_id=document_id,
            company_name=request.company_name, job_title=request.job_title, content=request.content)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    except (SandboxUnavailable, OcrServiceError) as exc:
        raise HTTPException(503, str(exc)) from None
    except Exception as exc:
        logger.error("岗位描述编辑失败（%s）", type(exc).__name__)
        raise HTTPException(503, "岗位描述暂时无法保存，请保留正文后重试") from None
    if document.status == "processing" and settings.DOCUMENT_QUEUE_ENABLED:
        response.status_code = 202
    return UploadDocumentResponse(document=DocumentResponse.model_validate(document), deduplicated=deduplicated)


@router.post('/documents/batch-upload', status_code=202, tags=['文档'])
async def batch_upload_documents(session: DatabaseSession,
        files: Annotated[list[UploadFile], File(...)],
        publish_when_ready: Annotated[bool, Form()] = True,
        user=Depends(require_admin)):
    from app.services.document_batch import validate_batch
    from app.services.document_publication import publish_if_requested
    if not settings.DOCUMENT_QUEUE_ENABLED or settings.KNOWLEDGE_PROVIDER != 'milvus':
        raise HTTPException(409, '批量上传需要启用文档队列和 Milvus')
    try:
        total_bytes = await validate_batch(files)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    items = []
    owner_id = user.id
    for file in files:
        document = None
        try:
            document, reused = await document_service.upload_document(
                session=session, owner_id=owner_id, file=file, document_type='knowledge')
            # Upload commits before workers run. Reload under lock to handle a
            # worker finishing before the publication intent is persisted.
            document = await session.scalar(select(Document).where(
                Document.id == document.id, Document.owner_id == owner_id,
            ).with_for_update().execution_options(populate_existing=True))
            if publish_when_ready and document.visibility != 'public':
                document.publication_requested, document.published_by = True, owner_id
            await knowledge_index_service.enqueue_owner(session, owner_id,
                document_id=document.id, retry_failed=True)
            await publish_if_requested(session, document, knowledge_index_service.signature())
            await session.commit()
            items.append({'filename': file.filename, 'document': DocumentResponse.model_validate(document),
                          'deduplicated': reused, 'error': None})
        except Exception as exc:
            await session.rollback()
            logger.warning('批量上传单项失败：%s', type(exc).__name__)
            items.append({'filename': file.filename, 'document': None, 'deduplicated': False,
                          'error': str(exc) if isinstance(exc, ValueError) else '文件接收失败，请重新提交本批以重试'})
    accepted = sum(item['document'] is not None for item in items)
    return {'total': len(files), 'total_bytes': total_bytes, 'accepted': accepted,
            'failed': len(files) - accepted, 'items': items}


@router.post(
    "/documents/upload",
    response_model=UploadDocumentResponse,
    tags=["文档"],
)
async def upload_document(
        user: CurrentUser,
        session: DatabaseSession,
        file: Annotated[UploadFile, File(...)],
        document_type: Annotated[
            str,
            Form(max_length=50),
        ] = "knowledge",
        original_filename: Annotated[str | None, Form(max_length=200)] = None,
        response: Response = None,
) -> UploadDocumentResponse:
    """上传并解析简历、JD 或知识文档；仅 Milvus 模式生成向量。

    按内容哈希（SHA-256）判重：同一份内容重复上传会直接复用既有记录，
    不重复解析或向量化，响应中 deduplicated 为 True。
    """

    try:
        document, deduplicated = await document_service.upload_document(
            owner_id=user.id,
            session=session,
            file=file,
            document_type=document_type,
            original_filename=original_filename,
        )

        if deduplicated:
            log_event(
                logger,
                logging.INFO,
                "上传命中已有文档（内容哈希相同），已跳过重复入库",
                document_id=str(document.id),
                document_type=document_type,
            )

        if response is not None and settings.DOCUMENT_QUEUE_ENABLED and document.status == "processing":
            response.status_code = 202
        return UploadDocumentResponse(
            document=DocumentResponse.model_validate(document),
            deduplicated=deduplicated,
        )

    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=str(exc),
        ) from exc
    except SandboxUnavailable as exc:
        # 前置条件没满足（沙箱未启动），属于服务不可用而非文档本身有问题。
        # 503 + 明确指引，比笼统的 500 更容易让人立刻行动。
        log_event(
            logger,
            logging.ERROR,
            f"文档上传被拒：{exc}",
            error=type(exc).__name__,
        )
        raise HTTPException(
            status_code=503,
            detail=str(exc),
        ) from exc
    except OcrServiceError as exc:
        log_event(logger, logging.ERROR, str(exc), error=type(exc).__name__, document_type=document_type)
        raise HTTPException(status_code=503, detail=str(exc)) from None
    except Exception as exc:
        # 诊断日志在此：前端只显示通用文案，没有日志就完全无法定位。
        log_event(
            logger,
            logging.ERROR,
            f"文档上传处理失败：{type(exc).__name__}: {exc}",
            error=type(exc).__name__,
            document_type=document_type,
        )
        logger.debug("文档上传异常堆栈", exc_info=True)
        raise HTTPException(
            status_code=500,
            detail="文档处理失败，请稍后重试",
        ) from exc


async def document_page(session, scope, *, page, page_size, query, document_type, public=False):
    conditions = [scope]
    if query:
        conditions.append(Document.filename.ilike('%' + query.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%', escape='\\'))
    if document_type != 'all':
        conditions.append(Document.document_type == document_type)
    total = await session.scalar(select(func.count()).select_from(Document).where(*conditions))
    pages = max(1, (total + page_size - 1) // page_size)
    page = min(page, pages)
    ordering = Document.published_at if public else Document.created_at
    documents = (await session.scalars(select(Document).where(*conditions)
        .order_by(ordering.desc(), Document.id.desc()).offset((page - 1) * page_size).limit(page_size))).all()
    return {'items': [DocumentResponse.model_validate(d) for d in documents],
            'total': total, 'page': page, 'page_size': page_size, 'pages': pages}


@router.get('/documents/page', tags=['文档'])
async def own_documents_page(user: CurrentUser, session: DatabaseSession,
        page: int = Query(1, ge=1), page_size: int = Query(12, ge=1, le=48),
        query: str = Query('', max_length=200),
        document_type: Literal['all', 'resume', 'job_description', 'knowledge'] = 'all'):
    return await document_page(session, Document.owner_id == user.id, page=page,
        page_size=page_size, query=query.strip(), document_type=document_type)


@router.get('/knowledge/public-documents/page', tags=['知识库'])
async def public_documents_page(user: CurrentUser, session: DatabaseSession,
        page: int = Query(1, ge=1), page_size: int = Query(12, ge=1, le=48),
        query: str = Query('', max_length=200)):
    return await document_page(session, public_document_clause(), page=page,
        page_size=page_size, query=query.strip(), document_type='knowledge', public=True)


@router.get(
    "/documents",
    response_model=list[DocumentResponse],
    tags=["文档"],
)
async def list_documents(
        user: CurrentUser,
        session: DatabaseSession,
) -> list[DocumentResponse]:
    """查询已上传文档。"""

    documents = await document_service.list_documents(session=session, owner_id=user.id)

    return [
        DocumentResponse.model_validate(document)
        for document in documents
    ]


@router.get("/documents/status", response_model=list[DocumentStatusResponse], tags=["文档"])
async def document_statuses(user: CurrentUser, session: DatabaseSession,
                            document_ids: Annotated[list[uuid.UUID], Query(min_length=1, max_length=100)]):
    """批量查询当前账号文件的处理状态，省去轮询时重复传输文件元数据。"""
    rows = (await session.execute(select(
        Document.id, Document.status, Document.processing_stage, Document.processing_attempts,
        Document.chunk_count, Document.error_message, Document.visibility, Document.publication_requested,
    ).where(Document.owner_id == user.id, Document.id.in_(document_ids)))).mappings().all()
    return [DocumentStatusResponse.model_validate(row) for row in rows]


@router.get(
    "/documents/{document_id}/text",
    response_model=DocumentTextResponse,
    tags=["文档"],
)
async def preview_document_text(
        user: CurrentUser,
        document_id: uuid.UUID,
        session: DatabaseSession,
) -> DocumentTextResponse:
    """Read saved parse text only; never trigger parsing, OCR or model calls."""
    document = await readable_document(session, document_id, user.id)
    if document.status != "ready":
        raise HTTPException(409, "该文档尚未就绪，暂不能预览解析文本")
    parsed = await session.get(DocumentParse, document_id)
    if parsed is None:
        raise HTTPException(409, "该历史文档未保存解析文本，请重新上传后预览")
    limit = settings.MAX_PARSED_DOCUMENT_CHARS
    return DocumentTextResponse(
        id=document.id, filename=document.filename,
        content=parsed.text[:limit], truncated=len(parsed.text) > limit,
    )


@router.get("/documents/{document_id}/download", tags=["文档"])
async def download_original_document(user: CurrentUser, document_id: uuid.UUID, session: DatabaseSession):
    """Proxy the owned original file; never expose object keys or storage credentials."""
    document = await readable_document(session, document_id, user.id)
    try:
        data = await minio_service.download(document.minio_object_key)
    except Exception as exc:
        logger.warning("原文件下载失败（%s），document_id=%s", type(exc).__name__, document_id)
        raise HTTPException(503, "原文件暂时无法下载，请稍后重试") from None
    fallback = "document" + Path(document.filename).suffix.lower()
    return Response(data, media_type=mimetypes.guess_type(document.filename)[0] or "application/octet-stream",
                    headers={"Content-Disposition": f'attachment; filename="{fallback}"; filename*=UTF-8\'\'{quote(document.filename, safe="")}',
                             "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})


@router.get("/documents/{document_id}", response_model=DocumentDetailResponse, tags=["文档"])
async def document_details(user: CurrentUser, document_id: uuid.UUID, session: DatabaseSession):
    document = await readable_document(session, document_id, user.id)
    try:
        metadata = await minio_service.metadata(document.minio_object_key)
    except Exception as exc:
        logger.warning("原文件信息读取失败（%s），document_id=%s", type(exc).__name__, document_id)
        raise HTTPException(503, "原文件信息暂时无法读取，请稍后重试") from None
    parsed = await session.get(DocumentParse, document_id)
    return DocumentDetailResponse(**DocumentResponse.model_validate(document).model_dump(), **metadata,
                                  preview_available=document.status == "ready" and parsed is not None)


@router.patch("/documents/{document_id}", response_model=DocumentResponse, tags=["文档"])
@router.post("/documents/{document_id}/rename", response_model=DocumentResponse, tags=["文档"])
async def rename_document(user: CurrentUser, document_id: uuid.UUID,
                          request: RenameDocumentRequest, session: DatabaseSession):
    try:
        return await document_service.rename_document(session=session, owner_id=user.id,
                                                       document_id=document_id, filename=request.filename)
    except DocumentNotFound as exc:
        raise HTTPException(404, str(exc)) from None
    except DocumentConflict as exc:
        raise HTTPException(409, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@router.post("/documents/{document_id}/retry", response_model=DocumentResponse, tags=["文档"])
async def retry_document(user: CurrentUser, document_id: uuid.UUID, session: DatabaseSession):
    """Retry a failed original in its existing sandbox/row, under the upload budget."""
    try:
        return await document_service.retry_document(session=session, owner_id=user.id, document_id=document_id)
    except DocumentNotFound as exc:
        raise HTTPException(404, str(exc)) from None
    except DocumentConflict as exc:
        raise HTTPException(409, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    except (SandboxUnavailable, OcrServiceError) as exc:
        raise HTTPException(503, str(exc)) from None
    except Exception as exc:
        logger.warning("文件重试处理失败（%s），document_id=%s", type(exc).__name__, document_id)
        raise HTTPException(503, "文件重新处理失败，请稍后重试；原文件仍保留") from None


@router.delete(
    "/documents/{document_id}",
    tags=["文档"],
)
async def delete_document(
        user: CurrentUser,
        document_id: uuid.UUID,
        session: DatabaseSession,
        response: Response,
) -> dict[str, str]:
    """立即从资料库移除，持久化原文件和索引的后台清理请求。"""

    try:
        cleanup = await document_service.delete_document(
            owner_id=user.id,
            session=session,
            document_id=document_id,
        )

        response.status_code = 200 if cleanup == "completed" else 202
        return {"message": "文档删除成功" if cleanup == "completed" else "文件已移除，后台正在清理原文件和索引",
                "cleanup_status": cleanup}

    except DocumentConflict as exc:
        raise HTTPException(409, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(
            status_code=404,
            detail=str(exc),
        ) from exc


# ----------------------------------------------------------------------
# 知识库检索
# ----------------------------------------------------------------------


class KnowledgeProviderChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: Literal["ima", "milvus"]


@router.put("/knowledge/provider", tags=["知识库"])
async def choose_knowledge_provider(request: KnowledgeProviderChoice, user: CurrentUser, session: DatabaseSession):
    if settings.KNOWLEDGE_PROVIDER != "credits":
        raise HTTPException(409, "当前部署由管理员统一配置检索方式")
    statement = insert(UserKnowledgePreference).values(user_id=user.id, provider=request.provider)
    await session.execute(statement.on_conflict_do_update(
        index_elements=[UserKnowledgePreference.user_id], set_={"provider": request.provider},
    ))
    queued = 0
    if request.provider == "milvus":
        queued = await knowledge_index_service.enqueue_owner(session, user.id, retry_failed=True)
    await session.commit()
    return {"knowledge_provider": request.provider, "queued": queued}


@router.get('/tools/sessions/{identifier}', tags=['工具审计'])
async def tool_session_details(identifier: uuid.UUID, session: DatabaseSession, user: CurrentUser):
    from app.services.tool_gateway import ToolGateway
    row = await session.scalar(select(ToolSession).where(ToolSession.id==identifier, ToolSession.owner_id==user.id))
    if row is None:
        raise HTTPException(404, '工具执行记录不存在或不可访问')
    gateway = ToolGateway(user.id, scope_id=row.scope_id, scope_type=row.scope_type, web_allowed=row.web_authorized)
    gateway.plan = row.plan or {}
    gateway.capacity = {'attempts':row.attempts, 'web_attempts':row.web_attempts,
                        'max_attempts':row.max_attempts, 'max_web_attempts':row.max_web_attempts}
    gateway.halted = bool(row.blocked_code)
    calls = (await session.scalars(select(ToolAttempt).where(ToolAttempt.session_id==row.id)
        .order_by(ToolAttempt.created_at.desc(),ToolAttempt.id.desc()).limit(100))).all()
    return {'id':str(row.id), 'scope_type':row.scope_type, 'scope_id':str(row.scope_id),
        'budget':gateway.capacity, 'blocked_code':row.blocked_code, 'plan':gateway.public_plan(),
        'calls':[{'id':str(c.id), 'tool':c.tool, 'provider':c.provider, 'status':c.status,
            'error_code':c.error_code, 'args_sha256':c.args_hash, 'duration_ms':c.duration_ms,
            'result_count':c.result_count, 'created_at':c.created_at} for c in reversed(calls)]}


@router.get('/knowledge/public-documents', response_model=list[DocumentResponse], tags=['知识库'])
async def public_knowledge_documents(user: CurrentUser, session: DatabaseSession):
    """Read-only catalog. No private admin files or private resume/JD can enter it."""
    rows = (await session.scalars(select(Document).where(public_document_clause())
                                 .order_by(Document.published_at.desc(), Document.id))).all()
    return [DocumentResponse.model_validate(row) for row in rows]


@router.post('/documents/{document_id}/publication', response_model=DocumentResponse, tags=['知识库'])
async def publish_knowledge_document(document_id: uuid.UUID, request: PublishDocumentRequest,
                                     session: DatabaseSession, user=Depends(require_admin)):
    document = await session.scalar(select(Document).where(
        Document.id == document_id, Document.owner_id == user.id,
    ).with_for_update())
    if document is None:
        raise HTTPException(404, '文件不存在或不可管理')
    if document.document_type != 'knowledge':
        raise HTTPException(400, '只有知识资料可以发布，简历和岗位描述始终保持私有')
    if request.published:
        index = await session.get(DocumentSearchIndex, document_id)
        if document.status != 'ready' or index is None or index.status != 'ready' or index.signature != knowledge_index_service.signature():
            raise HTTPException(409, '请等待混合检索索引准备完成后再发布')
        if document.visibility != 'public':
            document.visibility, document.published_at, document.published_by = 'public', datetime.now(UTC), user.id
    else:
        document.visibility, document.published_at = 'private', None
    document.publication_requested = False
    await session.commit()
    log_event(logger, logging.INFO, '知识资料发布状态已更新', document_id=str(document.id),
              actor_id=str(user.id), visibility=document.visibility)
    return DocumentResponse.model_validate(document)


@router.get("/knowledge/status", tags=["知识库"])
async def knowledge_status(user: CurrentUser, session: DatabaseSession):
    if knowledge_provider_for(user) != "ima":
        result = {"provider": "milvus", "name": "本地知识库",
                  'embedding_provider': settings.EMBEDDING_PROVIDER,
                  'embedding_model': (settings.OLLAMA_EMBEDDING_MODEL if settings.EMBEDDING_PROVIDER == 'ollama'
                                      else settings.BAILIAN_EMBEDDING_MODEL),
                  'reranker_provider': settings.RERANKER_PROVIDER}
        if settings.KNOWLEDGE_PROVIDER in ("subscription", "credits") or settings.DOCUMENT_QUEUE_ENABLED:
            result["index"] = await knowledge_index_service.status(session, user.id)
        return result
    try:
        return {"provider": "ima", **await ima_service.library_info()}
    except ImaUnavailable as exc:
        raise HTTPException(503, str(exc)) from None


@router.get("/knowledge/items", tags=["知识库"])
async def knowledge_items(user: CurrentUser, cursor: str = Query(default="", max_length=2000)):
    if knowledge_provider_for(user) != "ima":
        raise HTTPException(409, "当前使用本地知识库")
    try:
        return await ima_service.list_items(cursor=cursor)
    except ImaUnavailable as exc:
        raise HTTPException(503, str(exc)) from None


class KnowledgeSourceRequest(BaseModel):
    document_id: str = Field(min_length=5, max_length=500, pattern=r"^ima:")
    query: str = Field(min_length=1, max_length=2000)


@router.post("/knowledge/source", tags=["知识库"])
async def knowledge_source(user: CurrentUser, request: KnowledgeSourceRequest):
    if knowledge_provider_for(user) != "ima":
        raise HTTPException(409, "当前使用本地知识库")
    try:
        return await ima_service.source_preview(
            document_id=request.document_id, query=request.query, owner_id=str(user.id),
        )
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from None
    except (TimeoutError, ImaUnavailable, FetchBlocked, SandboxUnavailable):
        raise HTTPException(503, "来源原文暂时不可读取，请稍后重试或在 ima 客户端按标题查看") from None


@router.post("/knowledge/index/retry", tags=["知识库"])
async def retry_knowledge_index(user: CurrentUser, session: DatabaseSession):
    if ((settings.KNOWLEDGE_PROVIDER not in ("subscription", "credits") and not settings.DOCUMENT_QUEUE_ENABLED)
            or knowledge_provider_for(user) != "milvus"):
        raise HTTPException(403, "请先在知识库页面选择混合检索")
    count = await knowledge_index_service.enqueue_owner(session, user.id, retry_failed=True)
    await session.commit()
    return {"queued": count, "message": "文件检索准备任务已提交"}


async def search_with_provider(session, user, request, strategy="hybrid"):
    try:
        results = await knowledge_service.search(
            session=session, owner_id=user.id, query=request.query,
            document_type=request.document_type, top_k=request.top_k, strategy=strategy,
        )
        # Provider validates remote scope and queries local documents by owner before returning text.
        return [SearchResult.model_validate(item) for item in results]
    except (ImaUnavailable, KnowledgeIndexUnavailable) as exc:
        raise HTTPException(503, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@router.post(
    "/search",
    response_model=list[SearchResult],
    tags=["知识库"],
)
async def search_knowledge(
        session: DatabaseSession,
        user: CurrentUser,
        request: SearchRequest,
) -> list[SearchResult]:
    """使用配置的 Embedding 模型和 Milvus 检索知识库。"""

    if settings.KNOWLEDGE_PROVIDER == "milvus":
        return await search_with_provider(session, user, request, strategy="dense")
    if settings.KNOWLEDGE_PROVIDER in ("subscription", "credits"):
        if knowledge_provider_for(user) != "milvus":
            raise HTTPException(403, "请先切换为混合检索")
        return await search_with_provider(session, user, request, strategy="dense")
    if settings.KNOWLEDGE_PROVIDER == "ima":
        raise HTTPException(409, "ima 模式不提供本地向量检索，请使用知识库检索")
    owner_id = str(user.id)

    if not await has_ready_document(session=session, owner_id=user.id):
        return []
    try:
        query_vector = await bailian_service.embed_query(request.query)

        results = await milvus_service.search(
            query_vector=query_vector,
            owner_id=owner_id,
            document_type=request.document_type,
            top_k=request.top_k,
        )

        return await owned_search_results(session, user.id, results, request.document_type)

    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=str(exc),
        ) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail="操作失败，请稍后重试",
        ) from exc


@router.post(
    "/search/bm25",
    response_model=list[SearchResult],
    tags=["知识库"],
)
async def search_knowledge_with_bm25(
        session: DatabaseSession,
        user: CurrentUser,
        request: SearchRequest,
) -> list[SearchResult]:
    """使用 BM25 进行关键词检索。"""

    if settings.KNOWLEDGE_PROVIDER == "milvus":
        return await search_with_provider(session, user, request, strategy="bm25")
    if settings.KNOWLEDGE_PROVIDER in ("subscription", "credits"):
        if knowledge_provider_for(user) != "milvus":
            raise HTTPException(403, "请先切换为混合检索")
        return await search_with_provider(session, user, request, strategy="bm25")
    if settings.KNOWLEDGE_PROVIDER == "ima":
        raise HTTPException(409, "ima 模式不提供本地 BM25 检索，请使用知识库检索")
    owner_id = str(user.id)

    if not await has_ready_document(session=session, owner_id=user.id):
        return []
    try:
        results = await bm25_service.search(
            query=request.query,
            owner_id=owner_id,
            document_type=request.document_type,
            top_k=request.top_k,
        )

        return await owned_search_results(session, user.id, results, request.document_type)

    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=str(exc),
        ) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail="操作失败，请稍后重试",
        ) from exc


@router.post(
    "/search/hybrid",
    response_model=list[SearchResult],
    tags=["知识库"],
)
async def search_knowledge_hybrid(
        session: DatabaseSession,
        user: CurrentUser,
        request: SearchRequest,
) -> list[SearchResult]:
    """按提供方执行本地混合检索，或 ima 与本地文件检索。"""

    if settings.KNOWLEDGE_PROVIDER in ("milvus", "ima", "subscription", "credits"):
        return await search_with_provider(session, user, request)
    owner_id = str(user.id)

    if not await has_ready_document(session=session, owner_id=user.id):
        return []
    try:
        results = await hybrid_search_service.search(
            query=request.query,
            owner_id=owner_id,
            document_type=request.document_type,
            top_k=request.top_k,
        )

        return await owned_search_results(session, user.id, results, request.document_type)

    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=str(exc),
        ) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail="操作失败，请稍后重试",
        ) from exc


# ----------------------------------------------------------------------
# 岗位匹配与人机协同干预
# ----------------------------------------------------------------------


@router.post(
    "/match",
    response_model=RunResponse,
    tags=["求职分析"],
)
async def match_resume(
        user: CurrentUser,
        request: MatchRequest,
        session: DatabaseSession,
) -> RunResponse:
    """自动分析并校验；仅未通过校验时暂停人工审核。"""

    resume_text = await get_document_text(
        owner_id=user.id,
        session=session,
        document_id=request.resume_document_id,
    )

    if request.jd_text:
        jd_text = request.jd_text
    else:
        jd_text = await get_document_text(
            owner_id=user.id,
            session=session,
            document_id=request.jd_document_id,
        )

    run = await create_run(
        owner_id=user.id,
        session=session,
        task_type="match",
        input_data={
            "resume_document_id": str(request.resume_document_id),
            "jd_document_id": (
                str(request.jd_document_id)
                if request.jd_document_id
                else None
            ),
            "jd_input_type": "text" if request.jd_text else "document",
            "research_approved": request.research_approved,
        },
    )

    created_run_id = run.id
    try:
        match_result = await run_match(
            resume_text=resume_text,
            jd_text=jd_text,
            owner_id=str(user.id),
            thread_id=str(run.id),
            research_approved=request.research_approved,
        )

        await persist_match_outcome(session, run, match_result)

        return to_run_response(run)

    except BaseException as exc:
        await mark_run_failed(
            session=session,
            run_id=created_run_id,
            error=exc,
        )

        if not isinstance(exc, Exception):
            raise
        raise HTTPException(
            status_code=500,
            detail="操作失败，请稍后重试",
        ) from exc


@router.post(
    "/match/resume",
    response_model=RunResponse,
    tags=["求职分析"],
    summary="人工确认或修正后唤醒匹配工作流",
)
async def resume_match_endpoint(
        user: CurrentUser,
        request: MatchResumeRequest,
        session: DatabaseSession,
) -> RunResponse:
    """接收人工干预反馈，唤醒被挂起的工作流完成最终的事实校验与报告产出。"""

    target_run_id = request.run_id or request.thread_id
    run = await owned_record(session, AgentRun, target_run_id, user.id)

    if str(request.thread_id) != str(run.id):
        raise HTTPException(400, "thread_id 必须与任务 ID 一致")
    changed = (await session.execute(update(AgentRun).where(
        AgentRun.id == run.id, AgentRun.owner_id == user.id,
        AgentRun.task_type == 'match', AgentRun.status == 'paused',
    ).values(status='running').returning(AgentRun.id))).scalar_one_or_none()
    if changed is None:
        raise HTTPException(409, '只有暂停的匹配任务可以恢复')
    await session.commit()

    created_run_id = run.id
    try:
        outcome = await resume_match(
            thread_id=str(run.id),
            owner_id=str(user.id),
            human_feedback=request.human_feedback,
        )
        await persist_match_outcome(session, run, outcome)

        return to_run_response(run)

    except BaseException as exc:
        await mark_run_failed(
            session=session,
            run_id=created_run_id,
            error=exc,
        )
        if not isinstance(exc, Exception):
            raise
        raise HTTPException(
            status_code=500,
            detail="操作失败，请稍后重试",
        ) from exc


@router.post(
    "/match/stream",
    tags=["求职分析"],
    summary="SSE 实时流式岗位匹配接口 (支持中断)",
)
async def match_resume_stream(
        user: CurrentUser,
        request: MatchRequest,
        session: DatabaseSession,
):
    """
    分析简历与岗位描述，通过 SSE 实时流式推送 Agent 节点进展。
    运行至中断点时推送 interrupt 事件并挂起。
    """

    resume_text = await get_document_text(
        owner_id=user.id,
        session=session,
        document_id=request.resume_document_id,
    )

    if request.jd_text:
        jd_text = request.jd_text
    else:
        jd_text = await get_document_text(
            owner_id=user.id,
            session=session,
            document_id=request.jd_document_id,
        )

    run = await create_run(
        owner_id=user.id,
        session=session,
        task_type="match",
        input_data={
            "resume_document_id": str(request.resume_document_id),
            "jd_document_id": (
                str(request.jd_document_id)
                if request.jd_document_id
                else None
            ),
            "jd_input_type": "text" if request.jd_text else "document",
            "research_approved": request.research_approved,
        },
    )

    stream_run_id = run.id

    async def sse_event_generator():
        init_payload = {
            "run_id": str(run.id),
            "thread_id": str(run.id),
            "task_type": "match",
            "status": "running",
            "message": "任务已创建，启动 Multi-Agent 并发流水线...",
        }
        yield f"event: init\ndata: {json.dumps(init_payload, ensure_ascii=False)}\n\n"

        try:
            async for sse_chunk in run_match_stream(
                    resume_text=resume_text,
                    jd_text=jd_text,
                    owner_id=str(user.id),
                    thread_id=str(run.id),
                    research_approved=request.research_approved,
            ):
                outcome = match_sse_outcome(sse_chunk)
                if outcome is not None:
                    await persist_match_outcome(session, run, outcome)

                yield sse_chunk

        except Exception as exc:
            await mark_run_failed(
                session=session,
                run_id=run.id,
                error=exc,
            )
            error_payload = {"message": "岗位匹配失败，请稍后重试"}
            yield f"event: error\ndata: {json.dumps(error_payload, ensure_ascii=False)}\n\n"

        finally:
            with anyio.CancelScope(shield=True):
                async with asyncio.timeout(3):
                    await fail_unfinished_run(stream_run_id, user.id)

    return StreamingResponse(
        sse_event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post(
    "/match/stream/resume",
    tags=["求职分析"],
    summary="SSE 流式人工唤醒与干预接口",
)
async def resume_match_stream_endpoint(
        user: CurrentUser,
        request: MatchResumeRequest,
        session: DatabaseSession,
):
    """流式唤醒已暂停的工作流，实时查看事实校验员的审核进展与最终报告。"""

    target_run_id = request.run_id or request.thread_id
    run = await owned_record(session, AgentRun, target_run_id, user.id)

    if str(request.thread_id) != str(run.id):
        raise HTTPException(400, "thread_id 必须与任务 ID 一致")
    changed = (await session.execute(update(AgentRun).where(
        AgentRun.id == run.id, AgentRun.owner_id == user.id,
        AgentRun.task_type == 'match', AgentRun.status == 'paused',
    ).values(status='running').returning(AgentRun.id))).scalar_one_or_none()
    if changed is None:
        raise HTTPException(409, '只有暂停的匹配任务可以恢复')
    await session.commit()

    stream_run_id = run.id

    async def sse_event_generator():
        is_settled = False
        try:
            async for sse_chunk in resume_match_stream(
                    thread_id=str(run.id), owner_id=str(user.id),
                    human_feedback=request.human_feedback,
            ):
                outcome = match_sse_outcome(sse_chunk)
                if outcome is not None:
                    await persist_match_outcome(session, run, outcome)
                    is_settled = True
                yield sse_chunk

            if not is_settled:
                await mark_run_failed(
                    session=session, run_id=target_run_id,
                    error=Exception("恢复执行后未返回报告或人工审核状态"),
                )

        except Exception as exc:
            await mark_run_failed(
                session=session,
                run_id=target_run_id,
                error=exc,
            )
            error_payload = {"message": "工作流恢复失败，请稍后重试"}
            yield f"event: error\ndata: {json.dumps(error_payload, ensure_ascii=False)}\n\n"

        finally:
            with anyio.CancelScope(shield=True):
                async with asyncio.timeout(3):
                    await fail_unfinished_run(stream_run_id, user.id)

    return StreamingResponse(
        sse_event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# ----------------------------------------------------------------------
# 面试计划
# ----------------------------------------------------------------------


@router.post(
    "/interview",
    response_model=RunResponse,
    tags=["求职分析"],
)
async def create_interview_plan(
        user: CurrentUser,
        request: InterviewRequest,
        session: DatabaseSession,
) -> RunResponse:
    """根据岗位匹配报告生成面试问题。"""

    match_report = await get_match_report(
        owner_id=user.id,
        session=session,
        run_id=request.match_run_id,
    )

    run = await create_run(
        owner_id=user.id,
        session=session,
        task_type="interview",
        input_data=request.model_dump(mode="json"),
    )

    created_run_id = run.id
    try:
        plan = await run_interview(
            match_report=match_report,
            difficulty=request.difficulty,
            question_count=request.question_count,
            thread_id=str(run.id),
        )
        result = plan.model_dump(mode="json")

        run.status = "completed"
        run.result_data = result

        session.add(
            AnalysisResult(
                run_id=run.id,
                interview_plan=result,
            )
        )
        await session.commit()
        # updated_at 由数据库 onupdate 更新；即使 expire_on_commit=False，
        # 该字段仍会过期。显式刷新，避免响应构造触发异步隐式查询。
        await session.refresh(run)

        return to_run_response(run)

    except BaseException as exc:
        await mark_run_failed(
            session=session,
            run_id=created_run_id,
            error=exc,
        )

        if not isinstance(exc, Exception):
            raise
        if isinstance(exc, ModelServiceError) and exc.code == "request_timeout":
            raise HTTPException(504, "模型响应超时，本次生成未完成，请稍后重试") from exc
        raise HTTPException(
            status_code=500,
            detail="操作失败，请稍后重试",
        ) from exc


# ----------------------------------------------------------------------
# 学习计划
# ----------------------------------------------------------------------


@router.post(
    "/learning-plan",
    response_model=RunResponse,
    tags=["求职分析"],
)
async def create_learning_plan(
        user: CurrentUser,
        request: LearningRequest,
        session: DatabaseSession,
) -> RunResponse:
    """根据能力缺口生成学习计划。"""

    match_report = await get_match_report(
        owner_id=user.id,
        session=session,
        run_id=request.match_run_id,
    )

    run = await create_run(
        owner_id=user.id,
        session=session,
        task_type="learning_plan",
        input_data=request.model_dump(mode="json"),
    )

    created_run_id = run.id
    try:
        plan = await run_learning_plan(
            match_report=match_report,
            available_weeks=request.available_weeks,
            hours_per_week=request.hours_per_week,
            thread_id=str(run.id),
        )
        result = plan.model_dump(mode="json")

        run.status = "completed"
        run.result_data = result

        session.add(
            AnalysisResult(
                run_id=run.id,
                learning_plan=result,
            )
        )
        await session.commit()
        await session.refresh(run)

        return to_run_response(run)

    except BaseException as exc:
        await mark_run_failed(
            session=session,
            run_id=created_run_id,
            error=exc,
        )

        if not isinstance(exc, Exception):
            raise
        if isinstance(exc, ModelServiceError) and exc.code == "request_timeout":
            raise HTTPException(504, "模型响应超时，本次生成未完成，请稍后重试") from exc
        raise HTTPException(
            status_code=500,
            detail="操作失败，请稍后重试",
        ) from exc


# ----------------------------------------------------------------------
# 任务查询与历史列表
# ----------------------------------------------------------------------


@router.get(
    "/runs",
    response_model=list[RunResponse],
    tags=["任务"],
    summary="查询历史任务列表",
)
async def list_runs(
        user: CurrentUser,
        session: DatabaseSession,
        task_type: str | None = "match",
        status: str | None = None,
        limit: int = Query(20, ge=1, le=100),
) -> list[RunResponse]:
    """
    查询历史任务列表。
    可按 task_type（默认 match）和 status（如 paused, completed）筛选，按时间倒序排列。
    """

    query = select(AgentRun).where(AgentRun.owner_id == user.id).order_by(desc(AgentRun.created_at)).limit(limit)

    if task_type:
        query = query.where(AgentRun.task_type == task_type)
    if status:
        query = query.where(AgentRun.status == status)

    result = await session.execute(query)
    runs = result.scalars().all()

    responses = [to_run_response(run) for run in runs]
    # display_title exists on RunResponse but was never filled; resolve 公司 · 岗位
    # through plan → match → JD so history cards do not show the role alone.
    try:
        titles = await run_display_titles(session, user.id, runs)
    except Exception:  # noqa: BLE001 - 标题只是展示，不应影响列表
        titles = {}
    for response, run in zip(responses, runs, strict=False):
        raw = (titles.get(run.id) or "").strip()
        response.display_title = raw.removeprefix("未注明公司 · ") or None
    return responses


@router.get(
    "/runs/{run_id}",
    response_model=RunResponse,
    tags=["任务"],
)
async def get_run(
        user: CurrentUser,
        run_id: uuid.UUID,
        session: DatabaseSession,
) -> RunResponse:
    """查询指定 Agent 任务的当前状态和结果。"""

    run = await owned_record(session, AgentRun, run_id, user.id)

    if run is None:
        raise HTTPException(
            status_code=404,
            detail="任务不存在",
        )

    return to_run_response(run)


@router.delete(
    "/runs/{run_id}",
    tags=["任务"],
    summary="删除岗位匹配记录及其派生计划",
)
async def delete_match_run(
        user: CurrentUser,
        run_id: uuid.UUID,
        session: DatabaseSession,
) -> dict[str, Any]:
    # Locking the parent serializes deletion with resume and child creation.
    run = (await session.execute(
        select(AgentRun).where(AgentRun.id == run_id, AgentRun.owner_id == user.id).with_for_update()
    )).scalar_one_or_none()
    if run is None:
        raise HTTPException(404, "记录不存在或不可访问")
    if run.task_type != "match":
        raise HTTPException(400, "该入口仅支持删除岗位匹配记录")
    if run.status not in ("completed", "failed", "paused"):
        raise HTTPException(409, "任务正在运行，请等待完成后再删除")

    children = (await session.execute(
        select(AgentRun).where(
            AgentRun.owner_id == user.id,
            AgentRun.task_type.in_(("interview", "learning_plan")),
            AgentRun.input_data["match_run_id"].astext == str(run.id),
        ).with_for_update()
    )).scalars().all()
    if any(child.status not in ("completed", "failed", "paused") for child in children):
        raise HTTPException(409, "关联的面试或学习计划正在生成，请等待完成后再删除")

    identifiers = [run.id, *(child.id for child in children)]
    thread_ids = [str(identifier) for identifier in identifiers]
    # Same PostgreSQL transaction as the business rows. These are the saver
    # tables used by the installed AsyncPostgresSaver. Some failed tasks may
    # have no checkpoints, or may predate saver setup.
    checkpoint_deletes = (
        ("checkpoint_writes", "DELETE FROM checkpoint_writes WHERE thread_id IN :thread_ids"),
        ("checkpoint_blobs", "DELETE FROM checkpoint_blobs WHERE thread_id IN :thread_ids"),
        ("checkpoints", "DELETE FROM checkpoints WHERE thread_id IN :thread_ids"),
    )
    for table_name, statement in checkpoint_deletes:
        if (await session.execute(select(func.to_regclass(table_name)))).scalar_one() is not None:
            await session.execute(
                text(statement).bindparams(bindparam("thread_ids", expanding=True)), {"thread_ids": thread_ids},
            )
    await session.execute(delete(AnalysisResult).where(AnalysisResult.run_id.in_(identifiers)))
    await session.execute(delete(AgentRun).where(AgentRun.owner_id == user.id, AgentRun.id.in_(identifiers)))
    await session.commit()
    return {"message": "匹配记录已删除", "deleted_run_ids": thread_ids}


# ----------------------------------------------------------------------
# 辅助函数
# ----------------------------------------------------------------------


async def get_document_text(
        *,
        owner_id: uuid.UUID,
        session: AsyncSession,
        document_id: uuid.UUID | None,
) -> str:
    """获取并解析文档文本。"""

    if document_id is None:
        raise HTTPException(
            status_code=400,
            detail="缺少文档 ID",
        )

    await owned_record(session, Document, document_id, owner_id)
    try:
        content = await document_service.get_document_text(
            owner_id=owner_id,
            session=session,
            document_id=document_id,
        )
        if len(content) > settings.MAX_DOCUMENT_TEXT_CHARS:
            raise HTTPException(400, "分析资料过长，请拆分文档")
        return content
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=str(exc),
        ) from exc


async def create_run(
        *,
        owner_id: uuid.UUID,
        session: AsyncSession,
        task_type: str,
        input_data: dict[str, Any],
) -> AgentRun:
    """创建 Agent 任务记录。"""

    run = AgentRun(
        owner_id=owner_id,
        task_type=task_type,
        status="running",
        input_data=input_data,
    )

    session.add(run)
    await session.commit()
    await session.refresh(run)

    return run


async def get_match_report(
        *,
        owner_id: uuid.UUID,
        session: AsyncSession,
        run_id: uuid.UUID,
) -> dict[str, Any]:
    """读取已经完成的岗位匹配报告。"""

    # Hold the parent lock until create_run commits the new child. Deletion
    # will then see the running child and refuse to remove its source report.
    run = (await session.execute(
        select(AgentRun).where(AgentRun.id == run_id, AgentRun.owner_id == owner_id).with_for_update()
    )).scalar_one_or_none()

    if run is None:
        raise HTTPException(
            status_code=404,
            detail="岗位匹配任务不存在",
        )

    if run.task_type != "match":
        raise HTTPException(
            status_code=400,
            detail="该任务不是岗位匹配任务",
        )

    if run.status != "completed" or not run.result_data:
        raise HTTPException(
            status_code=400,
            detail="岗位匹配任务尚未完成",
        )

    return run.result_data


async def mark_run_failed(
        *,
        session: AsyncSession,
        run_id: uuid.UUID,
        error: BaseException,
) -> None:
    """记录 Agent 任务失败状态。"""

    log_event(logger, logging.ERROR, f"Agent 任务执行失败（{type(error).__name__}）",
              run_id=str(run_id), error=type(error).__name__)

    await session.rollback()

    run = await session.get(AgentRun, run_id)

    # 保存已成功提交时，后续响应构造失败不能再把成功结果改成失败。
    if run is not None and run.status != "completed":
        run.status = "failed"
        run.error_message = ("模型响应超时，未取得完整结果，请稍后重试"
                             if isinstance(error, ModelServiceError) and error.code == "request_timeout"
                             else "操作中断或执行失败，请稍后重试")
        await session.commit()


def to_run_response(
        run: AgentRun,
) -> RunResponse:
    """将数据库任务转换为 API 响应。"""

    return RunResponse(
        run_id=run.id,
        task_type=run.task_type,
        status=run.status,
        result=run.result_data,
        error_message=run.error_message,
        input_data=run.input_data,
        created_at=run.created_at,
        updated_at=run.updated_at,
    )


async def fail_unfinished_run(run_id, owner_id):
    async with AsyncSessionLocal() as session:
        await session.execute(update(AgentRun).where(AgentRun.id == run_id, AgentRun.owner_id == owner_id,
                                                     AgentRun.status == 'running').values(status='failed',
                                                                                          error_message='执行已中断，请重新提交'))
        await session.commit()
