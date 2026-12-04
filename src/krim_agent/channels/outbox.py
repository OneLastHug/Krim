"""Transactional public-message intents and fenced, at-least-once send attempts.

No network I/O runs inside SQLiteStore transactions. Each attempt is persisted
before I/O; an expired started attempt becomes unknown, not pending. Only an
explicit retry_wait receipt (or a proved pre-I/O crash) permits another send.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Mapping
from typing import Any
from uuid import uuid4

from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from krim_agent.collaboration.channel_contracts import OutboundAttempt, SendReceipt
from krim_agent.collaboration.contracts import MessageRecord
from krim_agent.collaboration.ports import ChannelAdapter
from krim_agent.contracts import ServiceError, fingerprint
from krim_agent.storage.channel_models import (
    channel_attempts,
    channel_inbox,
    channel_message_refs,
    channel_outbox,
    channel_rate_limits,
)

from .capabilities import require_capability
from .common import lease_inputs
from .contracts import ChannelHost, ChannelStore, OutboxClaim, OutboxView
from .installations import InstallationService
from .rendering import render_parts


class OutboxService:
    def __init__(
        self,
        store: ChannelStore,
        host: ChannelHost,
        installations: InstallationService,
        adapters: Mapping[str, ChannelAdapter],
        *,
        clock: Callable[[], float] = time.time,
        max_chars: int = 4000,
    ) -> None:
        self.store, self.host, self.installations = store, host, installations
        self.adapters, self.clock, self.max_chars = adapters, clock, max_chars

    async def enqueue_in_transaction(
        self,
        connection: AsyncConnection,
        message: MessageRecord,
    ) -> None:
        """S1 invokes this on its acceptance connection, before the single commit."""
        conn = connection
        digest = fingerprint(message.model_dump(mode="json"))
        for binding_id in message.output_audience.endpoint_binding_ids:
            binding = await self.installations.binding(conn, binding_id)
            installation = await self.installations.resolve(conn, binding.endpoint.installation_id)
            if (
                not binding.outbound
                or binding.conversation_id != message.conversation_id
                or binding.topic_id != message.topic_id
                or binding.visibility_revision != message.output_audience.visibility_revision
                or installation.workspace_id != message.workspace_id
            ):
                raise ServiceError("permission_denied", 403)
            await self.host.publish(installation, binding, message, connection=conn)
            # A platform input is already visible there. Do not repost it before
            # external_message_refs has been written by the inbox completion.
            if message.origin.source == "channel" and (
                message.origin.installation_id == installation.installation.id
            ):
                origin = (
                    await conn.execute(
                        select(channel_inbox.c.event).where(
                            channel_inbox.c.installation_id == message.origin.installation_id,
                            channel_inbox.c.external_event_id == message.origin.external_event_id,
                        )
                    )
                ).scalar_one_or_none()
                if origin is not None and origin.get("endpoint") == binding.endpoint.model_dump(
                    mode="json",
                ):
                    # Make reply context visible atomically with the inbound
                    # message, before a fast agent can enqueue its response.
                    existing = (
                        (
                            await conn.execute(
                                select(channel_message_refs).where(
                                    channel_message_refs.c.binding_id == binding.id,
                                    channel_message_refs.c.external_message_id
                                    == message.origin.external_message_id,
                                )
                            )
                        )
                        .mappings()
                        .first()
                    )
                    if existing is not None and existing["message_id"] != message.id:
                        raise ServiceError("key_conflict", 409)
                    if existing is None:
                        await conn.execute(
                            insert(channel_message_refs).values(
                                binding_id=binding.id,
                                external_message_id=message.origin.external_message_id,
                                message_id=message.id,
                                message_revision=message.revision,
                                part_index=0,
                                direction="inbound",
                                reply_expires_at=origin.get("reply_expires_at"),
                            )
                        )
                    continue
            prior = (
                (
                    await conn.execute(
                        select(channel_outbox)
                        .where(
                            channel_outbox.c.message_id == message.id,
                            channel_outbox.c.message_revision == message.revision,
                            channel_outbox.c.binding_id == binding.id,
                        )
                        .order_by(channel_outbox.c.part_index)
                    )
                )
                .mappings()
                .all()
            )
            if prior:
                if any(row["message_hash"] != digest for row in prior):
                    raise ServiceError("key_conflict", 409)
                continue
            require_capability(installation.capabilities, "send")
            reply_ref = None
            reply_expires = None
            if message.reply_to:
                ref = (
                    (
                        await conn.execute(
                            select(channel_message_refs)
                            .where(
                                channel_message_refs.c.binding_id == binding.id,
                                channel_message_refs.c.message_id == message.reply_to,
                            )
                            .order_by(channel_message_refs.c.part_index)
                        )
                    )
                    .mappings()
                    .first()
                )
                if ref is not None:
                    reply_ref = ref["external_message_id"]
                    reply_expires = ref["reply_expires_at"]
            if installation.capabilities.state("proactive_send") != "supported" and (
                reply_ref is None or reply_expires is None or reply_expires <= self.clock()
            ):
                raise ServiceError("permission_denied", 403)
            now = self.clock()
            for index, text in enumerate(render_parts(message, max_chars=self.max_chars)):
                outbox_id = "outbox:" + fingerprint(
                    {
                        "message": message.id,
                        "revision": message.revision,
                        "binding": binding.id,
                        "part": index,
                    }
                )
                await conn.execute(
                    insert(channel_outbox).values(
                        id=outbox_id,
                        installation_id=installation.installation.id,
                        installation_revision=installation.installation.revision,
                        binding_id=binding.id,
                        binding_revision=binding.revision,
                        message_id=message.id,
                        message_revision=message.revision,
                        message_hash=digest,
                        message=message.model_dump(mode="json"),
                        part_index=index,
                        text=text,
                        reply_to_external_id=reply_ref,
                        reply_expires_at=reply_expires,
                        status="pending",
                        attempt_number=0,
                        epoch=0,
                        next_attempt_at=now,
                        created_at=now,
                        updated_at=now,
                    )
                )

    async def view(self, outbox_id: str) -> OutboxView:
        async def read(conn: AsyncConnection) -> OutboxView:
            row = (
                (
                    await conn.execute(
                        select(channel_outbox).where(
                            channel_outbox.c.id == outbox_id,
                        )
                    )
                )
                .mappings()
                .first()
            )
            if row is None:
                raise ServiceError("not_found", 404)
            refs = tuple(
                (
                    await conn.execute(
                        select(channel_message_refs.c.external_message_id).where(
                            channel_message_refs.c.binding_id == row["binding_id"],
                            channel_message_refs.c.message_id == row["message_id"],
                            channel_message_refs.c.message_revision == row["message_revision"],
                            channel_message_refs.c.part_index == row["part_index"],
                            channel_message_refs.c.direction == "outbound",
                        )
                    )
                ).scalars()
            )
            return OutboxView(
                id=row["id"],
                message_id=row["message_id"],
                binding_id=row["binding_id"],
                part_index=row["part_index"],
                state=row["status"],
                attempt_number=row["attempt_number"],
                code=row["code"],
                next_attempt_at=row["next_attempt_at"],
                external_message_ids=refs,
            )

        return await self.store.work_read(read)

    async def _recover_in_transaction(self, conn: AsyncConnection, now: float) -> None:
        expired = (
            (
                await conn.execute(
                    select(channel_outbox).where(
                        channel_outbox.c.status == "sending",
                        channel_outbox.c.lease_expires_at <= now,
                    )
                )
            )
            .mappings()
            .all()
        )
        for row in expired:
            started = await conn.scalar(
                select(channel_attempts.c.io_started_at).where(
                    channel_attempts.c.id == row["current_attempt_id"],
                )
            )
            status = "unknown" if started is not None else "pending"
            await conn.execute(
                update(channel_outbox)
                .where(channel_outbox.c.id == row["id"])
                .values(
                    status=status,
                    code="execution_unknown" if started is not None else None,
                    epoch=row["epoch"] + 1,
                    worker_id=None,
                    lease_expires_at=None,
                    next_attempt_at=now,
                    updated_at=now,
                )
            )

    async def recover(self) -> None:
        async def operation(conn: AsyncConnection) -> bool:
            await self._recover_in_transaction(conn, self.clock())
            return True

        async def confirm() -> bool | None:
            return None

        await self.store.work_write(operation, confirm)

    async def claim(
        self,
        worker_id: str,
        *,
        now: float | None = None,
        lease_seconds: float = 30,
    ) -> OutboxClaim | None:
        stamp = self.clock() if now is None else now
        lease_inputs(worker_id, stamp, lease_seconds)
        claimed: OutboxClaim | None = None

        async def operation(conn: AsyncConnection) -> OutboxClaim | None:
            nonlocal claimed
            await self._recover_in_transaction(conn, stamp)
            rows = (
                (
                    await conn.execute(
                        select(channel_outbox)
                        .where(
                            channel_outbox.c.status.in_(("pending", "retry_wait")),
                            channel_outbox.c.next_attempt_at <= stamp,
                        )
                        .order_by(
                            channel_outbox.c.created_at,
                            channel_outbox.c.message_id,
                            channel_outbox.c.part_index,
                        )
                    )
                )
                .mappings()
                .all()
            )
            for row in rows:
                busy = await conn.scalar(
                    select(channel_outbox.c.id)
                    .where(
                        channel_outbox.c.installation_id == row["installation_id"],
                        channel_outbox.c.status == "sending",
                    )
                    .limit(1)
                )
                blocked = await conn.scalar(
                    select(channel_outbox.c.id)
                    .where(
                        channel_outbox.c.message_id == row["message_id"],
                        channel_outbox.c.message_revision == row["message_revision"],
                        channel_outbox.c.binding_id == row["binding_id"],
                        channel_outbox.c.part_index < row["part_index"],
                        channel_outbox.c.status != "sent",
                    )
                    .limit(1)
                )
                cooldown = await conn.scalar(
                    select(channel_rate_limits.c.not_before).where(
                        channel_rate_limits.c.installation_id == row["installation_id"],
                    )
                )
                if (
                    busy is not None
                    or blocked is not None
                    or (cooldown is not None and cooldown > stamp)
                ):
                    continue
                try:
                    installation = await self.installations.resolve(conn, row["installation_id"])
                    binding = await self.installations.binding(conn, row["binding_id"])
                    if (
                        installation.installation.revision != row["installation_revision"]
                        or binding.revision != row["binding_revision"]
                        or not binding.outbound
                    ):
                        raise ServiceError("permission_denied", 403)
                    message = MessageRecord.model_validate(row["message"])
                    await self.host.publish(installation, binding, message, connection=conn)
                except ServiceError as error:
                    await conn.execute(
                        update(channel_outbox)
                        .where(
                            channel_outbox.c.id == row["id"],
                        )
                        .values(status="cancelled", code=error.code, updated_at=stamp)
                    )
                    continue
                attempt = OutboundAttempt(
                    id=str(uuid4()),
                    outbox_id=row["id"],
                    installation=installation.installation,
                    endpoint=binding.endpoint,
                    message_id=row["message_id"],
                    message_revision=row["message_revision"],
                    part_index=row["part_index"],
                    attempt_number=row["attempt_number"] + 1,
                    idempotency_key="send:" + fingerprint({"outbox": row["id"]}),
                    text=row["text"],
                    reply_to_external_id=row["reply_to_external_id"],
                    reply_expires_at=row["reply_expires_at"],
                )
                epoch = row["epoch"] + 1
                await conn.execute(
                    insert(channel_attempts).values(
                        id=attempt.id,
                        outbox_id=row["id"],
                        epoch=epoch,
                        payload=attempt.model_dump(mode="json"),
                        created_at=stamp,
                    )
                )
                await conn.execute(
                    update(channel_outbox)
                    .where(
                        channel_outbox.c.id == row["id"],
                    )
                    .values(
                        status="sending",
                        worker_id=worker_id,
                        epoch=epoch,
                        lease_expires_at=stamp + lease_seconds,
                        current_attempt_id=attempt.id,
                        attempt_number=attempt.attempt_number,
                        updated_at=stamp,
                    )
                )
                claimed = OutboxClaim(
                    attempt=attempt,
                    worker_id=worker_id,
                    epoch=epoch,
                    expires_at=stamp + lease_seconds,
                )
                return claimed
            return None

        async def confirm() -> OutboxClaim | None:
            if claimed is None:
                return None

            async def read(conn: AsyncConnection) -> OutboxClaim | None:
                try:
                    await self._current(conn, claimed)
                except ServiceError:
                    return None
                return claimed

            return await self.store.work_read(read)

        return await self.store.work_write(operation, confirm)

    async def _current(self, conn: AsyncConnection, claim: OutboxClaim) -> Any:
        row = (
            (
                await conn.execute(
                    select(channel_outbox).where(
                        channel_outbox.c.id == claim.attempt.outbox_id,
                    )
                )
            )
            .mappings()
            .first()
        )
        if (
            row is None
            or row["status"] != "sending"
            or row["worker_id"] != claim.worker_id
            or row["epoch"] != claim.epoch
            or row["lease_expires_at"] <= self.clock()
            or row["current_attempt_id"] != claim.attempt.id
        ):
            raise ServiceError("revision_conflict", 409)
        return row

    async def _start_io(self, claim: OutboxClaim, *, reconcile: bool = False) -> None:
        async def operation(conn: AsyncConnection) -> bool:
            row = await self._current(conn, claim)
            # Sending a persisted claim twice must not execute two concurrent
            # network requests, even when the provider lacks idempotency support.
            if row["io_epoch"] == claim.epoch:
                raise ServiceError("revision_conflict", 409)
            installation = await self.installations.resolve(conn, row["installation_id"])
            binding = await self.installations.binding(conn, row["binding_id"])
            if (
                installation.installation != claim.attempt.installation
                or binding.revision != row["binding_revision"]
                or not binding.outbound
            ):
                raise ServiceError("permission_denied", 403)
            require_capability(installation.capabilities, "send")
            if not reconcile and installation.capabilities.state("proactive_send") != "supported":
                if (
                    row["reply_to_external_id"] is None
                    or row["reply_expires_at"] is None
                    or row["reply_expires_at"] <= self.clock()
                ):
                    raise ServiceError("permission_denied", 403)
            await self.host.publish(
                installation, binding, MessageRecord.model_validate(row["message"]), connection=conn
            )
            await conn.execute(
                update(channel_attempts)
                .where(
                    channel_attempts.c.id == claim.attempt.id,
                )
                .values(io_started_at=self.clock())
            )
            await conn.execute(
                update(channel_outbox)
                .where(
                    channel_outbox.c.id == claim.attempt.outbox_id,
                )
                .values(io_epoch=claim.epoch)
            )
            return True

        async def confirm() -> bool | None:
            # A return lost before network I/O must not be guessed into another send.
            return None

        await self.store.work_write(operation, confirm)

    async def settle(self, claim: OutboxClaim, receipt: SendReceipt) -> OutboxView:
        if (
            receipt.attempt_id != claim.attempt.id
            or receipt.installation_id != claim.attempt.installation.id
        ):
            raise ServiceError("invalid_input", 422)
        wire = receipt.model_dump(mode="json")

        async def operation(conn: AsyncConnection) -> bool:
            current = (
                (
                    await conn.execute(
                        select(channel_outbox).where(
                            channel_outbox.c.id == claim.attempt.outbox_id,
                        )
                    )
                )
                .mappings()
                .first()
            )
            if (
                current is None
                or current["epoch"] != claim.epoch
                or current["current_attempt_id"] != claim.attempt.id
            ):
                raise ServiceError("revision_conflict", 409)
            prior = await conn.scalar(
                select(channel_attempts.c.receipt).where(
                    channel_attempts.c.id == claim.attempt.id,
                    channel_attempts.c.epoch == claim.epoch,
                )
            )
            if prior is not None:
                if prior != wire:
                    raise ServiceError("key_conflict", 409)
                return True
            row = await self._current(conn, claim)
            next_at = self.clock()
            if receipt.state == "retry_wait":
                next_at += (
                    receipt.retry_after
                    if receipt.retry_after is not None
                    else min(
                        60.0,
                        2.0 ** min(row["attempt_number"], 6),
                    )
                )
                cooldown = await conn.scalar(
                    select(channel_rate_limits.c.not_before).where(
                        channel_rate_limits.c.installation_id == row["installation_id"],
                    )
                )
                if cooldown is None:
                    await conn.execute(
                        insert(channel_rate_limits).values(
                            installation_id=row["installation_id"],
                            not_before=next_at,
                        )
                    )
                elif next_at > cooldown:
                    await conn.execute(
                        update(channel_rate_limits)
                        .where(
                            channel_rate_limits.c.installation_id == row["installation_id"],
                        )
                        .values(not_before=next_at)
                    )
            if receipt.state == "sent":
                for external_id in receipt.external_message_ids:
                    prior_ref = (
                        (
                            await conn.execute(
                                select(channel_message_refs).where(
                                    channel_message_refs.c.binding_id == row["binding_id"],
                                    channel_message_refs.c.external_message_id == external_id,
                                )
                            )
                        )
                        .mappings()
                        .first()
                    )
                    if prior_ref is not None and (
                        prior_ref["message_id"] != row["message_id"]
                        or prior_ref["part_index"] != row["part_index"]
                    ):
                        raise ServiceError("key_conflict", 409)
                    if prior_ref is None:
                        await conn.execute(
                            insert(channel_message_refs).values(
                                binding_id=row["binding_id"],
                                external_message_id=external_id,
                                message_id=row["message_id"],
                                message_revision=row["message_revision"],
                                part_index=row["part_index"],
                                direction="outbound",
                            )
                        )
            await conn.execute(
                update(channel_attempts)
                .where(
                    channel_attempts.c.id == claim.attempt.id,
                )
                .values(receipt=wire)
            )
            await conn.execute(
                update(channel_outbox)
                .where(
                    channel_outbox.c.id == row["id"],
                )
                .values(
                    status=receipt.state,
                    code=receipt.code,
                    next_attempt_at=next_at,
                    worker_id=None,
                    lease_expires_at=None,
                    updated_at=self.clock(),
                )
            )
            return True

        async def confirm() -> bool | None:
            async def read(conn: AsyncConnection) -> bool | None:
                value = await conn.scalar(
                    select(channel_attempts.c.receipt).where(
                        channel_attempts.c.id == claim.attempt.id,
                    )
                )
                return True if value == wire else None

            return await self.store.work_read(read)

        await self.store.work_write(operation, confirm)
        return await self.view(claim.attempt.outbox_id)

    async def send(self, claim: OutboxClaim) -> OutboxView:
        adapter = self.adapters.get(claim.attempt.installation.provider)
        if adapter is None:
            return await self.settle(
                claim,
                SendReceipt(
                    attempt_id=claim.attempt.id,
                    installation_id=claim.attempt.installation.id,
                    state="failed",
                    code="provider_not_configured",
                ),
            )
        try:
            await self._start_io(claim)
        except ServiceError as error:
            if error.code in {"storage_unavailable", "revision_conflict"}:
                raise
            return await self.settle(
                claim,
                SendReceipt(
                    attempt_id=claim.attempt.id,
                    installation_id=claim.attempt.installation.id,
                    state="failed",
                    code=error.code,
                ),
            )
        try:
            receipt = await adapter.send(claim.attempt)
            if (
                receipt.attempt_id != claim.attempt.id
                or receipt.installation_id != claim.attempt.installation.id
            ):
                raise ValueError("adapter receipt scope differs")
        except asyncio.CancelledError:
            task = asyncio.create_task(
                self.settle(
                    claim,
                    SendReceipt(
                        attempt_id=claim.attempt.id,
                        installation_id=claim.attempt.installation.id,
                        state="unknown",
                        code="cancelled",
                    ),
                )
            )
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                await task
            raise
        except Exception:
            # Includes malformed receipts and timeout after a remote side effect.
            receipt = SendReceipt(
                attempt_id=claim.attempt.id,
                installation_id=claim.attempt.installation.id,
                state="unknown",
                code="execution_unknown",
            )
        return await self.settle(claim, receipt)

    async def reconcile(
        self,
        outbox_id: str,
        worker_id: str,
        *,
        lease_seconds: float = 30,
    ) -> OutboxView:
        """Query an unknown attempt without allocating another send or idempotency key."""
        stamp = self.clock()
        lease_inputs(worker_id, stamp, lease_seconds)
        claimed: OutboxClaim | None = None

        async def operation(conn: AsyncConnection) -> OutboxClaim:
            nonlocal claimed
            row = (
                (
                    await conn.execute(
                        select(channel_outbox).where(
                            channel_outbox.c.id == outbox_id,
                        )
                    )
                )
                .mappings()
                .first()
            )
            if row is None:
                raise ServiceError("not_found", 404)
            if row["status"] != "unknown":
                raise ServiceError("revision_conflict", 409)
            installation = await self.installations.resolve(conn, row["installation_id"])
            require_capability(installation.capabilities, "query_send")
            raw = await conn.scalar(
                select(channel_attempts.c.payload).where(
                    channel_attempts.c.id == row["current_attempt_id"],
                )
            )
            if raw is None:
                raise ServiceError("facts_corrupt")
            attempt = OutboundAttempt.model_validate(raw)
            epoch = row["epoch"] + 1
            await conn.execute(
                update(channel_attempts)
                .where(
                    channel_attempts.c.id == attempt.id,
                )
                .values(epoch=epoch, receipt=None)
            )
            await conn.execute(
                update(channel_outbox)
                .where(channel_outbox.c.id == outbox_id)
                .values(
                    status="sending",
                    epoch=epoch,
                    worker_id=worker_id,
                    lease_expires_at=stamp + lease_seconds,
                    updated_at=stamp,
                )
            )
            claimed = OutboxClaim(
                attempt=attempt, worker_id=worker_id, epoch=epoch, expires_at=stamp + lease_seconds
            )
            return claimed

        async def confirm() -> OutboxClaim | None:
            return None

        claim = await self.store.work_write(operation, confirm)
        try:
            await self._start_io(claim, reconcile=True)
        except ServiceError as error:
            if error.code in {"storage_unavailable", "revision_conflict"}:
                raise
            return await self.settle(
                claim,
                SendReceipt(
                    attempt_id=claim.attempt.id,
                    installation_id=claim.attempt.installation.id,
                    state="unknown",
                    code=error.code,
                ),
            )
        adapter = self.adapters.get(claim.attempt.installation.provider)
        try:
            if adapter is None:
                raise ValueError("adapter not configured")
            receipt = await adapter.reconcile(claim.attempt)
            # A reconcile lookup cannot authorize an automatic resend. Providers
            # that cannot prove sent keep unknown, including a retry-wait lookup.
            if receipt.state not in {"sent", "unknown"}:
                receipt = SendReceipt(
                    attempt_id=claim.attempt.id,
                    installation_id=claim.attempt.installation.id,
                    state="unknown",
                )
        except Exception:
            receipt = SendReceipt(
                attempt_id=claim.attempt.id,
                installation_id=claim.attempt.installation.id,
                state="unknown",
            )
        return await self.settle(claim, receipt)

    async def run_once(self, worker_id: str) -> OutboxView | None:
        claim = await self.claim(worker_id)
        return await self.send(claim) if claim is not None else None
