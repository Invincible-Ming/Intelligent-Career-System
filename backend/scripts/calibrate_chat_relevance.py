"""Local Qwen-only relevance cutoff development check; never calls a cloud LLM."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))
os.chdir(BACKEND)

from sqlalchemy import func, select

from app.core.config import settings
from app.core.database import AsyncSessionLocal, close_database
from app.core.models import Document, DocumentParse
from app.services.chat_prefetch import select_confident
from app.services.document_access import public_document_clause
from app.services.execution_manifest import fingerprint
from app.services.local_models import close_local_models, rerank_qwen
from app.services.redis_pool import close_pool
from app.services.rerank_cache import model_identity

# Explicit cross-topic controls, not labels for every other article or retrieved
# passage. Similar-topic passages remain unlabelled rather than guessed negative.
NEGATIVES = [
    (1, 12),
    (0, 6),
    (3, 10),
    (2, 12),
    (7, 16),
    (6, 1),
    (5, 14),
    (4, 15),
    (10, 1),
    (17, 3),
    (1, 16),
    (0, 10),
    (2, 3),
    (15, 14),
    (13, 0),
    (12, 4),
    (0, 10),
    (3, 6),
    (4, 12),
    (10, 1),
]
SOURCE_ALIASES = {"113-分布式锁的三种实现与失效场景.md": "113-分布式锁的三种实现与陷阱.md"}


def metrics(cases, minimum, ratio):
    tp = fp = fn = tn = empty = 0
    for case in cases:
        rows = case["candidates"]
        kept = {r["id"] for r in select_confident(rows, min_score=minimum, keep_ratio=ratio, top_k=len(rows))}
        empty += not kept
        for row in rows:
            selected = row["id"] in kept
            if row["relevant"]:
                tp += selected
                fn += not selected
            else:
                fp += selected
                tn += not selected
    return {
        "kept_positive": tp,
        "missed_positive": fn,
        "kept_negative": fp,
        "rejected_negative": tn,
        "empty_queries": empty,
        "precision": tp / (tp + fp) if tp + fp else 0,
        "positive_retention": tp / (tp + fn) if tp + fn else 0,
    }


def recommend(cases, baseline):
    training = [c for c in cases if c["split"] == "calibration"]
    heldout = [c for c in cases if c["split"] == "holdout"]
    grid = []
    for minimum in sorted({baseline[0], 0.001, 0.005, 0.01, 0.02, 0.03, 0.05, 0.1, 0.2}):
        for ratio in sorted({baseline[1], 0, 0.1, 0.15, 0.2, 0.3, 0.5, 0.7, 0.9}):
            score = metrics(training, minimum, ratio)
            grid.append({"min_score": minimum, "keep_ratio": ratio, "calibration": score})
    # Retain positive evidence first. Equivalent policies prefer the existing
    # configuration, avoiding arbitrary stricter cutoffs on easy negatives.
    best = min(
        grid,
        key=lambda r: (
            r["calibration"]["missed_positive"],
            r["calibration"]["kept_negative"],
            abs(r["min_score"] - baseline[0]) + abs(r["keep_ratio"] - baseline[1]),
        ),
    )
    old_test = metrics(heldout, *baseline)
    new_test = metrics(heldout, best["min_score"], best["keep_ratio"])
    acceptable = (
        new_test["missed_positive"] <= old_test["missed_positive"]
        and new_test["kept_negative"] <= old_test["kept_negative"]
    )
    return {
        "baseline": {
            "min_score": baseline[0],
            "keep_ratio": baseline[1],
            "calibration": metrics(training, *baseline),
            "holdout": old_test,
        },
        "recommendation": {**best, "holdout": new_test, "holdout_non_regression": acceptable},
        "grid": grid,
    }


async def run():
    if settings.RERANKER_PROVIDER != "qwen" or urlsplit(settings.QWEN_RERANK_URL).hostname not in (
        "localhost",
        "127.0.0.1",
        "::1",
    ):
        raise ValueError("此脚本只允许当前本机 Qwen 重排，不调用云端，也不切换或下载模型")
    source = BACKEND / "app/evaluation/public_regression_20.json"
    data = json.loads(source.read_text())["test_cases"]
    async with AsyncSessionLocal() as session:
        for index, case in enumerate(data):
            name = case["metadata"]["source_article"]
            name = SOURCE_ALIASES.get(name, name)
            for reference in case["reference_contexts"]:
                found = await session.scalar(
                    select(Document.id)
                    .join(DocumentParse, DocumentParse.document_id == Document.id)
                    .where(
                        public_document_clause(),
                        Document.filename == name,
                        func.strpos(
                            func.regexp_replace(DocumentParse.text, r"\s", "", "g"), re.sub(r"\s+", "", reference)
                        )
                        > 0,
                    )
                    .limit(1)
                )
                if not found:
                    raise ValueError(f"开发题 {index} 的参考正文与当前公共原文不匹配，停止校准")
    identity = fingerprint(model_identity())
    texts = ["\n\n".join(case["reference_contexts"]) for case in data]
    samples = []
    for index, case in enumerate(data):
        rows = [{"id": n, "content": texts[n], "relevant": n == index} for n in (index, *NEGATIVES[index])]
        ranked = await rerank_qwen(case["query"], rows, len(rows))
        samples.append(
            {
                "query_hash": hashlib.sha256(case["query"].encode()).hexdigest(),
                "split": "holdout" if index % 4 == 3 else "calibration",
                "candidates": [
                    {k: r[k] for k in ("id", "score", "relevant")}
                    | {
                        "content": "labelled-reference",
                        "content_hash": hashlib.sha256(r["content"].encode()).hexdigest(),
                    }
                    for r in ranked
                ],
            }
        )
        print(json.dumps({"scored_queries": index + 1, "total": len(data)}), flush=True)
    if fingerprint(model_identity()) != identity:
        raise RuntimeError("评分期间模型版本改变，不能使用本次校准结果")
    negative_only = [{**case, "candidates": [r for r in case["candidates"] if not r["relevant"]]} for case in samples]
    baseline = (settings.CHAT_PREFETCH_MIN_SCORE, settings.CHAT_PREFETCH_KEEP_RATIO)
    return {
        "schema_version": 1,
        "dataset_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "model_fingerprint": identity,
        "labels": "source_grounded_draft_positives_and_explicit_cross_topic_controls",
        "scope": "15题校准+5题留出；受控正负例开发对照，不是完整召回候选标注，也不代表线上准确率。",
        **recommend(samples + negative_only, baseline),
        "samples": samples,
        "positive_missing_controls": {
            "description": "从同组受控候选移除正例，模拟正例未召回；不代表原知识库没有答案。",
            "baseline": metrics(negative_only, *baseline),
        },
    }


async def main(args):
    try:
        result = await run()
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with open(args.output, "w", opener=lambda path, flags: os.open(path, flags, 0o600)) as output:
            json.dump(result, output, ensure_ascii=False, indent=2)
        print(json.dumps({k: result[k] for k in ("baseline", "recommendation", "scope")}, ensure_ascii=False))
    finally:
        await close_local_models()
        await close_pool()
        await close_database()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("evaluation_reports/relevance_calibration/controlled.json"))
    asyncio.run(main(parser.parse_args()))
