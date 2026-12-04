"""Groups and direct conversations, with explicit membership and reader revisions."""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, Literal

from pydantic import Field, field_validator, model_validator
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from krim_agent.collaboration.agents import ActorValidator
from krim_agent.collaboration.contracts import Key, ParticipantRef
from krim_agent.collaboration.repository import CollaborationRepository, new_id, participant_key
from krim_agent.contracts import ServiceError, StrictModel
from krim_agent.security import PrincipalContext
from krim_agent.storage.collaboration_models import (
    collab_agents,
    collab_conversations,
    collab_deliveries,
    collab_members,
    collab_topics,
)

if TYPE_CHECKING:
    from krim_agent.storage.sqlite import SQLiteStore

ProjectValidator = Callable[[AsyncConnection, PrincipalContext, str, str], Awaitable[None]]


class ConversationCreate(StrictModel):
    kind: Literal["group", "direct"] = "group"
    title: str = Field(min_length=1, max_length=256)
    participants: tuple[ParticipantRef, ...] = ()
    project_id: Key | None = None

    @field_validator("participants", mode="before")
    @classmethod
    def tuple_participants(cls, value: object) -> object:
        return tuple(value) if isinstance(value, list) else value

    @model_validator(mode="after")
    def meaningful(self) -> ConversationCreate:
        if not self.title.strip() or len({participant_key(p) for p in self.participants}) != len(
            self.participants,
        ):
            raise ValueError("blank title or duplicate participant")
        return self


class ConversationView(StrictModel):
    id: Key
    workspace_id: Key
    owner_id: Key
    project_id: Key | None = None
    kind: Literal["group", "direct"]
    title: str
    revision: int
    membership_revision: int
    visibility_revision: int
    message_seq: int
    event_seq: int
    created_at: float


class MemberView(StrictModel):
    participant: ParticipantRef
    status: Literal["active", "paused", "left"]
    role: Literal["manager", "member"]
    joined_visibility_revision: int


def conversation_view(row: Any) -> ConversationView:
    return ConversationView.model_validate({key: row[key] for key in ConversationView.model_fields})


