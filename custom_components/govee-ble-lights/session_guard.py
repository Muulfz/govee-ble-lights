"""Limits, priority and cancellation of BLE conversations (pure asyncio, no HA imports)."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable
from typing import TypeVar


T = TypeVar("T")


class SessionTimeoutError(TimeoutError):
    """The total session budget expired."""


class SessionClosedError(RuntimeError):
    """The config entry is unloading and no longer accepts conversations."""


def compute_poll_backoff(failures: int, base: float = 60.0, maximum: float = 600.0) -> float:
    """Deterministic bounded exponential backoff for failed background polls."""
    if failures <= 0:
        return 0.0
    exp = base * (2 ** min(int(failures) - 1, 10))
    return min(maximum, max(base, exp))


class SessionGuard:
    """Serializes BLE conversations, prioritizing urgent user commands over queued polls."""

    def __init__(self, timeout: float) -> None:
        self._timeout = timeout
        self._tasks: set[asyncio.Task[object]] = set()
        self._closed = False
        self._busy = False
        self._urgent_waiters: deque[asyncio.Future[None]] = deque()
        self._normal_waiters: deque[asyncio.Future[None]] = deque()

    async def run(self, work: Callable[[], Awaitable[T]], *, urgent: bool = False) -> T:
        if self._closed:
            raise SessionClosedError("a entrada Govee está a descarregar")
        task = asyncio.create_task(self._run_ordered(work, urgent))
        self._tasks.add(task)
        try:
            return await task
        finally:
            self._tasks.discard(task)

    async def _acquire(self, urgent: bool) -> None:
        if self._closed:
            raise SessionClosedError("a entrada Govee está a descarregar")
        if not self._busy:
            self._busy = True
            return
        fut = asyncio.get_running_loop().create_future()
        queue = self._urgent_waiters if urgent else self._normal_waiters
        queue.append(fut)
        try:
            await fut
        except asyncio.CancelledError:
            # If cancellation raced with handoff, pass the lock to the next waiter so it is not lost.
            if fut.done() and not fut.cancelled():
                self._release()
            else:
                try:
                    queue.remove(fut)
                except ValueError:
                    pass
            raise
        if self._closed:
            self._release()
            raise SessionClosedError("a entrada Govee está a descarregar")

    def _release(self) -> None:
        while self._urgent_waiters:
            nxt = self._urgent_waiters.popleft()
            if not nxt.done():
                nxt.set_result(None)
                return
        while self._normal_waiters:
            nxt = self._normal_waiters.popleft()
            if not nxt.done():
                nxt.set_result(None)
                return
        self._busy = False

    async def _run_ordered(self, work: Callable[[], Awaitable[T]], urgent: bool) -> T:
        acquired = False
        try:
            await self._acquire(urgent)
            acquired = True
            if self._closed:
                raise SessionClosedError("a entrada Govee está a descarregar")
            deadline = asyncio.timeout(self._timeout)
            try:
                async with deadline:
                    return await work()
            except TimeoutError as err:
                if deadline.expired():
                    raise SessionTimeoutError(
                        f"a conversa Bluetooth excedeu {self._timeout:.0f} segundos"
                    ) from err
                raise
        finally:
            if acquired:
                self._release()

    async def cancel_all(self) -> None:
        """Cancels running and queued work and waits for their cleanup."""
        self._closed = True
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        # Drain any waiter futures left unresolved.
        for q in (self._urgent_waiters, self._normal_waiters):
            for fut in list(q):
                if not fut.done():
                    fut.cancel()
            q.clear()
        self._busy = False
