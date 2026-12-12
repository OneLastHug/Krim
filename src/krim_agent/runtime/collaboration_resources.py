"""Durable, cancellation-safe resource coordination over the existing SQLiteStore.

This is a host seam, not a second sandbox or an authority source. C0 must route
legacy file/shell/background operations through it before enabling fine-grained
locks. Until that coverage is established, project requests are widened to the
project root. Existing sandbox/broker leases are still checked by the supplied
legacy_busy hook and acquired normally by the actual tool, inside this guard.

Time expiry quarantines a holder; only positive process-stop reconciliation can
release it. A memory condition is merely a latency hint: waiters always re-read
SQLite, including after restart or a signal timeout.
"""

from __future__ import annotations

import asyncio
import math
import time
import uuid
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, Literal, Protocol

from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from krim_agent.collaboration.contracts import (
    ResourceClaim,
    ResourceKey,
    ResourceLease,
    ResourceLock,
)
from krim_agent.contracts import ServiceError, fingerprint
from krim_agent.storage.collaboration_resource_models import (
    collaboration_resource_locks as locks,
)
from krim_agent.storage.collaboration_resource_models import (
    collaboration_resource_owners as owners,
)
from krim_agent.storage.collaboration_resource_models import (
    collaboration_resource_requests as requests,
)
from krim_agent.storage.models import runs

if TYPE_CHECKING:
    from krim_agent.storage.sqlite import SQLiteStore


class ResourceAuthority(Protocol):
    async def __call__(self, claim: ResourceClaim, connection: AsyncConnection) -> None:
        """Validate the actual producer and every requested resource, not just a DTO."""
        ...


class ResourceCanonicalizer(Protocol):
    async def __call__(self, resource: ResourceKey, connection: AsyncConnection) -> ResourceKey:
        """Resolve registered mount aliases, case and protected paths on the host."""
        ...


class ResourceFingerprint(Protocol):
    async def __call__(self, resource: ResourceKey) -> str | None:
        """Read through the authorized file surface after locks have been acquired."""
        ...


class LegacyBusy(Protocol):
    async def __call__(self, resource: ResourceKey, connection: AsyncConnection) -> bool:
        """True while a pre-existing broker operation owns the real resource."""
        ...


class ResourceConflict(Protocol):
    async def __call__(
        self, claim: ResourceClaim, holder: Any, connection: AsyncConnection,
    ) -> str | None: ...


def resources_overlap(first: ResourceKey, second: ResourceKey) -> bool:
    if (first.namespace, first.resource_id) != (second.namespace, second.resource_id):
        return False
    if first.namespace != "project":
        return True
    return (
        first.path == second.path or not first.path or not second.path
        or first.path.startswith(second.path + "/")
        or second.path.startswith(first.path + "/")
    )


def conflicting(first: tuple[ResourceLock, ...], second: tuple[ResourceLock, ...]) -> bool:
    return any(
        (left.mode == "exclusive" or right.mode == "exclusive")
        and resources_overlap(left.resource, right.resource)
        for left in first for right in second
    )


def _finite_seconds(value: float | None, *, positive: bool) -> None:
    if value is not None and (
        type(value) not in (float, int) or not math.isfinite(value)
        or value < 0 or positive and value == 0
    ):
        raise ServiceError("invalid_input", 422)


def _claim(row: Any) -> ResourceClaim:
    return ResourceClaim.model_validate(row["claim"])


def _lease(row: Any) -> ResourceLease:
    return ResourceLease(
        id=row["id"], claim=_claim(row), epoch=row["lease_epoch"],
        expires_at=row["expires_at"], job_id=row["job_id"],
    )


