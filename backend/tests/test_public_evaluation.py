"""Public evaluation isolation, fair retrieval and bounded background execution."""
import asyncio
import json
import os
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi import BackgroundTasks, FastAPI
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.core.limits import InvocationBudget, invocation_budget
from app.core.models import AuthSession, CreditEntry, CreditWallet, Document, DocumentParse, DocumentSearchIndex, User
from app.evaluation import api
from app.evaluation import scope as scope_module
from app.evaluation.config import ExperimentConfig
from app.evaluation.dataset import TestDataset as Dataset
from app.evaluation.executor import rag_executor
from app.evaluation.runner import EvaluationRunner
from app.evaluation.scope import EvaluationScope, prepare_evaluation_scope
from app.evaluation.wiki_comparison import PassageMatch
from app.services.document_pipeline import PIPELINE_VERSION, Block, build_chunks_legacy


def config(path, **overrides):
    return ExperimentConfig(experiment_name="public-test", test_dataset_path=str(path),
                            baseline={"name": "bm25", "search": {"search_mode": "bm25", "enable_reranker": False}},
                            **overrides)


def dataset_file(tmp_path):
    target = tmp_path / "dataset.json"
    target.write_text(json.dumps({"name": "test", "test_cases": [
        {"query": "问题" + str(n), "ground_truth": "回答"} for n in range(4)
    ]}), encoding="utf-8")
    return target


def test_shipped_public_datasets_have_grounded_references():
    root = Path(__file__).resolve().parents[1]
    source_root = root.parent / "knowledge_packs_drafts"
    cases = None
    if source_root.is_dir():
        import importlib.util
        spec = importlib.util.spec_from_file_location("public_eval_builder", root / "scripts/build_public_eval_dataset.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        cases = module.build_cases(source_root)
    for count in (3, 20):
        data = Dataset.model_validate_json((root / f"app/evaluation/public_regression_{count}.json").read_text())
        assert data.required_document_scope == "public"
        assert data.reference_status == "source_grounded_draft"
        assert len(data.test_cases) == count
        assert len({case.metadata["source_article"] for case in data.test_cases}) == count
        assert all(not case.alternative_evidence for case in data.test_cases)
        if cases is not None:
            assert [case.model_dump(exclude={'alternative_evidence'}) for case in data.test_cases] == cases[:count]
    if cases is not None:
        assert len({case["metadata"]["source_article"] for case in cases}) == 20


def test_holdout_022_accepts_its_verified_alternative_without_replacing_primary_evidence():
    path = Path(api.__file__).with_name('public_holdout_60.json')
    cases = Dataset.model_validate_json(path.read_bytes()).test_cases
    case = next(case for case in cases if case.metadata['case_id'] == 'holdout-022')
    alternative, = case.alternative_evidence
    expected = PassageMatch.from_case(case, {
        case.metadata['source_sha256']: 'primary', alternative.source_sha256: 'alternative',
    })

    assert expected({'document_id': 'primary', 'content': case.reference_contexts[0]})
    assert expected({'document_id': 'alternative', 'content': '## 原文\n' + alternative.passage})
    assert not expected({'document_id': 'alternative', 'content': '仅提及 SLI 和 SLO'})
    assert not expected({'document_id': 'other', 'content': alternative.passage})


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("RUN_TTS_DB_TESTS") != "1", reason="Isolated PostgreSQL opt-in")
async def test_scope_uses_other_owners_public_documents_and_excludes_private(db, monkeypatch, tmp_path):
    monkeypatch.setattr(scope_module, "AsyncSessionLocal", db)
    owner, publisher, public_id, private_id = (uuid.uuid4() for _ in range(4))
    content = "RAG 文档通过关键词和向量混合检索，融合后重排。"
    blocks = [Block(text=content)]
    chunks = build_chunks_legacy(blocks, 800, 100)
    async with db() as s:
        for who in (owner, publisher):
            s.add(User(id=who, username="eval_" + who.hex[:20], password_hash=uuid.uuid4().hex, is_active=True))
        await s.flush()
        for identifier, who, visibility in ((public_id, publisher, "public"), (private_id, owner, "private")):
            s.add(Document(id=identifier, owner_id=who, visibility=visibility, document_type="knowledge",
                           filename="article.md", minio_object_key=identifier.hex, status="ready"))
        await s.flush()
        for identifier in (public_id, private_id):
            s.add(DocumentParse(document_id=identifier, pipeline_version=PIPELINE_VERSION, text=content,
                                blocks=[block.__dict__ for block in blocks], chunks=chunks))
            s.add(DocumentSearchIndex(document_id=identifier, status="ready",
                                      signature=api.knowledge_index_service.signature()))
        await s.commit()
    c = config(dataset_file(tmp_path), document_scope="public")
    bound = await prepare_evaluation_scope(owner_id=str(owner), config=c)
    assert bound.document_ids == bound.public_document_ids == (str(public_id),)
    await scope_module.validate_scope_access(bound)
    async with db() as s:
        document = await s.get(Document, public_id)
        document.visibility = "private"
        await s.commit()
    with pytest.raises(ValueError, match="取消公开"):
        await scope_module.validate_scope_access(bound)


