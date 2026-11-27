"""Durable owner-bound history without Redis or paid model requests."""
import json
from unittest.mock import AsyncMock

import pytest

from app.core.config import settings
from app.services.experiment_store import ExperimentStore


@pytest.mark.asyncio
async def test_history_survives_restart_and_empty_redis(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, 'EVALUATION_STORE_REDIS_ENABLED', False)
    store = ExperimentStore(directory=tmp_path)
    await store.save(owner_id='admin-a', experiment_id='abc', status={
        'experiment_name': '混合检索去重对比', 'status': 'completed', 'started_at': 1,
        'report_path': 'evaluation_reports/report.html', 'progress': 1})
    await store.close()
    fresh = ExperimentStore(directory=tmp_path)
    monkeypatch.setattr(settings, 'EVALUATION_STORE_REDIS_ENABLED', True)
    fresh._client = AsyncMock()
    fresh._client.get.return_value = None
    fresh._client.mget.return_value = []

    async def no_keys(**kwargs):
        for item in []:
            yield item

    fresh._client.scan_iter = no_keys
    rows = await fresh.list_for_owner(owner_id='admin-a')
    assert len(rows) == 1 and rows[0]['experiment_name'] == '混合检索去重对比'
    assert (await fresh.get(owner_id='admin-a', experiment_id='abc'))['status'] == 'completed'
    assert await fresh.list_for_owner(owner_id='admin-b') == []
    assert await fresh.get(owner_id='admin-b', experiment_id='abc') is None


@pytest.mark.asyncio
async def test_archive_owner_identity_and_corrupt_files_are_not_trusted(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, 'EVALUATION_STORE_REDIS_ENABLED', False)
    store = ExperimentStore(directory=tmp_path)
    await store.save(owner_id='admin', experiment_id='../escape', status={
        'owner_id': 'other', 'experiment_id': 'other', 'status': 'completed'})
    path = store._archive_path('admin', '../escape')
    assert path.is_relative_to(tmp_path) and path.exists()
    assert json.loads(path.read_text())['owner_id'] == 'admin'
    path.write_text('{invalid json')
    await store.close()
    assert await ExperimentStore(directory=tmp_path).list_for_owner(owner_id='admin') == []


@pytest.mark.asyncio
async def test_new_fallback_write_is_not_hidden_by_other_redis_entries(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, 'EVALUATION_STORE_REDIS_ENABLED', False)
    store = ExperimentStore(directory=tmp_path)
    await store.save(owner_id='admin', experiment_id='new', status={'status': 'running'})
    monkeypatch.setattr(settings, 'EVALUATION_STORE_REDIS_ENABLED', True)
    store._client = AsyncMock()

    async def keys(**kwargs):
        yield 'old-key'

    store._client.scan_iter = keys
    store._client.mget.return_value = [json.dumps({'owner_id': 'admin', 'experiment_id': 'old',
                                                 'status': 'completed', 'started_at': 0})]
    assert {r['experiment_id'] for r in await store.list_for_owner(owner_id='admin')} == {'old', 'new'}


@pytest.mark.asyncio
async def test_disk_failure_does_not_hide_newer_in_memory_status(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, 'EVALUATION_STORE_REDIS_ENABLED', False)
    store = ExperimentStore(directory=tmp_path)
    await store.save(owner_id='admin', experiment_id='run', status={'status': 'running'})

    def full_disk(*args):
        raise OSError('disk full')

    monkeypatch.setattr(store, '_archive', full_disk)
    await store.save(owner_id='admin', experiment_id='run', status={'status': 'completed'})
    assert (await store.get(owner_id='admin', experiment_id='run'))['status'] == 'completed'
