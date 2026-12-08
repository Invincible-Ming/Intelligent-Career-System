"""Three-stage career preparation; no model-generated commands or autonomous tool expansion."""
from __future__ import annotations

import uuid
from datetime import timedelta

from fastapi import HTTPException
from sqlalchemy import func, select, text

from app.core.models import CareerPreparation, Document, MobileJob, User
from app.services.execution_manifest import fingerprint
from app.services.mobile_job_store import MobileJobStore
from app.services.task_events import publish_preparation_event, publish_worker_wakeup
from app.services.task_store import TaskStore

LABELS = {'match': '岗位匹配', 'interview': '面试题库', 'learning': '学习计划'}
ACTIVE = ('queued', 'running', 'needs_input')
MAX_CONTINUATIONS = 32


def public_plan(row):
    return {'id': str(row.id), 'status': row.status, 'message': row.message, 'task_brief': row.brief,
        'created_at': row.created_at.isoformat(), 'updated_at': row.updated_at.isoformat(),
        'stages': [{**step, 'label': LABELS[step['kind']],
            'execution_id': 'run:' + step['run_id'] if step.get('run_id') else None} for step in row.stages],
        'completion_receipt': row.payload.get('completion_receipt'),
        'awaiting_acceptance': all(step['status'] == 'completed' for step in row.stages) and row.status == 'needs_input',
        'progress': {'done': sum(s['status'] == 'completed' for s in row.stages), 'total': len(row.stages)}}


