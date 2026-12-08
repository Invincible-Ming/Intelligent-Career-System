"""
文档上传、解析与切块；仅 Milvus 模式执行向量入库。
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import mimetypes
import re
import traceback
import uuid
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import UploadFile
from sqlalchemy import delete, func, select
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import Headers

from app.core.config import settings
from app.core.models import Document, DocumentDeletion, DocumentJob, DocumentParse, DocumentSearchIndex, User
from app.services.bailian import OcrServiceError, bailian_service
from app.services.bm25_service import bm25_service
from app.services.document_chunking import build_chunk_layout, chunking_config
from app.services.document_pipeline import PIPELINE_VERSION, Block, build_chunks, serialize_blocks
from app.services.milvus_service import (
    DOCUMENT_TYPES,
    milvus_service,
)
from app.services.minio_service import minio_service
from app.services.sandbox_client import SandboxUnavailable, parse_document

logger = logging.getLogger(__name__)


def record_upload_error(document_id: uuid.UUID, trace: str) -> None:
    """Write diagnostic files in a worker thread, not the request event loop."""
    log_path = Path(".local/upload_errors.log")
    log_path.parent.mkdir(mode=0o700, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as log_file:
        log_file.write(f"\n=== {datetime.now().isoformat()} doc={document_id} ===\n")
        log_file.write(trace)

ALLOWED_EXTENSIONS = {
    ".pdf",
    ".docx",
    ".xlsx",
    ".txt",
    ".md",
}


class DocumentConflict(RuntimeError):
    """A document is busy or its current state does not permit this action."""


class DocumentNotFound(ValueError):
    pass


class DocumentLeaseLost(RuntimeError):
    """An expired worker must never publish a newer execution's results."""


def document_chunk_options(document_type: str, extension: str) -> dict:
    size, overlap = settings.CHUNK_SIZE, settings.CHUNK_OVERLAP
    if document_type == "resume":
        size, overlap = settings.RESUME_CHUNK_SIZE, settings.RESUME_CHUNK_OVERLAP
    elif document_type == "job_description":
        size, overlap = settings.JD_CHUNK_SIZE, settings.JD_CHUNK_OVERLAP
    return {"size": size, "overlap": overlap, "document_type": document_type, "extension": extension}


def job_description_markdown(content, company_name, job_title):
    fields = ["# 岗位描述"]
    if company_name:
        fields.append(f"公司名称：{company_name}")
    if job_title:
        fields.append(f"岗位名称：{job_title}")
    return "\n\n".join([*fields, content]) + "\n"


_preload_tasks: set[asyncio.Task] = set()


def _pdf_may_need_ocr(data: bytes, pages: int = 5) -> bool:
    """Cheap pre-check: would any of the first pages go through OCR?

    Reads the text layer only — no rendering, no model call — so it costs a few
    milliseconds. Text-layer PDFs skip the preload entirely instead of loading
    1.2 GB of weights for nothing.
    """
    try:
        import pymupdf

        from app.services.document_pipeline import page_needs_ocr
    except ImportError:
        return True  # Cannot judge: prefer warming over a slow first page.
    try:
        with pymupdf.open(stream=data, filetype="pdf") as pdf:
            for index, page in enumerate(pdf):
                if index >= pages:
                    break
                if page_needs_ocr(page.get_text("text"), bool(page.get_images())):
                    return True
    except Exception:
        return True
    return False


def _preload_ocr_if_needed(extension: str, data: bytes = b"") -> None:
    """Start loading the local OCR model while parsing is still reading text.

    Fire-and-forget on purpose: a scanned page usually arrives a few seconds
    into parsing, by which point the broker has the weights warm. No-op for
    non-PDF formats, for providers that do not use the local broker, and for
    PDFs whose first pages already have a usable text layer.
    """
    if extension != ".pdf" or settings.OCR_PROVIDER != "local" or not settings.OCR_PRELOAD_ON_PARSE:
        return
    if not _pdf_may_need_ocr(data):
        return
    from app.services import ocr_resident

    if not ocr_resident.available():
        return
    task = asyncio.create_task(_preload_ocr())
    _preload_tasks.add(task)
    task.add_done_callback(_preload_tasks.discard)