@pytest.mark.asyncio
async def test_public_acl_and_equal_candidate_counts_reach_every_search(monkeypatch):
    owner, public = str(uuid.uuid4()), str(uuid.uuid4())
    seen = []

    async def search(**kwargs):
        seen.append(kwargs)
        return [{"content": "片段" + str(n)} for n in range(20)]

    async def embed(_):
        return [1.0]

    async def rerank(**kwargs):
        assert len(kwargs["results"]) == 20
        return kwargs["results"][:kwargs["top_k"]]

    from app.evaluation import executor
    for service in (executor.milvus_service, executor.bm25_service):
        monkeypatch.setattr(service, "search", search)
    monkeypatch.setattr(executor.bailian_service, "embed_query", embed)
    monkeypatch.setattr(executor.reranker_service, "rerank", rerank)
    from app.evaluation.config import EvaluationConfig
    for mode, reranking in [("bm25", False), ("dense", False), ("hybrid", False), ("hybrid", True)]:
        result = await rag_executor._retrieve(query="query", config=EvaluationConfig(name=mode,
            search={"search_mode": mode, "enable_reranker": reranking}), owner_id=owner,
            allowed_document_ids=[public], public_document_ids=[public], document_type="knowledge")
        assert len(result) == 5
    assert all(call["top_k"] == 20 and call["public_document_ids"] == [public] and
               call["allowed_document_ids"] == [public] and call["owner_id"] == owner for call in seen)


@pytest.mark.asyncio
async def test_runner_three_cases_four_groups_with_mock_models(monkeypatch, tmp_path):
    from app.evaluation import runner as module
    owner, public = str(uuid.uuid4()), str(uuid.uuid4())
    c = config(dataset_file(tmp_path), document_scope="public", case_limit=3, timeout_seconds=600,
               variants=[{"name": name, "search": {"search_mode": mode, "enable_reranker": rerank}}
                         for name, mode, rerank in [("dense", "dense", False), ("hybrid", "hybrid", False),
                                                   ("hybrid_rerank", "hybrid", True)]])
    seen, progress = [], []

    async def execute(**kwargs):
        assert invocation_budget.get().deadline > time.monotonic() + 590
        assert kwargs["public_document_ids"] == [public]
        seen.append(kwargs)
        return {"answer": "回答", "contexts": ["正文"], "retrieved_count": 1, "reflection_iterations": 0}

    async def metrics(**kwargs):
        return {"faithfulness": 1.0}

    async def access(_):
        return None

    async def on_progress(done, total):
        progress.append((done, total))

    monkeypatch.setattr(module.evaluation_llm, "validate_configuration", lambda: None)
    monkeypatch.setattr(module.ragas_metrics, "ensure_available", lambda: None)
    monkeypatch.setattr(module.ragas_metrics, "evaluate", metrics)
    monkeypatch.setattr(module.rag_executor, "execute", execute)
    monkeypatch.setattr(module, "validate_scope_access", access)
    runner = EvaluationRunner(c, owner_id=owner, scope=EvaluationScope(owner, (public,), (public,)), on_progress=on_progress)
    token = invocation_budget.set(InvocationBudget(time.monotonic() - 1, 0))
    try:
        report = await runner.run()
    finally:
        invocation_budget.reset(token)
    assert len(seen) == 12 and progress[-1] == (12, 12)
    assert all(item["summary"]["success"] == 3 for item in report["configs"])
    assert report["retrieval_scope"]["document_scope"] == "public"
    path = await runner.generate_html_report(str(tmp_path / "report.html"))
    assert "公共资料" in Path(path).read_text()
    runner.config_results["bm25"].results[0]["answer"] = '<script>alert("unsafe")</script>'
    path = await runner.generate_html_report(str(tmp_path / "report.html"))
    assert '<script>alert("unsafe")</script>' not in Path(path).read_text()
    assert "&lt;script&gt;" in Path(path).read_text()