class ConversationService:
    def __init__(
        self,
        store: SQLiteStore,
        *,
        validate_actor: ActorValidator | None = None,
        validate_project: ProjectValidator | None = None,
    ) -> None:
        self.store = store
        self.repository = CollaborationRepository(store)
        self.validate_actor = validate_actor
        self.validate_project = validate_project

    def _actor(self, actor: PrincipalContext, workspace_id: str, *, write: bool = False) -> None:
        if self.validate_actor is not None:
            self.validate_actor(actor)
        actor.member(workspace_id, write=write)

    async def _authorized(
        self,
        conn: AsyncConnection,
        actor: PrincipalContext,
        workspace_id: str,
        conversation_id: str,
        *,
        manage: bool = False,
    ) -> Any:
        self._actor(actor, workspace_id, write=manage)
        conv = await self.repository.conversation_in_transaction(conn, conversation_id)
        if conv["workspace_id"] != workspace_id:
            raise ServiceError("not_found", 404)
        member = await self.repository.member_in_transaction(
            conn,
            conversation_id,
            ParticipantRef(kind="human", id=actor.principal_id),
        )
        if manage and member["role"] != "manager":
            raise ServiceError("permission_denied", 403)
        return conv

    async def _invite_agent(
        self,
        conn: AsyncConnection,
        actor: PrincipalContext,
        workspace_id: str,
        participant: ParticipantRef,
    ) -> None:
        # Inviting a peer is not a grant to configure/control another owner's agent.
        if participant.kind != "agent":
            return
        row = (
            (
                await conn.execute(
                    select(collab_agents).where(
                        collab_agents.c.id == participant.id,
                    )
                )
            )
            .mappings()
            .first()
        )
        if (
            row is None
            or row["workspace_id"] != workspace_id
            or row["owner_id"] != actor.principal_id
            or row["status"] == "archived"
        ):
            raise ServiceError("permission_denied", 403)

    async def create(
        self,
        actor: PrincipalContext,
        workspace_id: str,
        body: ConversationCreate,
        *,
        conversation_id: str | None = None,
        initiator: ParticipantRef | None = None,
    ) -> ConversationView:
        self._actor(actor, workspace_id, write=True)
        identity = conversation_id or new_id()
        # Host-only initiator preserves verified external/peer identity. HTTP never sets it.
        creator = initiator or ParticipantRef(kind="human", id=actor.principal_id)
        participants = (creator,) + tuple(p for p in body.participants if p != creator)
        if body.kind == "direct" and (
            len(participants) != 2 or sum(p.kind == "agent" for p in participants) != 1
        ):
            raise ServiceError("invalid_input", 422)

        async def existing(conn: AsyncConnection) -> ConversationView | None:
            # Creation and commit confirmation share the host's current project
            # decision; never return a replay before rechecking that authority.
            self._actor(actor, workspace_id, write=True)
            if body.project_id is not None and self.validate_project is not None:
                await self.validate_project(conn, actor, body.project_id, workspace_id)
                self._actor(actor, workspace_id, write=True)
            row = (
                (
                    await conn.execute(
                        select(collab_conversations).where(
                            collab_conversations.c.id == identity,
                        )
                    )
                )
                .mappings()
                .first()
            )
            if row is None:
                return None
            if (
                row["workspace_id"] != workspace_id
                or row["owner_id"] != actor.principal_id
                or row["kind"] != body.kind
                or row["title"] != body.title
                or row["project_id"] != body.project_id
            ):
                raise ServiceError("key_conflict")
            # Creation replay is only valid while its initial member set remains.
            rows = (
                (
                    await conn.execute(
                        select(collab_members).where(
                            collab_members.c.conversation_id == identity,
                        )
                    )
                )
                .mappings()
                .all()
            )
            if {r["participant_key"] for r in rows} != {
                participant_key(p) for p in participants
            } or any(r["status"] != "active" for r in rows):
                raise ServiceError("key_conflict")
            return conversation_view(row)

        async def operation(conn: AsyncConnection) -> ConversationView:
            self._actor(actor, workspace_id, write=True)
            old = await existing(conn)
            if old is not None:
                return old
            for participant in participants:
                await self._invite_agent(conn, actor, workspace_id, participant)
            now = time.time()
            values = dict(
                id=identity,
                workspace_id=workspace_id,
                owner_id=actor.principal_id,
                project_id=body.project_id,
                kind=body.kind,
                title=body.title,
                revision=1,
                membership_revision=1,
                visibility_revision=1,
                message_seq=0,
                event_seq=0,
                created_at=now,
            )
            await conn.execute(insert(collab_conversations).values(**values))
            for participant in participants:
                await conn.execute(
                    insert(collab_members).values(
                        conversation_id=identity,
                        participant_key=participant_key(participant),
                        participant=participant.model_dump(mode="json"),
                        kind=participant.kind,
                        participant_id=participant.id,
                        status="active",
                        role="manager" if participant == creator else "member",
                        joined_visibility_revision=1,
                        created_at=now,
                    )
                )
            event = await self.repository.event_in_transaction(
                conn,
                identity,
                "conversation.created",
                {"kind": body.kind},
            )
            return conversation_view({**values, "event_seq": event.seq})

        return await self.store.work_write(operation, lambda: self.store.work_read(existing))

    async def get(
        self,
        actor: PrincipalContext,
        workspace_id: str,
        conversation_id: str,
    ) -> ConversationView:
        async def read(conn: AsyncConnection) -> ConversationView:
            return conversation_view(
                await self._authorized(conn, actor, workspace_id, conversation_id)
            )

        return await self.store.work_read(read)

    async def list(
        self,
        actor: PrincipalContext,
        workspace_id: str,
        *,
        after_id: str = "",
        limit: int = 100,
    ) -> tuple[ConversationView, ...]:
        self._actor(actor, workspace_id)
        if not 1 <= limit <= 200:
            raise ServiceError("invalid_input", 422)

        async def read(conn: AsyncConnection) -> tuple[ConversationView, ...]:
            self._actor(actor, workspace_id)
            rows = (
                (
                    await conn.execute(
                        select(collab_conversations)
                        .join(collab_members)
                        .where(
                            collab_conversations.c.workspace_id == workspace_id,
                            collab_conversations.c.id > after_id,
                            collab_members.c.participant_key
                            == participant_key(
                                ParticipantRef(kind="human", id=actor.principal_id),
                            ),
                            collab_members.c.status != "left",
                        )
                        .order_by(collab_conversations.c.id)
                        .limit(limit)
                    )
                )
                .mappings()
                .all()
            )
            return tuple(conversation_view(row) for row in rows)

        return await self.store.work_read(read)

    async def members(
        self,
        actor: PrincipalContext,
        workspace_id: str,
        conversation_id: str,
    ) -> tuple[MemberView, ...]:
        async def read(conn: AsyncConnection) -> tuple[MemberView, ...]:
            await self._authorized(conn, actor, workspace_id, conversation_id)
            rows = (
                (
                    await conn.execute(
                        select(collab_members)
                        .where(
                            collab_members.c.conversation_id == conversation_id,
                        )
                        .order_by(collab_members.c.participant_key)
                    )
                )
                .mappings()
                .all()
            )
            return tuple(
                MemberView(
                    participant=ParticipantRef.model_validate(row["participant"]),
                    status=row["status"],
                    role=row["role"],
                    joined_visibility_revision=row["joined_visibility_revision"],
                )
                for row in rows
            )

        return await self.store.work_read(read)

    async def set_member(
        self,
        actor: PrincipalContext,
        workspace_id: str,
        conversation_id: str,
        participant: ParticipantRef,
        *,
        expected_revision: int,
        status: Literal["active", "paused", "left"] = "active",
    ) -> ConversationView:
        if status not in {"active", "paused", "left"}:
            raise ServiceError("invalid_input", 422)

        async def operation(conn: AsyncConnection) -> ConversationView:
            conv = await self._authorized(conn, actor, workspace_id, conversation_id, manage=True)
            if conv["revision"] != expected_revision:
                raise ServiceError("revision_conflict")
            if conv["kind"] == "direct":
                raise ServiceError("invalid_input", 422)
            key = participant_key(participant)
            row = (
                (
                    await conn.execute(
                        select(collab_members).where(
                            collab_members.c.conversation_id == conversation_id,
                            collab_members.c.participant_key == key,
                        )
                    )
                )
                .mappings()
                .first()
            )
            if row is not None and row["status"] == status:
                return conversation_view(conv)
            if row is not None and row["role"] == "manager":
                raise ServiceError("permission_denied", 403)
            if status != "left":
                await self._invite_agent(conn, actor, workspace_id, participant)
            if row is None and status == "left":
                raise ServiceError("not_found", 404)
            # Pausing affects scheduling, not history readers. Joining/leaving rotates readers.
            visibility_changed = row is None or row["status"] == "left" or status == "left"
            visibility = conv["visibility_revision"] + int(visibility_changed)
            if row is None:
                await conn.execute(
                    insert(collab_members).values(
                        conversation_id=conversation_id,
                        participant_key=key,
                        participant=participant.model_dump(mode="json"),
                        kind=participant.kind,
                        participant_id=participant.id,
                        status=status,
                        role="member",
                        joined_visibility_revision=visibility,
                        created_at=time.time(),
                    )
                )
            else:
                values: dict[str, Any] = {"status": status}
                if row["status"] == "left" and status != "left":
                    values["joined_visibility_revision"] = visibility
                await conn.execute(
                    update(collab_members)
                    .where(
                        collab_members.c.conversation_id == conversation_id,
                        collab_members.c.participant_key == key,
                    )
                    .values(**values)
                )
            values = dict(
                revision=conv["revision"] + 1,
                membership_revision=conv["membership_revision"] + 1,
                visibility_revision=visibility,
            )
            await conn.execute(
                update(collab_conversations)
                .where(
                    collab_conversations.c.id == conversation_id,
                )
                .values(**values)
            )
            if visibility_changed:
                deliveries = (
                    (
                        await conn.execute(
                            select(collab_deliveries).where(
                                collab_deliveries.c.conversation_id == conversation_id,
                                collab_deliveries.c.status.not_in(
                                    ("completed", "failed", "cancelled")
                                ),
                            )
                        )
                    )
                    .mappings()
                    .all()
                )
                for delivery in deliveries:
                    await conn.execute(
                        update(collab_deliveries)
                        .where(
                            collab_deliveries.c.id == delivery["id"],
                        )
                        .values(
                            status="cancelled",
                            worker_id=None,
                            expires_at=None,
                            epoch=delivery["epoch"] + 1,
                            code="permission_denied",
                        )
                    )
                    await self.repository.event_in_transaction(
                        conn,
                        conversation_id,
                        "delivery.cancelled",
                        {"delivery_id": delivery["id"]},
                    )
            event = await self.repository.event_in_transaction(
                conn,
                conversation_id,
                "member.changed",
                {
                    "participant": participant.model_dump(mode="json"),
                    "status": status,
                    "membership_revision": values["membership_revision"],
                    "visibility_revision": visibility,
                },
            )
            return conversation_view({**conv, **values, "event_seq": event.seq})

        async def confirm() -> ConversationView | None:
            async def read(conn: AsyncConnection) -> ConversationView | None:
                conv = await self._authorized(
                    conn, actor, workspace_id, conversation_id, manage=True
                )
                row = (
                    (
                        await conn.execute(
                            select(collab_members).where(
                                collab_members.c.conversation_id == conversation_id,
                                collab_members.c.participant_key == participant_key(participant),
                            )
                        )
                    )
                    .mappings()
                    .first()
                )
                if (
                    row is not None
                    and row["status"] == status
                    and (conv["revision"] == expected_revision + 1)
                ):
                    return conversation_view(conv)
                return None

            return await self.store.work_read(read)

        return await self.store.work_write(operation, confirm)

    async def create_topic(
        self,
        actor: PrincipalContext,
        workspace_id: str,
        conversation_id: str,
        title: str,
        *,
        topic_id: str | None = None,
    ) -> str:
        if not title.strip() or len(title) > 256:
            raise ServiceError("invalid_input", 422)
        identity = topic_id or new_id()

        async def existing(conn: AsyncConnection) -> str | None:
            row = (
                (
                    await conn.execute(
                        select(collab_topics).where(
                            collab_topics.c.id == identity,
                        )
                    )
                )
                .mappings()
                .first()
            )
            if row is None:
                return None
            if row["conversation_id"] != conversation_id or row["title"] != title:
                raise ServiceError("key_conflict")
            return identity

        async def operation(conn: AsyncConnection) -> str:
            await self._authorized(conn, actor, workspace_id, conversation_id)
            self._actor(actor, workspace_id, write=True)
            prior = await existing(conn)
            if prior is not None:
                return prior
            await conn.execute(
                insert(collab_topics).values(
                    id=identity,
                    conversation_id=conversation_id,
                    title=title,
                    created_at=time.time(),
                )
            )
            await self.repository.event_in_transaction(
                conn, conversation_id, "topic.created", {"topic_id": identity, "title": title}
            )
            return identity

        return await self.store.work_write(operation, lambda: self.store.work_read(existing))
