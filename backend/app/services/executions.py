"""Owner-scoped execution read model; existing workers remain the status authority.

IDs are namespaced resource IDs, not a new execution engine. A job ID remains a
stable alias after its business run is created. Reads never renew/replay work.
"""
from __future__ import annotations

import uuid

from fastapi import HTTPException
from sqlalchemy import String, case, cast, exists, func, literal, select, union_all

from app.core.models import (
    AgentRun,
    CareerPreparation,
    Conversation,
    Message,
    MobileJob,
    MockInterviewSession,
    SkillDraft,
    TaskCheckpoint,
    TaskWorkspace,
    ToolAttempt,
    ToolSession,
)
from app.services.execution_tracing import trace_view
from app.services.run_labels import run_display_titles, title_columns
from app.services.task_workspace import workspace_view
from app.skills.contracts import align_section_headings, issue_label, missing_sections, structure_issues
from app.skills.registry import get_skill

KINDS = {"match": "岗位匹配", "interview": "面试题库", "learning_plan": "学习计划", "practice": "模拟面试", "skill": "求职技能", "preparation": "一站式准备"}
JOB_KINDS = {"match": "match", "resume": "match", "interview": "interview", "learning": "learning_plan"}
ACTIVE = ("queued", "running")


def job_status(row, now):
    if row.has_payload and row.status == "queued":
        return "queued"
    if row.status in ACTIVE and (not row.has_lease or row.lease_until is None or row.lease_until <= now):
        return "interrupted"
    return row.status


def run_status(row, jobs, now):
    # A completed/failed business result outranks an old delivery receipt.
    if row.status not in ("running", "paused") or not jobs:
        return row.status
    latest = jobs[0]
    state = job_status(latest, now)
    if state in ACTIVE:
        return "queued" if state == "queued" else "running"
    if row.status == "running" and state in ("interrupted", "failed", "cancelled"):
        return state
    return row.status


def _job_columns():
    return (MobileJob.client_request_id, MobileJob.run_id, MobileJob.kind, MobileJob.status,
            MobileJob.created_at, MobileJob.lease_until, MobileJob.lease_token.is_not(None).label("has_lease"),
            MobileJob.payload.is_not(None).label("has_payload"))


def _run_jobs(owner_id):
    return select(*_job_columns(), MobileJob.message, MobileJob.failure_code, MobileJob.retry_required,
                  MobileJob.attempt_count).where(MobileJob.owner_id == owner_id).order_by(
                      MobileJob.created_at.desc(), MobileJob.client_request_id.desc())


def _skill_summary_metadata():
    meta = Message.meta_data
    return func.jsonb_build_object(
        'incomplete', meta['incomplete'],
        'skill', func.jsonb_build_object('title', meta['skill']['title'], 'topic', meta['skill']['topic']),
        'skill_acceptance', func.jsonb_build_object(
            'status', meta['skill_acceptance']['status'], 'execution_id', meta['skill_acceptance']['execution_id'],
            'profile', meta['skill_acceptance']['profile']),
    ).label('meta_data')


def _practice_progress():
    return (func.jsonb_array_length(MockInterviewSession.turns).label("done"),
            func.jsonb_array_length(MockInterviewSession.questions).label("total"))


def _summary(prefix, row, *, kind, title, status):
    return {"execution_id": f"{prefix}:{row.id}", "kind": kind, "title": title or KINDS.get(kind, "求职任务"),
            "status": status, "created_at": row.created_at.isoformat()}


def _skill_turn_msg_id(metadata):
    raw = str(((metadata or {}).get('skill_acceptance') or {}).get('execution_id') or '')
    if not raw.startswith('chat:'):
        return None
    try:
        return uuid.UUID(raw.removeprefix('chat:'))
    except ValueError:
        return None


