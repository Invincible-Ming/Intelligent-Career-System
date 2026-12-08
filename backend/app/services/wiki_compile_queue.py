"""Durable, shared Wiki compilation lease and batch progress."""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from datetime import datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert

from app.core.config import settings
from app.core.limits import BudgetExceeded
from app.core.logging_setup import log_event
from app.core.models import Document, PublicWikiCompileControl, PublicWikiIngestion, PublicWikiLog
from app.services.bailian import ModelServiceError, StructuredOutputError
from app.services.document_access import public_document_clause
from app.services.document_jobs import database_now

logger = logging.getLogger(__name__)
_IDLE = dict(running=False, stop_requested=False, waiting_for_current=False, total=0, processed=0,
             compiled=0, failed=0, active=0, last_error="")


class WikiCompileBusy(Exception):
    pass


class WikiCompileConflict(Exception):
    pass


class WikiTitleConflict(WikiCompileConflict):
    def __init__(self, slugs):
        self.slugs = tuple(sorted(set(slugs)))
        super().__init__('同名或已合并词条，请更新主词条')


def _failure_details(exc):
    details = {'error': type(exc).__name__}
    if isinstance(exc, StructuredOutputError):
        details['error_code'] = exc.code
        if exc.code == 'output_truncated':
            details.update(finish_reason='length', output_tokens=exc.output_tokens,
                           max_output_tokens=exc.max_output_tokens)
            usage = f"（输出 {exc.output_tokens if exc.output_tokens is not None else '未知'} / 上限 {exc.max_output_tokens} Token）"
            return '模型输出被截断' + (usage if exc.max_output_tokens else ''), details
        if exc.code == 'invalid_schema':
            fields = []
            for issue in exc.fields:
                path = ''
                for part in issue['field']:
                    if isinstance(part, int):
                        path += f'[{part}]'
                    else:
                        name = part if re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]{0,63}', part) else '?'
                        path = f'{path}.{name}' if path else name
                fields.append({'path': path or '$', 'type': issue['type']})
            details['validation_fields'] = fields
            return 'Wiki 字段校验失败', details
        summary = {'invalid_json': '模型输出无法解析为 JSON', 'empty_output': '模型返回空内容'}
        return summary.get(exc.code, '模型结构化输出失败'), details
    if isinstance(exc, ModelServiceError):
        code = exc.code if isinstance(exc.code, str) and re.fullmatch(r'[\w.\-]{1,80}', exc.code, re.ASCII) else None
        details.update(error_code=code, http_status=exc.status_code)
        description = ' · '.join(str(item) for item in (code, exc.status_code) if item is not None)
        return '模型服务调用失败' + (f'（{description}）' if description else ''), details
    if isinstance(exc, TimeoutError):
        return 'Wiki 编译超过总时限', details
    if isinstance(exc, BudgetExceeded):
        return 'Wiki 编译超过调用预算', details
    if isinstance(exc, WikiTitleConflict):
        details.update(error_code='duplicate_wiki_title', candidate_slugs=list(exc.slugs))
        return '需要复用已有 Wiki 词条' + (f'（{", ".join(exc.slugs)}）' if exc.slugs else ''), details
    if isinstance(exc, WikiCompileConflict):
        return 'Wiki 词条版本、原文或编译租约发生变化', details
    return f"Wiki 编译未完成（{type(exc).__name__}）", details


def _status(control):
    batch = control.batch if control is not None else {}
    result = {key: batch.get(key, default) for key, default in _IDLE.items()}
    result["waiting_for_current"] = bool(
        result["waiting_for_current"] and control.lease_token
        and batch.get("waiting_for_token") == str(control.lease_token)
    )
    if result["running"]:
        result["active"] = len(batch.get("leases", {})) + int(
            control.lease_token is not None and not result["waiting_for_current"]
        )
    return result


async def status(session):
    return _status(await session.get(PublicWikiCompileControl, 1, populate_existing=True))


async def _locked_control(session):
    await session.execute(insert(PublicWikiCompileControl).values(id=1, batch={}).on_conflict_do_nothing())
    return await session.get(PublicWikiCompileControl, 1, with_for_update=True, populate_existing=True)


async def lock_catalog(session):
    """Serialize catalog writes with the worker's final lease check."""
    await _locked_control(session)


async def check_idle(session):
    """Ensure no active compile lease or running batch before catalog repairs."""
    control = await _locked_control(session)
    await _expire_leases(session, control, await database_now(session))
    job = _status(control)
    if job["running"] or job["active"] > 0 or control.lease_token is not None:
        raise WikiCompileBusy("已有 Wiki 编译正在执行，请等待完成后再修复")


