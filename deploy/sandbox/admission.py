"""Bounded, owner-aware admission for every disposable container in one runner.

Counters change synchronously on its single event loop. A lease belongs to the
cleanup task, rather than the disconnected HTTP/WebSocket request.
"""
from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass


class ContainerBusy(Exception):
    pass


@dataclass(eq=False)
class ContainerLease:
    pool: ContainerPool
    owner: str
    released: bool = False

    def release(self):
        if self.released:
            return
        self.released = True
        self.pool._active[self.owner] -= 1
        if not self.pool._active[self.owner]:
            del self.pool._active[self.owner]
        self.pool._available += 1
        self.pool._drain()


class ContainerPool:
    def __init__(self, total=8, per_owner=2, max_waiters=64, per_owner_waiters=8):
        if not (1 <= per_owner <= total and 1 <= per_owner_waiters <= max_waiters):
            raise ValueError("Invalid container admission limits")
        self.total, self.per_owner = total, per_owner
        self.max_waiters, self.per_owner_waiters = max_waiters, per_owner_waiters
        self._available = total
        self._active = Counter()
        self._waiting = []

    @property
    def available(self):
        return self._available

    @property
    def waiting(self):
        return len(self._waiting)

    def _drain(self):
        # FIFO among eligible requests. A saturated user cannot block another
        # user while a global slot is available.
        for owner, future in list(self._waiting):
            if not self._available:
                break
            if self._active[owner] >= self.per_owner:
                continue
            self._waiting.remove((owner, future))
            self._active[owner] += 1
            self._available -= 1
            future.set_result(ContainerLease(self, owner))

    async def acquire(self, owner, timeout=15):
        owner = str(owner or "system")
        immediate = self._available and self._active[owner] < self.per_owner
        if not immediate and (len(self._waiting) >= self.max_waiters or
                sum(who == owner for who, _ in self._waiting) >= self.per_owner_waiters):
            raise ContainerBusy("容器排队名额已满，请稍后重试")
        future = asyncio.get_running_loop().create_future()
        ticket = (owner, future)
        self._waiting.append(ticket)
        self._drain()
        try:
            lease = await asyncio.wait_for(asyncio.shield(future), timeout)
            # Python 3.11 wait_for can return an already-completed future while
            # cancellation races with it. Do not hand an orphaned grant back.
            if asyncio.current_task().cancelling():
                raise asyncio.CancelledError()
            return lease
        except BaseException as exc:
            # Timeout/cancel can race with grant. Return exactly our own lease,
            # never a slot held by an unrelated running container.
            if future.done() and not future.cancelled():
                future.result().release()
            else:
                if ticket in self._waiting:
                    self._waiting.remove(ticket)
                future.cancel()
                self._drain()
            if isinstance(exc, TimeoutError):
                raise ContainerBusy("等待容器空位超时，请稍后重试") from None
            raise