def _skill_execution_title(metadata, conv_title, turn_topics):
    skill_meta = (metadata or {}).get('skill') or {}
    skill_title = skill_meta.get('title') or '求职技能'
    topic = str(skill_meta.get('topic') or '').strip()
    if not topic:
        msg_id = _skill_turn_msg_id(metadata)
        if msg_id is not None:
            topic = turn_topics.get(msg_id, '')
    topic = topic or (conv_title or '对话')
    return f"{skill_title} · {topic}"


async def list_executions(session, owner_id, *, offset=0, limit=20, kind=None):
    """Page identities and project only card fields and title fragments in SQL."""
    run_exists = exists(select(AgentRun.id).where(
        AgentRun.owner_id == owner_id, cast(AgentRun.id, String) == MobileJob.run_id))
    branches = [
        select(literal("run").label("source"), AgentRun.id.label("id"), AgentRun.created_at.label("created_at"),
               AgentRun.task_type.label("kind")).where(AgentRun.owner_id == owner_id),
        select(literal("preparation"), CareerPreparation.id, CareerPreparation.created_at, literal("preparation"))
        .where(CareerPreparation.owner_id == owner_id),
        select(literal("practice"), MockInterviewSession.id, MockInterviewSession.created_at, literal("practice"))
        .where(MockInterviewSession.owner_id == owner_id),
        # Linked deliveries are shown inside their run, avoiding duplicate cards.
        select(literal("job"), MobileJob.client_request_id, MobileJob.created_at,
               case(JOB_KINDS, value=MobileJob.kind, else_="match"))
        .where(MobileJob.owner_id == owner_id, ~run_exists),
        select(literal("skill"), Message.id, Message.created_at, literal("skill")).join(
            Conversation, Conversation.id == Message.conversation_id).where(Conversation.owner_id == owner_id,
            Message.role == "assistant", Message.meta_data['skill_acceptance']['status'].astext.is_not(None)),
    ]
    combined = union_all(*branches).subquery()
    query = select(combined)
    if kind:
        query = query.where(combined.c.kind == kind)
    keys = (await session.execute(query.order_by(combined.c.created_at.desc(), combined.c.source, combined.c.id.desc())
                                  .offset(offset).limit(limit + 1))).mappings().all()
    page = keys[:limit]
    ids = {source: [r["id"] for r in page if r["source"] == source] for source in ("run", "practice", "job", "skill", "preparation")}
    runs = (await session.execute(select(*title_columns(), AgentRun.status, AgentRun.created_at).where(
        AgentRun.owner_id == owner_id, AgentRun.id.in_(ids["run"])))).all() if ids["run"] else []
    practices = (await session.execute(select(MockInterviewSession.id, MockInterviewSession.title,
        MockInterviewSession.status, MockInterviewSession.created_at,
        *_practice_progress()).where(
        MockInterviewSession.owner_id == owner_id, MockInterviewSession.id.in_(ids["practice"])))).all() if ids["practice"] else []
    # Do not load transcript/question bodies to render a list.
    jobs = (await session.execute(select(*_job_columns()).where(MobileJob.owner_id == owner_id,
        MobileJob.run_id.in_([str(r.id) for r in runs])).distinct(MobileJob.run_id)
        .order_by(MobileJob.run_id, MobileJob.created_at.desc(), MobileJob.client_request_id.desc()))).all() if runs else []
    jobs += (await session.execute(select(*_job_columns()).where(MobileJob.owner_id == owner_id,
        MobileJob.client_request_id.in_(ids["job"])))).all() if ids["job"] else []
    titles = await run_display_titles(session, owner_id, runs)
    now = await session.scalar(select(func.now()))
    summaries = {}
    preparation_rows = (await session.execute(select(CareerPreparation.id, CareerPreparation.created_at,
        CareerPreparation.status, CareerPreparation.brief['goal'].astext.label('goal')).where(CareerPreparation.owner_id == owner_id,
            CareerPreparation.id.in_(ids.get('preparation', []))))).all() if ids.get('preparation') else []
    for preparation in preparation_rows:
        item = _summary('preparation', preparation, kind='preparation', title=preparation.goal, status=preparation.status)
        summaries[item['execution_id']] = item
    if ids['skill']:
        skill_rows = (await session.execute(select(Message.id, Message.created_at, _skill_summary_metadata(),
            Conversation.title).join(Conversation, Conversation.id == Message.conversation_id).where(
                Conversation.owner_id == owner_id, Message.id.in_(ids['skill']), Message.role == 'assistant'))).all()
        turn_ids = [
            msg_id for message in skill_rows
            if not ((message.meta_data or {}).get('skill') or {}).get('topic')
            and (msg_id := _skill_turn_msg_id(message.meta_data)) is not None
        ]
        turn_topics = {}
        if turn_ids:
            snippet = func.left(func.btrim(func.regexp_replace(Message.content, r'\s+', ' ', 'g')), 48)
            prompt_rows = (await session.execute(select(Message.id, snippet.label('topic')).join(
                Conversation, Conversation.id == Message.conversation_id).where(
                    Conversation.owner_id == owner_id, Message.id.in_(turn_ids)))).all()
            turn_topics = {row.id: row.topic or '' for row in prompt_rows}
        for message in skill_rows:
            item = _summary('skill', message, kind='skill',
                            title=_skill_execution_title(message.meta_data, message.title, turn_topics),
                            status=skill_status(message.meta_data))
            summaries[item['execution_id']] = item
    for run in runs:
        linked = [j for j in jobs if j.run_id == str(run.id)]
        item = _summary("run", run, kind=run.task_type,
                        title=titles.get(run.id, "").removeprefix("未注明公司 · "), status=run_status(run, linked, now))
        summaries[item["execution_id"]] = item
    for practice in practices:
        item = _summary("practice", practice, kind="practice", title=practice.title,
                        status=practice.status)
        item["progress"] = {"done": practice.done, "total": practice.total}
        summaries[item["execution_id"]] = item
    for job in jobs:
        identifier = f"job:{job.client_request_id}"
        if job.client_request_id in ids["job"]:
            summaries[identifier] = {"execution_id": identifier, "kind": JOB_KINDS.get(job.kind, "match"),
                "title": KINDS.get(JOB_KINDS.get(job.kind), "求职任务"), "status": job_status(job, now),
                "created_at": job.created_at.isoformat()}
    return {"items": [summaries[f'{r["source"]}:{r["id"]}'] for r in page],
            "offset": offset, "limit": limit, "has_more": len(keys) > limit}


