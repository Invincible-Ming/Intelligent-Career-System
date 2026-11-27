"""Web retries use durable owner-bound progress; no real model requests."""
import asyncio
import json
import uuid
from collections import Counter
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from fastapi import BackgroundTasks, HTTPException

from app.core.config import settings
from app.evaluation import api
from app.evaluation import runner as module
from app.evaluation.checkpoint import EvaluationCheckpoint
from app.evaluation.config import ExperimentConfig
from app.evaluation.metrics import RAGAS_METRIC_NAMES
from app.evaluation.runner import EvaluationRunner
from app.evaluation.scope import EvaluationScope
from app.evaluation.web_checkpoint import WebEvaluationFiles
from app.services.experiment_store import ExperimentStore


@pytest.fixture
def local_models(monkeypatch, tmp_path):
    calls = Counter()
    monkeypatch.setattr(settings, 'EVALUATION_STORE_REDIS_ENABLED', False)
    store = ExperimentStore(directory=tmp_path / 'experiments')
    monkeypatch.setattr(api, 'experiment_store', store)
    monkeypatch.setattr(module.evaluation_llm, 'validate_configuration', lambda: None)
    monkeypatch.setattr(module.ragas_metrics, 'ensure_available', lambda: None)
    async def access(*args, **kwargs):
        pass
    async def artifacts():
        return {'embedding': {'digest': 'fixed'}}
    async def execute(**kwargs):
        calls['generate'] += 1
        return {'answer': '已有回答：' + kwargs['query'], 'contexts': ['引用正文'],
                'retrieved_count': 1, 'reflection_iterations': 0}
    monkeypatch.setattr(module, 'validate_scope_access', access)
    monkeypatch.setattr(module, 'local_model_artifacts', artifacts)
    monkeypatch.setattr(module.rag_executor, 'execute', execute)
    monkeypatch.setattr(api.knowledge_index_service, 'prepare_search', access)
    @asynccontextmanager
    async def session():
        yield None
    from app.core import database
    monkeypatch.setattr(database, 'AsyncSessionLocal', session)
    # Server-owned dataset validation stays real; only model/DB calls are faked.
    config = ExperimentConfig(experiment_name='checkpoint-test', test_dataset_path='public_regression_3.json',
        case_limit=2, baseline={'name': 'baseline'}, max_concurrency=1)
    api.validate_dataset_path(config)
    owner = str(uuid.uuid4())
    scope = EvaluationScope(owner, (str(uuid.uuid4()),))
    async def prepare(**kwargs):
        return scope
    monkeypatch.setattr(api, 'prepare_evaluation_scope', prepare)
    # Keep generated reports within the fixture, never the user's report folder.
    original = EvaluationRunner.generate_html_report
    async def report(self, output_path=None):
        return await original(self, str(tmp_path / 'report.html'))
    monkeypatch.setattr(EvaluationRunner, 'generate_html_report', report)
    return store, owner, scope, config, calls


async def seeded(store, owner, config, *, status='running', identifier='experiment'):
    files = api.files_for(owner, identifier)
    lease = files.acquire()
    files.save_config(config)
    lease.close()
    await store.save(owner_id=owner, experiment_id=identifier, status={
        'status': status, 'progress': 0, 'checkpoint_enabled': True, 'experiment_name': config.experiment_name})
    return files


