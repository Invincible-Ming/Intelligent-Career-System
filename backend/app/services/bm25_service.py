"""
轻量 BM25 关键词检索服务。

BM25 索引保存在应用内存中：

- 应用启动时从 Milvus 读取 Chunk 并重建索引；
- 上传文档时更新语料并重建索引；
- 删除文档时移除对应 Chunk 并重建索引。

写入操作串行构建并发布新索引，检索只短暂持有快照锁。
锁与索引均在当前进程内；多进程部署需要额外的索引同步机制。

每个 Chunk 携带 owner_id；用户、文档与类型的位置映射在评分前限定范围。
继续保留单个全局模型的词频统计，白名单只能额外收窄用户与公共资料范围。

适合个人项目和中小型知识库。
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import heapq
import logging
import re
import time
from dataclasses import dataclass
from typing import Any

import jieba
import numpy as np
from rank_bm25 import BM25Okapi

logger = logging.getLogger(__name__)

# BM25 专用线程池。
#
# 与默认线程池分开，避免分词、建模和 Embedding、Reranker 任务
# 竞争同一线程池；线程池用于移出事件循环，不保证纯 Python CPU 并行。
_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
    max_workers=4,
    thread_name_prefix="bm25",
)


async def _run_in_pool(func, *args):
    """在 BM25 专用池里执行 CPU 任务。"""

    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_EXECUTOR, func, *args)


@dataclass(slots=True)
class BM25Chunk:
    """BM25 索引中的文本块。"""

    chunk_id: str
    document_id: str
    owner_id: str
    document_type: str
    content: str


@dataclass(frozen=True, slots=True)
class BM25Snapshot:
    """Publish model, text and positional maps as one read-only generation."""

    chunks: list[BM25Chunk]
    tokenized_corpus: list[list[str]]
    model: BM25Okapi | None
    term_positions: dict[str, tuple[int, ...]]
    document_lengths: np.ndarray
    owner_positions: dict[str, frozenset[int]]
    document_positions: dict[str, frozenset[int]]
    type_positions: dict[str, frozenset[int]]


# 分词结果缓存：同一文档重建索引时 jieba 结果可直接复用。
_TOKEN_CACHE: dict[str, list[str]] = {}
_TOKEN_CACHE_LIMIT = 20000


class BM25Service:
    """BM25 中文关键词检索服务。"""

    def __init__(self) -> None:
        self._snapshot = BM25Snapshot([], [], None, {}, np.array([], dtype=np.int64), {}, {}, {})
        # 写入锁覆盖读取基线、构建和发布，防止并发写入丢失更新。
        self._write_lock = asyncio.Lock()
        # 快照锁只保护读者取引用和发布；构建期间读者继续使用旧索引。
        # 同时持锁时固定先取 _write_lock，再取 lock；检索不取写入锁。
        self.lock = asyncio.Lock()

    async def rebuild(
        self,
        rows: list[dict[str, Any]],
    ) -> None:
        """使用完整语料替换索引，供启动或独立维护进程使用。

        rows 是全量替换快照，不与现有语料合并；在线更新使用 add/delete。
        """

        async with self._write_lock:
            chunks = [
                BM25Chunk(
                    chunk_id=str(row.get("chunk_id", "")),
                    document_id=str(row.get("document_id", "")),
                    owner_id=str(row.get("owner_id", "")),
                    document_type=str(row.get("document_type", "")),
                    content=str(row.get("content", "")),
                )
                for row in rows
                if row.get("content")
            ]
            await self._swap_in(chunks)

    async def add_document(
        self,
        *,
        document_id: str,
        owner_id: str,
        document_type: str,
        chunks: list[str],
    ) -> None:
        """将一个文档的文本块加入 BM25 索引。"""

        async with self._write_lock:
            async with self.lock:
                snapshot = [item for item in self.chunks if item.document_id != document_id]

            for index, content in enumerate(chunks):
                content = content.strip()

                if not content:
                    continue

                snapshot.append(
                    BM25Chunk(
                        chunk_id=f"{document_id}-{index}",
                        document_id=document_id,
                        owner_id=owner_id,
                        document_type=document_type,
                        content=content,
                    )
                )

            await self._swap_in(snapshot)

    async def replace_owner(self, owner_id: str, documents: list[dict]) -> None:
        """Refresh one user's process-local snapshot without disturbing other users."""
        async with self._write_lock:
            replacing = {document["document_id"] for document in documents}
            async with self.lock:
                snapshot = [
                    item for item in self.chunks if item.owner_id != owner_id and item.document_id not in replacing
                ]
            for document in documents:
                for index, content in enumerate(document["chunks"]):
                    if content.strip():
                        snapshot.append(
                            BM25Chunk(
                                chunk_id=f"{document['document_id']}-{index}",
                                document_id=document["document_id"],
                                owner_id=owner_id,
                                document_type=document["document_type"],
                                content=content.strip(),
                            )
                        )
            await self._swap_in(snapshot)

    async def delete_document(
        self,
        document_id: str,
    ) -> None:
        """从 BM25 索引中删除一个文档。"""

        async with self._write_lock:
            async with self.lock:
                snapshot = [item for item in self.chunks if item.document_id != document_id]
                had_document = len(snapshot) != len(self.chunks)

            if not had_document:
                return

            await self._swap_in(snapshot)

    async def _swap_in(
        self,
        chunks: list[BM25Chunk],
    ) -> None:
        """
        在线程池中构建新模型，构建完成后整体替换引用。

        调用方必须在读取更新基线前取得 _write_lock，并持有到发布结束。
        分词与建模不占用快照锁，因此检索可继续使用完整旧索引。
        所有新对象构建完成后才发布；失败或取消不会发布半成品。
        """

        snapshot = await _run_in_pool(_build_snapshot, chunks)
        # Atomic generation publication: searches retain the old snapshot until
        # all of its scoring/formatting finishes, even across an await/rebuild.
        async with self.lock:
            self._snapshot = snapshot
        logger.info("BM25 索引已更新，共%s 个 Chunk", len(chunks))

    async def search(
        self,
        *,
        query: str,
        owner_id: str | None = None,
        document_type: str | None = None,
        top_k: int = 5,
        allowed_document_ids: list[str] | None = None,
        public_document_ids: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Filter before scoring, preserving the single model's global IDF.

        Owner/public visibility is the primary boundary. The ready-document
        allowlist and requested type can only narrow it. A missing owner retains
        the existing trusted offline evaluation behavior, not an API bypass.
        """
        if top_k <= 0 or allowed_document_ids == []:
            return []
        async with self.lock:
            snapshot = self._snapshot
        if snapshot.model is None or not snapshot.chunks:
            return []
        # Tokenization, positional selection, scoring and sorting all run outside
        # the event loop and outside the snapshot lock.
        return await _run_in_pool(
            _search_snapshot,
            snapshot,
            query,
            owner_id,
            document_type,
            top_k,
            tuple(allowed_document_ids) if allowed_document_ids is not None else None,
            tuple(public_document_ids or ()),
        )

    @property
    def chunks(self) -> list[BM25Chunk]:
        return self._snapshot.chunks

    @property
    def model(self) -> BM25Okapi | None:
        return self._snapshot.model

    @property
    def tokenized_corpus(self) -> list[list[str]]:
        return self._snapshot.tokenized_corpus

    @property
    def chunk_count(self) -> int:
        """返回当前索引中的 Chunk 数量。"""

        return len(self.chunks)


def _build_snapshot(chunks: list[BM25Chunk]) -> BM25Snapshot:
    tokenized = _tokenize_all([chunk.content for chunk in chunks])
    model = _build_model(tokenized)
    owners: dict[str, set[int]] = {}
    documents: dict[str, set[int]] = {}
    types: dict[str, set[int]] = {}
    terms: dict[str, list[int]] = {}
    for position, chunk in enumerate(chunks):
        owners.setdefault(chunk.owner_id, set()).add(position)
        documents.setdefault(chunk.document_id, set()).add(position)
        types.setdefault(chunk.document_type, set()).add(position)
        for term in model.doc_freqs[position] if model is not None else ():
            terms.setdefault(term, []).append(position)
    lengths = np.array(model.doc_len if model is not None else [], dtype=np.int64)
    lengths.flags.writeable = False
    return BM25Snapshot(
        chunks,
        tokenized,
        model,
        {term: tuple(positions) for term, positions in terms.items()},
        lengths,
        {key: frozenset(value) for key, value in owners.items()},
        {key: frozenset(value) for key, value in documents.items()},
        {key: frozenset(value) for key, value in types.items()},
    )


def _document_positions(snapshot: BM25Snapshot, identifiers) -> set[int]:
    positions: set[int] = set()
    for identifier in identifiers:
        positions.update(snapshot.document_positions.get(identifier, ()))
    return positions


def _search_snapshot(snapshot, query, owner_id, document_type, top_k, allowed, published):
    started = time.monotonic()
    query_tokens = tokenize(query)
    if not query_tokens:
        return []
    positions = set()
    for term in set(query_tokens):
        positions.update(snapshot.term_positions.get(term, ()))
    if not positions:
        return []
    matched_count = len(positions)
    constraints = []
    if owner_id:
        visible = set(snapshot.owner_positions.get(owner_id, ()))
        visible.update(_document_positions(snapshot, published))
        constraints.append(visible)
    if allowed is not None:
        constraints.append(_document_positions(snapshot, allowed))
    if document_type:
        constraints.append(snapshot.type_positions.get(document_type, frozenset()))
    if constraints:
        constraints.sort(key=len)
        for constraint in constraints:
            positions.intersection_update(constraint)
    # Preserve the previous stable tie order, including negative BM25 scores.
    selected = sorted(positions)
    if not selected:
        return []
    scores = _batch_scores(snapshot, query_tokens, selected)
    ranked = heapq.nlargest(top_k, zip(scores, selected, strict=True), key=lambda item: item[0])
    logger.debug(
        "BM25 倒排定位：total=%s matched=%s scored=%s duration_ms=%.2f",
        len(snapshot.chunks),
        matched_count,
        len(selected),
        (time.monotonic() - started) * 1000,
    )
    return [
        {
            "document_id": snapshot.chunks[position].document_id,
            "document_type": snapshot.chunks[position].document_type,
            "content": snapshot.chunks[position].content,
            "score": round(float(score), 6),
            "source": "bm25",
        }
        for score, position in ranked[:top_k]
    ]


def _batch_scores(snapshot, query_tokens, selected):
    """rank_bm25's exact formula with the immutable generation's cached lengths.

    Keep corpus-wide IDF/avgdl and repeated query tokens. Only the selected
    document length slice is allocated per search, rather than a full-corpus array.
    """
    model = snapshot.model
    scores = np.zeros(len(selected))
    lengths = snapshot.document_lengths[selected]
    for term in query_tokens:
        frequencies = np.array([(model.doc_freqs[position].get(term) or 0) for position in selected])
        scores += (model.idf.get(term) or 0) * (
            frequencies * (model.k1 + 1) / (frequencies + model.k1 * (1 - model.b + model.b * lengths / model.avgdl))
        )
    return scores.tolist()


def _build_model(
    tokenized: list[list[str]],
) -> BM25Okapi | None:
    """按分词结果构造 BM25 模型（同步，供线程池调用）。"""

    if not tokenized:
        return None

    return BM25Okapi(tokenized)


def _tokenize_all(
    contents: list[str],
) -> list[list[str]]:
    """批量分词并复用缓存。"""

    return [tokenize(content) for content in contents]


def tokenize(text: str) -> list[str]:
    """
    对中文和英文技术文本进行简单分词。

    jieba 能处理中文，英文技术词统一转成小写。
    结果按文本缓存，避免重建索引时重复分词。
    """

    text = text.lower().strip()

    if not text:
        return []

    cached = _TOKEN_CACHE.get(text)
    if cached is not None:
        return cached

    tokens = [
        token.strip()
        for token in jieba.lcut(
            text,
            cut_all=False,
        )
        if token.strip()
        and re.search(
            r"[a-z0-9\u4e00-\u9fff]",
            token,
        )
    ]

    if len(_TOKEN_CACHE) >= _TOKEN_CACHE_LIMIT:
        _TOKEN_CACHE.clear()
    _TOKEN_CACHE[text] = tokens

    return tokens


bm25_service = BM25Service()
