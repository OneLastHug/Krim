"""Peer lifecycle observers must preserve existing delegated-tree callbacks."""

from __future__ import annotations

from types import SimpleNamespace
from typing import cast

import pytest

from krim_agent.contracts import ServiceError
from krim_agent.runtime.lifecycle import LifecycleChain, attach_lifecycle
from krim_agent.runtime.service import RunService


class Observer:
    def __init__(self, name: str, events: list[tuple[str, str]], error: Exception | None = None):
        self.name, self.events, self.error = name, events, error

    async def _record(self, kind: str) -> None:
        self.events.append((self.name, kind))
        if self.error is not None:
            raise self.error

    async def on_settled(self, run_id: str, status: str, code: str | None) -> None:
        assert run_id == "run" and status == "completed" and code is None
        await self._record("settled")

    async def on_cancelled(self, run_id: str) -> None:
        assert run_id == "run"
        await self._record("cancelled")

    async def on_stopping(self, run_id: str) -> None:
        assert run_id == "run"
        await self._record("stopping")


async def test_single_legacy_observer_keeps_its_exact_identity() -> None:
    events: list[tuple[str, str]] = []
    runtime = cast(RunService, SimpleNamespace(lifecycle=None))
    existing = Observer("subagents", events)
    attach_lifecycle(runtime, existing)
    assert runtime.lifecycle is existing
    attach_lifecycle(runtime, existing)
    assert runtime.lifecycle is existing


async def test_legacy_runtime_shell_can_attach_its_first_observer() -> None:
    events: list[tuple[str, str]] = []
    runtime = cast(RunService, SimpleNamespace())
    observer = Observer("process-subagents", events)
    attach_lifecycle(runtime, observer)
    assert runtime.lifecycle is observer
    await runtime.lifecycle.on_stopping("run")
    assert events == [("process-subagents", "stopping")]


async def test_peer_attachment_preserves_order_and_does_not_duplicate_hooks() -> None:
    events: list[tuple[str, str]] = []
    legacy, peer = Observer("subagents", events), Observer("peer", events)
    runtime = cast(RunService, SimpleNamespace(lifecycle=legacy))
    attach_lifecycle(runtime, peer)
    attach_lifecycle(runtime, legacy)
    attach_lifecycle(runtime, peer)
    chain = runtime.lifecycle
    assert isinstance(chain, LifecycleChain)
    assert chain.observers == (legacy, peer)
    await chain.on_stopping("run")
    await chain.on_cancelled("run")
    await chain.on_settled("run", "completed", None)
    assert events == [
        ("subagents", "stopping"), ("peer", "stopping"),
        ("subagents", "cancelled"), ("peer", "cancelled"),
        ("subagents", "settled"), ("peer", "settled"),
    ]


async def test_non_storage_failure_still_notifies_other_domains() -> None:
    events: list[tuple[str, str]] = []
    failure = RuntimeError("observer-failure")
    chain = LifecycleChain(Observer("subagents", events, failure), Observer("peer", events))
    with pytest.raises(RuntimeError) as error:
        await chain.on_stopping("run")
    assert error.value is failure
    assert events == [("subagents", "stopping"), ("peer", "stopping")]


async def test_storage_error_has_priority_and_all_hooks_get_the_transition() -> None:
    events: list[tuple[str, str]] = []
    chain = LifecycleChain(
        Observer("first", events, RuntimeError("defect")),
        Observer("subagents", events, ServiceError("storage_unavailable", 503)),
        Observer("peer", events),
    )
    with pytest.raises(ServiceError, match="storage_unavailable"):
        await chain.on_settled("run", "completed", None)
    assert events == [("first", "settled"), ("subagents", "settled"), ("peer", "settled")]
