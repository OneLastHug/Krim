"""Durable receive/ACK and restart-safe asynchronous message admission."""

from __future__ import annotations

import time
from collections.abc import Callable
from contextvars import ContextVar
from typing import Any, Literal
from uuid import uuid4

from sqlalchemy import insert, or_, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from krim_agent.collaboration.channel_contracts import VerifiedChannelEvent
from krim_agent.collaboration.contracts import (
    GrantContext,
    MessageOrigin,
    MessageRequest,
    ParticipantRef,
)
from krim_agent.collaboration.ports import MessageAcceptor
from krim_agent.contracts import ServiceError, fingerprint
from krim_agent.storage.channel_models import channel_inbox, channel_message_refs

from .common import lease_inputs
from .contracts import ChannelHost, ChannelStore, InboxClaim, InboxReceipt
from .identities import IdentityService
from .installations import InstallationService

_ADMISSION: ContextVar[InboxClaim | None] = ContextVar("channel_admission", default=None)


def _receipt(row: Any, *, replayed: bool = False) -> InboxReceipt:
    return InboxReceipt(
        id=row["id"],
        status=row["status"],
        code=row["code"],
        replayed=replayed,
        message_id=row["accepted_message_id"],
    )


def _business(event: VerifiedChannelEvent) -> tuple[str | None, str | None]:
    if event.kind != "message":
        return None, None
    key = fingerprint(
        {
            "endpoint": event.endpoint.model_dump(mode="json"),
            "message_id": event.external_message_id,
            "kind": event.kind,
        }
    )
    body = event.model_dump(
        mode="json",
        exclude={"event_id", "source_timestamp", "author_display_name", "author_avatar_url"},
    )
    return key, fingerprint(body)