def parse_id(value):
    try:
        prefix, identifier = value.split(":", 1)
        if prefix not in ("run", "practice", "job", "skill", "chat", "preparation"):
            raise ValueError
        return prefix, uuid.UUID(identifier)
    except (ValueError, AttributeError):
        raise HTTPException(404, "执行记录不存在") from None


async def execution_status(session, owner_id, execution_id):
    """Read progress without loading reports, transcripts, or traces."""
    prefix, identifier = parse_id(execution_id)
    status = {"execution_id": execution_id}
    if prefix == "job":
        job = (await session.execute(_run_jobs(owner_id).where(
            MobileJob.client_request_id == identifier))).one_or_none()
        if job is None:
            raise HTTPException(404, "执行记录不存在")
        run_id = await _owned_job_run(session, owner_id, job.run_id)
        if run_id:
            return await execution_status(session, owner_id, f"run:{run_id}")
        now = await session.scalar(select(func.now()))
        state = job_status(job, now)
        status.update(status=state, stage=_job_message(job, state), latest_attempt=_attempt(job, now),
                      next_action=_action(state, JOB_KINDS.get(job.kind, "match")))
    elif prefix == "run":
        row = (await session.execute(select(AgentRun.task_type, AgentRun.status, AgentRun.updated_at,
            TaskWorkspace.status.label("workspace_status"), TaskWorkspace.generation,
            TaskWorkspace.ready_generation, TaskWorkspace.attempts, TaskWorkspace.error).outerjoin(
            TaskWorkspace, (TaskWorkspace.run_id == AgentRun.id) & (TaskWorkspace.owner_id == owner_id))
            .where(AgentRun.owner_id == owner_id, AgentRun.id == identifier))).one_or_none()
        if row is None:
            raise HTTPException(404, "执行记录不存在")
        jobs = (await session.execute(_run_jobs(owner_id).where(MobileJob.run_id == str(identifier)).limit(1))).all()
        now = await session.scalar(select(func.now()))
        state = run_status(row, jobs, now)
        status.update(status=state, stage=_stage(state, row.task_type, jobs), updated_at=row.updated_at.isoformat(),
                      next_action=_action(state, row.task_type, identifier),
                      latest_attempt=_attempt(jobs[0], now) if jobs else None,
                      workspace={"status": row.workspace_status or "not_created", "generation": row.generation,
                                 "ready_generation": row.ready_generation, "attempts": row.attempts, "error": row.error})
    elif prefix == "practice":
        row = (await session.execute(select(MockInterviewSession.status, *_practice_progress()).where(
            MockInterviewSession.owner_id == owner_id, MockInterviewSession.id == identifier))).one_or_none()
        if row is None:
            raise HTTPException(404, "执行记录不存在")
        status.update(status=row.status, progress={"done": row.done, "total": row.total},
                      stage=f"已回答 {row.done} / {row.total} 题", next_action=_practice_action(row.status, identifier))
    elif prefix == "preparation":
        row = (await session.execute(select(CareerPreparation.status, CareerPreparation.message,
            CareerPreparation.updated_at, CareerPreparation.stages).where(
            CareerPreparation.owner_id == owner_id, CareerPreparation.id == identifier))).one_or_none()
        if row is None:
            raise HTTPException(404, "执行记录不存在")
        status.update(status=row.status, stage=row.message, updated_at=row.updated_at.isoformat(),
                      progress={"done": sum(step["status"] == "completed" for step in row.stages),
                                "total": len(row.stages)})
    elif prefix == "skill":
        metadata = await session.scalar(select(_skill_summary_metadata()).join(
            Conversation, Conversation.id == Message.conversation_id).where(
            Conversation.owner_id == owner_id, Message.id == identifier, Message.role == "assistant",
            Message.meta_data['skill_acceptance'].astext.is_not(None)))
        if metadata is None:
            raise HTTPException(404, "执行记录不存在")
        state = skill_status(metadata)
        status.update(status=state, stage=_skill_stage(state, metadata["skill_acceptance"]))
    else:
        if await session.scalar(select(Conversation.id).where(
                Conversation.owner_id == owner_id, Conversation.id == identifier)) is None:
            raise HTTPException(404, "执行记录不存在")
        status.update(status="completed", stage="对话调用记录")
    status["requires_confirmation"] = (status["status"] in ("paused", "needs_input")
                                       or bool((status.get("latest_attempt") or {}).get("retry_required")))
    return status


