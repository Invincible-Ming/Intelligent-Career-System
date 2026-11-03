"""Short database transactions fence chat writers without pinning a connection."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from datetime import timedelta

from fastapi import HTTPException
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeout

from app.core.config import settings
from app.core.models import ChatGenerationLease, Conversation

logger = logging.getLogger(__name__)


def transient_renewal_error(exc):
    return (isinstance(exc, (TimeoutError, ConnectionError, OSError, PoolTimeout, OperationalError, InterfaceError))
            or isinstance(exc, DBAPIError) and (exc.connection_invalidated
                or getattr(exc.orig, 'sqlstate', None) in {'40001', '40P01', '55P03'}))


class ChatLeaseLost(Exception):
    def __init__(self, message='对话执行资格已失效，请重新载入历史后重试', *, code='lease_lost'):
        super().__init__(message)
        self.code = code


class ChatLease:
    def __init__(self, factory, conversation_id, token, *, valid_until=None):
        self.factory, self.conversation_id, self.token = factory, conversation_id, token
        self.task = None
        self.heartbeat = None
        self.lost = False
        self.closed = False
        self.failure_code = None
        # Conservative local deadline measured BEFORE the confirmed DB update.
        # No wall-clock assumption and no extension after an ambiguous COMMIT.
        self.valid_until = valid_until if valid_until is not None else time.monotonic() + settings.CHAT_LEASE_SECONDS

    @classmethod
    async def acquire(cls, factory, conversation_id, owner_id):
        token = uuid.uuid4()
        started = time.monotonic()
        async with factory() as session:
            await session.execute(text("SET LOCAL lock_timeout = '2s'"))
            await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('chat-admission',0))"))
            exists = (await session.execute(select(Conversation.id).where(
                Conversation.id == conversation_id, Conversation.owner_id == owner_id))).scalar_one_or_none()
            if exists is None:
                raise HTTPException(404, '对话不存在或不可访问')
            live = ChatGenerationLease.expires_at > func.clock_timestamp()
            if (await session.execute(select(ChatGenerationLease.conversation_id).where(
                ChatGenerationLease.conversation_id == conversation_id, live))).scalar_one_or_none():
                raise HTTPException(409, '该对话正在生成回复，请等待完成')
            count = (await session.execute(select(func.count()).select_from(ChatGenerationLease).where(live))).scalar_one()
            if count >= settings.CHAT_MAX_CONCURRENT_GENERATIONS:
                raise HTTPException(429, '当前对话任务较多，请稍后重试', headers={'Retry-After': '3'})
            await session.execute(insert(ChatGenerationLease).values(
                conversation_id=conversation_id, token=token,
                expires_at=func.clock_timestamp() + timedelta(seconds=settings.CHAT_LEASE_SECONDS),
            ).on_conflict_do_update(index_elements=['conversation_id'], set_={
                'token': token, 'expires_at': func.clock_timestamp() + timedelta(seconds=settings.CHAT_LEASE_SECONDS),
            }))
            await session.commit()
        return cls(factory, conversation_id, token, valid_until=started + settings.CHAT_LEASE_SECONDS)

    def lose(self, code, error_type=None):
        if not self.lost:
            self.failure_code, self.lost = code, True
            logger.warning('对话执行资格失效 conversation_id=%s reason=%s error_type=%s',
                           self.conversation_id, code, error_type or '-')

    def bind(self):
        self.check()
        self.task = asyncio.current_task()
        if self.heartbeat is None:
            self.heartbeat = asyncio.create_task(self._renew_loop())

    def check(self):
        if not self.lost and not self.closed and time.monotonic() >= self.valid_until:
            self.lose('lease_expired')
        if self.lost or self.closed:
            raise ChatLeaseLost(code=self.failure_code or 'lease_lost')

    async def guard(self, session):
        self.check()
        # Keep this lock through the message/summary commit. A stale writer can
        # neither append a result nor race a replacement acquiring the lease.
        with session.no_autoflush:
            row = (await session.execute(select(ChatGenerationLease.conversation_id).where(
                ChatGenerationLease.conversation_id == self.conversation_id,
                ChatGenerationLease.token == self.token,
                ChatGenerationLease.expires_at > func.clock_timestamp(),
            ).with_for_update())).scalar_one_or_none()
        if row is None:
            self.lose('lease_lost')
            raise ChatLeaseLost('对话执行资格已失效，请重新载入历史后重试')

    async def renew(self):
        self.check()
        started = time.monotonic()
        async with asyncio.timeout(min(5, self.valid_until - started)), self.factory() as session:
            await session.execute(text("SET LOCAL lock_timeout = '2s'"))
            result = await session.execute(update(ChatGenerationLease).where(
                ChatGenerationLease.conversation_id == self.conversation_id,
                ChatGenerationLease.token == self.token,
                ChatGenerationLease.expires_at > func.clock_timestamp(),
            ).values(expires_at=func.clock_timestamp() + timedelta(seconds=settings.CHAT_LEASE_SECONDS)))
            if result.rowcount != 1:
                raise ChatLeaseLost('对话租约续期失败')
            await session.commit()
        self.valid_until = started + settings.CHAT_LEASE_SECONDS

    async def _renew_loop(self):
        try:
            while True:
                await asyncio.sleep(settings.CHAT_LEASE_SECONDS / 3)
                for attempt in range(2):
                    try:
                        await self.renew()
                        break
                    except ChatLeaseLost as exc:
                        self.lose(exc.code, type(exc).__name__)
                        raise
                    except Exception as exc:
                        remaining = self.valid_until - time.monotonic()
                        delay = min(1, settings.CHAT_LEASE_SECONDS / 12)
                        margin = min(2, settings.CHAT_LEASE_SECONDS / 6)
                        if attempt or not transient_renewal_error(exc) or remaining <= delay + margin:
                            self.lose('lease_renewal_failed', type(exc).__name__)
                            raise
                        logger.warning('对话续租短暂失败，将在已确认租约内重试 conversation_id=%s error_type=%s',
                                       self.conversation_id, type(exc).__name__)
                        await asyncio.sleep(delay)
        except asyncio.CancelledError:
            raise
        except Exception:
            if self.task is not None and not self.task.done():
                self.task.cancel('chat_lease_lost')

    async def close(self):
        self.closed = True
        if self.heartbeat is not None:
            self.heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.heartbeat
        async with self.factory() as session:
            await session.execute(delete(ChatGenerationLease).where(
                ChatGenerationLease.conversation_id == self.conversation_id, ChatGenerationLease.token == self.token))
            await session.commit()
