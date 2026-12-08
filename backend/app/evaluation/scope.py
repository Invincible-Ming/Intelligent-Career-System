"""Bind an experiment to its owner's ready documents and existing chunk layout."""
from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import String, cast, func, select

from app.core.database import AsyncSessionLocal
from app.core.models import Document, DocumentParse, DocumentSearchIndex
from app.evaluation.config import ExperimentConfig
from app.evaluation.dataset import TestDataset
from app.services.document_access import public_document_clause
from app.services.document_chunking import CHUNKING_VERSION
from app.services.document_pipeline import PIPELINE_VERSION, Block, build_chunks, build_chunks_legacy
from app.services.execution_manifest import fingerprint


class EvaluationSnapshotChanged(ValueError):
    """A result must not combine different corpus or dataset revisions."""


def normalize_owner_id(owner_id: str) -> str:
    try:
        return str(uuid.UUID(str(owner_id)))
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValueError("评测必须提供有效的用户 UUID，不能执行无用户范围的检索") from exc


@dataclass(frozen=True)
class EvaluationScope:
    owner_id: str
    document_ids: tuple[str, ...]
    public_document_ids: tuple[str, ...] = ()
    corpus_documents: tuple[dict, ...] = ()
    dataset_sha256: str | None = None


def revision(value):
    return value.isoformat() if hasattr(value, 'isoformat') else value


def parse_revision():
    # Database-side change marker: avoids transferring full sidecars per case.
    # Strong content hashes are recorded at capture; this is not an auth proof.
    return func.md5(cast(func.jsonb_build_array(DocumentParse.pipeline_version, DocumentParse.text,
        DocumentParse.blocks, DocumentParse.chunks, DocumentParse.parents, DocumentParse.chunking_config), String))


def document_snapshot(row):
    return {'id': str(row[0]), 'file_sha256': row[7], 'pipeline_version': row[1],
        'parse_revision': revision(row[8]), 'index_revision': revision(row[9]), 'index_signature': row[6],
        'chunks_sha256': fingerprint(row[3]), 'chunking_sha256': fingerprint(row[4]),
        'blocks_sha256': fingerprint(row[2])}


def _validate_chunk_layout(rows: list[Any], config: ExperimentConfig) -> None:
    layouts = {
        (item.search.chunk_size, item.search.chunk_overlap)
        for item in [config.baseline, *config.variants]
    }
    for row in rows:
        document_id, pipeline_version, raw_blocks, stored_chunks, *extra = row
        stored_config = extra[0] if extra else {}
        if pipeline_version != PIPELINE_VERSION or not raw_blocks or not stored_chunks:
            raise ValueError(
                f"文档 {document_id} 缺少当前版本的分块记录，请重新上传后评测"
            )
        try:
            blocks = [Block(**block) for block in raw_blocks]
            existing = [chunk["content"] for chunk in stored_chunks]
            for size, overlap in layouts:
                if stored_config:
                    if stored_config.get("version") != CHUNKING_VERSION:
                        raise ValueError(f"文档 {document_id} 分块策略版本不兼容，请重新分块后评测")
                    rebuilt = [chunk["content"] for chunk in build_chunks(
                        blocks, size, overlap, document_type=stored_config["document_type"],
                        extension=stored_config["extension"],
                    )]
                else:
                    rebuilt = [chunk["content"] for chunk in build_chunks_legacy(blocks, size, overlap)]
                if rebuilt != existing:
                    raise ValueError(
                        f"chunk_size={size}、chunk_overlap={overlap} 与文档 {document_id} "
                        "的现有分块不一致。评测使用既有索引；切块对照需要先建立对应的独立索引，"
                        "不能仅修改查询参数。"
                    )
        except (KeyError, TypeError) as exc:
            raise ValueError(f"文档 {document_id} 的分块记录无效，请重新上传后评测") from exc