async def _owned_job_run(session, owner_id, run_id):
    if not run_id:
        return None
    return await session.scalar(select(AgentRun.id).where(
        AgentRun.owner_id == owner_id, cast(AgentRun.id, String) == run_id))


async def execution_detail(session, owner_id, execution_id):
    prefix, identifier = parse_id(execution_id)
    if prefix == 'preparation':
        preparation = await session.scalar(select(CareerPreparation).where(CareerPreparation.owner_id == owner_id,
            CareerPreparation.id == identifier))
        if preparation is None:
            raise HTTPException(404, '执行记录不存在')
        from app.services.preparations import public_plan
        plan = public_plan(preparation)
        roots = list(dict.fromkeys(step['execution_id'] for step in plan['stages'] if step.get('execution_id')))
        return {'execution_id': execution_id, 'kind': 'preparation', 'title': preparation.brief.get('goal', '一站式准备'),
            'status': preparation.status, 'stage': preparation.message, 'task_brief': preparation.brief,
            'created_at': plan['created_at'], 'updated_at': plan['updated_at'],
            'preparation': plan, 'progress': plan['progress'], 'attempts': [], 'tools': [], 'result': None,
            'related': [{'execution_id': root, 'label': next(step['label'] for step in plan['stages'] if step['execution_id'] == root)} for root in roots],
            'trace': await trace_view(session, owner_id, roots),
            'next_action': {'label': '查看准备进度', 'href': '/career/preparation?task=' + str(identifier)}}
    if prefix == 'skill':
        return await skill_execution(session, owner_id, identifier)
    if prefix == 'chat':
        conversation = await session.scalar(select(Conversation).where(Conversation.id == identifier, Conversation.owner_id == owner_id))
        if conversation is None:
            raise HTTPException(404, '执行记录不存在')
        return {'execution_id': execution_id, 'kind': 'chat', 'title': conversation.title,
            'status': 'completed', 'stage': '对话调用记录', 'attempts': [], 'tools': [], 'related': [], 'result': None,
            'task_brief': conversation.task_brief, 'trace': await trace_view(session, owner_id, execution_id),
            'next_action': {'label': '返回对话', 'href': '/chat/' + str(identifier)}}
    now = await session.scalar(select(func.now()))
    if prefix == "job":
        row = (await session.execute(_run_jobs(owner_id).where(
            MobileJob.client_request_id == identifier))).one_or_none()
        if row is None:
            raise HTTPException(404, "执行记录不存在")
        # Resolve an alias only through a run owned by the same user.
        run = await _owned_job_run(session, owner_id, row.run_id)
        if run:
            detail = await execution_detail(session, owner_id, f"run:{run}")
            detail["requested_execution_id"] = execution_id
            return detail
        state = job_status(row, now)
        return {"execution_id": execution_id, "kind": JOB_KINDS.get(row.kind, "match"),
                "title": KINDS.get(JOB_KINDS.get(row.kind), "求职任务"), "status": state,
                "created_at": row.created_at.isoformat(), "stage": _job_message(row, state),
                "attempts": [_attempt(row, now)], "tools": [], "related": [], "result": None,
                "next_action": _action(state, JOB_KINDS.get(row.kind, "match"))}
    model = AgentRun if prefix == "run" else MockInterviewSession
    row = await session.scalar(select(model).where(model.owner_id == owner_id, model.id == identifier))
    if row is None:
        raise HTTPException(404, "执行记录不存在")
    if prefix == "practice":
        state = row.status
        detail = _summary(prefix, row, kind="practice", title=row.title, status=state)
        detail.update(stage=f"已回答 {len(row.turns)} / {len(row.questions)} 题", attempts=[], tools=[], result=None,
                      progress={"done": len(row.turns), "total": len(row.questions)},
                      next_action=_practice_action(state, row.id), related=[])
        if row.source_plan_id and await session.scalar(select(AgentRun.id).where(
                AgentRun.owner_id == owner_id, AgentRun.id == row.source_plan_id)):
            detail["related"].append({"execution_id": f"run:{row.source_plan_id}", "label": "来源题库"})
        detail["trace"] = await trace_view(session, owner_id, execution_id)
        return detail
    jobs = (await session.execute(_run_jobs(owner_id).where(MobileJob.run_id == str(row.id)).limit(51))).all()
    state = run_status(row, jobs, now)
    titles = await run_display_titles(session, owner_id, [row])
    detail = _summary("run", row, kind=row.task_type, title=titles.get(row.id, "").removeprefix("未注明公司 · "),
                      status=state)
    detail.update(updated_at=row.updated_at.isoformat(), stage=_stage(state, row.task_type, jobs),
                  attempts=[_attempt(j, now) for j in jobs[:50]], attempts_has_more=len(jobs) > 50, related=[],
                  result=row.result_data, next_action=_action(state, row.task_type, row.id))
    checkpoint = await session.scalar(select(TaskCheckpoint).where(TaskCheckpoint.owner_id == owner_id,
                                                                  TaskCheckpoint.run_id == row.id))
    if checkpoint:
        detail["manifest"] = checkpoint.manifest
        detail["task_memory"] = {**checkpoint.memory, "version": checkpoint.version,
                               "updated_at": checkpoint.updated_at.isoformat()}
        if row.result_data is None and checkpoint.state.get("match_report"):
            detail["partial_result"] = checkpoint.state["match_report"]
    parent_id = (row.input_data or {}).get("match_run_id")
    if isinstance(parent_id, str) and await session.scalar(select(AgentRun.id).where(
            AgentRun.owner_id == owner_id, cast(AgentRun.id, String) == parent_id)):
        detail["related"].append({"execution_id": f"run:{parent_id}", "label": "来源岗位匹配"})
    tools = (await session.execute(select(ToolAttempt).join(ToolSession, ToolSession.id == ToolAttempt.session_id)
        .where(ToolSession.owner_id == owner_id, ToolSession.scope_type == "match", ToolSession.scope_id == row.id)
        .order_by(ToolAttempt.created_at.desc(), ToolAttempt.id.desc()).limit(101))).scalars().all()
    detail["tools"] = [{"attempt_id": str(t.id), "tool": t.tool, "provider": t.provider, "status": t.status,
        "duration_ms": t.duration_ms, "result_count": t.result_count, "error_code": t.error_code,
        "created_at": t.created_at.isoformat()} for t in tools[:100]]
    detail["tools_has_more"] = len(tools) > 100
    detail['trace'] = await trace_view(session, owner_id, f'run:{row.id}')
    detail['workspace'] = await workspace_view(session, owner_id, row.id, run=row)
    return detail