async def _reset_processing(session, document_id):
    ingest = await session.get(PublicWikiIngestion, document_id, with_for_update=True, populate_existing=True)
    if ingest is not None and ingest.status == "processing":
        ingest.status = "pending"


async def _expire_leases(session, control, now):
    if control.lease_token is not None and control.lease_until <= now:
        await _reset_processing(session, control.lease_document_id)
        control.lease_token = control.lease_until = control.lease_document_id = None
    batch = control.batch
    leases = batch.get("leases", {})
    live = {}
    for index, lease in leases.items():
        if datetime.fromisoformat(lease["until"]) > now:
            live[index] = lease
        else:
            await _reset_processing(session, uuid.UUID(batch["targets"][int(index)]))
    if live != leases:
        control.batch = {**batch, "leases": live}
    if batch.get("running") and batch.get("stop_requested") and not (live or control.lease_token):
        control.batch = {**control.batch, "running": False}


async def start(session, actor_id, *, include_failed, force, failed_only=False):
    control = await _locked_control(session)
    await _expire_leases(session, control, await database_now(session))
    active = control.lease_token is not None
    if _status(control)["running"]:
        return {"started": False, "job": _status(control)}

    statuses = ["failed"] if failed_only else ["pending"]
    if not failed_only:
        if force or include_failed:
            statuses.append("failed")
        if force:
            statuses.append("compiled")
    eligible = PublicWikiIngestion.status.in_(statuses)
    if active and not failed_only:
        eligible = or_(eligible, (PublicWikiIngestion.document_id == control.lease_document_id)
                       & (PublicWikiIngestion.status == "processing"))
    targets = (await session.execute(
        select(PublicWikiIngestion.document_id)
        .join(Document, Document.id == PublicWikiIngestion.document_id)
        .where(public_document_clause(), eligible)
        .order_by(PublicWikiIngestion.updated_at, PublicWikiIngestion.document_id)
    )).scalars().all()
    if not targets:
        return {"started": False, "job": _status(control)}
    control.batch = {
        **_IDLE, "running": True, "total": len(targets), "targets": [str(doc_id) for doc_id in targets],
        "actor_id": str(actor_id), "force": force and not failed_only, "waiting_for_current": active,
        "waiting_for_token": str(control.lease_token) if active else None,
    }
    return {"started": True, "job": _status(control)}


async def stop(session):
    control = await _locked_control(session)
    await _expire_leases(session, control, await database_now(session))
    job = _status(control)
    if job["running"]:
        finishing = job["active"] > 0
        control.batch = {**control.batch, "running": finishing, "stop_requested": True, "waiting_for_current": False}
    return _status(control)


async def claim(session, document_id=None, *, actor_id=None, force=False):
    control = await _locked_control(session)
    now = await database_now(session)
    manual = document_id is not None
    await _expire_leases(session, control, now)
    # The original singleton lease also covers single-document requests and automatic publishing.
    if control.lease_token is not None:
        if manual:
            raise WikiCompileBusy("已有 Wiki 编译正在执行")
        return None
    batch = control.batch
    batch_active = batch.get("running", False)
    batch_index = None
    if manual and batch_active:
        raise WikiCompileBusy("已有 Wiki 批次正在执行")
    if batch_active:
        leases = batch.get("leases", {})
        if batch["stop_requested"] or len(leases) >= settings.WIKI_COMPILE_CONCURRENCY:
            return None
        completed = set(batch.get("completed", []))
        batch_index = next((index for index in range(batch.get("cursor", batch["processed"]), batch["total"])
                            if index not in completed and str(index) not in leases), None)
        if batch_index is None:
            return None
        document_id = uuid.UUID(batch["targets"][batch_index])
        actor_id, force = uuid.UUID(batch["actor_id"]), batch["force"]
    elif not manual and settings.WIKI_AUTO_COMPILE_ENABLED:
        row = (await session.execute(
            select(PublicWikiIngestion.document_id, Document.published_by)
            .join(Document, Document.id == PublicWikiIngestion.document_id)
            .where(public_document_clause(), PublicWikiIngestion.auto_queued.is_(True),
                   PublicWikiIngestion.status == "pending")
            .order_by(PublicWikiIngestion.updated_at, PublicWikiIngestion.document_id).limit(1)
        )).first()
        if row is not None:
            document_id, actor_id = row
    if document_id is None:
        return None

    ingest = await session.get(PublicWikiIngestion, document_id, with_for_update=True, populate_existing=True)
    if ingest is not None and ingest.status != "unlinked":
        if ingest.status != "compiled" or force:
            ingest.status = "processing"
        ingest.attempts = int(ingest.attempts or 0) + int(ingest.status == "processing")
    token = uuid.uuid4()
    until = now + timedelta(seconds=settings.KNOWLEDGE_INDEX_TIMEOUT + 30)
    if batch_index is None:
        control.lease_token, control.lease_document_id, control.lease_until = token, document_id, until
    else:
        control.batch = {
            **batch, "waiting_for_current": False,
            "leases": {**leases, str(batch_index): {"token": str(token), "until": until.isoformat()}},
        }
    return document_id, actor_id, force, token, batch_index


