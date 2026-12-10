"""Owner-scoped installation/endpoint management over the existing work store."""

from __future__ import annotations

import time
from collections.abc import Callable

from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from krim_agent.collaboration.channel_contracts import (
    ChannelCapabilities,
    ChannelEndpoint,
    VerifiedChannelEvent,
)
from krim_agent.contracts import ServiceError, fingerprint
from krim_agent.security import PrincipalContext
from krim_agent.storage.channel_models import (
    channel_attempts,
    channel_endpoint_bindings,
    channel_inbox,
    channel_installations,
    channel_outbox,
)

from .common import endpoint_view, installation_view, remember, replay
from .contracts import (
    ChannelHost,
    ChannelStore,
    EndpointBinding,
    EndpointCreate,
    InstallationCreate,
    InstallationRecord,
)


class InstallationService:
    def __init__(
        self,
        store: ChannelStore,
        host: ChannelHost,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store, self.host, self.clock = store, host, clock

    async def resolve(
        self,
        connection: AsyncConnection,
        installation_id: str,
        *,
        active: bool = True,
    ) -> InstallationRecord:
        row = (
            (
                await connection.execute(
                    select(channel_installations).where(
                        channel_installations.c.id == installation_id,
                    )
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            raise ServiceError("not_found", 404)
        result = installation_view(row)
        if active and not result.active:
            raise ServiceError("permission_denied", 403)
        return result

    async def endpoint(
        self,
        connection: AsyncConnection,
        endpoint: ChannelEndpoint,
    ) -> EndpointBinding:
        row = (
            (
                await connection.execute(
                    select(channel_endpoint_bindings).where(
                        channel_endpoint_bindings.c.installation_id == endpoint.installation_id,
                        channel_endpoint_bindings.c.room_id == endpoint.room_id,
                        channel_endpoint_bindings.c.thread_id == (endpoint.thread_id or ""),
                    )
                )
            )
            .mappings()
            .first()
        )
        if row is None or not row["active"] or row["kind"] != endpoint.kind:
            raise ServiceError("not_found", 404)
        return endpoint_view(row)

    async def binding(
        self,
        connection: AsyncConnection,
        binding_id: str,
    ) -> EndpointBinding:
        row = (
            (
                await connection.execute(
                    select(channel_endpoint_bindings).where(
                        channel_endpoint_bindings.c.id == binding_id,
                    )
                )
            )
            .mappings()
            .first()
        )
        if row is None or not row["active"]:
            raise ServiceError("not_found", 404)
        return endpoint_view(row)

    async def get(self, actor: PrincipalContext, installation_id: str) -> InstallationRecord:
        async def operation(conn: AsyncConnection) -> InstallationRecord:
            await self.host.principal(actor, connection=conn)
            result = await self.resolve(conn, installation_id, active=False)
            actor.owns(result.workspace_id, result.owner_id)
            return result

        return await self.store.work_read(operation)

    async def list(
        self, actor: PrincipalContext, workspace_id: str
    ) -> tuple[InstallationRecord, ...]:
        async def operation(conn: AsyncConnection) -> tuple[InstallationRecord, ...]:
            await self.host.principal(actor, connection=conn)
            membership = actor.member(workspace_id)
            query = (
                select(channel_installations)
                .where(
                    channel_installations.c.workspace_id == workspace_id,
                )
                .order_by(channel_installations.c.created_at, channel_installations.c.id)
            )
            if membership.role != "admin":
                query = query.where(channel_installations.c.owner_id == actor.principal_id)
            return tuple(installation_view(row) for row in (await conn.execute(query)).mappings())

        return await self.store.work_read(operation)

    async def list_bindings(
        self,
        actor: PrincipalContext,
        workspace_id: str,
        *,
        conversation_id: str | None = None,
        installation_id: str | None = None,
        active_only: bool = True,
    ) -> tuple[EndpointBinding, ...]:
        async def operation(conn: AsyncConnection) -> tuple[EndpointBinding, ...]:
            await self.host.principal(actor, connection=conn)
            membership = actor.member(workspace_id)
            query = (
                select(channel_endpoint_bindings)
                .join(
                    channel_installations,
                    channel_installations.c.id == channel_endpoint_bindings.c.installation_id,
                )
                .where(channel_installations.c.workspace_id == workspace_id)
                .order_by(
                    channel_endpoint_bindings.c.created_at,
                    channel_endpoint_bindings.c.id,
                )
            )
            if membership.role != "admin":
                query = query.where(channel_installations.c.owner_id == actor.principal_id)
            if conversation_id is not None:
                query = query.where(channel_endpoint_bindings.c.conversation_id == conversation_id)
            if installation_id is not None:
                query = query.where(channel_endpoint_bindings.c.installation_id == installation_id)
            if active_only:
                query = query.where(channel_endpoint_bindings.c.active == 1)
            return tuple(endpoint_view(row) for row in (await conn.execute(query)).mappings())

        return await self.store.work_read(operation)

    async def create(
        self,
        actor: PrincipalContext,
        request: InstallationCreate,
    ) -> InstallationRecord:
        digest = fingerprint(
            {
                "operation": "installation.create",
                "body": request.model_dump(
                    mode="json",
                ),
            }
        )

        async def operation(conn: AsyncConnection) -> InstallationRecord:
            await self.host.principal(actor, connection=conn)
            actor.member(request.workspace_id, write=True)
            previous = await replay(conn, actor.principal_id, request.request_key, digest)
            if previous is not None:
                return InstallationRecord.model_validate(previous)
            existing = (
                await conn.execute(
                    select(channel_installations.c.id).where(
                        (channel_installations.c.id == request.id)
                        | (
                            (channel_installations.c.provider == request.provider)
                            & (channel_installations.c.tenant_id == request.tenant_id)
                            & (channel_installations.c.account_id == request.account_id)
                        ),
                    )
                )
            ).first()
            if existing is not None:
                raise ServiceError("key_conflict", 409)
            now = self.clock()
            await conn.execute(
                insert(channel_installations).values(
                    id=request.id,
                    workspace_id=request.workspace_id,
                    owner_id=actor.principal_id,
                    provider=request.provider,
                    tenant_id=request.tenant_id,
                    account_id=request.account_id,
                    revision=1,
                    active=1,
                    credential_ref=request.credential_ref,
                    credential_revision=request.credential_revision,
                    capabilities=request.capabilities.model_dump(mode="json"),
                    created_at=now,
                    updated_at=now,
                )
            )
            result = await self.resolve(conn, request.id)
            await remember(
                conn,
                actor.principal_id,
                request.request_key,
                digest,
                result.model_dump(mode="json"),
            )
            return result

        async def confirm() -> InstallationRecord | None:
            async def read(conn: AsyncConnection) -> InstallationRecord | None:
                value = await replay(conn, actor.principal_id, request.request_key, digest)
                return InstallationRecord.model_validate(value) if value is not None else None

            return await self.store.work_read(read)

        return await self.store.work_write(operation, confirm)

    async def configure(
        self,
        actor: PrincipalContext,
        installation_id: str,
        *,
        request_key: str,
        expected_revision: int,
        active: bool,
        capabilities: ChannelCapabilities | None = None,
    ) -> InstallationRecord:
        """Configure transport availability; active=False is not reader revocation.

        Pausing fences pending transport work through the installation revision.
        To remove the platform reader boundary, unbind each endpoint (or use a
        host-managed atomic uninstall that invokes unmanage_endpoint for all).
        """
        digest = fingerprint(
            {
                "operation": "installation.configure",
                "id": installation_id,
                "expected": expected_revision,
                "active": active,
                "capabilities": capabilities.model_dump(mode="json") if capabilities else None,
            }
        )

        async def operation(conn: AsyncConnection) -> InstallationRecord:
            await self.host.principal(actor, connection=conn)
            current = await self.resolve(conn, installation_id, active=False)
            actor.owns(current.workspace_id, current.owner_id, write=True)
            previous = await replay(conn, actor.principal_id, request_key, digest)
            if previous is not None:
                return InstallationRecord.model_validate(previous)
            if current.installation.revision != expected_revision:
                raise ServiceError("revision_conflict", 409)
            revision = expected_revision + 1
            selected = capabilities or current.capabilities.model_copy(
                update={"revision": revision}
            )
            if selected.installation_id != installation_id or selected.revision != revision:
                raise ServiceError("invalid_input", 422)
            await conn.execute(
                update(channel_installations)
                .where(
                    channel_installations.c.id == installation_id,
                )
                .values(
                    active=int(active),
                    revision=revision,
                    capabilities=selected.model_dump(mode="json"),
                    updated_at=self.clock(),
                )
            )
            result = await self.resolve(conn, installation_id, active=False)
            await remember(
                conn, actor.principal_id, request_key, digest, result.model_dump(mode="json")
            )
            return result

        async def confirm() -> InstallationRecord | None:
            async def read(conn: AsyncConnection) -> InstallationRecord | None:
                value = await replay(conn, actor.principal_id, request_key, digest)
                return InstallationRecord.model_validate(value) if value is not None else None

            return await self.store.work_read(read)

        return await self.store.work_write(operation, confirm)

    async def bind(
        self,
        actor: PrincipalContext,
        request: EndpointCreate,
    ) -> EndpointBinding:
        digest = fingerprint(
            {"operation": "endpoint.bind", "body": request.model_dump(mode="json")}
        )

        async def operation(conn: AsyncConnection) -> EndpointBinding:
            await self.host.principal(actor, connection=conn)
            installation = await self.resolve(conn, request.endpoint.installation_id)
            actor.owns(installation.workspace_id, installation.owner_id, write=True)
            if request.outbound and not request.confirm_external_publication:
                raise ServiceError("permission_denied", 403)
            previous = await replay(conn, actor.principal_id, request.request_key, digest)
            if previous is not None:
                accepted = EndpointBinding.model_validate(previous)
                current = await self.binding(conn, accepted.id)
                if current != accepted:
                    raise ServiceError("revision_conflict", 409)
                await self.host.manage_endpoint(
                    actor,
                    installation,
                    request,
                    connection=conn,
                    replay=True,
                )
                return accepted
            existing = (
                await conn.execute(
                    select(channel_endpoint_bindings.c.id).where(
                        (channel_endpoint_bindings.c.id == request.id)
                        | (
                            (
                                channel_endpoint_bindings.c.installation_id
                                == request.endpoint.installation_id
                            )
                            & (channel_endpoint_bindings.c.room_id == request.endpoint.room_id)
                            & (
                                channel_endpoint_bindings.c.thread_id
                                == (request.endpoint.thread_id or "")
                            )
                        ),
                    )
                )
            ).first()
            if existing is not None:
                raise ServiceError("key_conflict", 409)
            await self.host.manage_endpoint(
                actor,
                installation,
                request,
                connection=conn,
                replay=False,
            )
            await conn.execute(
                insert(channel_endpoint_bindings).values(
                    id=request.id,
                    installation_id=request.endpoint.installation_id,
                    room_id=request.endpoint.room_id,
                    thread_id=request.endpoint.thread_id or "",
                    kind=request.endpoint.kind,
                    conversation_id=request.conversation_id,
                    topic_id=request.topic_id,
                    revision=1,
                    visibility_revision=request.visibility_revision,
                    inbound=int(request.inbound),
                    outbound=int(request.outbound),
                    active=1,
                    created_at=self.clock(),
                )
            )
            result = await self.binding(conn, request.id)
            await remember(
                conn,
                actor.principal_id,
                request.request_key,
                digest,
                result.model_dump(mode="json"),
            )
            return result

        async def confirm() -> EndpointBinding | None:
            async def read(conn: AsyncConnection) -> EndpointBinding | None:
                value = await replay(conn, actor.principal_id, request.request_key, digest)
                return EndpointBinding.model_validate(value) if value is not None else None

            return await self.store.work_read(read)

        return await self.store.work_write(operation, confirm)

    async def refresh_visibility_in_transaction(
        self,
        connection: AsyncConnection,
        binding_id: str,
        *,
        expected_binding_revision: int,
        expected_visibility_revision: int,
        new_visibility_revision: int,
    ) -> EndpointBinding:
        """Host-only CAS after explicit conversation reader authorization.

        The host first authenticates the current manager and the actual new
        reader boundary, and rotates/verifies S1's conversation on this SAME
        connection. This method neither infers the conversation version nor
        grants permission or changes a grant. It has no public HTTP endpoint.
        Binding refresh and old transport-work fencing share the caller's
        transaction; any caller failure rolls back all these changes.

        Started external I/O cannot be recalled. Such attempts become unknown
        and cannot be resent automatically; receipts/remote references remain
        historical evidence. New traffic must resolve new host grants.
        """
        versions = (
            expected_binding_revision,
            expected_visibility_revision,
            new_visibility_revision,
        )
        if (
            not connection.in_transaction()
            or any(type(value) is not int or value < 1 for value in versions)
            or new_visibility_revision <= expected_visibility_revision
        ):
            raise ServiceError("invalid_input", 422)
        current = await self.binding(connection, binding_id)
        if (
            current.revision != expected_binding_revision
            or current.visibility_revision != expected_visibility_revision
        ):
            raise ServiceError("revision_conflict", 409)
        changed = await connection.scalar(
            update(channel_endpoint_bindings)
            .where(
                channel_endpoint_bindings.c.id == binding_id,
                channel_endpoint_bindings.c.active == 1,
                channel_endpoint_bindings.c.revision == expected_binding_revision,
                channel_endpoint_bindings.c.visibility_revision == expected_visibility_revision,
            )
            .values(
                revision=expected_binding_revision + 1,
                visibility_revision=new_visibility_revision,
            )
            .returning(channel_endpoint_bindings.c.id)
        )
        if changed is None:
            raise ServiceError("revision_conflict", 409)
        stamp = self.clock()
        pending_inputs = (
            (
                await connection.execute(
                    select(channel_inbox).where(
                        channel_inbox.c.installation_id == current.endpoint.installation_id,
                        channel_inbox.c.status.in_(("pending", "processing")),
                    )
                )
            )
            .mappings()
            .all()
        )
        for row in pending_inputs:
            event = VerifiedChannelEvent.model_validate(row["event"])
            if event.endpoint != current.endpoint:
                continue
            # Never replay an old request silently under a different audience.
            await connection.execute(
                update(channel_inbox)
                .where(
                    channel_inbox.c.id == row["id"],
                    channel_inbox.c.epoch == row["epoch"],
                )
                .values(
                    status="failed",
                    code="context_binding_changed",
                    epoch=row["epoch"] + 1,
                    worker_id=None,
                    lease_expires_at=None,
                    updated_at=stamp,
                )
            )
        pending_outputs = (
            (
                await connection.execute(
                    select(channel_outbox).where(
                        channel_outbox.c.binding_id == binding_id,
                        channel_outbox.c.status.in_(
                            ("pending", "retry_wait", "sending", "unknown")
                        ),
                    )
                )
            )
            .mappings()
            .all()
        )
        for row in pending_outputs:
            started = None
            if row["status"] == "sending" and row["current_attempt_id"] is not None:
                started = await connection.scalar(
                    select(channel_attempts.c.io_started_at).where(
                        channel_attempts.c.id == row["current_attempt_id"],
                    )
                )
            uncertain = row["status"] == "unknown" or started is not None
            await connection.execute(
                update(channel_outbox)
                .where(
                    channel_outbox.c.id == row["id"],
                    channel_outbox.c.epoch == row["epoch"],
                )
                .values(
                    status="unknown" if uncertain else "cancelled",
                    code="context_binding_changed",
                    epoch=row["epoch"] + 1,
                    worker_id=None,
                    lease_expires_at=None,
                    updated_at=stamp,
                )
            )
        return await self.binding(connection, binding_id)

    async def unbind(
        self,
        actor: PrincipalContext,
        binding_id: str,
        *,
        expected_revision: int,
    ) -> None:
        async def operation(conn: AsyncConnection) -> bool:
            await self.host.principal(actor, connection=conn)
            binding = await self.binding(conn, binding_id)
            installation = await self.resolve(conn, binding.endpoint.installation_id, active=False)
            actor.owns(installation.workspace_id, installation.owner_id, write=True)
            if binding.revision != expected_revision:
                raise ServiceError("revision_conflict", 409)
            await self.host.unmanage_endpoint(
                actor,
                installation,
                binding,
                connection=conn,
            )
            await conn.execute(
                update(channel_endpoint_bindings)
                .where(
                    channel_endpoint_bindings.c.id == binding_id,
                )
                .values(active=0, revision=expected_revision + 1)
            )
            return True

        async def confirm() -> bool | None:
            async def read(conn: AsyncConnection) -> bool | None:
                row = (
                    (
                        await conn.execute(
                            select(channel_endpoint_bindings).where(
                                channel_endpoint_bindings.c.id == binding_id,
                            )
                        )
                    )
                    .mappings()
                    .first()
                )
                return (
                    True
                    if row is not None
                    and not row["active"]
                    and (row["revision"] == expected_revision + 1)
                    else None
                )

            return await self.store.work_read(read)

        await self.store.work_write(operation, confirm)
