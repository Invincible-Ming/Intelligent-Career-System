"""Registration/login/logout; registration can never create an administrator."""
import asyncio
import secrets
from datetime import UTC, datetime, timedelta
from typing import Annotated
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Form, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.models import AuthSession, RateLimitBucket, User, UserVoicePreference
from app.security.auth import (
    AuthenticatedUser,
    CurrentUser,
    anonymous_auth_limit,
    consume_limits,
    hash_password,
    registration_limit,
    token_hash,
    verify_password,
)
from app.services import registration_bloom, tts
from app.services.credits import credit_rules, ensure_wallet, wallet_info

router = APIRouter(prefix="/auth", tags=["登录"])
DatabaseSession = Annotated[AsyncSession, Depends(get_db, scope="request")]
DUMMY_HASH = hash_password(secrets.token_urlsafe(24))


class UsernameInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=3, max_length=32, pattern=r"^[a-zA-Z0-9_]+$")

    @field_validator("username")
    @classmethod
    def lowercase(cls, value):
        return value.lower()


class Credentials(UsernameInput):
    password: str = Field(min_length=12, max_length=128)


async def user_response(user, session):
    saved = getattr(user, "voice_preference", None)
    return {"id": str(user.id), "username": user.username, "is_admin": user.is_admin,
            "knowledge_provider": "milvus",
            "tts_voice": tts.normalize_voice(saved.voice if saved else None),
            "credits": await wallet_info(session, user.id)}


@router.get("/options")
async def options():
    return {"registration_enabled": settings.AUTH_REGISTRATION_ENABLED,
            "knowledge_provider": settings.KNOWLEDGE_PROVIDER,
            "credit_rules": credit_rules(),
            "auth_cookie_name": settings.AUTH_COOKIE_NAME,
            "chat_max_input_chars": settings.CHAT_MAX_INPUT_CHARS, "chat_context_budget": settings.CHAT_CONTEXT_BUDGET,
            "chat_max_output_tokens": settings.CHAT_MAX_OUTPUT_TOKENS,
            "generation_requests_per_minute": settings.GENERATION_REQUESTS_PER_MINUTE,
            "generation_requests_per_day": settings.GENERATION_REQUESTS_PER_DAY,
            "upload_total_timeout": settings.UPLOAD_TOTAL_TIMEOUT, "api_total_timeout": settings.API_TOTAL_TIMEOUT,
            "chat_total_timeout": settings.CHAT_TOTAL_TIMEOUT,
            "analysis_total_timeout": settings.ANALYSIS_TOTAL_TIMEOUT,
            "plan_total_timeout": settings.PLAN_TOTAL_TIMEOUT,
            "match_total_timeout": settings.MATCH_TOTAL_TIMEOUT,
            "max_upload_size_mb": settings.MAX_UPLOAD_SIZE_MB, "jd_max_input_chars": settings.MAX_DOCUMENT_TEXT_CHARS,
            "document_batch_max_files": settings.DOCUMENT_BATCH_MAX_FILES,
            "document_batch_file_max_mb": min(settings.MAX_UPLOAD_SIZE_MB, settings.DOCUMENT_BATCH_FILE_MAX_MB),
            "document_batch_total_max_mb": settings.DOCUMENT_BATCH_TOTAL_MAX_MB,
            "feedback_max_input_chars": 2000, "search_max_input_chars": 2000}


@router.post("/username-availability", dependencies=[Depends(anonymous_auth_limit)])
async def username_availability(body: UsernameInput, response: Response, session: DatabaseSession):
    if not settings.AUTH_REGISTRATION_ENABLED:
        raise HTTPException(403, "当前未开放注册")
    response.headers["Cache-Control"] = "no-store"
    # The Bloom filter learns names lazily. A cache miss cannot establish availability.
    existing = await session.scalar(select(User.id).where(User.username == body.username))
    return {"available": existing is None}


