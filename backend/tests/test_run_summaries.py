"""List projections remain small and owned; detail and legacy contracts stay full."""
import json
import re
import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import event
from test_task_worker import seed

from app.api.api import get_run, list_runs
from app.core.models import AgentRun


@pytest.mark.asyncio
async def test_summary_projects_titles_score_and_parent_without_loading_reports(db):
    _, owner, other, _ = await seed(db)
    match, plan, foreign = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    report = {"total_score": 82, "job_analysis": {"company_name": "示例科技", "job_title": "后端工程师"},
              "long_report": "large-private-report" * 10000}
    async with db() as s:
        s.add_all([AgentRun(id=match, owner_id=owner, task_type="match", status="completed",
                           input_data={"jd_text": "private-input" * 10000}, result_data={"report": report}),
                   AgentRun(id=plan, owner_id=owner, task_type="interview", status="completed",
                            input_data={"match_run_id": str(match)}, result_data={"questions": ["q"]}),
                   AgentRun(id=foreign, owner_id=other, task_type="match", status="completed",
                            input_data={}, result_data={"total_score": 99})])
        await s.commit()
    statements = []
    engine = db.kw["bind"].sync_engine

    def observe(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", observe)
    try:
        async with db() as s:
            rows = await list_runs(user=SimpleNamespace(id=owner), session=s, task_type="interview",
                                   status=None, limit=100, summary=True)
        assert len(rows) == 1 and rows[0].display_title == "示例科技 · 后端工程师"
        assert rows[0].input_data is rows[0].result is None
        assert not re.search(r"agent_runs\.(?:input_data|result_data)(?:,|\s+AS)", " ".join(statements))
        async with db() as s:
            rows = await list_runs(user=SimpleNamespace(id=owner), session=s, task_type="",
                                   status=None, limit=100, summary=True)
            assert next(r for r in rows if r.run_id == match).summary_score == 82
            assert len(json.dumps([r.model_dump(mode="json") for r in rows])) < 2000
            detail = await get_run(user=SimpleNamespace(id=owner), run_id=match, session=s)
            assert detail.result["report"] == report and detail.input_data["jd_text"].startswith("private-input")
            with pytest.raises(HTTPException) as error:
                await get_run(user=SimpleNamespace(id=other), run_id=match, session=s)
            assert error.value.status_code == 404
        statements.clear()
        async with db() as s:
            legacy = await list_runs(user=SimpleNamespace(id=owner), session=s, task_type="match",
                                     status=None, limit=100, summary=False)
            assert legacy[0].result["report"] == report
    finally:
        event.remove(engine, "before_cursor_execute", observe)