@pytest.mark.asyncio
async def test_http_timeout_does_not_cancel_detached_experiment(monkeypatch, tmp_path):
    # Use a short middleware deadline instead of waiting 180 seconds in a test.
    import app.core.limits as limits
    from app.core.limits import SecurityLimitsMiddleware
    monkeypatch.setattr(limits, "operation_timeout", lambda path: .025)
    started, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def run(**kwargs):
        started.set()
        await release.wait()
        finished.set()

    monkeypatch.setattr(api, "run_experiment_background", run)
    app = FastAPI()
    app.add_middleware(SecurityLimitsMiddleware)

    @app.post("/test")
    async def start(tasks: BackgroundTasks):
        tasks.add_task(api.schedule_experiment)
        return {"started": True}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        result = await client.post("/test")
        assert result.status_code == 200
    await started.wait()
    await asyncio.sleep(.05)
    assert not finished.is_set()
    release.set()
    await asyncio.wait_for(finished.wait(), 1)
    await api.close_evaluations()


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("RUN_TTS_DB_TESTS") != "1", reason="Isolated PostgreSQL opt-in")
async def test_admin_api_start_list_and_status_are_owner_bound(db, monkeypatch, tmp_path):
    from app.security.auth import require_admin
    from app.services.experiment_store import ExperimentStore
    monkeypatch.setattr(settings, "EVALUATION_STORE_REDIS_ENABLED", False)
    monkeypatch.setattr(api, "experiment_store", ExperimentStore(directory=tmp_path / 'experiments'))
    monkeypatch.setattr(api.ragas_metrics, "ensure_available", lambda: None)
    from app.evaluation.llm import evaluation_llm
    monkeypatch.setattr(evaluation_llm, "validate_configuration", lambda: None)
    owner, other, public = (uuid.uuid4() for _ in range(3))
    actor = User(id=owner, username="eval-admin", password_hash=uuid.uuid4().hex, is_admin=True, is_active=True)
    ran = asyncio.Event()

    async def prepared(**kwargs):
        assert kwargs["config"].document_scope == "public"
        return EvaluationScope(str(owner), (str(public),), (str(public),))

    async def materialize(*args, **kwargs):
        assert kwargs["require_complete"] is False

    async def background(**kwargs):
        assert kwargs["scope"].public_document_ids == (str(public),)
        ran.set()

    monkeypatch.setattr(api, "prepare_evaluation_scope", prepared)
    monkeypatch.setattr(api.knowledge_index_service, "prepare_search", materialize)
    monkeypatch.setattr(api, "run_experiment_background", background)
    app = FastAPI()
    app.include_router(api.router, prefix="/api")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/api/evaluation/datasets")).status_code == 401
        app.dependency_overrides[require_admin] = lambda: actor
        datasets = (await client.get("/api/evaluation/datasets")).json()
        assert any(row["filename"] == "public_regression_3.json" for row in datasets)
        body = {"experiment_config": config("public_regression_3.json", document_scope="public", case_limit=3).model_dump()}
        response = await client.post("/api/evaluation/experiments", json=body)
        assert response.status_code == 200, response.text
        identifier = response.json()["experiment_id"]
        await asyncio.wait_for(ran.wait(), 1)
        assert (await client.get(f"/api/evaluation/experiments/{identifier}")).status_code == 200
        actor.id = other
        assert (await client.get(f"/api/evaluation/experiments/{identifier}")).status_code == 404
        assert (await client.get("/api/evaluation/experiments")).json() == []
    await api.close_evaluations()