class DurableResourceCoordinator:
    """Persistent FIFO conflict ordering, no implicit parent/same-run reentrancy.

    authorize/canonicalize are mandatory so a forged run ID or arbitrary host
    path cannot become an execution capability. fine_grained_project_locks must
    stay False until C0 has connected every relevant legacy mutation path.
    """

    def __init__(
        self,
        store: SQLiteStore,
        *,
        authorize: ResourceAuthority,
        canonicalize: ResourceCanonicalizer,
        fingerprint_of: ResourceFingerprint | None = None,
        legacy_busy: LegacyBusy | None = None,
        conflict_error: ResourceConflict | None = None,
        fine_grained_project_locks: bool = False,
        lease_seconds: float = 120.0,
        poll_seconds: float = 0.05,
        clock: Callable[[], float] = time.time,
    ) -> None:
        _finite_seconds(lease_seconds, positive=True)
        _finite_seconds(poll_seconds, positive=True)
        self.store = store
        self.authorize = authorize
        self.canonicalize = canonicalize
        self.fingerprint_of = fingerprint_of
        self.legacy_busy = legacy_busy
        self.conflict_error = conflict_error
        self.fine_grained = fine_grained_project_locks
        self.lease_seconds = lease_seconds
        self.poll_seconds = poll_seconds
        self.clock = clock
        self.changed = asyncio.Event()
        self.closed = False

    def _live(self) -> None:
        if self.closed or self.store.closed:
            raise ServiceError("closed")
        if not self.store.healthy:
            raise ServiceError("storage_unavailable", 503)

    async def _expire(
        self, conn: AsyncConnection, now: float, *, exclude_waiter: str | None = None,
    ) -> None:
        await conn.execute(update(requests).where(
            requests.c.status.in_(("held", "job")), requests.c.expires_at <= now,
        ).values(status="quarantined", updated_at=now))
        await conn.execute(update(requests).where(
            requests.c.status == "waiting", requests.c.wait_expires_at.is_not(None),
            requests.c.wait_expires_at < now,
            *([requests.c.id != exclude_waiter] if exclude_waiter is not None else []),
        ).values(status="cancelled", updated_at=now))

    async def _authorize(self, conn: AsyncConnection, claim: ResourceClaim) -> None:
        await self.authorize(claim, conn)
        await self._owner_live(conn, claim)

    async def _owner_live(self, conn: AsyncConnection, claim: ResourceClaim) -> None:
        row = (await conn.execute(select(runs.c.status, runs.c.stop_requested).where(
            runs.c.id == claim.owner_run_id,
        ))).mappings().first()
        if row is None or row["status"] != "running" or row["stop_requested"]:
            raise ServiceError("run_closed")
        owner = (await conn.execute(select(owners).where(
            owners.c.run_id == claim.owner_run_id,
        ))).mappings().first()
        if owner is not None and (
            owner["producer_epoch"] > claim.producer_epoch
            or owner["producer_epoch"] == claim.producer_epoch and owner["cancelled"]
        ):
            raise ServiceError("cancelled")

    async def _prepare(
        self, conn: AsyncConnection, original: ResourceClaim,
    ) -> tuple[ResourceClaim, tuple[ResourceLock, ...]]:
        await self._authorize(conn, original)
        checks: list[ResourceLock] = []
        effective: dict[tuple[str, str, str], ResourceLock] = {}
        for lock in original.locks:
            resource = await self.canonicalize(lock.resource, conn)
            check = ResourceLock(
                resource=resource, mode=lock.mode, expected_fingerprint=lock.expected_fingerprint,
            )
            checks.append(check)
            if lock.expected_fingerprint is not None and self.fingerprint_of is None:
                raise ServiceError("workspace_contract_required")
            actual = resource
            if (not self.fine_grained and resource.namespace == "project"
                    and not resource.path.startswith(".krim/subagent-workspaces/")):
                actual = resource.model_copy(update={"path": ""})
            key = actual.namespace, actual.resource_id, actual.path
            previous = effective.get(key)
            mode: Literal["shared", "exclusive"] = "exclusive" if lock.mode == "exclusive" or (
                previous is not None and previous.mode == "exclusive"
            ) else "shared"
            effective[key] = ResourceLock(resource=actual, mode=mode)
        prepared = ResourceClaim(
            request_key=original.request_key, owner_run_id=original.owner_run_id,
            producer_epoch=original.producer_epoch,
            locks=tuple(effective[key] for key in sorted(effective)),
        )
        # Canonical targets themselves must be authorized when widened/aliased.
        if prepared != original:
            await self.authorize(prepared, conn)
        return prepared, tuple(checks)

    async def _reserve(
        self, original: ResourceClaim, token: str, wait_until: float | None,
    ) -> dict[str, Any]:
        async def operation(conn: AsyncConnection) -> dict[str, Any]:
            prepared, checks = await self._prepare(conn, original)
            digest = fingerprint({
                "claim": prepared.model_dump(mode="json"),
                "checks": [item.model_dump(mode="json") for item in checks],
            })
            old = (await conn.execute(select(requests).where(
                requests.c.owner_run_id == original.owner_run_id,
                requests.c.request_key == original.request_key,
            ))).mappings().first()
            if old is not None:
                if old["request_hash"] != digest:
                    raise ServiceError("key_conflict")
                # Never execute the same tool/resource admission twice.
                raise ServiceError("execution_unknown" if old["status"] in {
                    "held", "job", "quarantined",
                } else "key_conflict")
            now = self.clock()
            owner = (await conn.execute(select(owners).where(
                owners.c.run_id == original.owner_run_id,
            ))).mappings().first()
            if owner is None:
                await conn.execute(insert(owners).values(
                    run_id=original.owner_run_id, producer_epoch=original.producer_epoch,
                    cancelled=0, updated_at=now,
                ))
            elif owner["producer_epoch"] < original.producer_epoch:
                await conn.execute(update(requests).where(
                    requests.c.owner_run_id == original.owner_run_id,
                    requests.c.status.in_(("held", "job")),
                ).values(status="quarantined", updated_at=now))
                await conn.execute(update(requests).where(
                    requests.c.owner_run_id == original.owner_run_id,
                    requests.c.status == "waiting",
                ).values(status="cancelled", updated_at=now))
                await conn.execute(update(owners).where(
                    owners.c.run_id == original.owner_run_id,
                ).values(producer_epoch=original.producer_epoch, cancelled=0, updated_at=now))
            values = dict(
                id=token, owner_run_id=original.owner_run_id, request_key=original.request_key,
                request_hash=digest, claim=prepared.model_dump(mode="json"),
                checks=[item.model_dump(mode="json") for item in checks], status="waiting",
                lease_epoch=1, expires_at=None, wait_expires_at=wait_until, job_id=None,
                created_at=now, updated_at=now,
            )
            await conn.execute(insert(requests).values(**values))
            for ordinal, lock in enumerate(prepared.locks):
                await conn.execute(insert(locks).values(
                    request_id=token, ordinal=ordinal, namespace=lock.resource.namespace,
                    resource_id=lock.resource.resource_id, path=lock.resource.path, mode=lock.mode,
                ))
            return values

        async def confirm() -> dict[str, Any] | None:
            return await self._row(token, missing=True)

        result = await self.store.work_write(operation, confirm)
        self.changed.set()
        return result

    async def _row(self, identity: str, *, missing: bool = False) -> dict[str, Any] | None:
        async def read(conn: AsyncConnection) -> dict[str, Any] | None:
            row = (await conn.execute(select(requests).where(
                requests.c.id == identity,
            ))).mappings().first()
            if row is None:
                if missing:
                    return None
                raise ServiceError("not_found", 404)
            return dict(row)
        return await self.store.work_read(read)

    async def _try_grant(
        self, identity: str,
    ) -> tuple[ResourceLease, tuple[ResourceLock, ...]] | None:
        async def operation(conn: AsyncConnection) -> dict[str, Any] | None:
            now = self.clock()
            await self._expire(conn, now, exclude_waiter=identity)
            current = (await conn.execute(select(requests).where(
                requests.c.id == identity,
            ))).mappings().one()
            if current["status"] != "waiting":
                raise ServiceError("cancelled" if current["status"] == "cancelled"
                                   else "execution_unknown")
            claim = _claim(current)
            await self._owner_live(conn, claim)
            candidates = (await conn.execute(select(requests).where(
                requests.c.id != identity,
                requests.c.status.in_(("waiting", "held", "job", "quarantined")),
            ).order_by(requests.c.ticket))).mappings().all()
            for row in candidates:
                if row["status"] == "waiting" and row["ticket"] > current["ticket"]:
                    continue
                if conflicting(claim.locks, _claim(row).locks):
                    if row["owner_run_id"] == claim.owner_run_id and row["status"] != "waiting":
                        raise ServiceError("self_wait")
                    if self.conflict_error is not None:
                        code = await self.conflict_error(claim, row, conn)
                        if code is not None:
                            raise ServiceError(code)
                    return None
            if self.legacy_busy is not None:
                for lock in claim.locks:
                    if await self.legacy_busy(lock.resource, conn):
                        return None
            await self._authorize(conn, claim)
            now = self.clock()
            values = dict(current)
            values.update(status="held", expires_at=now + self.lease_seconds, updated_at=now)
            await conn.execute(update(requests).where(
                requests.c.id == identity, requests.c.status == "waiting",
            ).values(status="held", expires_at=values["expires_at"], updated_at=now))
            return values

        async def confirm() -> dict[str, Any] | None:
            row = await self._row(identity, missing=True)
            return row if row is not None and row["status"] == "held" else None

        row = await self.store.work_write(operation, confirm)
        if row is None:
            return None
        return _lease(row), tuple(ResourceLock.model_validate(item) for item in row["checks"])

    async def _wake_wait(self, seconds: float) -> None:
        self.changed.clear()
        try:
            await asyncio.wait_for(self.changed.wait(), timeout=seconds)
        except TimeoutError:
            pass

    async def _cancel_waiter(self, identity: str) -> None:
        async def operation(conn: AsyncConnection) -> bool:
            row = (await conn.execute(select(requests).where(
                requests.c.id == identity,
            ))).mappings().first()
            if row is not None and row["status"] in {"waiting", "held"}:
                # The caller has not entered its tool body. A grant may have
                # committed immediately before cancellation returned to it.
                await conn.execute(update(requests).where(requests.c.id == identity).values(
                    status="cancelled" if row["status"] == "waiting" else "released",
                    updated_at=self.clock(),
                ))
            return True
        await self.store.work_write(operation, lambda: self._is_status(
            identity, {"cancelled", "released"},
        ))
        self.changed.set()

    async def _is_status(self, identity: str, states: set[str]) -> bool | None:
        row = await self._row(identity, missing=True)
        return True if row is not None and row["status"] in states else None

    async def _cleanup(self, action: Coroutine[Any, Any, Any]) -> None:
        task: asyncio.Task[Any] = asyncio.create_task(action)
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await task
            raise

    @asynccontextmanager
    async def acquire(
        self, claim: ResourceClaim, *, timeout: float | None = None,  # noqa: ASYNC109
    ) -> AsyncIterator[ResourceLease]:
        self._live()
        _finite_seconds(timeout, positive=False)
        token = str(uuid.uuid4())
        deadline = None if timeout is None else self.clock() + timeout
        acquired: ResourceLease | None = None
        body_entered = False
        try:
            await self._reserve(claim, token, deadline)
            while True:
                self._live()
                result = await self._try_grant(token)
                if result is not None:
                    acquired, checks = result
                    for check in checks:
                        if check.expected_fingerprint is not None:
                            if self.fingerprint_of is None or (
                                await self.fingerprint_of(check.resource)
                            ) != check.expected_fingerprint:
                                raise ServiceError("input_revision_conflict")
                    await self.check(acquired)
                    break
                if deadline is not None and self.clock() >= deadline:
                    raise ServiceError("queue_timeout")
                remaining = self.poll_seconds if deadline is None else min(
                    self.poll_seconds, max(0.0, deadline - self.clock()),
                )
                await self._wake_wait(remaining)
            body_entered = True
            yield acquired
        finally:
            if acquired is not None:
                # The tool body must reconcile/transfer any surviving process.
                # Cancellation after entering a body cannot prove cleanup.
                import sys

                uncertain = body_entered and sys.exc_info()[0] is not None
                await self._cleanup(self._finish_context(acquired, clean=not uncertain))
            else:
                # A cancellation can land after reserve commits but before it
                # returns. The fresh token identifies exactly this waiter.
                await self._cleanup(self._cancel_waiter(token))

    async def _validate_handle(
        self, conn: AsyncConnection, lease: ResourceLease,
    ) -> Any:
        row = (await conn.execute(select(requests).where(
            requests.c.id == lease.id,
        ))).mappings().first()
        if row is None or row["lease_epoch"] != lease.epoch or _claim(row) != lease.claim:
            raise ServiceError("input_revision_conflict")
        return row

    async def check(self, lease: ResourceLease) -> None:
        self._live()

        async def operation(conn: AsyncConnection) -> str:
            await self._expire(conn, self.clock())
            row = await self._validate_handle(conn, lease)
            if row["status"] not in {"held", "job"}:
                return "sandbox_cleanup_required"
            await self._authorize(conn, lease.claim)
            return "ok"

        async def confirm() -> str | None:
            return None

        status = await self.store.work_write(operation, confirm)
        if status != "ok":
            raise ServiceError(status)

    async def complete_read(self, lease: ResourceLease) -> None:
        """Host-proven native read completion, including a returned read error.

        No process may have taken ownership and every lock must remain shared.
        Expired/quarantined leases retain the ordinary conservative behavior.
        """
        if lease.job_id is not None or any(lock.mode != "shared" for lock in lease.claim.locks):
            raise ServiceError("sandbox_cleanup_required")
        await self._finish_context(lease, clean=True)

    async def _finish_context(self, lease: ResourceLease, *, clean: bool) -> None:
        async def operation(conn: AsyncConnection) -> bool:
            row = (await conn.execute(select(requests).where(
                requests.c.id == lease.id,
            ))).mappings().first()
            if row is None:
                raise ServiceError("facts_corrupt")
            if _claim(row) != lease.claim:
                raise ServiceError("input_revision_conflict")
            if row["status"] == "job":
                return True
            if row["lease_epoch"] != lease.epoch:
                # A transfer/renew made the context handle stale. It must not
                # release a newer holder, including a quarantined job.
                return True
            if row["status"] in {"released", "cancelled", "quarantined"}:
                return True
            state = "released" if clean and row["expires_at"] > self.clock() else "quarantined"
            await conn.execute(update(requests).where(requests.c.id == lease.id).values(
                status=state, updated_at=self.clock(),
            ))
            return True
        await self.store.work_write(operation, lambda: self._is_status(
            lease.id, {"released", "job", "quarantined", "cancelled"},
        ))
        self.changed.set()

    async def transfer_to_job(self, lease: ResourceLease, *, job_id: str) -> ResourceLease:
        self._live()
        if not job_id or len(job_id) > 128:
            raise ServiceError("invalid_input", 422)

        async def operation(conn: AsyncConnection) -> dict[str, Any]:
            await self._expire(conn, self.clock())
            row = await self._validate_handle(conn, lease)
            if row["status"] == "job" and row["job_id"] == job_id:
                return dict(row)
            if row["status"] != "held":
                raise ServiceError("sandbox_cleanup_required")
            await self._authorize(conn, lease.claim)
            values = dict(row)
            values.update(status="job", job_id=job_id, lease_epoch=lease.epoch + 1,
                          expires_at=self.clock() + self.lease_seconds, updated_at=self.clock())
            await conn.execute(update(requests).where(requests.c.id == lease.id).values(
                status="job", job_id=job_id, lease_epoch=values["lease_epoch"],
                expires_at=values["expires_at"], updated_at=values["updated_at"],
            ))
            return values

        async def confirm() -> dict[str, Any] | None:
            row = await self._row(lease.id, missing=True)
            return row if row is not None and row["status"] == "job" and (
                row["job_id"] == job_id and row["lease_epoch"] == lease.epoch + 1
            ) else None

        row = await self.store.work_write(operation, confirm)
        return _lease(row)

    async def complete_job(self, lease: ResourceLease, *, stopped: bool) -> None:
        """Host-only positive stop evidence, including reconciliation after expiry."""
        if stopped is not True:
            raise ServiceError("sandbox_cleanup_required")

        async def operation(conn: AsyncConnection) -> bool:
            row = await self._validate_handle(conn, lease)
            if row["status"] == "released":
                return True
            if row["status"] not in {"job", "quarantined"}:
                raise ServiceError("input_revision_conflict")
            if row["job_id"] != lease.job_id:
                raise ServiceError("input_revision_conflict")
            await conn.execute(update(requests).where(requests.c.id == lease.id).values(
                status="released", updated_at=self.clock(),
            ))
            return True
        await self.store.work_write(operation, lambda: self._is_status(lease.id, {"released"}))
        self.changed.set()

    async def renew(self, lease: ResourceLease) -> ResourceLease:
        self._live()

        async def operation(conn: AsyncConnection) -> dict[str, Any]:
            await self._expire(conn, self.clock())
            row = await self._validate_handle(conn, lease)
            if row["status"] not in {"held", "job"}:
                raise ServiceError("sandbox_cleanup_required")
            await self._authorize(conn, lease.claim)
            values = dict(row)
            values.update(expires_at=self.clock() + self.lease_seconds, updated_at=self.clock())
            await conn.execute(update(requests).where(requests.c.id == lease.id).values(
                expires_at=values["expires_at"], updated_at=values["updated_at"],
            ))
            return values

        async def confirm() -> dict[str, Any] | None:
            row = await self._row(lease.id, missing=True)
            return row if row is not None and row["lease_epoch"] == lease.epoch and (
                row["status"] in {"held", "job"}
            ) else None

        return _lease(await self.store.work_write(operation, confirm))

    async def cancel_owner(self, owner_run_id: str) -> None:
        """Cancel waiters, quarantine holders; never assume task.cancel stopped a process."""
        async def operation(conn: AsyncConnection) -> bool:
            now = self.clock()
            await conn.execute(update(owners).where(owners.c.run_id == owner_run_id).values(
                cancelled=1, updated_at=now,
            ))
            await conn.execute(update(requests).where(
                requests.c.owner_run_id == owner_run_id, requests.c.status == "waiting",
            ).values(status="cancelled", updated_at=now))
            await conn.execute(update(requests).where(
                requests.c.owner_run_id == owner_run_id,
                requests.c.status.in_(("held", "job")),
            ).values(status="quarantined", updated_at=now))
            return True
        await self.store.work_write(operation, lambda: self._owner_cancelled(owner_run_id))
        self.changed.set()

    async def _owner_cancelled(self, run_id: str) -> bool | None:
        async def read(conn: AsyncConnection) -> bool | None:
            found = await conn.scalar(select(owners.c.cancelled).where(owners.c.run_id == run_id))
            return True if found == 1 else None
        return await self.store.work_read(read)

    async def recover(self) -> int:
        """Startup only: retained resource rows outlive an unproven old process."""
        async def operation(conn: AsyncConnection) -> int:
            rows = (await conn.execute(select(requests.c.id).where(
                requests.c.status.in_(("held", "job")),
            ))).scalars().all()
            await conn.execute(update(requests).where(
                requests.c.status.in_(("held", "job")),
            ).values(
                status="quarantined", updated_at=self.clock(),
            ))
            return len(rows)

        async def confirm() -> int | None:
            return None

        count = await self.store.work_write(operation, confirm)
        self.changed.set()
        return count

    async def inspect(self, lease_id: str) -> dict[str, Any]:
        row = await self._row(lease_id)
        if row is None:
            raise ServiceError("not_found", 404)
        return {"lease": _lease(row) if row["expires_at"] is not None else None,
                "status": row["status"], "owner_run_id": row["owner_run_id"]}

    async def close(self) -> None:
        self.closed = True
        self.changed.set()
