"""Limites e cancelamento das conversas Bluetooth da integração."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TypeVar


T = TypeVar("T")


class SessionTimeoutError(TimeoutError):
    """A conversa Bluetooth excedeu o tempo total permitido."""


class SessionClosedError(RuntimeError):
    """A entrada está a descarregar e já não aceita conversas."""


class SessionGuard:
    """Serializa conversas BLE e permite anulá-las ao descarregar a entrada."""

    def __init__(self, timeout: float) -> None:
        self._timeout = timeout
        self._lock = asyncio.Lock()
        self._tasks: set[asyncio.Task[object]] = set()
        self._closed = False

    async def run(self, work: Callable[[], Awaitable[T]]) -> T:
        if self._closed:
            raise SessionClosedError("a entrada Govee está a descarregar")
        task = asyncio.create_task(self._run_locked(work))
        self._tasks.add(task)
        try:
            return await task
        finally:
            self._tasks.discard(task)

    async def _run_locked(self, work: Callable[[], Awaitable[T]]) -> T:
        async with self._lock:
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

    async def cancel_all(self) -> None:
        """Anula também ordens à espera do trinco e espera pela sua limpeza."""
        self._closed = True
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