@pytest.mark.asyncio
async def test_web_retry_after_store_recreation_reuses_answers_cases_and_completed_metrics(local_models, monkeypatch):
    store, owner, scope, config, calls = local_models
    runners = []
    def create_runner(*args, **kwargs):
        runner = EvaluationRunner(*args, **kwargs)
        runners.append(runner)
        return runner
    monkeypatch.setattr(api, 'EvaluationRunner', create_runner)
    files = await seeded(store, owner, config)
    failed_once = False
    queries = []
    async def metrics(*, query, progress, **kwargs):
        nonlocal failed_once
        if query not in queries:
            queries.append(query)
        scores = progress.get('metrics') or {}
        for name in RAGAS_METRIC_NAMES:
            if name in scores:
                continue
            calls[query, name] += 1
            if len(queries) == 2 and query == queries[1] and name == 'faithfulness' and not failed_once:
                failed_once = True
                raise ValueError('模拟裁判解析失败')
            scores[name] = .8
            progress.save('metrics', scores)
        return scores
    monkeypatch.setattr(module.ragas_metrics, 'evaluate', metrics)
    await api.run_experiment_background(owner_id=owner, experiment_id='experiment', scope=scope, experiment_config=config)
    first = await store.get(owner_id=owner, experiment_id='experiment')
    assert first['success_count'] == 1 and first['failure_count'] == 1
    assert api.visible_status(first).can_retry
    report = __import__('pathlib').Path(first['report_path']).read_text()
    assert '模拟裁判解析失败' in report and '引用正文' in report and '已完成评分' in report
    assert files.progress.stat().st_mode & 0o777 == 0o600
    checkpoint = json.loads(files.progress.read_text())
    assert len(checkpoint['cases']) == 2 and calls['generate'] == 2
    finished = next(case for case in checkpoint['cases'].values() if 'result' in case)
    assert set(finished) == {'result'}

    # Simulate losing every in-memory status/cache after an API restart.
    restarted = ExperimentStore(directory=store.directory)
    monkeypatch.setattr(api, 'experiment_store', restarted)
    actor = SimpleNamespace(id=uuid.UUID(owner))
    tasks = BackgroundTasks()
    result = await api.retry_experiment(actor, 'experiment', tasks)
    assert result.status == 'running' and result.attempt == 2
    assert not files.available()
    with pytest.raises(HTTPException) as duplicate:
        await api.retry_experiment(actor, 'experiment', BackgroundTasks())
    assert duplicate.value.status_code == 409
    await tasks()
    await asyncio.gather(*list(api._running_tasks))
    last = await restarted.get(owner_id=owner, experiment_id='experiment')
    assert runners[1].resume_checkpoint and runners[1].checkpoint.resumed
    assert last['success_count'] == 2 and last['failure_count'] == 0
    assert not api.visible_status(last).can_retry
    assert calls['generate'] == 2  # Neither answer was generated again.
    assert calls[queries[0], 'faithfulness'] == 1  # Whole successful case reused.
    assert calls[queries[1], 'context_precision'] == 1
    assert calls[queries[1], 'context_recall'] == 1
    assert calls[queries[1], 'faithfulness'] == 2  # Only the failed metric repeated.
    assert calls[queries[1], 'answer_relevancy'] == 1
    assert files.available()


def test_large_legacy_checkpoint_compacts_successes_and_retains_pending_progress(tmp_path):
    path = tmp_path / 'progress.json'
    manifest = {'fixture': 1}
    checkpoint = EvaluationCheckpoint(path, manifest)
    success = {'status': 'success', 'answer': '已有回答', 'metrics': {'faithfulness': .8}}
    pending = {'rag_result': {'answer': '待评分'}, 'metrics': {'context_recall': .9}}
    legacy = checkpoint.data
    legacy['cases'] = {
        'completed': {'result': success, 'retrieval_bundle': 'x' * (16 * 1024 * 1024)},
        'incomplete': pending,
    }
    path.write_text(json.dumps(legacy), encoding='utf-8')
    assert path.stat().st_size > 16 * 1024 * 1024

    resumed = EvaluationCheckpoint(path, manifest, resume=path)

    assert resumed.data['cases'] == {'completed': {'result': success}, 'incomplete': pending}
    assert json.loads(path.read_text(encoding='utf-8')) == resumed.data
    assert path.stat().st_size < 1024


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['config', 'corpus', 'runtime', 'model', 'owner', 'dataset', 'endpoint'])
async def test_resume_rejects_drift_before_retrieval_or_paid_calls(local_models, monkeypatch, change):
    _, owner, scope, config, calls = local_models
    files = api.files_for(owner, 'drift')
    lease = files.acquire()
    lease.close()
    async def metrics(**kwargs):
        return {name: .8 for name in RAGAS_METRIC_NAMES}
    monkeypatch.setattr(module.ragas_metrics, 'evaluate', metrics)
    await EvaluationRunner(config, owner_id=owner, scope=scope, checkpoint_path=files.progress).run()
    calls.clear()
    if change == 'config':
        config.baseline.search.top_k += 1
    elif change == 'corpus':
        scope = EvaluationScope(owner, scope.document_ids, corpus_documents=({'id': 'different'},))
    elif change == 'runtime':
        monkeypatch.setattr(settings, 'CHAT_PREFETCH_KEEP_RATIO', .99)
    elif change == 'model':
        async def changed():
            return {'embedding': {'digest': 'changed'}}
        monkeypatch.setattr(module, 'local_model_artifacts', changed)
    elif change == 'owner':
        owner = str(uuid.uuid4())
        scope = EvaluationScope(owner, scope.document_ids)
    elif change == 'dataset':
        config.case_limit = 1
    else:
        monkeypatch.setattr(settings, 'MIMO_BASE_URL', 'https://example.invalid/changed')
        monkeypatch.setattr(settings, 'EVALUATION_LLM_PROVIDER', 'mimo')
    with pytest.raises(ValueError, match='不一致'):
        await EvaluationRunner(config, owner_id=owner, scope=scope,
            checkpoint_path=files.progress, resume_checkpoint=True).run()
    assert calls['generate'] == 0