@router.post("/register", status_code=201, dependencies=[Depends(anonymous_auth_limit), Depends(registration_limit)])
async def register(credentials: Credentials, request: Request, session: DatabaseSession):
    if not settings.AUTH_REGISTRATION_ENABLED:
        raise HTTPException(403, "当前未开放注册")
    username_exists = select(User.id).where(User.username == credentials.username)
    bloom_hit = await registration_bloom.might_contain(credentials.username)
    if bloom_hit and await session.scalar(username_exists) is not None:
        raise HTTPException(409, "该用户名不可用")
    user = User(username=credentials.username,
                password_hash=await asyncio.to_thread(hash_password, credentials.password),
                is_admin=False, voice_preference=None)
    session.add(user)
    try:
        await session.flush()
        await ensure_wallet(session, user.id)
        await session.commit()
    except IntegrityError:
        await session.rollback()
        # A cold or evicted filter learns an existing name on its first conflict.
        if bloom_hit is not None and await session.scalar(username_exists) is not None:
            await registration_bloom.remember(credentials.username)
        raise HTTPException(409, "该用户名不可用") from None
    # Count only after a successful commit: the pre-flight dependency checked
    # headroom without consuming, so failures never burn the daily quota.
    key = getattr(request.state, "registration_key", None)
    if key:
        await consume_limits([
            (f"registration-ip-day:{key}", 86400, settings.AUTH_REGISTRATIONS_PER_IP_DAY),
            ("registration-global-day", 86400, settings.AUTH_REGISTRATIONS_PER_DAY),
        ])
    if bloom_hit is not None:
        await registration_bloom.remember(credentials.username)
    return await user_response(user, session)


@router.post("/login", dependencies=[Depends(anonymous_auth_limit)])
async def login(credentials: Credentials, session: DatabaseSession):
    import hashlib
    username_key = hashlib.sha256(credentials.username.encode()).hexdigest()
    await consume_limits([(f"login-name:{username_key}", 60, 5)])
    user = (await session.execute(select(User).where(User.username == credentials.username))).scalar_one_or_none()
    valid = await asyncio.to_thread(verify_password, credentials.password, user.password_hash if user else DUMMY_HASH)
    if not valid or not user or not user.is_active:
        raise HTTPException(401, "用户名或密码不正确")
    token = secrets.token_urlsafe(32)
    expires = datetime.now(UTC) + timedelta(hours=settings.AUTH_SESSION_HOURS)
    session.add(AuthSession(token_hash=token_hash(token), user_id=user.id, expires_at=expires))
    await session.commit()
    return {"access_token": token, "token_type": "bearer", "expires_at": expires.isoformat(),
            "user": await user_response(user, session)}


@router.get("/me")
async def me(user: CurrentUser, session: DatabaseSession):
    return await user_response(user, session)


class VoicePreferenceBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    voice: str = Field(min_length=1, max_length=32)


@router.put("/me/voice")
async def update_voice(body: VoicePreferenceBody, user: AuthenticatedUser, session: DatabaseSession):
    """Persist the interviewer voice. The provider whitelist stays authoritative:
    a stale id from another provider degrades to the configured default."""
    if not tts.enabled():
        raise HTTPException(503, "服务端朗读未启用，暂无可保存的音色")
    voice = tts.normalize_voice(body.voice)
    await session.execute(
        insert(UserVoicePreference).values(user_id=user.id, voice=voice).on_conflict_do_update(
            index_elements=[UserVoicePreference.user_id], set_={"voice": voice}))
    await session.commit()
    return {"tts_voice": voice}


@router.post("/logout")
async def logout(request: Request, user: AuthenticatedUser, session: DatabaseSession):
    token = request.headers["authorization"].split(None, 1)[1]
    await session.execute(
        delete(AuthSession).where(AuthSession.token_hash == token_hash(token), AuthSession.user_id == user.id))
    await session.commit()
    return {"message": "已退出登录"}


def browser_return_url(request: Request, return_to: str) -> str:
    """Only allow an approved frontend sharing this host-only cookie."""
    parsed = urlsplit(return_to)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    if (origin not in settings.cors_origin_list or parsed.path not in ("", "/")
            or parsed.query or parsed.fragment or parsed.username or parsed.password
            or parsed.hostname != request.url.hostname):
        raise HTTPException(400, "登录返回地址必须是同域的已配置前端地址")
    if settings.AUTH_COOKIE_SECURE and parsed.scheme != "https":
        raise HTTPException(400, "安全 Cookie 需要 HTTPS 前端地址")
    return origin + "/"