async def _check_lease(session, work):
    _, _, _, token, batch_index = work
    control = await _locked_control(session)
    if batch_index is None:
        matches, until = control.lease_token == token, control.lease_until
    else:
        lease = control.batch.get("leases", {}).get(str(batch_index))
        matches = lease is not None and lease["token"] == str(token)
        until = datetime.fromisoformat(lease["until"]) if matches else None
    if not matches or until is None or until <= await database_now(session):
        raise WikiCompileConflict("Wiki 编译租约已失效")
    return control


async def _finish(session, work, *, result=None, error="", diagnostics=None):
    doc_id, actor_id, _, _, batch_index = work
    control = await _check_lease(session, work)
    ingest = await session.get(PublicWikiIngestion, doc_id, with_for_update=True, populate_existing=True)
    if ingest is not None:
        if error and ingest.status == "processing":
            ingest.status = "failed"
            diagnostics = diagnostics or {}
            fields = diagnostics.get('validation_fields', [])
            field_summary = '、'.join(f"{item['path']}（{item['type']}）" for item in fields[:2])
            ingest.error_message = (f'{error} · {field_summary}' if field_summary else error)[:500]
            ingest.auto_queued = False
            document = await session.get(Document, doc_id)
            summary = f'《{document.filename}》· {error}' if document is not None else error
            session.add(PublicWikiLog(action='compile_failed', summary=summary[:500],
                                      details={'document_id': str(doc_id), **diagnostics}, actor_id=actor_id))
        elif result is not None and ingest.status == "compiled":
            ingest.auto_queued = False
    if batch_index is not None:
        previous = control.batch
        leases = dict(previous["leases"])
        del leases[str(batch_index)]
        processed = previous["processed"] + 1
        completed = set(previous.get("completed", [])) | {batch_index}
        cursor = previous.get("cursor", previous["processed"])
        while cursor in completed:
            completed.remove(cursor)
            cursor += 1
        control.batch = {
            **previous,
            "leases": leases, "cursor": cursor, "completed": sorted(completed), "processed": processed,
            "compiled": previous["compiled"] + int(bool(result and not result["skipped"])),
            "failed": previous["failed"] + int(bool(error)),
            "running": bool(leases) if previous["stop_requested"] else processed < previous["total"],
            "last_error": error or previous["last_error"],
        }
    else:
        control.lease_token = control.lease_until = control.lease_document_id = None
    await session.commit()


async def run_claimed(session, service, work):
    """Commit the result and cursor together. A stale worker can never publish."""
    doc_id, actor_id, force, _, batch_index = work
    attempts = 2 if batch_index is None else max(2, settings.WIKI_COMPILE_CONCURRENCY)
    preferred_slugs = ()
    try:
        async with asyncio.timeout(settings.KNOWLEDGE_INDEX_TIMEOUT):
            for attempt in range(attempts):
                try:
                    await _check_lease(session, work)
                    await session.commit()
                    result = await service.compile_document(
                        session, doc_id, actor_id=actor_id, force=force,
                        before_save=lambda: _check_lease(session, work),
                        **({'preferred_slugs': preferred_slugs} if preferred_slugs else {}),
                    )
                    await _finish(session, work, result=result)
                    return result
                except WikiCompileConflict as exc:
                    if attempt + 1 == attempts:
                        raise
                    if isinstance(exc, WikiTitleConflict):
                        preferred_slugs = exc.slugs
                    await session.rollback()
    except (Exception, BudgetExceeded) as exc:
        await session.rollback()
        error, diagnostics = _failure_details(exc)
        try:
            await _finish(session, work, error=error, diagnostics=diagnostics)
        except WikiCompileConflict:
            await session.rollback()
        log_event(logger, logging.WARNING, 'Wiki 编译未完成', document_id=str(doc_id), model=settings.chat_model,
                  reason=error, **diagnostics)
        if isinstance(exc, BudgetExceeded):
            raise
        return None
    except asyncio.CancelledError:
        await session.rollback()
        try:
            control = await _check_lease(session, work)
            await _reset_processing(session, doc_id)
            if batch_index is None:
                control.lease_token = control.lease_until = control.lease_document_id = None
            else:
                batch = control.batch
                leases = dict(batch["leases"])
                del leases[str(batch_index)]
                control.batch = {**batch, "leases": leases, "running": bool(leases) or not batch["stop_requested"]}
            await session.commit()
        except WikiCompileConflict:
            await session.rollback()
        raise
