"""Supervisor wakeups are hints; durable state and lease checks still drive transitions."""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from krim_agent.collaboration.execution import service as execution
from krim_agent.contracts import ServiceError


@pytest.fixture
def supervisor(monkeypatch):
    deliveries = SimpleNamespace(renew=AsyncMock())
    service = execution.ExecutionService(SimpleNamespace(
        application=None, store=None, messages=None, deliveries=deliveries, authorizer=None,
        configuration=SimpleNamespace(delivery_lease_seconds=4.0),
    ))
    monkeypatch.setattr(service, "bind", AsyncMock(return_value=SimpleNamespace(turn_id="turn")))
    monkeypatch.setattr(
        service, "_refresh_binding_claim", AsyncMock(side_effect=lambda owned: owned),
    )
    monkeypatch.setattr(service, "_advance_work_mode", AsyncMock(return_value=None))
    monkeypatch.setattr(service, "_with_preparation_lease", AsyncMock(return_value=None))
    monkeypatch.setattr(service, "settle_workspace_preparation", AsyncMock())
    monkeypatch.setattr(service, "_bind_run", AsyncMock())
    monkeypatch.setattr(service, "_save_claim", AsyncMock())
    monkeypatch.setattr(service, "_complete", AsyncMock())
    return service


def claim(expires_at):
    return SimpleNamespace(delivery=SimpleNamespace(id="delivery"), expires_at=expires_at)


@pytest.mark.parametrize("notice", ["settled", "cancelled", "stopping"])
async def test_run_signal_during_bind_is_not_lost_or_shared(supervisor, monkeypatch, notice):
    monkeypatch.setattr(execution, "_SUPERVISOR_ACTIVE_RECHECK_SECONDS", 60)
    binding, resume = asyncio.Event(), asyncio.Event()
    current = claim(time.time() + 60)
    running = SimpleNamespace(run_id="run", status="running")
    completed = SimpleNamespace(run_id="run", status="completed")
    reads = AsyncMock(side_effect=[running, completed])
    monkeypatch.setattr(supervisor, "_owned_turn", reads)

    async def bind_run(owned, run_id):
        assert (owned, run_id) == (current, "run")
        binding.set()
        await resume.wait()

    monkeypatch.setattr(supervisor, "_bind_run", bind_run)
    task = asyncio.create_task(supervisor._supervise(current))
    try:
        async with asyncio.timeout(3):
            await binding.wait()
            unrelated = asyncio.Event()
            supervisor._run_wakes["unrelated"] = unrelated
            hook = getattr(supervisor, "on_" + notice)
            args = ("completed", None) if notice == "settled" else ()
            await hook("unmatched", *args)
            assert not supervisor._run_wakes["run"].is_set()
            await hook("run", *args)
            assert not unrelated.is_set()
            resume.set()
            await asyncio.shield(task)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert supervisor._run_wakes == {"unrelated": unrelated}
    assert reads.await_count == 2
    supervisor._complete.assert_awaited_once_with(current, completed)


async def test_fallback_rechecks_durable_revocation_without_signal(supervisor, monkeypatch):
    monkeypatch.setattr(execution, "_SUPERVISOR_ACTIVE_RECHECK_SECONDS", 0.01)
    current = claim(time.time() + 60)
    running = SimpleNamespace(run_id="run", status="running")
    reads = AsyncMock(side_effect=[running, ServiceError("permission_denied", 403)])
    fence = AsyncMock(return_value=True)
    cancel = AsyncMock()
    monkeypatch.setattr(supervisor, "_owned_turn", reads)
    monkeypatch.setattr(supervisor, "_fence_delivery", fence)
    monkeypatch.setattr(supervisor, "_cancel_execution", cancel)

    async with asyncio.timeout(3):
        await supervisor._supervise(current)

    assert reads.await_count == 2
    fence.assert_awaited_once_with("delivery", "permission_denied", claim=current)
    cancel.assert_awaited_once_with("delivery")
    supervisor._complete.assert_not_awaited()
    assert not supervisor._run_wakes


async def test_wait_is_bounded_by_lease_renewal(supervisor, monkeypatch):
    monkeypatch.setattr(execution, "_SUPERVISOR_ACTIVE_RECHECK_SECONDS", 60)
    current = claim(time.time() + supervisor.lease_seconds / 2 + 0.2)
    renewed = claim(time.time() + supervisor.lease_seconds)
    running = SimpleNamespace(run_id="run", status="running")
    completed = SimpleNamespace(run_id="run", status="completed")
    reads = AsyncMock(side_effect=[running, completed])
    supervisor.deliveries.renew.return_value = renewed
    monkeypatch.setattr(supervisor, "_owned_turn", reads)

    async with asyncio.timeout(1.5):
        await supervisor._supervise(current)

    assert [call.args[0] for call in reads.await_args_list] == [current, renewed]
    supervisor.deliveries.renew.assert_awaited_once_with(current, lease_seconds=4.0)
    supervisor._save_claim.assert_awaited_once_with(renewed)
    supervisor._complete.assert_awaited_once_with(renewed, completed)
    assert not supervisor._run_wakes


async def test_cancelling_supervisor_removes_its_run_wakeup(supervisor, monkeypatch):
    waiting = asyncio.Event()
    current = claim(time.time() + 60)
    reads = AsyncMock(return_value=SimpleNamespace(run_id="run", status="running"))
    monkeypatch.setattr(supervisor, "_owned_turn", reads)

    async def wait(wake, owned, *, active):
        assert active and owned is current and supervisor._run_wakes["run"] is wake
        waiting.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(supervisor, "_wait_for_recheck", wait)
    task = asyncio.create_task(supervisor._supervise(current))
    try:
        async with asyncio.timeout(3):
            await waiting.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert not supervisor._run_wakes
    supervisor._complete.assert_not_awaited()