def check_browser_origin(request: Request, return_to: str) -> str:
    destination = browser_return_url(request, return_to)
    backend_origin = f"{request.url.scheme}://{request.url.netloc}"
    if request.headers.get("origin") not in (backend_origin, destination.rstrip("/")):
        raise HTTPException(403, "不允许此来源提交登录操作")
    return destination


@router.post("/browser-login", include_in_schema=False)
async def browser_login(request: Request, session: DatabaseSession,
                        return_to: Annotated[str, Form(max_length=2048)],
                        username: Annotated[str, Form(max_length=32)],
                        password: Annotated[str, Form(max_length=128)]):
    check_browser_origin(request, return_to)
    try:
        await anonymous_auth_limit(request)
        credentials = Credentials(username=username, password=password)
        result = await login(credentials, session)
    except ValidationError:
        return JSONResponse({"detail": "请检查用户名格式及密码长度"}, status_code=422,
                            headers={"Cache-Control": "no-store"})
    except HTTPException as exc:
        if exc.status_code not in (401, 429):
            raise
        return JSONResponse({"detail": str(exc.detail)}, status_code=exc.status_code,
                            headers={"Cache-Control": "no-store", **(exc.headers or {})})
    response = JSONResponse({"logged_in": True}, headers={"Cache-Control": "no-store"})
    response.set_cookie(settings.AUTH_COOKIE_NAME, result["access_token"],
                        max_age=settings.AUTH_SESSION_HOURS * 3600,
                        expires=datetime.fromisoformat(result["expires_at"]),
                        httponly=True, secure=settings.AUTH_COOKIE_SECURE or request.url.scheme == "https",
                        samesite="lax", path="/")
    return response


@router.post("/browser-logout", include_in_schema=False)
async def browser_logout(request: Request, session: DatabaseSession,
                         return_to: Annotated[str, Form(max_length=2048)]):
    # Clearing an expired/revoked cookie must also succeed without authentication.
    check_browser_origin(request, return_to)
    token = request.cookies.get(settings.AUTH_COOKIE_NAME, "")
    if 32 <= len(token) <= 128:
        await session.execute(delete(AuthSession).where(AuthSession.token_hash == token_hash(token)))
        await session.commit()
    response = JSONResponse({"cleared": True}, headers={"Cache-Control": "no-store"})
    response.delete_cookie(settings.AUTH_COOKIE_NAME, path="/", httponly=True,
                           secure=settings.AUTH_COOKIE_SECURE or request.url.scheme == "https", samesite="lax")
    return response


@router.get("/usage")
async def usage(user: CurrentUser, session: DatabaseSession):
    """当前账户的生成配额使用情况（管理员不限次数）。"""
    if user.is_admin:
        return {"is_admin": True, "generation_daily": None, "generation_minute": None}
    now = datetime.now(UTC)
    timestamp = int(now.timestamp())
    day_start = datetime.fromtimestamp(timestamp - timestamp % 86400, UTC)
    minute_start = datetime.fromtimestamp(timestamp - timestamp % 60, UTC)
    day_key = f"generation-day:{user.id}"
    minute_key = f"generation-minute:{user.id}"
    # 必须按各自当前窗口精确匹配：分钟桶存在多条历史记录，
    # 只按 key 聚合会取到过期窗口的旧计数。
    stmt = select(RateLimitBucket.key, RateLimitBucket.count).where(
        RateLimitBucket.key.in_([day_key, minute_key]),
        RateLimitBucket.window_start.in_([day_start, minute_start]),
    )
    used = {key: count for key, count in (await session.execute(stmt)).all()}
    daily_limit = settings.GENERATION_REQUESTS_PER_DAY
    minute_limit = settings.GENERATION_REQUESTS_PER_MINUTE
    daily_used = min(used.get(day_key, 0), daily_limit)
    minute_used = min(used.get(minute_key, 0), minute_limit)
    return {
        "is_admin": False,
        "generation_daily": {"used": daily_used, "limit": daily_limit,
                             "remaining": max(0, daily_limit - daily_used),
                             "resets_at": (day_start + timedelta(seconds=86400)).isoformat()},
        "generation_minute": {"used": minute_used, "limit": minute_limit,
                              "remaining": max(0, minute_limit - minute_used),
                              "resets_in_seconds": 60 - timestamp % 60},
    }