class PreparationStore(MobileJobStore):
    @property
    def children(self):
        return TaskStore(self.factory)

    async def create(self, owner, identifier, payload):
        digest = fingerprint(payload)
        async with self.transaction() as s:
            await s.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('preparation-admission',0))"))
            previous = await s.get(CareerPreparation, identifier)
            if previous:
                if previous.owner_id != owner or previous.request_hash != digest:
                    raise HTTPException(409, '请求编号不可用于不同准备任务')
                return public_plan(previous)
            user = await s.get(User, owner)
            if user is None or not user.is_active:
                raise HTTPException(403, '账户不可用')
            own = await s.scalar(select(func.count()).select_from(CareerPreparation).where(
                CareerPreparation.owner_id == owner, CareerPreparation.status.in_(ACTIVE)))
            total = await s.scalar(select(func.count()).select_from(CareerPreparation).where(CareerPreparation.status.in_(ACTIVE)))
            if own >= 4 or total >= 128:
                raise HTTPException(429, '待处理准备任务较多，请先完成或取消已有任务', headers={'Retry-After': '5'})
            match = payload['match']
            for key, kind in (('resume_document_id', 'resume'), ('jd_document_id', 'job_description')):
                if match.get(key):
                    valid = await s.scalar(select(Document.id).where(Document.id == uuid.UUID(match[key]),
                        Document.owner_id == owner, Document.status == 'ready', Document.document_type == kind))
                    if valid is None:
                        raise HTTPException(409, '简历或岗位材料不存在、未就绪或类型不匹配')
            if any(kind not in ('interview', 'learning') for kind in payload['outputs']) or len(set(payload['outputs'])) != len(payload['outputs']):
                raise HTTPException(422, '准备任务只能安排题库与学习计划')
            brief = match.get('task_brief') or {'goal': '完成目标岗位的求职准备', 'constraints': [], 'success_criteria': []}
            stages = [{'kind': kind, 'job_id': str(uuid.uuid5(identifier, kind)), 'status': 'pending', 'run_id': None}
                      for kind in ['match', *payload['outputs']]]
            row = CareerPreparation(id=identifier, owner_id=owner, request_hash=digest, payload=payload,
                                    brief=brief, stages=stages)
            s.add(row)
            await s.flush()
            plan = public_plan(row)
        await publish_preparation_event(owner, identifier, plan)
        await publish_worker_wakeup()
        return plan

    async def read(self, owner, identifier):
        async with self.transaction() as s:
            row = await s.get(CareerPreparation, identifier)
            if row is None or row.owner_id != owner:
                raise HTTPException(404, '准备任务不存在')
            return public_plan(row)

    async def list(self, owner, *, limit=20):
        async with self.transaction() as s:
            rows = (await s.scalars(select(CareerPreparation).where(CareerPreparation.owner_id == owner)
                .order_by(CareerPreparation.created_at.desc(), CareerPreparation.id).limit(limit))).all()
            return [public_plan(row) for row in rows]

    async def cancel(self, owner, identifier):
        async with self.transaction() as s:
            row = await self._owned(s, owner, identifier)
            if row.status not in ACTIVE:
                return public_plan(row)
            stages = [dict(step) for step in row.stages]
            for step in stages:
                job = await self._stage_job(s, owner, step)
                if job and job.status in ('queued', 'running'):
                    state = await self.children.load(owner, uuid.UUID(step['job_id']), cancel=True)
                    step['status'] = state['status']
            row.stages = stages
            row.status, row.message = 'cancelled', '已停止后续阶段；已产生用量仍按现有收据结算'
            plan = public_plan(row)
        await publish_preparation_event(owner, identifier, plan)
        return plan

    async def _owned(self, s, owner, identifier):
        row = await s.scalar(select(CareerPreparation).where(CareerPreparation.id == identifier,
            CareerPreparation.owner_id == owner).with_for_update())
        if row is None:
            raise HTTPException(404, '准备任务不存在')
        return row

    @staticmethod
    async def _stage_job(session, owner, step):
        # A human-review delivery commits before the parent transaction. Rejoin
        # it by its owned business run after a crash or an external review.
        if step.get('run_id'):
            job = await session.scalar(select(MobileJob).where(MobileJob.owner_id == owner,
                MobileJob.run_id == step['run_id']).order_by(
                    MobileJob.created_at.desc(), MobileJob.client_request_id.desc()).limit(1))
        else:
            job = await session.get(MobileJob, (owner, uuid.UUID(step['job_id'])))
        if job:
            step.update(job_id=str(job.client_request_id), status=job.status, run_id=job.run_id,
                        failure_code=job.failure_code, retry_required=job.retry_required)
        return job

    async def continue_plan(self, owner, identifier, *, request_id, feedback=None,
                            accept_repeat_cost=False, accept_configuration_change=False, confirm_completion=False,
                            expected_job_id=None):
        async with self.transaction() as s:
            row = await self._owned(s, owner, identifier)
            actions = row.payload.get('continuations', [])
            signature = fingerprint({'feedback': feedback, 'accept_repeat_cost': accept_repeat_cost,
                'accept_configuration_change': accept_configuration_change, 'confirm_completion': confirm_completion,
                'expected_job_id': str(expected_job_id) if expected_job_id else None})
            previous = next((a for a in actions if a['request_id'] == str(request_id)), None)
            if previous:
                if previous['signature'] != signature:
                    raise HTTPException(409, '同一确认编号不能用于不同反馈或授权')
                return public_plan(row)
            receipt = row.payload.get('completion_receipt') or {}
            if row.status == 'completed' and receipt.get('request_id') == str(request_id) and confirm_completion:
                return public_plan(row)
            if row.status not in ACTIVE:
                raise HTTPException(409, '当前准备任务不能继续')
            if len(actions) >= MAX_CONTINUATIONS:
                raise HTTPException(409, '本次准备的确认次数已达上限，请保留报告并创建新任务')
            row.payload = {**row.payload, 'continuations': [*actions, {'request_id': str(request_id), 'signature': signature}]}
            stages = [dict(step) for step in row.stages]
            step = next((step for step in stages if step['status'] != 'completed'), None)
            if confirm_completion and step is not None:
                raise HTTPException(409, '当前仍有未完成阶段，请刷新后核对')
            if step is None:
                if not confirm_completion:
                    raise HTTPException(409, '请先按本次目标核对报告并确认完成')
                now = await s.scalar(select(func.clock_timestamp()))
                row.payload = {**row.payload, 'completion_receipt': {'source': 'user', 'request_id': str(request_id),
                    'confirmed_at': now.isoformat(), 'criteria': row.brief.get('success_criteria', [])}}
                row.status, row.message = 'completed', '已由用户按目标确认完成'
                return public_plan(row)
            original_job = step['job_id']
            job = await self._stage_job(s, owner, step)
            if expected_job_id is not None and str(expected_job_id) != step['job_id']:
                raise HTTPException(409, '当前阶段已更新，请刷新后再确认')
            if job and job.status == 'paused':
                review_id = uuid.uuid5(identifier, 'review:' + str(request_id))
                result = await self.children.enqueue(owner, review_id, 'resume', {
                    'run_id': job.run_id, 'thread_id': job.run_id, 'human_feedback': feedback})
                step.update(job_id=result['job_id'], status=result['status'], failure_code='', retry_required=False)
            elif job and job.status == 'failed':
                await self.children.retry(owner, uuid.UUID(step['job_id']), accept_repeat_cost=accept_repeat_cost,
                                          accept_configuration_change=accept_configuration_change)
                step.update(status='queued', failure_code='', retry_required=False)
            elif job and job.status == 'cancelled':
                raise HTTPException(409, '已取消的阶段不能自动复活，请创建新任务')
            elif job and original_job == step['job_id']:
                raise HTTPException(409, '当前阶段状态已变化，请刷新进度后再确认')
            row.stages, row.status, row.message = stages, 'running', '已确认继续，等待后台阶段更新'
            row.next_check_at = func.clock_timestamp()
            plan = public_plan(row)
        await publish_preparation_event(owner, identifier, plan)
        await publish_worker_wakeup()
        return plan

    async def advance_batch(self, *, limit=8):
        """Drain a bounded batch; repeated workers still use SKIP LOCKED."""
        count = 0
        for _ in range(max(1, min(limit, 16))):
            if not await self.advance_once():
                break
            count += 1
        return count

    async def advance_once(self):
        # A short row lock serializes coordinators. Child submission is separately
        # committed and idempotent: a crash before saving this parent safely rejoins it.
        notify_target = None
        async with self.transaction() as s:
            row = await s.scalar(select(CareerPreparation).where(CareerPreparation.status.in_(ACTIVE),
                CareerPreparation.next_check_at <= func.clock_timestamp()).order_by(
                    CareerPreparation.next_check_at, CareerPreparation.created_at).with_for_update(skip_locked=True).limit(1))
            if row is None:
                return False
            user = await s.get(User, row.owner_id)
            if user is None or not user.is_active:
                row.status, row.message = 'cancelled', '账户不可用，已停止安排后续阶段'
                notify_target = (row.owner_id, row.id, public_plan(row))
            else:
                stages = [dict(step) for step in row.stages]
                step = next((step for step in stages if step['status'] != 'completed'), None)
                if step is None:
                    row.status, row.message = 'needs_input', '阶段已交付，请按本次目标核对并确认完成'
                    row.next_check_at = func.clock_timestamp() + timedelta(seconds=60)
                    notify_target = (row.owner_id, row.id, public_plan(row))
                else:
                    job = await self._stage_job(s, row.owner_id, step)
                    if job is None:
                        if row.status == 'needs_input':
                            row.next_check_at = func.clock_timestamp() + timedelta(seconds=60)
                            return True
                        if step['kind'] == 'match':
                            payload = row.payload['match']
                        else:
                            payload = {'match_run_id': stages[0]['run_id'], 'task_brief': row.brief,
                                **({key: row.payload[key] for key in ('difficulty', 'question_count')} if step['kind'] == 'interview'
                                   else {key: row.payload[key] for key in ('available_weeks', 'hours_per_week')})}
                        try:
                            result = await self.children.enqueue(row.owner_id, uuid.UUID(step['job_id']), step['kind'], payload)
                        except HTTPException as exc:
                            row.status = 'queued' if exc.status_code == 429 else 'needs_input'
                            row.message = '等待后台容量' if exc.status_code == 429 else '阶段材料或状态需要确认，请查看任务后继续'
                            row.next_check_at = func.clock_timestamp() + timedelta(seconds=5 if exc.status_code == 429 else 15)
                            notify_target = (row.owner_id, row.id, public_plan(row))
                            result = None
                        if result is not None:
                            step.update(status=result['status'], run_id=result['run_id'])
                            row.status, row.message = 'running', '已安排' + LABELS[step['kind']]
                    else:
                        step.update(status=job.status, run_id=job.run_id, failure_code=job.failure_code, retry_required=job.retry_required)
                        row.status = 'needs_input' if job.status in ('paused', 'failed') else 'cancelled' if job.status == 'cancelled' else 'running'
                        row.message = '需要确认当前阶段后继续' if row.status == 'needs_input' else '正在进行' + LABELS[step['kind']]
                    if notify_target is None:
                        if all(step['status'] == 'completed' for step in stages):
                            row.status, row.message = 'needs_input', '阶段已交付，请按本次目标核对并确认完成'
                        row.stages = stages
                        row.next_check_at = func.clock_timestamp() + timedelta(seconds=15 if row.status == 'needs_input' else 2)
                        notify_target = (row.owner_id, row.id, public_plan(row))
        if notify_target is not None:
            await publish_preparation_event(*notify_target)
        return True


preparation_store = PreparationStore()