@pytest.mark.asyncio
async def test_ownership_live_lock_stale_state_and_artifact_deletion(local_models):
    store, owner, _, config, _ = local_models
    files = await seeded(store, owner, config)
    EvaluationCheckpoint(files.progress, {'fixture': 1})
    actor = SimpleNamespace(id=uuid.UUID(owner))
    stranger = SimpleNamespace(id=uuid.uuid4())
    for operation in (api.retry_experiment,):
        with pytest.raises(HTTPException) as denied:
            await operation(stranger, 'experiment', BackgroundTasks())
        assert denied.value.status_code == 404
    with pytest.raises(HTTPException) as denied:
        await api.delete_experiment(stranger, 'experiment')
    assert denied.value.status_code == 404
    lease = files.acquire()
    live = await store.get(owner_id=owner, experiment_id='experiment')
    assert api.visible_status(live).status == 'running'
    assert not api.visible_status(live).can_retry
    with pytest.raises(HTTPException) as denied:
        await api.delete_experiment(actor, 'experiment')
    assert denied.value.status_code == 409
    lease.close()
    # No lease after a process exits: it is recoverable, not forever "running".
    assert api.visible_status(live).status == 'failed' and api.visible_status(live).can_retry
    assert await api.delete_experiment(actor, 'experiment') == {'status': 'deleted'}
    assert not files.request.exists() and not files.progress.exists()
    assert await store.get(owner_id=owner, experiment_id='experiment') is None


@pytest.mark.asyncio
async def test_delete_live_paused_experiment_waits_for_worker_and_cleans_checkpoint(local_models, monkeypatch):
    store, owner, _, config, _ = local_models
    files = await seeded(store, owner, config)
    EvaluationCheckpoint(files.progress, {'fixture': 1})
    actor = SimpleNamespace(id=uuid.UUID(owner))
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def worker(owner_id, experiment_id):
        api.pause_gate(experiment_id)
        started.set()
        try:
            await asyncio.Future()
        finally:
            # The real cancellation handler writes the final status before releasing its lease.
            await store.save(owner_id=owner_id, experiment_id=experiment_id, status={
                'status': 'failed', 'progress': 0, 'checkpoint_enabled': True})
            api.release_pause_gate(experiment_id)
            stopped.set()

    monkeypatch.setattr(api, 'run_experiment_background', worker)
    lease = files.acquire()
    await api.schedule_experiment(owner_id=owner, experiment_id='experiment', lease=lease)
    try:
        await started.wait()
        assert (await api.pause_experiment(actor, 'experiment')).status == 'paused'
        assert await api.delete_experiment(actor, 'experiment') == {'status': 'deleted'}
        assert stopped.is_set()
        assert files.available() and not files.progress.exists() and not files.request.exists()
        assert await store.get(owner_id=owner, experiment_id='experiment') is None
    finally:
        await api.close_evaluations()


def test_run_lock_is_shared_by_independent_handles_and_config_is_owner_bound(tmp_path):
    first = WebEvaluationFiles(tmp_path, 'owner', 'run')
    second = WebEvaluationFiles(tmp_path, 'owner', 'run')
    lease = first.acquire()
    assert second.acquire() is None
    lease.close()
    assert second.available()
    first.request.write_text(json.dumps({'owner_id': 'other', 'experiment_id': 'run'}))
    with pytest.raises(ValueError, match='不属于'):
        first.read_config()
