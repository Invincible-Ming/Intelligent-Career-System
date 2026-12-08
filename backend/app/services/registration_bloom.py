"""Redis Bloom filter for usernames observed by registration."""
import asyncio
import hashlib

from redis.exceptions import RedisError

from app.services.redis_pool import get_redis

KEY = "career:auth:registered-usernames:bloom:v1"
BIT_COUNT = 1 << 20
HASH_COUNT = 7
REDIS_TIMEOUT = 0.15


def _offsets(username: str):
    digest = hashlib.blake2b(username.encode(), digest_size=16).digest()
    start = int.from_bytes(digest[:8], "big")
    step = int.from_bytes(digest[8:], "big") | 1
    return [(start + index * step) % BIT_COUNT for index in range(HASH_COUNT)]


async def might_contain(username: str) -> bool | None:
    reads = [part for offset in _offsets(username) for part in ("GET", "u1", offset)]
    try:
        async with asyncio.timeout(REDIS_TIMEOUT):
            bits = await get_redis().execute_command("BITFIELD_RO", KEY, *reads)
        return len(bits) == HASH_COUNT and all(bits)
    except (RedisError, TimeoutError):
        return None


async def remember(username: str) -> None:
    writes = [part for offset in _offsets(username) for part in ("SET", "u1", offset, 1)]
    try:
        async with asyncio.timeout(REDIS_TIMEOUT):
            await get_redis().execute_command("BITFIELD", KEY, *writes)
    except (RedisError, TimeoutError):
        pass