def _job_message(row, state):
    return "执行连接已中断，请先确认现有结果，再决定是否重新提交。" if state == "interrupted" else row.message


def _attempt(row, now):
    state = job_status(row, now)
    return {"job_id": str(row.client_request_id), "kind": row.kind, "status": state,
            "message": _job_message(row, state), "created_at": row.created_at.isoformat(),
            "lease_active": state == "running", "failure_code": row.failure_code or "", "retry_required": bool(row.retry_required),
            "attempt_count": row.attempt_count or 0}


def _stage(state, kind, jobs):
    if state == "completed":
        return "结果已保存"
    if state == "paused":
        return "等待你确认后继续"
    if state == "interrupted":
        return "执行连接已中断，请先确认现有结果，再决定是否重新提交。"
    if state in ("failed", "cancelled"):
        return "任务未完成，可返回对应页面检查结果"
    return jobs[0].message if jobs else f"正在执行{KINDS.get(kind, '求职任务')}"


def _action(state, kind, run_id=None):
    section = {"interview": "interview", "learning_plan": "learning"}.get(kind, "match")
    return {"label": "返回岗位匹配审核" if state == "paused" else f"打开{KINDS.get(kind, '求职页面')}",
            "href": f"/career/{section}" + (f"?run={run_id}" if run_id else "")}


