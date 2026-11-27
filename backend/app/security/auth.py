"""Opaque, revocable database sessions and server-owned identities."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated

import anyio
from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import delete, func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import AsyncSessionLocal, get_db
from app.core.limits import heavy_operation, operation_timeout, set_operation_actor
from app.core.models import AuthSession, OperationLease, RateLimitBucket, User
from app.services.credits import billing_scope

bearer = HTTPBearer(auto_error=False)


def hash_password(password):
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=32768, r=8, p=3, maxmem=64 * 1024 * 1024)
    return "scrypt$32768$8$3$" + salt.hex() + "$" + digest.hex()


def verify_password(password, encoded):
    try:
        algorithm, n, r, p, salt, digest = encoded.split("$")
        if (algorithm, n, r, p) != ("scrypt", "32768", "8", "3"):
            return False
        actual = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=int(n), r=int(r), p=int(p),
                                maxmem=64 * 1024 * 1024)
        return hmac.compare_digest(actual.hex(), digest)
    except (ValueError, TypeError):
        return False


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def rate_limit_message(key, ceiling, remaining):
    """Distinguish UI traffic from generation quotas without exposing internal bucket keys."""
    category = key.split(":", 1)[0]
    if category == "speech-minute":
        return f"朗读请求过于频繁（每分钟最多 {ceiling} 次），请在 {remaining} 秒后重试"
    if category == "speech-day":
        return f"今日朗读次数已达到上限（{ceiling} 次），请在配额重置后重试"
    if category == "api":
        return f"接口请求过于频繁（每分钟最多 {ceiling} 次），请在 {remaining} 秒后重试"
    if category == "generation-minute":
        return f"本分钟的生成、上传或检索次数已达到上限（{ceiling} 次），请在 {remaining} 秒后重试"
    if category == "generation-day":
        return f"今日的生成、上传或检索次数已达到上限（{ceiling} 次），请在配额重置后重试"
    if category == "generation-global-day":
        return "系统今日的生成、上传或检索次数已达到上限，请在配额重置后重试"
    if category in ("auth-ip", "login-name"):
        return f"登录或注册尝试过于频繁，请在 {remaining} 秒后重试"
    if category == "registration-ip-day":
        return f"该网络今日注册数量已达上限（{ceiling} 个），请明日再试或联系管理员"
    if category == "registration-global-day":
        return "今日注册名额已用完，请明日再试或联系管理员"
    return f"请求过于频繁，请在 {remaining} 秒后重试"


async def consume_limits(entries):
    """Atomic across users/workers, all counters roll back on a rejected request."""
    now = datetime.now(UTC)
    async with AsyncSessionLocal() as session:
        for key, seconds, ceiling in entries:
            timestamp = int(now.timestamp())
            start = datetime.fromtimestamp(timestamp - timestamp % seconds, UTC)
            statement = insert(RateLimitBucket).values(key=key, window_start=start, count=1)
            statement = statement.on_conflict_do_update(
                index_elements=[RateLimitBucket.key, RateLimitBucket.window_start],
                set_={"count": RateLimitBucket.count + 1}, where=RateLimitBucket.count < ceiling,
            ).returning(RateLimitBucket.count)
            if (await session.execute(statement)).scalar_one_or_none() is None:
                await session.rollback()
                remaining = seconds - timestamp % seconds
                raise HTTPException(429, rate_limit_message(key, ceiling, remaining),
                                    headers={"Retry-After": str(remaining)})
        await session.commit()


async def anonymous_auth_limit(request: Request):
    address = request.client.host if request.client else "unknown"
    key = hashlib.sha256(address.encode()).hexdigest()
    await consume_limits([(f"auth-ip:{key}", 60, settings.AUTH_REQUESTS_PER_MINUTE)])


async def registration_limit(request: Request):
    if not settings.AUTH_REGISTRATION_ENABLED:
        raise HTTPException(403, "当前未开放注册")
    address = request.client.host if request.client else "unknown"
    key = hashlib.sha256(address.encode()).hexdigest()
    # Read-only on purpose: failed signups (name taken, weak password…) must not
    # burn the daily quota. The counters are consumed after a successful commit.
    now = datetime.now(UTC)
    checks = [
        (f"registration-ip-day:{key}", 86400, settings.AUTH_REGISTRATIONS_PER_IP_DAY),
        ("registration-global-day", 86400, settings.AUTH_REGISTRATIONS_PER_DAY),
    ]
    async with AsyncSessionLocal() as session:
        for full_key, seconds, ceiling in checks:
            timestamp = int(now.timestamp())
            start = datetime.fromtimestamp(timestamp - timestamp % seconds, UTC)
            count = (await session.scalar(select(RateLimitBucket.count).where(
                RateLimitBucket.key == full_key, RateLimitBucket.window_start == start)))
            if count is not None and count >= ceiling:
                remaining = seconds - timestamp % seconds
                raise HTTPException(429, rate_limit_message(full_key, ceiling, remaining),
                                    headers={"Retry-After": str(remaining)})
    request.state.registration_key = key


async def get_current_user(request: Request,
                           credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
                           session: Annotated[AsyncSession, Depends(get_db, scope="request")]) -> User:
    if credentials is None or credentials.scheme.lower() != "bearer" or not 32 <= len(credentials.credentials) <= 128:
        raise HTTPException(401, "请先登录", headers={"WWW-Authenticate": "Bearer"})
    user = (await session.execute(select(User).join(AuthSession, AuthSession.user_id == User.id).where(
        AuthSession.token_hash == token_hash(credentials.credentials), AuthSession.expires_at > func.now(),
        User.is_active.is_(True),
    ))).scalar_one_or_none()
    if user is None:
        raise HTTPException(401, "登录已过期，请重新登录", headers={"WWW-Authenticate": "Bearer"})
    request.state.user_id = user.id
    # Admission/credit checks use short independent transactions. Release the
    # authentication read first so concurrent requests cannot hoard the pool
    # while waiting to borrow their second connection.
    await session.commit()
    return user


async def release_lease(identifier):
    async with AsyncSessionLocal() as session:
        await session.execute(delete(OperationLease).where(OperationLease.id == identifier))
        await session.commit()


async def operation_user(request: Request, user: Annotated[User, Depends(get_current_user)]):
    set_operation_actor(is_admin=user.is_admin)
    if not user.is_admin:
        await consume_limits([(f"api:{user.id}", 60, settings.API_REQUESTS_PER_MINUTE)])
    lease_id = None
    if heavy_operation(request.url.path, request.method):
        if not user.is_admin:
            await consume_limits([(f"generation-minute:{user.id}", 60, settings.GENERATION_REQUESTS_PER_MINUTE),
                                  (f"generation-day:{user.id}", 86400, settings.GENERATION_REQUESTS_PER_DAY),
                                  ("generation-global-day", 86400, settings.GLOBAL_GENERATION_REQUESTS_PER_DAY)])
        async with AsyncSessionLocal() as session:
            await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                                  {"key": str(user.id)})
            await session.execute(delete(OperationLease).where(OperationLease.owner_id == user.id,
                                                               OperationLease.expires_at <= func.now()))
            active = (await session.execute(select(func.count()).select_from(OperationLease).where(
                OperationLease.owner_id == user.id))).scalar_one()
            if active >= settings.MAX_CONCURRENT_OPERATIONS:
                raise HTTPException(429, "同时执行的操作过多，请等待当前任务结束", headers={"Retry-After": "5"})
            lease = OperationLease(owner_id=user.id, expires_at=datetime.now(UTC) + timedelta(
                seconds=operation_timeout(request.url.path) + 10))
            session.add(lease)
            await session.commit()
            lease_id = lease.id
    try:
        parts = request.url.path.strip('/').split('/')
        execution = None
        if len(parts) >= 3 and parts[1] in ('interview-sessions', 'documents', 'runs'):
            try:
                identifier = uuid.UUID(parts[2])
                execution = {'interview-sessions': 'practice', 'documents': 'document', 'runs': 'run'}[parts[1]] + ':' + str(identifier)
            except ValueError:
                pass
        with billing_scope(user.id, request.url.path, execution_id=execution):
            yield user
    finally:
        if lease_id:
            with anyio.CancelScope(shield=True):
                try:
                    async with asyncio.timeout(3):
                        await release_lease(lease_id)
                except (TimeoutError, asyncio.CancelledError):
                    pass  # Expiring leases also recover crashed/disconnected workers.


CurrentUser = Annotated[User, Depends(operation_user, scope="request")]
AuthenticatedUser = Annotated[User, Depends(get_current_user)]


async def require_admin(user: CurrentUser):
    if not user.is_admin:
        raise HTTPException(403, "该功能仅限管理员")
    return user


async def owned_record(session, model, identifier, owner_id):
    record = (await session.execute(
        select(model).where(model.id == identifier, model.owner_id == owner_id))).scalar_one_or_none()
    if record is None:
        raise HTTPException(404, "记录不存在或不可访问")
    return record