@pytest.mark.asyncio
async def test_background_uses_independent_budget_and_records_progress(monkeypatch, tmp_path):
    from app.services.experiment_store import ExperimentStore
    monkeypatch.setattr(settings, "EVALUATION_STORE_REDIS_ENABLED", False)
    monkeypatch.setattr(settings, "ANALYSIS_TOTAL_TIMEOUT", .001)
    store = ExperimentStore(directory=tmp_path / 'experiments')
    monkeypatch.setattr(api, "experiment_store", store)
    owner = str(uuid.uuid4())
    c = config(dataset_file(tmp_path), experiment_timeout_seconds=60)

    class Runner:
        def __init__(self, *args, on_progress, **kwargs):
            self.on_progress = on_progress

        async def run(self):
            assert invocation_budget.get().deadline > time.monotonic() + 59
            await asyncio.sleep(.02)
            await self.on_progress(1, 2)

        async def generate_html_report(self):
            return str(tmp_path / "mock-report.html")

    monkeypatch.setattr(api, "EvaluationRunner", Runner)
    await api.run_experiment_background(owner_id=owner, scope=EvaluationScope(owner, ()),
                                        experiment_id="mock-background", experiment_config=c)
    status = await store.get(owner_id=owner, experiment_id="mock-background")
    assert status["status"] == "completed" and status["progress"] == 1


