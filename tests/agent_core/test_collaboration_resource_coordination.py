"""Real SQLite resource conflicts and recovery; no Docker or provider calls."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import Any

import pytest
from sqlalchemy import select, update

from krim_agent.collaboration.contracts import ResourceClaim, ResourceKey, ResourceLock
from krim_agent.contracts import RunRequest, ServiceError
from krim_agent.runtime.collaboration_resources import (
    DurableResourceCoordinator,
    conflicting,
    resources_overlap,
)
from krim_agent.storage.collaboration_resource_models import (
    collaboration_resource_requests as requests,
)
from krim_agent.storage.models import runs
from krim_agent.storage.sqlite import SQLiteStore


class Host:
    def __init__(self):
        self.epochs = {}
        self.hashes = {}
        self.aliases = {"alias": "project"}
        self.busy = False
        self.calls = []

    async def authorize(self, claim, connection):
        self.calls.append(claim)
        if self.epochs.get(claim.owner_run_id) != claim.producer_epoch:
            raise ServiceError("permission_denied")
        if any(lock.resource.resource_id == "forbidden" for lock in claim.locks):
            raise ServiceError("permission_denied")

    async def canonicalize(self, key, connection):
        return key.model_copy(update={"resource_id": self.aliases.get(key.resource_id,
                                                                    key.resource_id)})

    async def fingerprint(self, key):
        return self.hashes.get((key.resource_id, key.path))

    async def legacy_busy(self, key, connection):
        return self.busy and key.namespace == "project"


def request(run, key, *, path="src/file.py", mode="exclusive", project="project", epoch=1,
            expected=None):
    return ResourceClaim(
        request_key=key, owner_run_id=run, producer_epoch=epoch,
        locks=(ResourceLock(
            resource=ResourceKey(namespace="project", resource_id=project, path=path),
            mode=mode, expected_fingerprint=expected,
        ),),
    )


@asynccontextmanager
async def setup(tmp_path, *, fine=True, clock=None):
    store = await SQLiteStore.open(tmp_path / "resources.sqlite")
    host = Host()
    ids = []
    for i in range(4):
        run, _ = await store.begin(RunRequest(text="resource test", request_key=f"run-{i}"), {})
        ids.append(run.id)
        host.epochs[run.id] = 1
    async with store.engine.begin() as conn:
        await conn.execute(update(runs).values(status="running"))
    coordinator = DurableResourceCoordinator(
        store, authorize=host.authorize, canonicalize=host.canonicalize,
        fingerprint_of=host.fingerprint, legacy_busy=host.legacy_busy,
        fine_grained_project_locks=fine, poll_seconds=0.005,
        **({"clock": clock} if clock is not None else {}),
    )
    try:
        yield store, coordinator, host, ids
    finally:
        await coordinator.close()
        await store.close()


async def rows(store):
    async def read(conn):
        return [dict(r) for r in (await conn.execute(select(requests))).mappings().all()]
    return await store.work_read(read)


async def wait_for_waiter(
    store: Any, changed: asyncio.Event, count: int = 1,
) -> None:
    deadline = asyncio.get_running_loop().time() + 2
    # Observe durable SQLite state; an in-process event cannot prove commit.
    while len([r for r in await rows(store) if r["status"] == "waiting"]) < count:
        if asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError("waiting row did not commit")
        changed.clear()
        if len([r for r in await rows(store) if r["status"] == "waiting"]) >= count:
            return
        await changed.wait()


def test_path_hierarchy_and_shared_reads():
    root = ResourceKey(namespace="project", resource_id="p")
    directory = ResourceKey(namespace="project", resource_id="p", path="src")
    child = ResourceKey(namespace="project", resource_id="p", path="src/file")
    sibling = ResourceKey(namespace="project", resource_id="p", path="src-other/file")
    assert resources_overlap(root, child)
    assert resources_overlap(directory, child)
    assert not resources_overlap(directory, sibling)
    assert not conflicting((ResourceLock(resource=root, mode="shared"),),
                           (ResourceLock(resource=child, mode="shared"),))
    assert conflicting((ResourceLock(resource=directory, mode="exclusive"),),
                       (ResourceLock(resource=child, mode="shared"),))


async def test_different_files_parallel_same_file_waits_and_follows_release(tmp_path):
    async with setup(tmp_path) as (store, coordinator, _, ids):
        entered = asyncio.Event()
        async def second():
            async with coordinator.acquire(request(ids[1], "second")):
                entered.set()
        async with coordinator.acquire(request(ids[0], "first")):
            async with coordinator.acquire(request(ids[2], "other", path="src/other.py")):
                task = asyncio.create_task(second())
                await wait_for_waiter(store, coordinator.changed)
                assert not entered.is_set()
        await asyncio.wait_for(task, 2)
        assert entered.is_set()
        assert {r["status"] for r in await rows(store)} == {"released"}


async def test_blocked_poll_skips_full_authorization_but_rechecks_before_grant(tmp_path):
    async with setup(tmp_path) as (store, coordinator, host, ids):
        async with coordinator.acquire(request(ids[0], "holder")):
            waiter = request(ids[1], "waiter")
            await coordinator._reserve(waiter, "queued-poll", None)
            before = len(host.calls)
            host.epochs[ids[1]] = 2
            for _ in range(3):
                assert await asyncio.wait_for(coordinator._try_grant("queued-poll"), 1) is None
            assert len(host.calls) == before
            assert any(row["id"] == "queued-poll" and row["status"] == "waiting"
                       for row in await rows(store))
        with pytest.raises(ServiceError, match="permission_denied"):
            await coordinator._try_grant("queued-poll")
        assert len(host.calls) == before + 1
        await coordinator._cancel_waiter("queued-poll")


async def test_blocked_poll_still_checks_run_stop_without_full_authorization(tmp_path):
    async with setup(tmp_path) as (store, coordinator, host, ids):
        async with coordinator.acquire(request(ids[0], "holder")):
            await coordinator._reserve(request(ids[1], "waiter"), "stopped-poll", None)
            before = len(host.calls)
            async with store.engine.begin() as connection:
                await connection.execute(update(runs).where(
                    runs.c.id == ids[1],
                ).values(stop_requested=True))
            with pytest.raises(ServiceError, match="run_closed"):
                await coordinator._try_grant("stopped-poll")
            assert len(host.calls) == before
            await coordinator._cancel_waiter("stopped-poll")


async def test_root_shell_excludes_child_reads_and_writes(tmp_path):
    async with setup(tmp_path) as (store, coordinator, _, ids):
        async with coordinator.acquire(request(ids[0], "shell", path="")):
            for mode in ("shared", "exclusive"):
                with pytest.raises(ServiceError) as failure:
                    async with coordinator.acquire(request(ids[1], mode, mode=mode), timeout=0):
                        pytest.fail("root write lease must exclude child access")
                assert failure.value.code == "queue_timeout"
        assert len([r for r in await rows(store) if r["status"] == "cancelled"]) == 2


async def test_default_widens_to_project_until_legacy_tools_share_lock_domain(tmp_path):
    async with setup(tmp_path, fine=False) as (_, coordinator, _, ids):
        async with coordinator.acquire(request(ids[0], "first")) as lease:
            assert lease.claim.locks[0].resource.path == ""
            with pytest.raises(ServiceError) as failure:
                async with coordinator.acquire(
                    request(ids[1], "other", path="unrelated/file"), timeout=0,
                ):
                    pytest.fail("unified integration has not enabled file concurrency")
            assert failure.value.code == "queue_timeout"


async def test_shared_reads_parallel_writer_has_fifo_priority(tmp_path):
    async with setup(tmp_path) as (store, coordinator, _, ids):
        order = []
        async def acquire(run, key, mode):
            async with coordinator.acquire(request(run, key, mode=mode)):
                order.append(key)
        async with coordinator.acquire(request(ids[0], "reader-one", mode="shared")):
            async with coordinator.acquire(request(ids[1], "reader-two", mode="shared")):
                writer = asyncio.create_task(acquire(ids[2], "writer", "exclusive"))
                await wait_for_waiter(store, coordinator.changed)
                reader = asyncio.create_task(acquire(ids[3], "later-reader", "shared"))
                await wait_for_waiter(store, coordinator.changed, 2)
                assert order == []
        await asyncio.wait_for(asyncio.gather(writer, reader), 2)
        assert order == ["writer", "later-reader"]


async def test_cancelling_waiter_does_not_unlock_holder(tmp_path):
    async with setup(tmp_path) as (store, coordinator, _, ids):
        async def wait():
            async with coordinator.acquire(request(ids[1], "cancelled")):
                pytest.fail("waiter should have been cancelled")
        async with coordinator.acquire(request(ids[0], "holder")) as held:
            task = asyncio.create_task(wait())
            await wait_for_waiter(store, coordinator.changed)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert (await coordinator.inspect(held.id))["status"] == "held"
        assert len([r for r in await rows(store) if r["status"] == "cancelled"]) == 1


async def test_aliases_cannot_bypass_lock_and_no_same_run_reentrancy(tmp_path):
    async with setup(tmp_path) as (_, coordinator, _, ids):
        async with coordinator.acquire(request(ids[0], "holder", project="alias")):
            with pytest.raises(ServiceError) as failure:
                async with coordinator.acquire(request(ids[1], "alias-conflict"), timeout=0):
                    pytest.fail("mount alias bypassed lock")
            assert failure.value.code == "queue_timeout"
            with pytest.raises(ServiceError) as own:
                async with coordinator.acquire(request(ids[0], "same-owner")):
                    pytest.fail("same owner does not prove process compatibility")
            assert own.value.code == "self_wait"


async def test_expected_hash_checked_after_lock_and_before_body(tmp_path):
    async with setup(tmp_path) as (store, coordinator, host, ids):
        host.hashes[("project", "src/file.py")] = "a" * 64
        with pytest.raises(ServiceError) as failure:
            async with coordinator.acquire(request(ids[0], "stale", expected="b" * 64)):
                pytest.fail("stale edit entered body")
        assert failure.value.code == "input_revision_conflict"
        assert (await rows(store))[0]["status"] == "released"
        async with coordinator.acquire(request(ids[1], "valid", expected="a" * 64)):
            pass


async def test_owner_epoch_and_current_run_state_are_real_guards(tmp_path):
    async with setup(tmp_path) as (store, coordinator, host, ids):
        with pytest.raises(ServiceError):
            async with coordinator.acquire(request(ids[0], "forged", epoch=2)):
                pytest.fail("forged epoch")
        async with store.engine.begin() as conn:
            await conn.execute(update(runs).where(runs.c.id == ids[0]).values(stop_requested=True))
        with pytest.raises(ServiceError) as failure:
            async with coordinator.acquire(request(ids[0], "stopped")):
                pytest.fail("stopped run")
        assert failure.value.code == "run_closed"
        assert await rows(store) == []
        assert host.calls


async def test_old_legacy_broker_lease_blocks_until_resolved(tmp_path):
    async with setup(tmp_path) as (store, coordinator, host, ids):
        host.busy = True
        entered = asyncio.Event()
        async def waiter():
            async with coordinator.acquire(request(ids[0], "legacy")):
                entered.set()
        task = asyncio.create_task(waiter())
        await wait_for_waiter(store, coordinator.changed)
        assert not entered.is_set()
        host.busy = False
        await asyncio.wait_for(task, 2)
        assert entered.is_set()


async def test_job_transfer_retains_lock_and_requires_actual_stop(tmp_path):
    async with setup(tmp_path) as (_, coordinator, _, ids):
        async with coordinator.acquire(request(ids[0], "launch")) as original:
            job = await coordinator.transfer_to_job(original, job_id="real-job")
        assert (await coordinator.inspect(job.id))["status"] == "job"
        with pytest.raises(ServiceError):
            await coordinator.complete_job(original, stopped=True)
        with pytest.raises(ServiceError):
            await coordinator.complete_job(job, stopped=False)
        with pytest.raises(ServiceError):
            async with coordinator.acquire(request(ids[1], "still-running"), timeout=0):
                pytest.fail("job lock disappeared when launcher returned")
        await coordinator.complete_job(job, stopped=True)
        async with coordinator.acquire(request(ids[1], "after-stop")):
            pass


async def test_known_perpetual_holder_reports_block_instead_of_waiting_forever(tmp_path):
    async with setup(tmp_path) as (store, coordinator, _, ids):
        async with coordinator.acquire(request(ids[0], "service-launch")) as original:
            job = await coordinator.transfer_to_job(original, job_id="persistent-service")

        async def conflict(claim, holder, connection):
            assert claim.owner_run_id == ids[1]
            assert holder["job_id"] == "persistent-service"
            return "project_service_running"

        coordinator.conflict_error = conflict
        async with asyncio.timeout(2):
            with pytest.raises(ServiceError, match="project_service_running"):
                async with coordinator.acquire(request(ids[1], "blocked-review")):
                    pytest.fail("perpetual holder must report the resource blocker")
        assert (await coordinator.inspect(job.id))["status"] == "job"
        assert any(row["request_key"] == "blocked-review" and row["status"] == "cancelled"
                   for row in await rows(store))
        await coordinator.complete_job(job, stopped=True)


async def test_expiry_does_not_release_and_reconciliation_fences_old_handle(tmp_path):
    now = [100.0]
    async with setup(tmp_path, clock=lambda: now[0]) as (_, coordinator, _, ids):
        async with coordinator.acquire(request(ids[0], "launch")) as original:
            job = await coordinator.transfer_to_job(original, job_id="job")
        now[0] = 300.0
        with pytest.raises(ServiceError):
            await coordinator.check(job)
        assert (await coordinator.inspect(job.id))["status"] == "quarantined"
        with pytest.raises(ServiceError):
            async with coordinator.acquire(request(ids[1], "expired-not-free"), timeout=0):
                pytest.fail("deadline is not stop evidence")
        await coordinator.complete_job(job, stopped=True)
        with pytest.raises(ServiceError):
            await coordinator.renew(job)
        async with coordinator.acquire(request(ids[1], "reconciled")):
            pass


async def test_restart_recovery_retains_durable_quarantine(tmp_path):
    async with setup(tmp_path) as (store, coordinator, host, ids):
        async with coordinator.acquire(request(ids[0], "launch")) as original:
            job = await coordinator.transfer_to_job(original, job_id="surviving-process")
        restarted = DurableResourceCoordinator(
            store, authorize=host.authorize, canonicalize=host.canonicalize,
            fine_grained_project_locks=True, poll_seconds=0.005,
        )
        assert await restarted.recover() == 1
        with pytest.raises(ServiceError):
            async with restarted.acquire(request(ids[1], "after-restart"), timeout=0):
                pytest.fail("restart cannot forget old process")
        await restarted.complete_job(job, stopped=True)
        async with restarted.acquire(request(ids[1], "after-reconcile")):
            pass
        await restarted.close()


async def test_cancel_owner_quarantines_process_and_new_epoch_does_not_bypass(tmp_path):
    async with setup(tmp_path) as (_, coordinator, host, ids):
        async with coordinator.acquire(request(ids[0], "launch")) as original:
            job = await coordinator.transfer_to_job(original, job_id="job")
        await coordinator.cancel_owner(ids[0])
        assert (await coordinator.inspect(job.id))["status"] == "quarantined"
        with pytest.raises(ServiceError):
            async with coordinator.acquire(request(ids[0], "old-epoch")):
                pytest.fail("cancelled owner regained producer")
        host.epochs[ids[0]] = 2
        with pytest.raises(ServiceError):
            async with coordinator.acquire(request(ids[0], "new-epoch", epoch=2), timeout=0):
                pytest.fail("new epoch is not old process stop proof")
        await coordinator.complete_job(job, stopped=True)
        async with coordinator.acquire(request(ids[0], "new-clean", epoch=2)):
            pass


async def test_exception_preserves_unknown_effect_and_retry_never_reexecutes(tmp_path):
    async with setup(tmp_path) as (_, coordinator, _, ids):
        handle = None
        with pytest.raises(RuntimeError):
            async with coordinator.acquire(request(ids[0], "mutation")) as handle:
                raise RuntimeError("response lost after effect")
        assert (await coordinator.inspect(handle.id))["status"] == "quarantined"
        with pytest.raises(ServiceError) as failure:
            async with coordinator.acquire(request(ids[0], "mutation")):
                pytest.fail("same request must not replay unknown operation")
        assert failure.value.code == "execution_unknown"
        await coordinator.complete_job(handle, stopped=True)
        async with coordinator.acquire(request(ids[1], "safe-next")):
            pass
