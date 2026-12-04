"""Compose domain observers without replacing existing subagent lifecycle hooks.

Observers must commit their own idempotent domain transitions. An observer's
failure does not prevent other domains from seeing a persisted run transition;
the runtime still receives that failure under its existing error semantics.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from krim_agent.contracts import ServiceError

if TYPE_CHECKING:
    from krim_agent.runtime.service import RunLifecycle, RunService


class LifecycleChain:
    def __init__(self, *observers: RunLifecycle) -> None:
        if not observers or len({id(item) for item in observers}) != len(observers):
            raise ValueError("lifecycle chain requires distinct observers")
        self.observers = tuple(observers)

    async def _notify(
        self, callback: Callable[[RunLifecycle], Awaitable[None]],
    ) -> None:
        failure: Exception | None = None
        storage_failure: ServiceError | None = None
        for observer in self.observers:
            try:
                await callback(observer)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                if failure is None:
                    failure = error
                if (storage_failure is None and isinstance(error, ServiceError)
                        and error.code == "storage_unavailable"):
                    storage_failure = error
        if storage_failure is not None:
            raise storage_failure
        if failure is not None:
            raise failure

    async def on_settled(self, run_id: str, status: str, code: str | None) -> None:
        await self._notify(lambda observer: observer.on_settled(run_id, status, code))

    async def on_cancelled(self, run_id: str) -> None:
        await self._notify(lambda observer: observer.on_cancelled(run_id))

    async def on_stopping(self, run_id: str) -> None:
        await self._notify(lambda observer: observer.on_stopping(run_id))


def attach_lifecycle(runtime: RunService, observer: RunLifecycle) -> None:
    """Assembly-time only. Keep the single-observer legacy object unchanged."""
    existing = getattr(runtime, "lifecycle", None)
    if existing is observer:
        return
    if existing is None:
        runtime.lifecycle = observer
    elif isinstance(existing, LifecycleChain):
        if all(item is not observer for item in existing.observers):
            runtime.lifecycle = LifecycleChain(*existing.observers, observer)
    else:
        runtime.lifecycle = LifecycleChain(existing, observer)
