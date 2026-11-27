"""Query windows preserve exact source text and existing envelope budgets."""

import hashlib
import json
import random

import pytest

from app.services.chat_evidence import ChatEvidence
from app.services.chat_prefetch import fit_reference_message
from app.services.retrieval_context import select_reference, window_span


def row(text, **metadata):
    return {
        "document_id": "fixture",
        "content": text,
        "source": "hybrid_reranked",
        "score": 0.8,
        "chunk_metadata": {"title": "公开测试文档", "visibility": "public", **metadata},
    }


def test_answer_at_tail_is_retained_as_contiguous_original_text():
    text = (
        "背景资料与常规介绍。" * 65 + "幂等键用于防止重复执行，必须在任务提交前持久化。" + "具体实施需结合事务。" * 12
    )
    result = select_reference(row(text), "幂等键如何防止重复执行？")
    assert "必须在任务提交前持久化" not in text[:600]
    assert "幂等键用于防止重复执行" in result["content"]
    meta = result["chunk_metadata"]
    assert result["content"] == text[meta["context_start"] : meta["context_end"]]
    assert len(result["content"]) <= 600 and meta["truncated"]


def test_no_keyword_keeps_legacy_prefix_and_unicode_never_breaks_offsets():
    text = "开头资料。" + "中文内容🌱。" * 150
    result = select_reference(row(text), "unmatched-code")
    assert result["content"] == text[:600]
    assert result["chunk_metadata"]["context_start"] == 0
    text = "İ开始。" + "文字" * 400 + "ASR语音转写" + "结尾" * 20
    result = select_reference(row(text), "ASR")
    meta = result["chunk_metadata"]
    assert result["content"] == text[meta["context_start"] : meta["context_end"]]


def test_short_child_can_use_verified_parent_and_does_not_claim_neighbor_page_numbers():
    body = "任务成功后必须先提交结果，再确认消息。"
    prefix = "章节：消息幂等\n"
    parent = "这是父段前文。" * 80 + body + "确认失败时允许重试，必须使用幂等键去重。" + "后续解释。" * 100
    left = parent.index(body)
    item = row(
        prefix + body,
        parent_start=left,
        parent_end=left + len(body),
        parent_context_start=0,
        retrieved_content_sha256=hashlib.sha256((prefix + body).encode()).hexdigest(),
        page_start=2,
        page_end=2,
    )
    item["parent_context"] = parent
    selected = select_reference(item, "结果提交后如何确认消息和幂等键去重？")
    assert body in selected["content"] and "必须使用幂等键去重" in selected["content"]
    assert "parent_context" not in selected
    meta = selected["chunk_metadata"]
    assert meta["context_source"] == "parent" and meta["context_pages_unverified"]
    assert "page_start" not in meta and meta["hit_page_start"] == 2
    assert parent[meta["context_start"] : meta["context_end"]] == selected["content"]
    shorter = select_reference(selected, "幂等键", max_chars=150)
    assert (
        shorter["content"]
        == parent[shorter["chunk_metadata"]["context_start"] : shorter["chunk_metadata"]["context_end"]]
    )


def test_unverified_or_mismatched_parent_is_not_used():
    item = row("原始子片段", parent_start=0, parent_end=6, parent_context_start=0)
    item["parent_context"] = "无法证实来自当前子片段的正文。"
    assert select_reference(item, "正文")["content"] == "原始子片段"
    item["chunk_metadata"]["retrieved_content_sha256"] = hashlib.sha256(item["content"].encode()).hexdigest()
    assert select_reference(item, "正文")["content"] == "原始子片段"


@pytest.mark.parametrize("budget", [500, 900, 1500, 3000])
def test_json_utf8_budget_and_registered_citations_match_exactly_sent_text(budget):
    text = "一般背景资料。" * 95 + "ASR采用幂等请求标识，避免重复执行。" + "结果需要持久化。" * 30
    evidence = ChatEvidence()
    message, rows = fit_reference_message("ASR如何避免重复执行？", [row(text)], evidence, max_bytes=budget)
    if rows:
        assert len(message.encode()) <= budget
        content = json.loads(message)["references"][0]["content"]
        assert content == rows[0]["content"] == evidence.sources[0]["excerpt"]
        assert content in text and "ASR" in content
        assert evidence.sources[0]["content_sha256"] == hashlib.sha256(content.encode()).hexdigest()
    else:
        assert message == "ASR如何避免重复执行？" and not evidence.sources


def test_sweep_finds_maximum_distinct_keyword_coverage_under_a_required_hit():
    rng = random.Random(9)  # noqa: S311 - deterministic test data, not credentials
    for _ in range(20):
        text = "".join(rng.choice(["a", "b", "c", "d", "x", " "]) for _ in range(160))
        left, right = window_span(text, "ab cd", 40, required=(60, 70))
        assert right - left == 40 and left <= 60 and right >= 70

        def score(start, content=text):
            return sum(2 for term in ("ab", "cd") if term in content[start : start + 40])

        assert score(left) == max(score(i) for i in range(30, 61))
