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
    TaskCheckpoint,
    ToolAttempt,
    ToolSession,
)
from app.services.execution_tracing import trace_view
from app.services.run_labels import run_display_titles
from app.services.task_workspace import workspace_view

KINDS = {"match": "岗位匹配", "interview": "面试题库", "learning_plan": "学习计划", "practice": "模拟面试", "skill": "求职技能", "preparation": "一站式准备"}
JOB_KINDS = {"match": "match", "resume": "match", "interview": "interview", "learning": "learning_plan"}
ACTIVE = ("queued", "running")


def job_status(row, now):
    if row.payload is not None and row.status == "queued":
        return "queued"
    if row.status in ACTIVE and (row.lease_token is None or row.lease_until is None or row.lease_until <= now):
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


def _summary(prefix, row, *, kind, title, status):
    return {"execution_id": f"{prefix}:{row.id}", "kind": kind, "title": title or KINDS.get(kind, "求职任务"),
            "status": status, "created_at": row.created_at.isoformat()}


async def list_executions(session, owner_id, *, offset=0, limit=20, kind=None):
    """Page identities in SQL before loading JSON bodies (at most one page)."""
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
    runs = (await session.scalars(select(AgentRun).where(
        AgentRun.owner_id == owner_id, AgentRun.id.in_(ids["run"])))).all() if ids["run"] else []
    practices = (await session.execute(select(MockInterviewSession.id, MockInterviewSession.title,
        MockInterviewSession.status, MockInterviewSession.created_at,
        func.jsonb_array_length(MockInterviewSession.turns).label("done"),
        func.jsonb_array_length(MockInterviewSession.questions).label("total")).where(
        MockInterviewSession.owner_id == owner_id, MockInterviewSession.id.in_(ids["practice"])))).all() if ids["practice"] else []
    # Do not load transcript/question bodies to render a list.
    jobs = (await session.scalars(select(MobileJob).where(MobileJob.owner_id == owner_id,
        MobileJob.run_id.in_([str(r.id) for r in runs])).distinct(MobileJob.run_id)
        .order_by(MobileJob.run_id, MobileJob.created_at.desc(), MobileJob.client_request_id.desc()))).all()
    jobs += (await session.scalars(select(MobileJob).where(MobileJob.owner_id == owner_id,
        MobileJob.client_request_id.in_(ids["job"])))).all()
    titles = await run_display_titles(session, owner_id, runs)
    now = await session.scalar(select(func.now()))
    summaries = {}
    preparation_rows = (await session.execute(select(CareerPreparation.id, CareerPreparation.created_at,
        CareerPreparation.status, CareerPreparation.brief).where(CareerPreparation.owner_id == owner_id,
            CareerPreparation.id.in_(ids.get('preparation', []))))).all() if ids.get('preparation') else []
    for preparation in preparation_rows:
        item = _summary('preparation', preparation, kind='preparation', title=preparation.brief.get('goal'), status=preparation.status)
        summaries[item['execution_id']] = item
    if ids['skill']:
        skill_rows = (await session.execute(select(Message.id, Message.created_at, Message.meta_data,
            Conversation.title).join(Conversation, Conversation.id == Message.conversation_id).where(
                Conversation.owner_id == owner_id, Message.id.in_(ids['skill']), Message.role == 'assistant'))).all()
        for message in skill_rows:
            item = _summary('skill', message, kind='skill', title=(message.meta_data.get('skill') or {}).get('title', '求职技能')
                            + ' · ' + (message.title or '对话'), status=skill_status(message.meta_data))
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
            'preparation': plan, 'attempts': [], 'tools': [], 'result': None,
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
    model, key = {"run": (AgentRun, AgentRun.id), "practice": (MockInterviewSession, MockInterviewSession.id),
                  "job": (MobileJob, MobileJob.client_request_id)}[prefix]
    query = select(model).where(model.owner_id == owner_id, key == identifier)
    row = await session.scalar(query)
    if row is None:
        raise HTTPException(404, "执行记录不存在")
    if prefix == "job":
        # Resolve an alias only through a run owned by the same user.
        run = await session.scalar(select(AgentRun.id).where(
            AgentRun.owner_id == owner_id, cast(AgentRun.id, String) == row.run_id))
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
    if prefix == "practice":
        state = row.status
        detail = _summary(prefix, row, kind="practice", title=row.title, status=state)
        detail.update(stage=f"已回答 {len(row.turns)} / {len(row.questions)} 题", attempts=[], tools=[], result=None,
                      progress={"done": len(row.turns), "total": len(row.questions)},
                      next_action={"label": "继续面试" if state == "active" else "查看面试总结",
                                   "href": f"/interview/{row.id}"}, related=[])
        if row.source_plan_id and await session.scalar(select(AgentRun.id).where(
                AgentRun.owner_id == owner_id, AgentRun.id == row.source_plan_id)):
            detail["related"].append({"execution_id": f"run:{row.source_plan_id}", "label": "来源题库"})
        detail["trace"] = await trace_view(session, owner_id, execution_id)
        return detail
    jobs = (await session.scalars(select(MobileJob).where(MobileJob.owner_id == owner_id,
        MobileJob.run_id == str(row.id)).order_by(MobileJob.created_at.desc(), MobileJob.client_request_id.desc())
        .limit(51))).all()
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


def skill_status(metadata):
    if metadata.get('incomplete'):
        return 'interrupted'
    status = (metadata.get('skill_acceptance') or {}).get('status')
    return {'passed': 'completed', 'needs_input': 'needs_input', 'needs_revision': 'needs_revision'}.get(status, 'unverified')


async def skill_execution(session, owner_id, identifier):
    row = (await session.execute(select(Message.id, Message.created_at, Message.content, Message.meta_data,
        Message.conversation_id, Conversation.title).join(Conversation, Conversation.id == Message.conversation_id)
        .where(Conversation.owner_id == owner_id, Message.id == identifier, Message.role == 'assistant'))).one_or_none()
    receipt = (row.meta_data or {}).get('skill_acceptance') if row else None
    if not receipt:
        raise HTTPException(404, '执行记录不存在')
    status = skill_status(row.meta_data)
    item = _summary('skill', row, kind='skill', title=(row.meta_data.get('skill') or {}).get('title', '求职技能')
                    + ' · ' + (row.title or '对话'), status=status)
    item['trace'] = await trace_view(session, owner_id, 'chat:' + str(row.conversation_id))
    item['trace']['scope'] = '用量为所属整段对话的已记录调用，包含其他轮次；不是此技能单轮费用。' + item['trace']['scope']
    item['manifest'] = (row.meta_data or {}).get('execution_manifest')
    item.update(skill_acceptance=receipt, answer=row.content, attempts=[], tools=[], related=[], result=None,
                stage={'completed': '已完成技能验收', 'needs_input': '等待补充原始材料', 'needs_revision': '交付仍有待完善事项',
                       'interrupted': '执行已中断', 'unverified': '本次未完成验收'}[status],
                next_action={'label': '返回对话', 'href': '/chat/' + str(row.conversation_id)})
    parent = receipt.get('context_run_id')
    if isinstance(parent, str) and await session.scalar(select(AgentRun.id).where(
            AgentRun.owner_id == owner_id, cast(AgentRun.id, String) == parent)):
        item['related'].append({'execution_id': 'run:' + parent, 'label': '来源岗位匹配'})
    return item