def _practice_action(state, identifier):
    return {"label": "继续面试" if state == "active" else "查看面试总结", "href": f"/interview/{identifier}"}


def skill_status(metadata):
    if metadata.get('incomplete'):
        return 'interrupted'
    status = (metadata.get('skill_acceptance') or {}).get('status')
    return {'passed': 'completed', 'needs_input': 'needs_input', 'needs_revision': 'needs_revision'}.get(status, 'unverified')


def _skill_stage(status, receipt):
    needs_input = '等待开启联网或补充资料' if receipt.get('profile') == 'research-delivery-v1' else '等待补充原始材料'
    return {'completed': '已完成技能验收', 'needs_input': needs_input, 'needs_revision': '交付仍有待完善事项',
            'interrupted': '执行已中断', 'unverified': '本次未完成验收'}[status]


async def skill_execution(session, owner_id, identifier):
    has_draft = exists().where(SkillDraft.message_id == Message.id).label('has_draft')
    row = (await session.execute(select(Message.id, Message.created_at, Message.content, Message.meta_data,
        Message.conversation_id, Conversation.title, has_draft).join(Conversation, Conversation.id == Message.conversation_id)
        .where(Conversation.owner_id == owner_id, Message.id == identifier, Message.role == 'assistant'))).one_or_none()
    receipt = (row.meta_data or {}).get('skill_acceptance') if row else None
    if not receipt:
        raise HTTPException(404, '执行记录不存在')
    status = skill_status(row.meta_data)
    turn_topics = {}
    if not ((row.meta_data or {}).get('skill') or {}).get('topic'):
        msg_id = _skill_turn_msg_id(row.meta_data)
        if msg_id is not None:
            content = await session.scalar(select(Message.content).where(
                Message.id == msg_id, Message.conversation_id == row.conversation_id))
            if content:
                turn_topics[msg_id] = ' '.join(content.split())[:48]
    item = _summary('skill', row, kind='skill',
                    title=_skill_execution_title(row.meta_data, row.title, turn_topics), status=status)
    item['trace'] = await trace_view(session, owner_id, 'chat:' + str(row.conversation_id))
    item['trace']['scope'] = '用量为所属整段对话的已记录调用，包含其他轮次；不是此技能单轮费用。' + item['trace']['scope']
    item['manifest'] = (row.meta_data or {}).get('execution_manifest')
    item.update(skill_acceptance=receipt, has_skill_draft=row.has_draft, answer=row.content, attempts=[], tools=[], related=[], result=None,
                stage=_skill_stage(status, receipt),
                next_action={'label': '返回对话', 'href': '/chat/' + str(row.conversation_id)})
    parent = receipt.get('context_run_id')
    if isinstance(parent, str) and await session.scalar(select(AgentRun.id).where(
            AgentRun.owner_id == owner_id, cast(AgentRun.id, String) == parent)):
        item['related'].append({'execution_id': 'run:' + parent, 'label': '来源岗位匹配'})
    return item