async def prepare_evaluation_scope(
    *, owner_id: str, config: ExperimentConfig, verify_rechunking: bool = True,
) -> EvaluationScope:
    owner_id = normalize_owner_id(owner_id)
    public = config.document_scope == "public"
    async with AsyncSessionLocal() as session:
        rows = (await session.execute(
            select(
                Document.id, DocumentParse.pipeline_version,
                DocumentParse.blocks, DocumentParse.chunks, DocumentParse.chunking_config,
                DocumentSearchIndex.status, DocumentSearchIndex.signature, Document.file_hash,
                parse_revision(), DocumentSearchIndex.updated_at,
            )
            .outerjoin(DocumentParse, DocumentParse.document_id == Document.id)
            .outerjoin(DocumentSearchIndex, DocumentSearchIndex.document_id == Document.id)
            .where(public_document_clause() if public else
                   (Document.owner_id == uuid.UUID(owner_id)) & (Document.status == "ready"))
            .order_by(Document.id)
        )).all()
    if not rows:
        raise ValueError("所选范围没有已就绪文档")
    from app.services.knowledge_index import knowledge_index_service

    signature = knowledge_index_service.signature()
    if any(row[5] != "ready" or row[6] != signature for row in rows):
        raise ValueError("所选范围存在未就绪或模型版本不一致的索引，请先完成索引再评测")
    import hashlib
    raw_dataset = Path(config.test_dataset_path).read_bytes()
    dataset = TestDataset.model_validate_json(raw_dataset)
    if dataset.required_document_scope and dataset.required_document_scope != config.document_scope:
        raise ValueError("此数据集要求使用公共资料范围")
    hashes = {row[7] for row in rows}
    cases = dataset.test_cases[:config.case_limit] if config.case_limit else dataset.test_cases
    for case in cases:
        expected = case.metadata.get("source_sha256")
        if config.citation_comparison and (not expected or not case.reference_contexts):
            raise ValueError('引用对照需要题库包含原文文件指纹和参考段落')
        if expected and expected not in hashes:
            raise ValueError(f"参考文章未入库或内容已改变：{case.metadata.get('source_article', '未知文章')}")
    alternatives = [item for case in cases for item in case.alternative_evidence]
    if alternatives:
        identifiers = [row[0] for row in rows]
        async with AsyncSessionLocal() as session:
            approved = (await session.execute(select(Document.filename, Document.file_hash, DocumentParse.text)
                .join(DocumentParse, DocumentParse.document_id == Document.id)
                .where(Document.id.in_(identifiers), Document.file_hash.in_({item.source_sha256 for item in alternatives}))
            )).all()
        texts = {(name, file_hash): text for name, file_hash, text in approved}
        for item in alternatives:
            lines = (texts.get((item.source_article, item.source_sha256)) or '').splitlines()
            if item.passage not in '\n'.join(lines[item.start_line - 1:item.end_line]):
                raise ValueError(f'替代证据未在指定原文位置找到：{item.source_article}')
    if verify_rechunking and not config.citation_comparison:
        await asyncio.to_thread(_validate_chunk_layout, [row[:5] for row in rows], config)
    elif any(not row[1] or not row[3] for row in rows):
        raise ValueError("现有索引缺少已保存的解析版本或分块记录")
    identifiers = tuple(str(row[0]) for row in rows)
    documents = tuple(document_snapshot(row) for row in rows)
    return EvaluationScope(owner_id, identifiers, identifiers if public else (), documents,
                           hashlib.sha256(raw_dataset).hexdigest())


async def validate_scope_access(scope: EvaluationScope) -> None:
    """Recheck publication/ownership before each paid case; never expand the snapshot."""
    if not scope.document_ids and not scope.corpus_documents:
        return None
    async with AsyncSessionLocal() as session:
        clause = public_document_clause() if scope.public_document_ids else (
            (Document.owner_id == uuid.UUID(scope.owner_id)) & (Document.status == "ready")
        )
        rows = (await session.execute(select(Document.id, Document.file_hash, DocumentParse.pipeline_version,
            parse_revision(), DocumentSearchIndex.updated_at, DocumentSearchIndex.signature,
            DocumentSearchIndex.status).outerjoin(DocumentParse, DocumentParse.document_id == Document.id)
            .outerjoin(DocumentSearchIndex, DocumentSearchIndex.document_id == Document.id).where(
            Document.id.in_([uuid.UUID(value) for value in scope.document_ids]), clause,
        ))).all()
    if {str(row[0]) for row in rows} != set(scope.document_ids):
        raise EvaluationSnapshotChanged("评测文档已删除、取消公开或不可访问，请重新创建实验")
    expected = {row['id']: row for row in scope.corpus_documents}
    for row in rows:
        saved = expected.get(str(row[0]))
        current = {'id': str(row[0]), 'file_sha256': row[1], 'pipeline_version': row[2],
            'parse_revision': revision(row[3]), 'index_revision': revision(row[4]), 'index_signature': row[5]}
        if saved and (row[6] != 'ready' or any(saved[key] != value for key, value in current.items())):
            raise EvaluationSnapshotChanged('评测资料、分块或索引版本已变化，请重新创建实验')
