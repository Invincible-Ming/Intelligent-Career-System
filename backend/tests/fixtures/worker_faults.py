"""Subprocess-only fixtures: isolated schema + synthetic model receipts, never external models."""
import asyncio
import sys
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agents import workflow
from app.core.config import settings
from app.core.models import CareerPreparation
from app.services import credits, execution_tracing
from app.services.credits import ModelCharge
from app.services.preparations import PreparationStore
from app.services.task_runtime import TaskRuntime
from app.services.task_store import TaskStore


async def main(schema, mode):
    if not schema.startswith('test_tts_') or not schema.removeprefix('test_tts_').isalnum():
        raise ValueError('isolated schema required')
    engine = create_async_engine(settings.DATABASE_URL, execution_options={'schema_translate_map': {None: schema}})
    factory = async_sessionmaker(engine, expire_on_commit=False)
    store = TaskStore(factory)
    credits.AsyncSessionLocal = execution_tracing.AsyncSessionLocal = factory
    async def billed(name):
        charge = await ModelCharge.begin('fixture-' + name, [{'role': 'user', 'content': 'synthetic fixture'}], 100)
        charge.record(usage={'prompt_tokens': 10, 'completion_tokens': 20}, output='synthetic output')
        await charge.settle()
    async def resume(state, config):
        await billed('resume')
        return {'resume_analysis': {'name': 'fixture'}}
    async def jd(state, config):
        await billed('jd')
        return {'job_analysis': {'job_title': '开发实习生'}}
    async def match(state, config):
        await billed('match')
        if mode in ('uncertain', 'cancel'):
            print('MODEL_SETTLED', flush=True)
            await asyncio.Event().wait()
        return {'match_report': {'total_score': 82, 'job_analysis': state['job_analysis']}}
    async def verify(state, config):
        await billed('verify')
        return {'is_valid': True}
    workflow.resume_agent, workflow.jd_agent = resume, jd
    workflow.match_agent, workflow.verify_agent = match, verify
    try:
        if mode == 'resume-commit':
            async with factory() as session:
                plan = (await session.scalars(select(CareerPreparation))).one()
                owner, identifier = plan.owner_id, plan.id
            original = TaskStore.enqueue
            async def committed(self, *args, **kwargs):
                await original(self, *args, **kwargs)
                print('REVIEW_COMMITTED', flush=True)
                await asyncio.Event().wait()
            TaskStore.enqueue = committed
            await PreparationStore(factory).continue_plan(owner, identifier,
                request_id=uuid.uuid4(), feedback='补充真实取舍')
            return
        claim = await store.claim_next()
        if claim is None:
            raise ValueError('no fixture job')
        runtime = TaskRuntime(claim, store)
        if mode == 'saved':
            from app.services.credits import billing_scope
            config = {'configurable': {'owner_id': str(claim['owner']), 'thread_id': str(claim['run_id'])}}
            state = await store.context(*runtime.identity)
            with billing_scope(claim['owner'], 'fixture', execution_id='run:' + str(claim['run_id'])):
                await asyncio.gather(runtime.wrap('resume_agent', resume)(state, config),
                                     runtime.wrap('jd_agent', jd)(state, config))
            print('CHECKPOINT_SAVED', flush=True)
            await asyncio.Event().wait()
        else:
            await runtime.execute()
            print('WORKER_FINISHED', flush=True)
    finally:
        await engine.dispose()


if __name__ == '__main__':
    try:
        asyncio.run(main(*sys.argv[1:]))
    except Exception as exc:
        # Database driver exceptions may contain connection strings.
        print('FIXTURE_ERROR:' + type(exc).__name__, flush=True)
        sys.exit(1)
