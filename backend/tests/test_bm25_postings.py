"""Posting lookup must preserve rank_bm25 scores, visibility and snapshot isolation."""

import asyncio
import random

import numpy as np
import pytest

from app.services import bm25_service as module
from app.services.bm25_service import BM25Chunk, BM25Service, _batch_scores, _build_snapshot, _search_snapshot


def reference(snapshot, query, owner, kind, top_k, allowed, published):
    tokens = module.tokenize(query)
    positions = [
        i
        for i, chunk in enumerate(snapshot.chunks)
        if (not owner or chunk.owner_id == owner or chunk.document_id in published)
        and (allowed is None or chunk.document_id in allowed)
        and (not kind or chunk.document_type == kind)
        and set(tokens).intersection(snapshot.model.doc_freqs[i])
    ]
    scores = snapshot.model.get_batch_scores(tokens, positions)
    ranked = sorted(zip(scores, positions, strict=True), key=lambda item: item[0], reverse=True)[:top_k]
    return [
        {
            "document_id": snapshot.chunks[i].document_id,
            "document_type": snapshot.chunks[i].document_type,
            "content": snapshot.chunks[i].content,
            "score": round(float(score), 6),
            "source": "bm25",
        }
        for score, i in ranked
    ]


@pytest.fixture
def words(monkeypatch):
    monkeypatch.setattr(module, "tokenize", lambda text: text.lower().split())


def test_scores_and_rankings_equal_library_across_visibility_and_query_cases(words):
    rng = random.Random(31)  # noqa: S311 - deterministic regression corpus
    vocabulary = ["common", "rare", "asr", "rag", "redis", "milvus", "java"]
    chunks = [
        BM25Chunk(
            str(i),
            f"doc-{i // 3}",
            f"owner-{i % 3}",
            "knowledge" if i % 2 else "resume",
            " ".join(rng.choices(vocabulary, k=rng.randrange(1, 30))),
        )
        for i in range(120)
    ]
    snapshot = _build_snapshot(chunks)
    for query in ("rare", "asr asr redis", "unknown", "", "common milvus java"):
        for owner in (None, "owner-0", "unknown-owner"):
            for kind in (None, "knowledge", "resume"):
                for allowed in (None, (), ("doc-0", "doc-5", "doc-8")):
                    for limit in (1, 5, 200):
                        published = ("doc-3", "doc-8")
                        actual = _search_snapshot(snapshot, query, owner, kind, limit, allowed, published)
                        assert actual == reference(snapshot, query, owner, kind, limit, allowed, published)
    selected = [0, 8, 24, 47]
    assert _batch_scores(snapshot, ["asr", "asr", "unknown"], selected) == snapshot.model.get_batch_scores(
        ["asr", "asr", "unknown"], selected
    )
    assert not snapshot.document_lengths.flags.writeable


def test_negative_scores_ties_and_postings_keep_original_order(words):
    snapshot = _build_snapshot([BM25Chunk(str(i), str(i), "own", "knowledge", "common") for i in range(12)])
    rows = _search_snapshot(snapshot, "common", "own", None, 5, None, ())
    assert [r["document_id"] for r in rows] == [str(i) for i in range(5)]
    assert all(r["score"] < 0 for r in rows)
    assert snapshot.term_positions["common"] == tuple(range(12))
    np.testing.assert_array_equal(snapshot.document_lengths, snapshot.model.doc_len)


@pytest.mark.asyncio
async def test_replacement_deletion_and_inflight_search_use_complete_generations(words, monkeypatch):
    service = BM25Service()
    await service.rebuild(
        [
            {"document_id": "old", "owner_id": "a", "document_type": "knowledge", "content": "old rare"},
            {"document_id": "other", "owner_id": "b", "document_type": "knowledge", "content": "secret rare"},
        ]
    )
    original = module._run_in_pool
    entered, release = asyncio.Event(), asyncio.Event()

    async def gated(function, *args):
        if function is module._search_snapshot and args[1] == "old":
            entered.set()
            await release.wait()
        return await original(function, *args)

    monkeypatch.setattr(module, "_run_in_pool", gated)
    running = asyncio.create_task(service.search(query="old", owner_id="a"))
    await entered.wait()
    await service.replace_owner("a", [{"document_id": "new", "document_type": "knowledge", "chunks": ["new rare"]}])
    release.set()
    assert [r["document_id"] for r in await running] == ["old"]
    assert await service.search(query="old", owner_id="a") == []
    assert [r["document_id"] for r in await service.search(query="new", owner_id="a")] == ["new"]
    assert await service.search(query="secret", owner_id="a") == []
    await service.delete_document("new")
    assert await service.search(query="new", owner_id="a") == []
    assert [r["document_id"] for r in await service.search(query="secret", owner_id="b")] == ["other"]
    await service.rebuild([])
    assert await service.search(query="rare") == []
