"""Reproduction evidence and drift guards with isolated real PostgreSQL, no provider calls."""
import json
import uuid

import httpx
import pytest
from test_public_evaluation import config, dataset_file

from app.core.config import settings
from app.core.models import Document, DocumentParse, DocumentSearchIndex, User
from app.evaluation import reproducibility as repro
from app.evaluation import runner as module
from app.evaluation import scope as scope_module
from app.evaluation.runner import EvaluationRunner
from app.evaluation.scope import EvaluationSnapshotChanged, prepare_evaluation_scope, validate_scope_access
from app.services.document_pipeline import PIPELINE_VERSION, Block, build_chunks_legacy
from app.services.execution_manifest import fingerprint
from app.services.knowledge_index import knowledge_index_service


async def corpus(db, monkeypatch, tmp_path):
    monkeypatch.setattr(scope_module, 'AsyncSessionLocal', db)
    owner, identifier = uuid.uuid4(), uuid.uuid4()
    blocks = [Block(text='资料介绍如何使用向量检索和关键词检索，合并后进行重排。')]
    async with db() as s:
        s.add(User(id=owner, username=owner.hex[:20], password_hash=uuid.uuid4().hex))
        await s.flush()
        s.add(Document(id=identifier, owner_id=owner, document_type='knowledge', visibility='public',
            status='ready', filename='fixture.md', minio_object_key=identifier.hex, file_hash='a'*64))
        await s.flush()
        s.add(DocumentParse(document_id=identifier, pipeline_version=PIPELINE_VERSION, text=blocks[0].text,
            blocks=[b.__dict__ for b in blocks], chunks=build_chunks_legacy(blocks, 800, 100)))
        s.add(DocumentSearchIndex(document_id=identifier, signature=knowledge_index_service.signature(), status='ready'))
        await s.commit()
    path = dataset_file(tmp_path)
    conf = config(path)
    return owner, identifier, path, conf, await prepare_evaluation_scope(owner_id=str(owner), config=conf)


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['text', 'chunks', 'index'])
async def test_content_or_index_change_is_detected_even_if_document_id_and_file_hash_stay_same(db, monkeypatch, tmp_path, change):
    owner, identifier, path, conf, bound = await corpus(db, monkeypatch, tmp_path)
    await validate_scope_access(bound)
    assert bound.corpus_documents[0]['chunks_sha256'] and bound.dataset_sha256
    async with db() as s:
        if change == 'index':
            row = await s.get(DocumentSearchIndex, identifier)
            row.signature = 'b'*64
        else:
            row = await s.get(DocumentParse, identifier)
            if change == 'text':
                row.text = '原文已修改，既有分块没有同步更新。'
            else:
                row.chunks = [{'content': '分块内容已替换'}]
        await s.commit()
    with pytest.raises(EvaluationSnapshotChanged):
        await validate_scope_access(bound)


@pytest.mark.asyncio
async def test_dataset_edit_between_enqueue_and_run_stops_before_any_model_request(db, monkeypatch, tmp_path):
    owner, identifier, path, conf, bound = await corpus(db, monkeypatch, tmp_path)
    value = json.loads(path.read_text())
    value['test_cases'][0]['ground_truth'] = '新版本参考答案'
    path.write_text(json.dumps(value))
    monkeypatch.setattr(module.evaluation_llm, 'validate_configuration', lambda: None)
    monkeypatch.setattr(module.ragas_metrics, 'ensure_available', lambda: None)
    async def unexpected(*args, **kwargs):
        pytest.fail('dataset drift must stop before model or artifact requests')
    monkeypatch.setattr(module.rag_executor, 'execute', unexpected)
    monkeypatch.setattr(module, 'local_model_artifacts', unexpected)
    with pytest.raises(EvaluationSnapshotChanged):
        await EvaluationRunner(conf, owner_id=str(owner), scope=bound).run()


@pytest.mark.asyncio
async def test_local_artifact_lookup_reports_provider_digest_without_loading_weights(monkeypatch):
    monkeypatch.setattr(settings, 'EMBEDDING_PROVIDER', 'ollama')
    monkeypatch.setattr(settings, 'OLLAMA_BASE_URL', 'http://127.0.0.1:11434')
    monkeypatch.setattr(settings, 'OLLAMA_EMBEDDING_MODEL', 'fixture-model:latest')
    monkeypatch.setattr(settings, 'RERANKER_PROVIDER', 'bge')
    requested = []
    def handler(request):
        requested.append((request.method, request.url.path))
        return httpx.Response(200, json={'models':[{'name':'fixture-model:latest','digest':'d'*64}]})
    factory = httpx.AsyncClient
    monkeypatch.setattr(repro.httpx, 'AsyncClient', lambda **kwargs: factory(transport=httpx.MockTransport(handler), **kwargs))
    artifacts = await repro.local_model_artifacts()
    assert requested == [('GET','/api/tags')]
    assert artifacts['embedding']['digest'] == 'sha256:'+'d'*64
    assert artifacts['embedding']['verification'] == 'ollama_reported_manifest'
    assert repro.artifact_drift(artifacts, {'embedding':{'digest':'sha256:'+'e'*64}})
    assert not repro.artifact_drift(artifacts, {'embedding':{'digest':None}})


def test_refactored_chat_and_acceptance_modules_are_part_of_runtime_fingerprint():
    value = repro.runtime_snapshot()
    assert 'services/chat_delivery.py' in value['execution']['runtime']
    assert 'skills/contracts.py' in value['execution']['runtime']
    assert len(fingerprint(value)) == 64
    assert not any('KEY' in k or 'URL' in k for k in value['execution']['models'])


@pytest.mark.asyncio
async def test_a_fatal_snapshot_change_cancels_other_cases_without_changing_dataset_order(monkeypatch, tmp_path):
    import asyncio

    from app.evaluation.dataset import TestDataset as Dataset
    from app.evaluation.scope import EvaluationScope
    path = dataset_file(tmp_path)
    conf = config(path)
    owner = str(uuid.uuid4())
    runner = EvaluationRunner(conf, owner_id=owner, scope=EvaluationScope(owner, ()))
    runner.test_dataset = Dataset.model_validate_json(path.read_text())
    started, cancelled = asyncio.Event(), asyncio.Event()
    async def fatal(*, test_case, **kwargs):
        if test_case.query.endswith('0'):
            await started.wait()
            raise EvaluationSnapshotChanged('fixture drift')
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
    monkeypatch.setattr(runner, '_bounded_test_case', fatal)
    async with asyncio.timeout(3):
        with pytest.raises(EvaluationSnapshotChanged):
            await runner._evaluate_config(conf.baseline)
    assert cancelled.is_set()
    async def unordered(*, test_case, **kwargs):
        await asyncio.sleep((3-int(test_case.query[-1]))*.002)
        return {'query': test_case.query, 'status': 'success', 'metrics': {}}
    monkeypatch.setattr(runner, '_bounded_test_case', unordered)
    result = await runner._evaluate_config(conf.baseline)
    assert [row['query'] for row in result.results] == [case.query for case in runner.test_dataset.test_cases]