@pytest.mark.asyncio
async def test_timed_out_cases_are_failures_not_fake_success_scores(monkeypatch, tmp_path):
    from app.evaluation import runner as module
    owner = str(uuid.uuid4())
    monkeypatch.setattr(module.evaluation_llm, "validate_configuration", lambda: None)
    monkeypatch.setattr(module.ragas_metrics, "ensure_available", lambda: None)

    async def execute(**kwargs):
        return {"answer": "回答", "contexts": ["正文"], "retrieved_count": 1, "reflection_iterations": 0}

    async def metrics(**kwargs):
        raise TimeoutError()

    async def access(_):
        return None

    monkeypatch.setattr(module.rag_executor, "execute", execute)
    monkeypatch.setattr(module.ragas_metrics, "evaluate", metrics)
    monkeypatch.setattr(module, "validate_scope_access", access)
    runner = EvaluationRunner(config(dataset_file(tmp_path)), owner_id=owner, scope=EvaluationScope(owner, ()))
    report = await runner.run()
    result = report["configs"][0]
    assert result["summary"]["success"] == 0 and result["summary"]["failure"] == 4
    assert result["metric_stats"]["faithfulness"]["n"] == 0
    assert all(row["status"] == "timeout" and "metrics" not in row for row in result["results"])


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("RUN_TTS_DB_TESTS") != "1", reason="Isolated PostgreSQL opt-in")
async def test_zero_credit_admin_evaluation_is_free_but_auth_and_business_billing_remain(db, monkeypatch, tmp_path):
    from sqlalchemy import func, select

    from app.security import auth
    from app.services import credits
    from app.services.experiment_store import ExperimentStore

    monkeypatch.setattr(credits, "AsyncSessionLocal", db)
    monkeypatch.setattr(settings, "EVALUATION_STORE_REDIS_ENABLED", False)
    store = ExperimentStore(directory=tmp_path / 'experiments')
    monkeypatch.setattr(api, "experiment_store", store)
    monkeypatch.setattr(api.ragas_metrics, "ensure_available", lambda: None)
    from app.evaluation.llm import evaluation_llm
    monkeypatch.setattr(evaluation_llm, "validate_configuration", lambda: None)

    async def no_limits(*args, **kwargs):
        return None

    monkeypatch.setattr(auth, "consume_limits", no_limits)
    admin_id, member_id, public_id = (uuid.uuid4() for _ in range(3))
    tokens = {admin_id: uuid.uuid4().hex, member_id: uuid.uuid4().hex}
    async with db() as session:
        for who in tokens:
            session.add(User(id=who, username="eval_" + who.hex[:20], password_hash=uuid.uuid4().hex,
                             is_active=True, is_admin=who == admin_id))
        await session.flush()
        for who, token in tokens.items():
            session.add(AuthSession(user_id=who, token_hash=auth.token_hash(token),
                                    expires_at=datetime.now(UTC) + timedelta(minutes=5)))
            session.add(CreditWallet(user_id=who, balance_units=0, reserved_units=0))
        await session.commit()

    async def prepare(**kwargs):
        assert kwargs["owner_id"] == str(admin_id)
        return EvaluationScope(str(admin_id), (str(public_id),), (str(public_id),))

    monkeypatch.setattr(api, "prepare_evaluation_scope", prepare)
    monkeypatch.setattr(api.knowledge_index_service, "prepare_search", no_limits)
    model_attempts = []

    class Runner:
        def __init__(self, *args, **kwargs):
            pass

        async def run(self):
            assert credits.credit_actor.get() is None
            charge = await credits.ModelCharge.begin("mock-evaluator", [{"content": "问题"}], 8192)
            assert charge.entry_id is None
            charge.record(usage={"prompt_tokens": 10, "completion_tokens": 5}, output="模拟回答")
            await charge.finish()
            model_attempts.append("evaluation")

        async def generate_html_report(self):
            return str(tmp_path / "mock-report.html")

    monkeypatch.setattr(api, "EvaluationRunner", Runner)
    app = FastAPI()
    app.include_router(api.router, prefix="/api")
    body = {"experiment_config": config("public_regression_3.json", document_scope="public").model_dump()}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.post("/api/evaluation/experiments", json=body)).status_code == 401
        result = await client.post("/api/evaluation/experiments", json=body,
                                   headers={"Authorization": "Bearer " + tokens[member_id]})
        assert result.status_code == 403
        assert model_attempts == []
        result = await client.post("/api/evaluation/experiments", json=body,
                                   headers={"Authorization": "Bearer " + tokens[admin_id]})
        assert result.status_code == 200, result.text
        await asyncio.gather(*list(api._running_tasks))
        status = await store.get(owner_id=str(admin_id), experiment_id=result.json()["experiment_id"])
        assert status["status"] == "completed" and model_attempts == ["evaluation"]

    # An inherited ordinary operation's billing actor is restored after the task.
    with credits.billing_scope(admin_id, "chat"):
        actor = credits.credit_actor.get()
        await api.run_experiment_background(owner_id=str(admin_id), scope=EvaluationScope(str(admin_id), ()),
                                            experiment_id="context-restore", experiment_config=config(dataset_file(tmp_path)))
        assert credits.credit_actor.get() is actor
        with pytest.raises(credits.InsufficientCredits):
            await credits.ModelCharge.begin("mock-chat", [{"content": "问题"}], 20)

    async with db() as session:
        assert (await session.get(CreditWallet, admin_id)).balance_units == 0
        assert await session.scalar(select(func.count()).select_from(CreditEntry)) == 0
        wallet = await session.get(CreditWallet, admin_id)
        wallet.balance_units = 1000  # Isolated test schema only.
        await session.commit()
    with credits.billing_scope(admin_id, "chat"):
        charge = await credits.ModelCharge.begin("mock-chat", [{"content": "问题"}], 20)
        assert charge.entry_id is not None
        charge.record(usage={"prompt_tokens": 10, "completion_tokens": 5}, output="模拟回答")
        await charge.finish()
    async with db() as session:
        assert (await session.get(CreditWallet, admin_id)).balance_units == 985
        entries = (await session.scalars(select(CreditEntry))).all()
        assert len(entries) == 1 and entries[0].operation == "chat" and entries[0].delta_units == -15
    await api.close_evaluations()