async def replay_skill_structure(session, owner_id, execution_id):
    prefix, identifier = parse_id(execution_id)
    if prefix != 'skill':
        raise HTTPException(404, '这条记录没有可复验的初稿')
    receipt = Message.meta_data['skill_acceptance']
    row = (await session.execute(
        select(SkillDraft.content, SkillDraft.finish_reason, receipt['skill_id'].astext.label('skill_id'))
        .join(Message, Message.id == SkillDraft.message_id)
        .join(Conversation, Conversation.id == Message.conversation_id)
        .where(Message.id == identifier, Conversation.owner_id == owner_id, Message.role == 'assistant')
    )).one_or_none()
    if row is None:
        raise HTTPException(404, '这条记录没有可复验的初稿')
    try:
        skill = get_skill(row.skill_id)
    except ValueError:
        skill = None
    if skill is None or skill.acceptance is None:
        return {'draft': row.content, 'status': 'not_checked', 'issues': ['当前找不到此技能的验收规则']}
    if row.finish_reason not in ('stop', 'end_turn'):
        return {'draft': row.content, 'status': 'not_checked', 'issues': [issue_label('output_incomplete')]}
    contract = skill.acceptance
    aligned = align_section_headings(row.content, contract)
    issues = structure_issues(aligned, contract)
    return {
        'draft': row.content,
        'aligned_draft': aligned if aligned != row.content else None,
        'status': 'needs_revision' if issues else 'passed',
        'contract_version': contract.version,
        'issues': [issue_label(code, contract.profile) for code in issues],
        'missing_sections': missing_sections(aligned, contract),
    }
