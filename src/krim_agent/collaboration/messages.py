"""Single transactional message admission path for Krim, tools and channels."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any, Literal, Protocol

from pydantic import Field, field_validator
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from krim_agent.collaboration.contracts import (
    AcceptedMessage,
    AgentRef,
    AgentVersion,
    AudienceSnapshot,
    ContentBlock,
    ConversationEvent,
    DeliveryIntent,
    GrantContext,
    Key,
    MessageOrigin,
    MessageRecord,
    MessageRequest,
    ParticipantRef,
    RejectedRecipient,
)
from krim_agent.collaboration.ports import CollaborationAuthorizer, MessagePublication
from krim_agent.collaboration.repository import CollaborationRepository, new_id, participant_key
from krim_agent.contracts import ServiceError, StrictModel, fingerprint
from krim_agent.storage.collaboration_models import (
    collab_agent_versions,
    collab_agents,
    collab_conversations,
    collab_deliveries,
    collab_events,
    collab_grants,
    collab_members,
    collab_message_revisions,
    collab_messages,
    collab_topics,
)

if TYPE_CHECKING:
    from krim_agent.storage.sqlite import SQLiteStore


class OriginAdmission(Protocol):
    """Verified channel ingress recheck borrowing the message write transaction.

    S4 supplies InboxService. The hook reads current claim, installation and
    endpoint facts; it must not acquire another store lock, commit or send I/O.
    """

    async def validate_admission_in_transaction(
        self,
        connection: AsyncConnection,
        request: MessageRequest,
        *,
        sender: ParticipantRef,
        origin: MessageOrigin,
        grant: GrantContext,
    ) -> None: ...


class AgentOriginAdmission(Protocol):
    """Host producer guard; S3 supplies real run/peer/Delivery ownership checks.

    The callable borrows this transaction and the host's current producer
    context. S1 never infers an authenticated producer from sender or run IDs.
    """

    async def __call__(
        self,
        connection: AsyncConnection,
        request: MessageRequest,
        *,
        sender: ParticipantRef,
        origin: MessageOrigin,
        grant: GrantContext,
    ) -> None: ...


class MessageEdit(StrictModel):
    request_key: Key
    expected_revision: int = Field(ge=1)
    content: tuple[ContentBlock, ...] = Field(min_length=1, max_length=128)

    @field_validator("content", mode="before")
    @classmethod
    def tuple_content(cls, value: object) -> object:
        return tuple(value) if isinstance(value, list) else value


class MessageService:
    def __init__(
        self,
        store: SQLiteStore,
        authorizer: CollaborationAuthorizer,
        *,
        publication: MessagePublication | None = None,
        origin_admission: OriginAdmission | None = None,
        agent_origin_admission: AgentOriginAdmission | None = None,
    ) -> None:
        self.store = store
        self.authorizer = authorizer
        self.publication = publication
        self.origin_admission = origin_admission
        self.agent_origin_admission = agent_origin_admission
        self.repository = CollaborationRepository(store)

    async def _check(self, conn: AsyncConnection, grant: GrantContext) -> None:
        await self.repository.check_grant_in_transaction(conn, grant)
        await self.authorizer.recheck(grant, connection=conn)

    async def _publication(self, conn: AsyncConnection, grant: GrantContext) -> None:
        await self.repository.check_publication_in_transaction(conn, grant, grant.output_audience)
        await self.authorizer.publication(grant, grant.output_audience, connection=conn)
        if grant.output_audience.endpoint_binding_ids and self.publication is None:
            # Never acknowledge an external publication while losing its durable outbox.
            raise ServiceError("provider_not_configured", 503)

    async def _scope(
        self,
        conn: AsyncConnection,
        grant: GrantContext,
        conversation_id: str,
    ) -> Any:
        await self._check(conn, grant)
        if conversation_id != grant.output_audience.conversation_id:
            raise ServiceError("permission_denied", 403)
        return await self.repository.conversation_in_transaction(conn, conversation_id)

    async def members(
        self, grant: GrantContext, *, conversation_id: str,
        after_agent_id: str = "", limit: int = 100,
    ) -> dict[str, Any]:
        if not 1 <= limit <= 200:
            raise ServiceError("invalid_input", 422)

        async def read(conn: AsyncConnection) -> dict[str, Any]:
            conversation = await self._scope(conn, grant, conversation_id)
            allowed = await conn.scalar(select(collab_grants.c.allowed_agent_ids).where(
                collab_grants.c.id == grant.grant_id,
            ))
            query = select(
                collab_agent_versions.c.body,
                collab_agents.c.status.label("agent_status"),
                collab_members.c.status.label("membership_status"),
            ).select_from(collab_members.join(
                collab_agents, (collab_members.c.participant_id == collab_agents.c.id)
                & (collab_members.c.kind == "agent"),
            ).join(
                collab_agent_versions,
                (collab_agent_versions.c.agent_id == collab_agents.c.id)
                & (collab_agent_versions.c.version == collab_agents.c.current_version),
            )).where(
                collab_members.c.conversation_id == conversation_id,
                collab_members.c.status != "left",
                collab_agents.c.workspace_id == grant.workspace_id,
                collab_agents.c.id > after_agent_id,
            )
            if allowed is not None:
                permitted = list(allowed)
                if grant.requester.kind == "agent":
                    permitted.append(grant.requester.id)
                query = query.where(collab_agents.c.id.in_(permitted))
            rows = (await conn.execute(
                query.order_by(collab_agents.c.id).limit(limit + 1),
            )).mappings().all()
            members = []
            for row in rows[:limit]:
                agent = AgentVersion.model_validate(row["body"])
                members.append({
                    "agent_id": agent.agent.agent_id, "version": agent.agent.version,
                    "name": agent.name, "membership_status": row["membership_status"],
                    "agent_status": row["agent_status"],
                    "is_self": grant.requester.kind == "agent"
                    and grant.requester.id == agent.agent.agent_id,
                })
            return {
                "conversation_id": conversation_id, "conversation_kind": conversation["kind"],
                "membership_revision": conversation["membership_revision"], "members": members,
                "next_after_agent_id": members[-1]["agent_id"] if len(rows) > limit else None,
            }

        return await self.store.work_read(read)

    async def _readable(
        self,
        conn: AsyncConnection,
        grant: GrantContext,
        message_id: str,
        *,
        current_segment: bool = True,
    ) -> MessageRecord:
        row = (
            (
                await conn.execute(
                    select(collab_messages).where(
                        collab_messages.c.id == message_id,
                        collab_messages.c.conversation_id == grant.output_audience.conversation_id,
                    )
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            raise ServiceError("not_found", 404)
        message = MessageRecord.model_validate(row["body"])
        member = await self.repository.member_in_transaction(
            conn,
            message.conversation_id,
            grant.requester,
        )
        minimum = member["joined_visibility_revision"]
        if current_segment:
            minimum = max(minimum, grant.output_audience.visibility_revision)
        if minimum > message.output_audience.visibility_revision:
            raise ServiceError("permission_denied", 403)
        return message

    async def _topic(
        self,
        conn: AsyncConnection,
        conversation_id: str,
        topic_id: str | None,
    ) -> None:
        if topic_id is None:
            return
        found = await conn.scalar(
            select(collab_topics.c.id).where(
                collab_topics.c.id == topic_id,
                collab_topics.c.conversation_id == conversation_id,
            )
        )
        if found is None:
            raise ServiceError("not_found", 404)

    async def _audience(
        self,
        conn: AsyncConnection,
        request: MessageRequest,
        sender: ParticipantRef,
        grant: GrantContext,
        conv: Any,
    ) -> tuple[AudienceSnapshot, tuple[AgentRef, ...], set[str]]:
        rows = (
            (
                await conn.execute(
                    select(collab_members)
                    .where(
                        collab_members.c.conversation_id == conv["id"],
                        collab_members.c.kind == "agent",
                        collab_members.c.status != "left",
                    )
                    .order_by(collab_members.c.participant_id)
                )
            )
            .mappings()
            .all()
        )
        members = {row["participant_id"]: row for row in rows}
        kind: Literal["none", "direct", "agents", "all_agents"] = request.audience.kind
        if conv["kind"] == "direct" and sender.kind != "agent":
            kind = "direct"
            if len(members) != 1:
                raise ServiceError("invalid_input", 422)
            targets = tuple(members)
            if request.audience.kind == "agents" and request.audience.agent_ids != targets:
                raise ServiceError("invalid_input", 422)
            if request.audience.kind == "all_agents":
                raise ServiceError("invalid_input", 422)
        elif conv["kind"] == "direct":
            # A peer's ordinary reply to its human DM never schedules itself.
            if request.audience.kind != "none":
                raise ServiceError("invalid_input", 422)
            kind, targets = "none", ()
        elif kind == "all_agents":
            targets = tuple(
                identity
                for identity in members
                if not (sender.kind == "agent" and sender.id == identity)
            )
        else:
            targets = request.audience.agent_ids
        accepted: list[AgentRef] = []
        rejected: list[RejectedRecipient] = []
        held: set[str] = set()
        for identity in targets:
            code: str | None = None
            row = (
                (
                    await conn.execute(
                        select(collab_agents).where(
                            collab_agents.c.id == identity,
                        )
                    )
                )
                .mappings()
                .first()
            )
            if sender.kind == "agent" and sender.id == identity:
                code = "self_target"
            elif identity not in members:
                code = "not_member"
            elif row is None or row["status"] == "archived":
                code = "agent_unavailable"
            else:
                target = AgentRef(agent_id=identity, version=row["current_version"])
                try:
                    await self.repository.check_target_in_transaction(conn, grant, target)
                    await self.authorizer.target(grant, target, operation="wake", connection=conn)
                except ServiceError as error:
                    if error.code not in {"permission_denied", "not_found", "closed"}:
                        raise
                    code = error.code
                else:
                    accepted.append(target)
                    if members[identity]["status"] == "paused" or row["status"] == "paused":
                        held.add(identity)
            if code is not None:
                rejected.append(RejectedRecipient(agent_id=identity, code=code))
        snapshot = AudienceSnapshot(
            kind=kind,
            membership_revision=conv["membership_revision"],
            agent_ids=tuple(a.agent_id for a in accepted),
            rejected=tuple(rejected),
        )
        return snapshot, tuple(accepted), held

    async def accept(
        self,
        request: MessageRequest,
        *,
        sender: ParticipantRef,
        origin: MessageOrigin,
        grant: GrantContext,
        causation_id: str | None = None,
        correlation_id: str | None = None,
    ) -> AcceptedMessage:
        sender_key = participant_key(sender)
        # A renewed grant does not turn transport replay into a new message. Account,
        # requester and original origin still bind the stable idempotency scope.
        digest = fingerprint(
            {
                "request": request.model_dump(mode="json"),
                "sender": sender.model_dump(mode="json"),
                "origin": origin.model_dump(mode="json"),
                "workspace_id": grant.workspace_id,
                "requester": grant.requester.model_dump(mode="json"),
                "principal": grant.principal.model_dump(mode="json"),
                "causation_id": causation_id,
                "correlation_id": correlation_id,
            }
        )

        async def existing(conn: AsyncConnection) -> AcceptedMessage | None:
            await self._scope(conn, grant, request.conversation_id)
            row = (
                (
                    await conn.execute(
                        select(collab_messages).where(
                            collab_messages.c.conversation_id == request.conversation_id,
                            collab_messages.c.sender_key == sender_key,
                            collab_messages.c.request_key == request.request_key,
                        )
                    )
                )
                .mappings()
                .first()
            )
            if row is None:
                return None
            if row["request_hash"] != digest:
                raise ServiceError("key_conflict")
            await self._readable(conn, grant, row["id"], current_segment=False)
            return AcceptedMessage.model_validate(row["accepted"]).model_copy(
                update={"replayed": True}
            )

        async def operation(conn: AsyncConnection) -> AcceptedMessage:
            conv = await self._scope(conn, grant, request.conversation_id)
            await self.repository.member_in_transaction(conn, conv["id"], sender)
            if sender.kind != "agent" and sender != grant.requester:
                raise ServiceError("permission_denied", 403)
            old = await existing(conn)
            if old is not None:
                return old
            if {"krim": "human", "channel": "external", "agent": "agent"}.get(
                origin.source
            ) != sender.kind:
                raise ServiceError("permission_denied", 403)
            if origin.source == "channel":
                if self.origin_admission is None:
                    raise ServiceError("permission_denied", 403)
                await self.origin_admission.validate_admission_in_transaction(
                    conn,
                    request,
                    sender=sender,
                    origin=origin,
                    grant=grant,
                )
            elif origin.source == "agent":
                if self.agent_origin_admission is None:
                    raise ServiceError("permission_denied", 403)
                await self.agent_origin_admission(
                    conn,
                    request,
                    sender=sender,
                    origin=origin,
                    grant=grant,
                )
            await self._publication(conn, grant)
            await self._topic(conn, conv["id"], request.topic_id)
            if request.reply_to is not None:
                parent = await self._readable(conn, grant, request.reply_to)
                if parent.topic_id != request.topic_id:
                    raise ServiceError("invalid_input", 422)
            # Quotes are display-only but may not reference another private conversation.
            for block in request.content:
                if block.kind == "quote":
                    await self._readable(conn, grant, block.message_id)
            audience, targets, held = await self._audience(conn, request, sender, grant, conv)
            now = time.time()
            message = MessageRecord(
                id=new_id(),
                workspace_id=grant.workspace_id,
                conversation_id=conv["id"],
                topic_id=request.topic_id,
                seq=conv["message_seq"] + 1,
                request_key=request.request_key,
                sender=sender,
                origin=origin,
                content=request.content,
                audience=audience,
                output_audience=grant.output_audience,
                created_at=now,
                reply_to=request.reply_to,
                causation_id=causation_id,
                correlation_id=correlation_id,
            )
            deliveries = tuple(
                DeliveryIntent(
                    id=new_id(),
                    message_id=message.id,
                    conversation_id=conv["id"],
                    topic_id=request.topic_id,
                    target=target,
                    grant=grant,
                    status="held" if target.agent_id in held else "queued",
                    created_at=now,
                )
                for target in targets
            )
            result = AcceptedMessage(message=message, deliveries=deliveries)
            await conn.execute(
                update(collab_conversations)
                .where(
                    collab_conversations.c.id == conv["id"],
                )
                .values(message_seq=message.seq)
            )
            await conn.execute(
                insert(collab_messages).values(
                    id=message.id,
                    conversation_id=conv["id"],
                    topic_id=message.topic_id,
                    sender_key=sender_key,
                    request_key=request.request_key,
                    request_hash=digest,
                    seq=message.seq,
                    revision=1,
                    body=message.model_dump(mode="json"),
                    accepted=result.model_dump(mode="json"),
                    created_at=now,
                )
            )
            await conn.execute(
                insert(collab_message_revisions).values(
                    message_id=message.id,
                    revision=1,
                    request_key=request.request_key,
                    request_hash=digest,
                    body=message.model_dump(mode="json"),
                )
            )
            for intent in deliveries:
                await conn.execute(
                    insert(collab_deliveries).values(
                        id=intent.id,
                        message_id=message.id,
                        conversation_id=conv["id"],
                        target_agent_id=intent.target.agent_id,
                        target_version=intent.target.version,
                        intent=intent.model_dump(mode="json"),
                        status=intent.status,
                        epoch=0,
                        created_at=now,
                    )
                )
            await self.repository.event_in_transaction(
                conn,
                conv["id"],
                "message.accepted",
                {"message_id": message.id, "seq": message.seq},
            )
            if self.publication is not None:
                await self.publication.enqueue_in_transaction(conn, message)
            return result

        return await self.store.work_write(operation, lambda: self.store.work_read(existing))

    async def messages(
        self,
        grant: GrantContext,
        *,
        conversation_id: str,
        after_seq: int,
        through_seq: int,
        limit: int = 100,
        topic_id: str | None = None,
    ) -> tuple[MessageRecord, ...]:
        if not 1 <= limit <= 200 or after_seq < 0 or through_seq < after_seq:
            raise ServiceError("invalid_input", 422)

        async def read(conn: AsyncConnection) -> tuple[MessageRecord, ...]:
            await self._scope(conn, grant, conversation_id)
            await self._topic(conn, conversation_id, topic_id)
            member = await self.repository.member_in_transaction(
                conn, conversation_id, grant.requester
            )
            query = select(collab_messages).where(
                collab_messages.c.conversation_id == conversation_id,
                collab_messages.c.seq > after_seq,
                collab_messages.c.seq <= through_seq,
            )
            if topic_id is not None:
                query = query.where(collab_messages.c.topic_id == topic_id)
            # Filter in SQL so hidden history never consumes the page size.
            query = query.where(
                collab_messages.c.body["output_audience"]["visibility_revision"].as_integer()
                >= max(
                    member["joined_visibility_revision"], grant.output_audience.visibility_revision
                ),
            )
            rows = (
                await conn.execute(query.order_by(collab_messages.c.seq).limit(limit))
            ).mappings()
            return tuple(MessageRecord.model_validate(row["body"]) for row in rows)

        return await self.store.work_read(read)

    async def events(
        self,
        grant: GrantContext,
        *,
        conversation_id: str,
        after_seq: int,
        limit: int = 100,
    ) -> tuple[ConversationEvent, ...]:
        if not 1 <= limit <= 200 or after_seq < 0:
            raise ServiceError("invalid_input", 422)

        async def read(conn: AsyncConnection) -> tuple[ConversationEvent, ...]:
            await self._scope(conn, grant, conversation_id)
            member = await self.repository.member_in_transaction(
                conn, conversation_id, grant.requester
            )
            rows = (
                await conn.execute(
                    select(collab_events.c.body)
                    .where(
                        collab_events.c.conversation_id == conversation_id,
                        collab_events.c.seq > after_seq,
                        collab_events.c.visibility_revision
                        >= max(
                            member["joined_visibility_revision"],
                            grant.output_audience.visibility_revision,
                        ),
                    )
                    .order_by(collab_events.c.seq)
                    .limit(limit)
                )
            ).scalars()
            return tuple(ConversationEvent.model_validate(body) for body in rows)

        return await self.store.work_read(read)

    async def edit(
        self,
        message_id: str,
        body: MessageEdit,
        *,
        sender: ParticipantRef,
        grant: GrantContext,
    ) -> MessageRecord:
        digest = fingerprint(
            {
                "message_id": message_id,
                "body": body.model_dump(mode="json"),
                "sender": sender.model_dump(mode="json"),
            }
        )

        async def existing(conn: AsyncConnection) -> MessageRecord | None:
            await self._check(conn, grant)
            old = (
                (
                    await conn.execute(
                        select(collab_message_revisions).where(
                            collab_message_revisions.c.message_id == message_id,
                            collab_message_revisions.c.request_key == body.request_key,
                        )
                    )
                )
                .mappings()
                .first()
            )
            if old is None:
                return None
            if old["request_hash"] != digest:
                raise ServiceError("key_conflict")
            await self._readable(conn, grant, message_id)
            return MessageRecord.model_validate(old["body"])

        async def operation(conn: AsyncConnection) -> MessageRecord:
            await self._check(conn, grant)
            await self.repository.member_in_transaction(
                conn, grant.output_audience.conversation_id, sender
            )
            old = await existing(conn)
            if old is not None:
                return old
            original = await self._readable(conn, grant, message_id)
            if original.sender != sender:
                raise ServiceError("permission_denied", 403)
            if original.revision != body.expected_revision:
                raise ServiceError("revision_conflict")
            # A reader change requires a new message, not republishing old content to new readers.
            if original.output_audience != grant.output_audience:
                raise ServiceError("permission_denied", 403)
            await self._publication(conn, grant)
            for block in body.content:
                if block.kind == "quote":
                    await self._readable(conn, grant, block.message_id)
            # Validate content through the canonical request contract, without scheduling.
            validated = MessageRequest(
                request_key=body.request_key,
                conversation_id=original.conversation_id,
                content=body.content,
            )
            message = MessageRecord.model_validate(
                {
                    **original.model_dump(mode="python"),
                    "content": validated.content,
                    "revision": original.revision + 1,
                }
            )
            await conn.execute(
                update(collab_messages)
                .where(collab_messages.c.id == message_id)
                .values(
                    revision=message.revision,
                    body=message.model_dump(mode="json"),
                )
            )
            await conn.execute(
                insert(collab_message_revisions).values(
                    message_id=message_id,
                    revision=message.revision,
                    request_key=body.request_key,
                    request_hash=digest,
                    body=message.model_dump(mode="json"),
                )
            )
            await self.repository.event_in_transaction(
                conn,
                message.conversation_id,
                "message.edited",
                {"message_id": message_id, "revision": message.revision},
            )
            if self.publication is not None:
                await self.publication.enqueue_in_transaction(conn, message)
            return message

        return await self.store.work_write(operation, lambda: self.store.work_read(existing))