class InboxService:
    def __init__(
        self,
        store: ChannelStore,
        host: ChannelHost,
        installations: InstallationService,
        identities: IdentityService,
        acceptor: MessageAcceptor,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store, self.host, self.installations = store, host, installations
        self.identities, self.acceptor, self.clock = identities, acceptor, clock

    async def receive_verified(self, event: VerifiedChannelEvent) -> InboxReceipt:
        """Transport-only boundary: authenticate before calling, ACK after this returns.

        Never expose a generic HTTP route that constructs VerifiedChannelEvent
        from arbitrary JSON. The adapter verifies the exact request bytes first.
        This function does no model or network I/O and persists before ACK.
        """
        digest = fingerprint(event.model_dump(mode="json"))
        business_key, business_hash = _business(event)
        inbox_id = str(uuid4())

        async def operation(conn: AsyncConnection) -> InboxReceipt:
            installation = await self.installations.resolve(conn, event.installation_id)
            prior = (
                (
                    await conn.execute(
                        select(channel_inbox).where(
                            channel_inbox.c.installation_id == event.installation_id,
                            channel_inbox.c.external_event_id == event.event_id,
                        )
                    )
                )
                .mappings()
                .first()
            )
            if prior is not None:
                if prior["event_hash"] != digest:
                    raise ServiceError("key_conflict", 409)
                return _receipt(prior, replayed=True)
            if business_key is not None:
                same = (
                    (
                        await conn.execute(
                            select(channel_inbox).where(
                                channel_inbox.c.business_key == business_key,
                            )
                        )
                    )
                    .mappings()
                    .first()
                )
                if same is not None:
                    if same["business_hash"] != business_hash:
                        raise ServiceError("key_conflict", 409)
                    return _receipt(same, replayed=True)
            # Match authenticated physical bot identity before waiting for a send receipt.
            echo = event.author_kind == "self" or (
                event.author_id == installation.installation.account_id
            )
            ignored = echo or event.kind != "message" or event.author_kind != "human"
            code = (
                "self_echo"
                if echo
                else ("event_recorded" if event.kind != "message" else "nonhuman_sender")
                if ignored
                else None
            )
            now = self.clock()
            await conn.execute(
                insert(channel_inbox).values(
                    id=inbox_id,
                    installation_id=event.installation_id,
                    installation_revision=installation.installation.revision,
                    external_event_id=event.event_id,
                    event_hash=digest,
                    business_key=business_key,
                    business_hash=business_hash,
                    event=event.model_dump(mode="json"),
                    status="ignored" if ignored else "pending",
                    code=code,
                    epoch=0,
                    created_at=now,
                    updated_at=now,
                )
            )
            return InboxReceipt(id=inbox_id, status="ignored" if ignored else "pending", code=code)

        async def confirm() -> InboxReceipt | None:
            async def read(conn: AsyncConnection) -> InboxReceipt | None:
                row = (
                    (
                        await conn.execute(
                            select(channel_inbox).where(
                                channel_inbox.c.installation_id == event.installation_id,
                                channel_inbox.c.external_event_id == event.event_id,
                            )
                        )
                    )
                    .mappings()
                    .first()
                )
                if row is not None and row["event_hash"] == digest:
                    return _receipt(row, replayed=True)
                return None

            return await self.store.work_read(read)

        return await self.store.work_write(operation, confirm)

    async def claim(
        self,
        worker_id: str,
        *,
        now: float | None = None,
        lease_seconds: float = 30,
    ) -> InboxClaim | None:
        stamp = self.clock() if now is None else now
        lease_inputs(worker_id, stamp, lease_seconds)
        claimed: InboxClaim | None = None

        async def operation(conn: AsyncConnection) -> InboxClaim | None:
            nonlocal claimed
            row = (
                (
                    await conn.execute(
                        select(channel_inbox)
                        .where(
                            or_(
                                channel_inbox.c.status == "pending",
                                (channel_inbox.c.status == "processing")
                                & (channel_inbox.c.lease_expires_at <= stamp),
                            )
                        )
                        .order_by(channel_inbox.c.created_at, channel_inbox.c.id)
                        .limit(1)
                    )
                )
                .mappings()
                .first()
            )
            if row is None:
                return None
            epoch = row["epoch"] + 1
            await conn.execute(
                update(channel_inbox)
                .where(channel_inbox.c.id == row["id"])
                .values(
                    status="processing",
                    worker_id=worker_id,
                    epoch=epoch,
                    lease_expires_at=stamp + lease_seconds,
                    updated_at=stamp,
                )
            )
            claimed = InboxClaim(
                id=row["id"],
                worker_id=worker_id,
                epoch=epoch,
                expires_at=stamp + lease_seconds,
                installation_revision=row["installation_revision"],
                event=VerifiedChannelEvent.model_validate(row["event"]),
            )
            return claimed

        async def confirm() -> InboxClaim | None:
            if claimed is None:
                return None

            async def read(conn: AsyncConnection) -> InboxClaim | None:
                try:
                    await self._current(conn, claimed)
                except ServiceError:
                    return None
                return claimed

            return await self.store.work_read(read)

        return await self.store.work_write(operation, confirm)

    async def _current(self, conn: AsyncConnection, claim: InboxClaim) -> Any:
        row = (
            (
                await conn.execute(
                    select(channel_inbox).where(
                        channel_inbox.c.id == claim.id,
                    )
                )
            )
            .mappings()
            .first()
        )
        if (
            row is None
            or row["status"] != "processing"
            or row["worker_id"] != claim.worker_id
            or row["epoch"] != claim.epoch
            or row["lease_expires_at"] <= self.clock()
        ):
            raise ServiceError("revision_conflict", 409)
        return row

    async def process(self, claim: InboxClaim) -> InboxReceipt:
        event = claim.event

        async def prepare(conn: AsyncConnection) -> tuple[Any, Any, Any, str | None]:
            await self._current(conn, claim)
            installation = await self.installations.resolve(conn, event.installation_id)
            if installation.installation.revision != claim.installation_revision:
                raise ServiceError("permission_denied", 403)
            binding = await self.installations.endpoint(conn, event.endpoint)
            if not binding.inbound:
                raise ServiceError("permission_denied", 403)
            identity = await self.identities.resolve(
                conn, event.installation_id, event.author_id or ""
            )
            grant = await self.host.inbound_grant(
                installation, binding, event, identity, connection=conn
            )
            # The resolver may choose a shared grant, never a different requester/scope.
            if (
                grant.requester != event.sender()
                or grant.workspace_id != installation.workspace_id
                or grant.output_audience.conversation_id != binding.conversation_id
                or grant.output_audience.visibility_revision != binding.visibility_revision
            ):
                raise ServiceError("permission_denied", 403)
            reply = None
            if event.reply_to_external_id:
                reply = await conn.scalar(
                    select(channel_message_refs.c.message_id).where(
                        channel_message_refs.c.binding_id == binding.id,
                        channel_message_refs.c.external_message_id == event.reply_to_external_id,
                    )
                )
            return installation, binding, grant, reply

        try:
            _, binding, grant, reply = await self.store.work_read(prepare)
            token = _ADMISSION.set(claim)
            try:
                message = await self.acceptor.accept(
                    MessageRequest(
                        request_key="channel:" + fingerprint({"inbox": claim.id}),
                        conversation_id=binding.conversation_id,
                        topic_id=binding.topic_id,
                        content=event.content,
                        audience=event.audience,
                        reply_to=reply,
                    ),
                    sender=event.sender(),
                    origin=MessageOrigin(
                        source="channel",
                        installation_id=event.installation_id,
                        external_event_id=event.event_id,
                        external_message_id=event.external_message_id,
                    ),
                    grant=grant,
                )
            finally:
                _ADMISSION.reset(token)
        except ServiceError as error:
            # Ambiguous storage/transport failures retain the claim for idempotent recovery.
            if error.code in {"storage_unavailable", "execution_unknown"}:
                raise
            return await self._finish(claim, "failed", code=error.code)
        if (
            message.message.conversation_id != binding.conversation_id
            or message.message.origin
            != MessageOrigin(
                source="channel",
                installation_id=event.installation_id,
                external_event_id=event.event_id,
                external_message_id=event.external_message_id,
            )
        ):
            raise ServiceError("facts_corrupt")
        return await self._finish(
            claim, "accepted", message_id=message.message.id, binding_id=binding.id
        )

    async def validate_admission_in_transaction(
        self,
        connection: AsyncConnection,
        request: MessageRequest,
        *,
        sender: ParticipantRef,
        origin: MessageOrigin,
        grant: GrantContext,
    ) -> None:
        """S1/C0 calls this for channel-origin input on its acceptance connection.

        The active claim is a host ContextVar, not a caller-controlled body field.
        It is rechecked together with installation, endpoint and the host grant
        immediately before message+Delivery+Outbox commit. No nested transaction.
        """
        claim = _ADMISSION.get()
        if claim is None or origin.source != "channel":
            raise ServiceError("permission_denied", 403)
        await self._current(connection, claim)
        event = claim.event
        installation = await self.installations.resolve(connection, event.installation_id)
        binding = await self.installations.endpoint(connection, event.endpoint)
        if (
            installation.installation.revision != claim.installation_revision
            or not binding.inbound
            or request.conversation_id != binding.conversation_id
            or request.topic_id != binding.topic_id
            or sender != event.sender()
            or origin.installation_id != event.installation_id
            or origin.external_event_id != event.event_id
            or origin.external_message_id != event.external_message_id
            or request.content != event.content
            or request.audience != event.audience
            or request.request_key != "channel:" + fingerprint({"inbox": claim.id})
        ):
            raise ServiceError("permission_denied", 403)
        identity = await self.identities.resolve(
            connection, event.installation_id, event.author_id or ""
        )
        current = await self.host.inbound_grant(
            installation, binding, event, identity, connection=connection
        )
        if current != grant or current.requester != sender:
            raise ServiceError("permission_denied", 403)

    async def _finish(
        self,
        claim: InboxClaim,
        status: Literal["accepted", "failed"],
        *,
        code: str | None = None,
        message_id: str | None = None,
        binding_id: str | None = None,
    ) -> InboxReceipt:
        async def operation(conn: AsyncConnection) -> InboxReceipt:
            await self._current(conn, claim)
            if status == "accepted" and binding_id and message_id:
                existing = (
                    (
                        await conn.execute(
                            select(channel_message_refs).where(
                                channel_message_refs.c.binding_id == binding_id,
                                channel_message_refs.c.external_message_id
                                == claim.event.external_message_id,
                            )
                        )
                    )
                    .mappings()
                    .first()
                )
                if existing is not None and existing["message_id"] != message_id:
                    raise ServiceError("key_conflict", 409)
                if existing is None:
                    await conn.execute(
                        insert(channel_message_refs).values(
                            binding_id=binding_id,
                            external_message_id=claim.event.external_message_id,
                            message_id=message_id,
                            message_revision=1,
                            part_index=0,
                            direction="inbound",
                            reply_expires_at=claim.event.reply_expires_at,
                        )
                    )
            await conn.execute(
                update(channel_inbox)
                .where(channel_inbox.c.id == claim.id)
                .values(
                    status=status,
                    code=code,
                    accepted_message_id=message_id,
                    worker_id=None,
                    lease_expires_at=None,
                    updated_at=self.clock(),
                )
            )
            return InboxReceipt(id=claim.id, status=status, code=code, message_id=message_id)

        async def confirm() -> InboxReceipt | None:
            async def read(conn: AsyncConnection) -> InboxReceipt | None:
                row = (
                    (
                        await conn.execute(
                            select(channel_inbox).where(
                                channel_inbox.c.id == claim.id,
                            )
                        )
                    )
                    .mappings()
                    .first()
                )
                return (
                    _receipt(row)
                    if row is not None
                    and row["status"] == status
                    and (row["epoch"] == claim.epoch and row["accepted_message_id"] == message_id)
                    else None
                )

            return await self.store.work_read(read)

        return await self.store.work_write(operation, confirm)

    async def run_once(self, worker_id: str) -> InboxReceipt | None:
        claim = await self.claim(worker_id)
        return await self.process(claim) if claim is not None else None
