"""评测实验状态存储。

原先状态只存在进程内 dict，重启即丢、多 worker 下各自为政。
使用本地原子存档长期保存，Redis 负责共享缓存，内存负责故障降级。

设计取舍：

- 状态按 owner_id 分前缀，列表查询只扫描当前管理员自己的命名空间，
  不存在跨用户泄漏；与系统其他部分的 owner_id 隔离维度一致。
- Redis 不可用时降级为进程内 dict，保证评测仍能跑完（只是不持久化）。
- Redis 终态缓存保留七天；本地记录与报告长期保留，不受缓存清理影响。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
import uuid
from pathlib import Path
from typing import Any

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.config import settings
from app.services.redis_pool import get_redis

logger = logging.getLogger(__name__)

KEY_PREFIX = "career:evaluation:v1"
# 终态实验保留时长：足够排查问题，又不会让 Redis 无限增长。
TERMINAL_TTL = 7 * 24 * 3600
STATUS_DIR = Path(__file__).resolve().parents[2] / 'evaluation_reports' / 'experiments'


class ExperimentStore:
    """评测实验状态的 Redis 存储，含进程内降级。"""

    def __init__(self, *, directory: Path | None = None) -> None:
        self._client: Redis | None = None
        self._skip_until = 0.0
        self._fallback: dict[str, dict[str, Any]] = {}
        # 启动时无法得知Redis 里有哪些键，降级期间补记已知的键以便回写。
        self._fallback_keys: set[str] = set()
        self.directory = directory if directory is not None else STATUS_DIR

    def _owner_dir(self, owner_id: str) -> Path:
        return self.directory / hashlib.sha256(owner_id.encode()).hexdigest()

    def _archive_path(self, owner_id: str, experiment_id: str) -> Path:
        return self._owner_dir(owner_id) / (hashlib.sha256(experiment_id.encode()).hexdigest() + '.json')

    def _archive(self, snapshot: dict) -> None:
        target = self._archive_path(snapshot['owner_id'], snapshot['experiment_id'])
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temp = target.with_name('.' + uuid.uuid4().hex + '.tmp')
        try:
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                json.dump(snapshot, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, target)
        finally:
            temp.unlink(missing_ok=True)

    def _read_archive(self, path: Path, owner_id: str, experiment_id: str | None = None) -> dict | None:
        try:
            if path.stat().st_size > 128 * 1024:
                return None
            value = json.loads(path.read_text(encoding='utf-8'))
            if (isinstance(value, dict) and value.get('owner_id') == owner_id
                    and isinstance(value.get('experiment_id'), str)
                    and (experiment_id is None or value['experiment_id'] == experiment_id)
                    and value.get('status') in {'running', 'paused', 'completed', 'failed'}):
                return value
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            logger.warning('评测记录存档不可读，已跳过')
        return None

    def _list_archives(self, owner_id: str) -> list[dict]:
        return [value for path in self._owner_dir(owner_id).glob('*.json')
                if (value := self._read_archive(path, owner_id)) is not None]

    @staticmethod
    def _updated_at(value: dict) -> float:
        try:
            return float(value.get('updated_at', value.get('started_at', 0)))
        except (ValueError, TypeError):
            return 0

    @property
    def enabled(self) -> bool:
        return bool(settings.EVALUATION_STORE_REDIS_ENABLED)

    @property
    def client(self) -> Redis:
        if self._client is None:
            self._client = get_redis()
        return self._client

    def unavailable(self, exc: Exception) -> None:
        """Redis 不可用时熔断，并同步现有降级状态，供恢复后回写。"""

        self._skip_until = time.monotonic() + 30
        logger.warning(
            "Redis 评测状态存储暂不可用（%s），暂用进程内状态",
            type(exc).__name__,
        )
        for key in self._fallback:
            self._fallback_keys.add(key)

    @staticmethod
    def key(owner_id: str, experiment_id: str) -> str:
        return f"{KEY_PREFIX}:{owner_id}:{experiment_id}"

    async def initialize(self) -> None:
        if not self.enabled:
            return

        try:
            await self.client.ping()
            logger.info("Redis 评测状态存储已连接")
        except RedisError as exc:
            self.unavailable(exc)

    @property
    def _degraded(self) -> bool:
        return not self.enabled or time.monotonic() < self._skip_until

    async def save(
            self,
            *,
            owner_id: str,
            experiment_id: str,
            status: dict[str, Any],
    ) -> None:
        """写入或更新实验状态。

        存的是拷贝：调用方后续修改原 dict 不应影响已落库的状态。
        """

        key = self.key(owner_id, experiment_id)
        snapshot = {**status, 'owner_id': owner_id, 'experiment_id': experiment_id, 'updated_at': time.time()}
        payload = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"))
        self._fallback[key] = snapshot
        try:
            await asyncio.to_thread(self._archive, snapshot)
        except OSError as exc:
            logger.error('评测记录落盘失败（%s），暂依赖 Redis 和内存', type(exc).__name__)

        if self._degraded:
            self._fallback_keys.add(key)
            return

        try:
            terminal = snapshot.get("status") in {"completed", "failed"}
            await self.client.set(
                key,
                payload,
                ex=TERMINAL_TTL if terminal else None,
            )
            self._fallback_keys.discard(key)
        except RedisError as exc:
            self.unavailable(exc)

    async def get(
            self,
            *,
            owner_id: str,
            experiment_id: str,
    ) -> dict[str, Any] | None:
        """读取单个实验状态；不属于该owner 时返回 None。

        返回的是拷贝，调用方可以安全地读-改-写后再 save。
        """

        key = self.key(owner_id, experiment_id)
        archived = await asyncio.to_thread(self._read_archive,
            self._archive_path(owner_id, experiment_id), owner_id, experiment_id)
        candidates = [archived, self._fallback.get(key)]

        if not self._degraded:
            try:
                raw = await self.client.get(key)
                if raw is not None:
                    candidates.append(json.loads(raw))
            except (RedisError, ValueError) as exc:
                if isinstance(exc, ValueError):
                    # 数据损坏视同未命中，并顺手清掉坏键。
                    try:
                        await self.client.delete(key)
                    except RedisError:
                        pass
                else:
                    self.unavailable(exc)

        valid = [value for value in candidates if isinstance(value, dict)
                 and value.get('owner_id') == owner_id and value.get('experiment_id') == experiment_id]
        return dict(max(valid, key=self._updated_at)) if valid else None

    async def list_for_owner(
            self,
            *,
            owner_id: str,
    ) -> list[dict[str, Any]]:
        """列出该管理员名下全部实验，按创建时间倒序。"""

        prefix = f"{KEY_PREFIX}:{owner_id}:"
        statuses: list[dict[str, Any]] = await asyncio.to_thread(self._list_archives, owner_id)

        if not self._degraded:
            try:
                keys = [key async for key in self.client.scan_iter(match=f"{prefix}*")]
                if keys:
                    values = await self.client.mget(keys)
                    for raw in values:
                        if raw is None:
                            continue
                        try:
                            statuses.append(json.loads(raw))
                        except ValueError:
                            continue
            except RedisError as exc:
                self.unavailable(exc)

        # Merge, do not discard newer degraded writes when Redis has older keys.
        statuses.extend([
                dict(status)
                for key, status in self._fallback.items()
                if key.startswith(prefix)
            ])
        merged = {}
        for status in statuses:
            if not isinstance(status, dict) or status.get('owner_id') != owner_id:
                continue
            identifier = status.get('experiment_id')
            if not isinstance(identifier, str):
                continue
            if identifier not in merged or self._updated_at(status) > self._updated_at(merged[identifier]):
                merged[identifier] = status

        return sorted(
            merged.values(),
            key=lambda item: item.get("started_at", 0),
            reverse=True,
        )

    async def delete(
            self,
            *,
            owner_id: str,
            experiment_id: str,
    ) -> bool:
        """永久删除一条实验记录：Redis 键、进程内副本和本地存档。

        只删数据库记录，不碰报告文件 —— 报告由调用方按自己的路径约束处理。
        返回是否确实删掉了东西，便于端点区分「不存在」和「已删除」。
        """

        key = self.key(owner_id, experiment_id)
        removed = self._fallback.pop(key, None) is not None
        self._fallback_keys.discard(key)

        archive = self._archive_path(owner_id, experiment_id)
        try:
            await asyncio.to_thread(archive.unlink)
            removed = True
        except FileNotFoundError:
            pass
        except OSError as exc:
            logger.error('评测记录存档删除失败（%s）', type(exc).__name__)

        if not self._degraded:
            try:
                removed = bool(await self.client.delete(key)) or removed
            except RedisError as exc:
                self.unavailable(exc)

        return removed

    async def clear_expired(self) -> int:
        """清理终态实验的进程内副本。

        Redis 侧终态键自带 TTL，无需手动处理；这里只回收本地副本。
        """

        cleared = 0

        for key in list(self._fallback):
            if self._fallback[key].get("status") in {"completed", "failed"}:
                self._fallback.pop(key, None)
                self._fallback_keys.discard(key)
                cleared += 1

        return cleared

    async def close(self) -> None:
        # 共享池不由单个服务关闭，只丢弃自己的客户端引用。
        self._client = None
        self._fallback.clear()
        self._fallback_keys.clear()


experiment_store = ExperimentStore()