async def _preload_ocr() -> None:
    from app.services import ocr_resident

    try:
        await ocr_resident.warm(keep_alive=settings.OCR_RESIDENT_IDLE_SECONDS)
    except asyncio.CancelledError:
        raise
    except Exception:
        # Preparation is optional; the page falls back to on-demand loading.
        logger.info("OCR 预热未完成，识别时按需加载")


class DocumentService:
    """文档上传和知识库入库服务。"""

    async def create_job_description(self, *, session, owner_id, company_name, job_title, content,
                                     filename: str | None = None):
        """Generate a downloadable Markdown original and reuse the authenticated upload pipeline."""
        label = " - ".join(value for value in (company_name, job_title) if value) or "岗位描述"
        label = re.sub(r'[/\\<>:"|?*]', "-", label).strip(" .")[:180].strip(" .") or "岗位描述"
        if filename is None:
            filename = label + ".md"
        else:
            stem = re.sub(r'[/\\<>:"|?*]', "-", Path(filename).stem).strip(" .")[:160].strip(" .")
            filename = (stem or label) + ".md"
        return await self.upload_markdown(
            session=session, owner_id=owner_id, filename=filename,
            text=job_description_markdown(content, company_name, job_title), document_type="job_description",
        )

    async def upload_markdown(self, *, session, owner_id, filename, text, document_type):
        file = UploadFile(filename=filename, file=io.BytesIO(text.encode("utf-8")),
                          headers=Headers({"content-type": "text/markdown; charset=utf-8"}))
        try:
            return await self.upload_document(session=session, owner_id=owner_id, file=file,
                                              document_type=document_type)
        finally:
            await file.close()

    async def revise_job_description(self, *, session, owner_id, document_id, company_name, job_title, content):
        """另存一份编辑后的岗位描述；原文档保持不变。

        历史匹配记录只保存 jd_document_id，不存 JD 原文，覆盖原文档会让旧报告指向新正文；
        因此这里生成新文档，旧版本仍可下载、可回看。
        内容与既有文档完全相同时，上传管线会按 sha256 去重并复用那条记录。
        """
        document = await session.get(Document, document_id)
        if document is None or document.owner_id != owner_id:
            raise LookupError("文档不存在或不可访问")
        if document.document_type != "job_description":
            raise ValueError("只有岗位描述文档可以编辑")
        stem = Path(document.filename).stem.strip(" .")[:100] or "岗位描述"
        stamp = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%m-%d %H:%M")
        return await self.create_job_description(
            session=session, owner_id=owner_id, company_name=company_name,
            job_title=job_title, content=content, filename=f"{stem}（编辑版 {stamp}）",
        )

    async def upload_document(
            self,
            *,
            session: AsyncSession,
            owner_id: uuid.UUID,
            file: UploadFile,
            document_type: str,
            original_filename: str | None = None,
    ) -> tuple[Document, bool]:
        """上传并解析文件，按知识库配置决定是否生成向量。

        返回 (文档, 是否命中已有文档)。
        第二项为 True 表示内容哈希相同、已直接复用既有记录（未重复入库），
        调用方可据此提示用户而无需靠比对 id 猜测。
        """

        if document_type not in DOCUMENT_TYPES:
            raise ValueError(
                "document_type 必须是 "
                "resume、job_description 或 knowledge"
            )

        filename, extension, data, file_hash, content_type, expected_chunking = await self._read_validated_upload(
            file, document_type=document_type, original_filename=original_filename,
        )

        if settings.DOCUMENT_QUEUE_ENABLED:
            # Serialize per-owner quota/dedup decisions, including concurrent uploads.
            await session.execute(sql_text("SELECT pg_advisory_xact_lock(hashtextextended(:owner, 0))"),
                                  {"owner": str(owner_id)})
            pending = (await session.execute(select(Document).join(DocumentJob).where(
                Document.owner_id == owner_id, Document.file_hash == file_hash,
                Document.document_type == document_type, func.lower(Document.filename).endswith(extension),
                DocumentJob.kind == "parse", DocumentJob.fingerprint == expected_chunking["fingerprint"],
                DocumentJob.status.in_(("pending", "published", "running")),
            ))).scalars().first()
            if pending:
                await session.commit()
                return pending, True

        # 查询数据库中是否已有该 Hash 且状态为已就绪的文档
        existing_doc_result = await session.execute(
            select(Document).join(DocumentParse, DocumentParse.document_id == Document.id).where(
                Document.file_hash == file_hash,
                # 相同字节的 TXT/Markdown 具有不同的章节解析方式。
                func.lower(Document.filename).endswith(extension),
                Document.owner_id == owner_id,
                Document.document_type == document_type,
                Document.status == "ready",
                DocumentParse.pipeline_version == PIPELINE_VERSION,
                DocumentParse.chunking_config["fingerprint"].astext == expected_chunking["fingerprint"],
            )
        )
        existing_doc = existing_doc_result.scalars().first()

        if existing_doc:
            # 修复旧版小程序遗留的临时名称，同时保留用户手动命名的文件。
            renamed = original_filename is not None and bool(re.fullmatch(r"tmp_[0-9a-fA-F]+\.[^.]+", existing_doc.filename))
            if renamed:
                existing_doc.filename = filename
                await session.commit()
            # 内容哈希相同：直接复用既有记录，0 Token 消耗、0 重复入库。
            return existing_doc, True
        # ==========================================

        count = (await session.execute(
            select(func.count()).select_from(Document).where(Document.owner_id == owner_id))).scalar_one()
        is_admin = await session.scalar(select(User.is_admin).where(User.id == owner_id, User.is_active.is_(True)))
        document_limit = max(settings.MAX_DOCUMENTS_PER_USER, settings.ADMIN_MAX_DOCUMENTS) if is_admin else settings.MAX_DOCUMENTS_PER_USER
        if count >= document_limit:
            raise ValueError("文档数量已达到限制，请删除不再使用的文档")

        document_id = uuid.uuid4()
        object_key = await minio_service.upload(
            document_id=str(document_id),
            filename=filename,
            data=data,
            content_type=content_type,
        )

        document = Document(
            owner_id=owner_id,
            id=document_id,
            filename=filename,
            document_type=document_type,
            minio_object_key=object_key,
            file_hash=file_hash,  # ✨ 存入计算好的 Hash 值
            status="processing",
            processing_stage="queued" if settings.DOCUMENT_QUEUE_ENABLED else "parsing",
        )

        session.add(document)
        try:
            if settings.DOCUMENT_QUEUE_ENABLED:
                from app.services.document_jobs import enqueue_job
                await session.flush()
                await enqueue_job(session, document_id, "parse", fingerprint=expected_chunking["fingerprint"])
            await session.commit()
        except BaseException:
            await session.rollback()
            await minio_service.delete(object_key)
            raise

        if not settings.DOCUMENT_QUEUE_ENABLED:
            await self._process_document(session=session, document=document, data=data)
        return document, False

    @staticmethod
    async def _read_validated_upload(
        file: UploadFile,
        *,
        document_type: str,
        original_filename: str | None = None,
    ) -> tuple[str, str, bytes, str, str, dict]:
        filename = original_filename.strip() if original_filename is not None else Path(file.filename or "document.txt").name
        if (not filename or filename in {".", ".."}
                or any(char in filename for char in '/\\<>:"|?*')
                or any(ord(char) == 127 for char in filename)):
            raise ValueError("文件名不能为空或包含路径及特殊字符")
        if len(filename) > 200 or any(ord(char) < 32 for char in filename):
            raise ValueError("文件名过长或包含非法字符")
        extension = Path(filename).suffix.lower()
        if extension not in ALLOWED_EXTENSIONS:
            raise ValueError("仅支持 PDF、DOCX、XLSX、TXT 和 Markdown（.md）文件")

        data = await file.read(settings.max_upload_size_bytes + 1)
        if not data:
            raise ValueError("上传文件不能为空")
        if len(data) > settings.max_upload_size_bytes:
            raise ValueError(f"文件不能超过 {settings.MAX_UPLOAD_SIZE_MB} MB")

        file_hash = hashlib.sha256(data).hexdigest()
        expected_chunking = chunking_config(**document_chunk_options(document_type, extension))
        content_type = (
            file.content_type
            or mimetypes.guess_type(filename)[0]
            or "application/octet-stream"
        )
        return filename, extension, data, file_hash, content_type, expected_chunking

    async def replace_document(
        self,
        *,
        session: AsyncSession,
        owner_id: uuid.UUID,
        document_id: uuid.UUID,
        file: UploadFile,
        original_filename: str | None = None,
    ) -> tuple[Document, bool]:
        """原地更新知识文档文件内容，保留 document_id、公开状态并触发索引与 Wiki 重编译。"""
        document = await self._locked_document(session, owner_id, document_id)
        if document.document_type != "knowledge":
            raise ValueError("仅支持原地替换知识库资料")
        filename, _, data, file_hash, content_type, expected_chunking = await self._read_validated_upload(
            file, document_type=document.document_type, original_filename=original_filename,
        )
        if document.file_hash == file_hash and document.status == "ready":
            if filename != document.filename:
                document.filename = filename
                if document.visibility == "public":
                    from app.services.public_wiki import public_wiki_service

                    await public_wiki_service.queue_public_document(session, document, auto_queue=True)
                await session.commit()
            return document, True

        old_object_key = document.minio_object_key
        version_tag = f"v{file_hash[:8]}-{uuid.uuid4().hex[:6]}"
        new_object_key = await minio_service.upload(
            document_id=str(document_id),
            filename=filename,
            data=data,
            content_type=content_type,
            version=version_tag,
        )
        try:
            document.filename = filename
            document.minio_object_key = new_object_key
            document.file_hash = file_hash
            document.error_message = None
            document.processing_attempts = 0
            await session.execute(delete(DocumentSearchIndex).where(DocumentSearchIndex.document_id == document_id))
            if settings.DOCUMENT_QUEUE_ENABLED:
                from app.services.document_jobs import enqueue_job

                document.status = "processing"
                document.processing_stage = "queued"
                await enqueue_job(session, document_id, "parse", reset=True, fingerprint=expected_chunking["fingerprint"])
                await session.commit()
            else:
                await milvus_service.delete_document(str(document_id))
                await bm25_service.delete_document(str(document_id))
                document.status = "processing"
                await self._process_document(session=session, document=document, data=data)
                if document.visibility == "public":
                    from app.services.public_wiki import public_wiki_service

                    await public_wiki_service.queue_public_document(session, document, auto_queue=True)
                    await session.commit()
        except BaseException:
            await session.rollback()
            try:
                await minio_service.delete(new_object_key)
            except Exception:
                logger.warning("新版本文件清理失败，object_key=%s", new_object_key)
            raise

        if old_object_key and old_object_key != new_object_key:
            try:
                await minio_service.delete(old_object_key)
            except Exception as exc:
                logger.warning("旧版本 MinIO 对象清理失败（%s），object_key=%s", type(exc).__name__, old_object_key)
        await session.refresh(document)
        return document, False

    async def _locked_document(self, session, owner_id, document_id):
        # A retry holds this row through parsing. Reject concurrent edits/deletes
        # immediately instead of queueing another parse after the first finishes.
        try:
            document = (await session.execute(select(Document).where(
                Document.id == document_id, Document.owner_id == owner_id,
            ).with_for_update(nowait=True))).scalar_one_or_none()
        except DBAPIError as exc:
            await session.rollback()
            if getattr(exc.orig, "sqlstate", None) == "55P03":
                raise DocumentConflict("文件正在处理，请稍后重试") from None
            raise
        if document is None:
            raise DocumentNotFound("文档不存在或不可访问")
        if document.status == "processing":
            raise DocumentConflict("文件正在处理，请稍后重试")
        return document

    async def rename_document(self, *, session, owner_id, document_id, filename):
        document = await self._locked_document(session, owner_id, document_id)
        filename = filename.strip()
        if (not filename or len(filename) > 200 or filename in {".", ".."}
                or any(ord(char) < 32 or ord(char) == 127 for char in filename)
                or any(char in filename for char in '/\\<>:"|?*')):
            raise ValueError("文件名不能为空、超过 200 字或包含路径及特殊字符")
        if Path(filename).suffix.lower() != Path(document.filename).suffix.lower():
            raise ValueError("重命名不能修改文件扩展名")
        document.filename = filename
        await session.commit()
        return document

    async def retry_document(self, *, session, owner_id, document_id):
        document = await self._locked_document(session, owner_id, document_id)
        if document.status != "failed":
            raise DocumentConflict("仅支持重试处理失败的文件")
        if settings.DOCUMENT_QUEUE_ENABLED:
            from app.services.document_jobs import enqueue_job
            options = chunking_config(**document_chunk_options(document.document_type, Path(document.filename).suffix.lower()))
            await enqueue_job(session, document_id, "parse", reset=True, fingerprint=options["fingerprint"])
            document.status, document.processing_stage = "processing", "queued"
            document.error_message, document.processing_attempts = None, 0
            await session.commit()
            return document
        data = await minio_service.download(document.minio_object_key)
        if not data or len(data) > settings.max_upload_size_bytes:
            raise ValueError("原文件为空或超过大小限制，请重新上传")
        await milvus_service.delete_document(str(document_id))
        await bm25_service.delete_document(str(document_id))
        await session.execute(delete(DocumentSearchIndex).where(DocumentSearchIndex.document_id == document_id))
        document.status = "processing"
        document.error_message = None
        return await self._process_document(session=session, document=document, data=data)

    async def _process_document(self, *, session, document, data, progress=None, before_commit=None):
        owner_id, document_id = document.owner_id, document.id
        document_type = document.document_type
        extension = Path(document.filename).suffix.lower()
        try:
            _preload_ocr_if_needed(extension, data)

            async def ocr(*args, **kwargs):
                if progress:
                    await progress("ocr")
                result = await bailian_service.ocr_image(*args, **kwargs)
                if progress:
                    await progress("parsing")
                return result

            blocks = await parse_document(
                owner_id=owner_id, run_id=document_id, data=data, extension=extension,
                ocr=ocr, max_chars=settings.MAX_PARSED_DOCUMENT_CHARS)
            text = "\n\n".join(block.text for block in blocks)

            if not text.strip():
                raise ValueError(
                    "文档中没有提取到有效文本，且兜底策略未检测到内容。"
                )

            if len(text) > settings.MAX_PARSED_DOCUMENT_CHARS:
                raise ValueError("文档解析文本超限，请拆分文件")

            # 4. 智能路由分块
            if progress:
                await progress("chunking")
            layout = build_chunk_layout(blocks, **document_chunk_options(document_type, extension))
            structured_chunks = layout.chunks
            if len(structured_chunks) > settings.MAX_CHUNKS_PER_DOCUMENT:
                raise ValueError("文档分块数量超限，请拆分文件")
            chunks = [chunk["content"] for chunk in structured_chunks]

            if not chunks:
                raise ValueError("文档切块结果为空")

            inserted_count = len(chunks)
            if not settings.DOCUMENT_QUEUE_ENABLED:
                vectors = await embed_chunks(chunks)
                inserted_count = await milvus_service.insert(
                    document_id=str(document_id), owner_id=str(owner_id),
                    document_type=document_type, chunks=chunks, vectors=vectors,
                )
                await bm25_service.add_document(
                    document_id=str(document_id), owner_id=str(owner_id),
                    document_type=document_type, chunks=chunks,
                )

            # Fence before any dirty ORM state can flush; a stale worker cannot overwrite a retry.
            if before_commit:
                await before_commit(session)
            document.status = "ready"
            document.processing_stage = "completed"
            parse_values = dict(pipeline_version=PIPELINE_VERSION, text=text,
                                blocks=serialize_blocks(blocks), chunks=structured_chunks,
                                parents=layout.parents, chunking_config=layout.config)
            await session.execute(pg_insert(DocumentParse).values(
                document_id=document_id, **parse_values,
            ).on_conflict_do_update(index_elements=["document_id"], set_=parse_values))
            document.chunk_count = inserted_count
            document.error_message = None

            if settings.DOCUMENT_QUEUE_ENABLED:
                await session.flush()
                await self._queue_index(session, owner_id, document_id)
                state = await session.get(DocumentSearchIndex, document_id)
                if state is not None and state.status == "pending":
                    document.processing_stage = "indexing"

            await session.commit()
            await session.refresh(document)
            from app.services.task_events import publish_document_event

            await publish_document_event(owner_id, document_id, document.processing_stage or document.status)
            return document

        except BaseException as exc:
            await session.rollback()

            if before_commit:
                # The durable worker owns retries/error state. Never let an old worker mark a newer run failed.
                raise

            failed_document = await session.get(
                Document,
                document_id,
            )

            if failed_document is not None:
                failed_document.status = "failed"
                # 保留可操作的原因：ValueError 是文档本身的问题，
                # SandboxUnavailable 是「沙箱没启动」——两者都需要让用户看到。
                if isinstance(exc, (ValueError, SandboxUnavailable, OcrServiceError)):
                    failed_document.error_message = str(exc)
                else:
                    failed_document.error_message = "文档处理失败或中断，请重新上传"
                await session.commit()

            # 清理可能已经写入的部分向量。
            try:
                await milvus_service.delete_document(str(document_id))
                await bm25_service.delete_document(str(document_id))
            except Exception as cleanup_error:
                logger.warning("文档索引清理失败（%s）", type(cleanup_error).__name__)

            if not isinstance(exc, Exception):
                raise

            # 诊断日志：真实异常落盘，避免 500 时代码路径不可见。
            try:
                await asyncio.to_thread(record_upload_error, document_id, traceback.format_exc())
            except Exception as log_error:
                logger.debug("上传诊断日志写入失败（%s）", type(log_error).__name__)

            # 业务类错误（大小超限、内容为空等）保留具体原因，供接口返回 400。
            if isinstance(exc, (ValueError, SandboxUnavailable, OcrServiceError)):
                raise

            raise RuntimeError(
                "文档处理失败，请稍后重试"
            ) from exc

    async def get_document_text(
            self,
            *,
            session: AsyncSession,
            owner_id: uuid.UUID,
            document_id: uuid.UUID,
    ) -> str:
        """从 MinIO 下载文档并重新解析文本。"""

        document = await session.get(
            Document,
            document_id,
        )

        if document is None or document.owner_id != owner_id:
            raise ValueError("文档不存在或不可访问")

        if document.status != "ready":
            raise ValueError(
                f"文档当前不可用，状态：{document.status}"
            )

        parsed = await session.get(DocumentParse, document_id)
        if parsed is not None:
            return parsed.text

        data = await minio_service.download(
            document.minio_object_key
        )

        extension = Path(
            document.filename
        ).suffix.lower()

        blocks = await parse_document(
            owner_id=owner_id, run_id=document_id, data=data, extension=extension,
            ocr=bailian_service.ocr_image, max_chars=settings.MAX_PARSED_DOCUMENT_CHARS)
        text = "\n\n".join(block.text for block in blocks)

        if not text.strip():
            raise ValueError("文档中没有有效文本")

        layout = build_chunk_layout(blocks, **document_chunk_options(document.document_type, extension))
        if len(layout.chunks) > settings.MAX_CHUNKS_PER_DOCUMENT:
            raise ValueError("文档分块数量超限，请拆分文件")
        await session.execute(pg_insert(DocumentParse).values(
            document_id=document_id, pipeline_version=PIPELINE_VERSION,
            text=text, blocks=serialize_blocks(blocks), chunks=layout.chunks,
            parents=layout.parents, chunking_config=layout.config,
        ).on_conflict_do_nothing(index_elements=["document_id"]))
        await session.commit()
        return text

    async def _queue_index(self, session, owner_id, document_id):
        from app.services.knowledge_index import knowledge_index_service

        await knowledge_index_service.enqueue_owner(session, owner_id, document_id=document_id)

    async def list_documents(
            self,
            *,
            session: AsyncSession,
            owner_id: uuid.UUID,
    ) -> list[Document]:
        """查询全部文档。"""

        result = await session.execute(
            select(Document).where(Document.owner_id == owner_id).order_by(
                Document.created_at.desc()
            )
        )

        return list(result.scalars())

    async def delete_document(
            self,
            *,
            session: AsyncSession,
            owner_id: uuid.UUID,
            document_id: uuid.UUID,
    ) -> str:
        """Atomically revoke visibility and retain a retryable physical-cleanup receipt."""
        try:
            document = await self._locked_document(session, owner_id, document_id)
        except DocumentNotFound:
            receipt = await session.scalar(select(DocumentDeletion).where(
                DocumentDeletion.document_id == document_id, DocumentDeletion.owner_id == owner_id,
            ))
            if receipt is None:
                raise
            return receipt.status

        # No storage or model call may happen before this transaction commits.
        # The outbox intentionally has no FK to documents: deleting a document
        # cascades its parse/index/work rows but must not discard cleanup work.
        collection = milvus_service.collection
        if document.visibility == "public" and document.document_type == "knowledge":
            from app.services.public_wiki import public_wiki_service

            await public_wiki_service.handle_unpublished_document(
                session,
                document_id,
                filename=document.filename,
                actor_id=owner_id,
                action="unlink",
            )
        session.add(DocumentDeletion(document_id=document_id, owner_id=owner_id,
            object_key=document.minio_object_key, bucket=minio_service.bucket,
            vector_collection=collection, status="pending"))
        await session.delete(document)
        await session.commit()
        return "pending"


async def embed_chunks(
        chunks: list[str],
        batch_size: int = 10,
) -> list[list[float]]:
    """分批调用百炼 Embedding，避免单次输入过多。"""

    vectors: list[list[float]] = []

    for start in range(0, len(chunks), batch_size):
        batch = chunks[start: start + batch_size]
        batch_vectors = await bailian_service.embed(batch)
        vectors.extend(batch_vectors)

    return vectors


# ==========================================
# 文档解析层：重构 PDF 与 DOCX 解析机制
# ==========================================

def split_text(text: str, document_type: str = "knowledge") -> list[str]:
    """Compatibility entry point using the structure-aware chunker."""
    text = text.replace("\r\n", "\n").strip()
    blocks = [Block(p.strip()) for p in re.split(r"\n\s*\n", text) if p.strip()]
    return [c["content"] for c in build_chunks(
        blocks, **document_chunk_options(document_type, "")
    )]


document_service = DocumentService()
