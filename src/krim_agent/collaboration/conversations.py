"""Groups and direct conversations, with explicit membership and reader revisions."""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, Literal

from pydantic import Field, field_validator, model_validator
from sqlalchemy import func, insert, or_, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncConnection

from krim_agent.collaboration.agents import ActorValidator
from krim_agent.collaboration.contracts import Key, ParticipantRef
from krim_agent.collaboration.repository import CollaborationRepository, new_id, participant_key
from krim_agent.contracts import ServiceError, StrictModel, fingerprint
from krim_agent.security import PrincipalContext
from krim_agent.storage.account_models import AVATARS_META_ID, account_meta, accounts
from krim_agent.storage.channel_models import (
    channel_endpoint_bindings,
    channel_identities,
    channel_inbox,
    channel_installations,
)
from krim_agent.storage.collaboration_models import (
    collab_agent_versions,
    collab_agents,
    collab_conversations,
    collab_deliveries,
    collab_members,
    collab_messages,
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


class ParticipantProfileView(StrictModel):
    participant: ParticipantRef
    display_name: str
    avatar_url: str | None = Field(default=None, exclude_if=lambda value: value is None)
    platform: Key | None = Field(default=None, exclude_if=lambda value: value is None)


class ConversationSummaryView(StrictModel):
    conversation_id: Key
    member_count: int = Field(ge=0)
    last_message_preview: str | None = Field(default=None, exclude_if=lambda value: value is None)
    last_message_at: float | None = Field(default=None, exclude_if=lambda value: value is None)
    last_sender_kind: Literal["human", "agent", "external"] | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    channel_provider: Key | None = Field(default=None, exclude_if=lambda value: value is None)


def _message_preview(body: Any) -> str | None:
    if not isinstance(body, dict):
        return None
    blocks = body.get("content")
    if not isinstance(blocks, list):
        return None
    parts: list[str] = []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        kind = block.get("kind")
        if kind == "text" and isinstance(block.get("text"), str):
            text = " ".join(block["text"].split())
            if text:
                parts.append(text)
        elif kind == "quote":
            raw_quote = (
                block.get("text")
                if isinstance(block.get("text"), str)
                else block.get("excerpt")
            )
            if isinstance(raw_quote, str):
                excerpt = " ".join(raw_quote.split())
                if excerpt:
                    parts.append(excerpt)
        elif kind in {"artifact", "artifact_ref"}:
            art = block.get("artifact") if isinstance(block.get("artifact"), dict) else None
            name = art.get("name") if art and isinstance(art.get("name"), str) else None
            parts.append(f"[产物: {name}]" if name else "[产物]")
        elif kind == "attachment":
            parts.append("[附件]")
    if not parts:
        return None
    joined = " ".join(parts)
    return joined if len(joined) <= 120 else joined[:119] + "…"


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
        self.on_activity: Callable[[], None] | None = None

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
        share_history: bool | None = None,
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
            # Standalone single-user default shares prior history unless explicitly False.
            effective_share = True if share_history is None else share_history
            joined_vis = 1 if effective_share else visibility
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
                        joined_visibility_revision=joined_vis,
                        created_at=time.time(),
                    )
                )
            else:
                values: dict[str, Any] = {"status": status}
                if row["status"] == "left" and status != "left":
                    values["joined_visibility_revision"] = joined_vis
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

        updated = await self.store.work_write(operation, confirm)
        if status == "active" and self.on_activity is not None:
            self.on_activity()
        return updated

    async def set_project(
        self, actor: PrincipalContext, workspace_id: str, conversation_id: str,
        project_id: str, *, expected_revision: int, request_key: str,
    ) -> ConversationView:
        from krim_agent.storage.collaboration_execution_models import (
            execution_deliveries,
            execution_segments,
            execution_threads,
        )
        from krim_agent.storage.collaboration_resource_models import collaboration_resource_requests
        from krim_agent.storage.models import turns
        from krim_agent.storage.peer_workspace_models import (
            peer_workspace_actions,
            peer_workspace_preparations,
        )
        from krim_agent.storage.session_origins import collab_project_changes
        from krim_agent.storage.subagent_models import (
            subagent_child_runs,
            subagent_tasks,
            subagent_trees,
        )
        from krim_agent.subagents.types import ACTIVE_TASK_STATUS

        if self.store.schema_version < 29:
            raise ServiceError("schema_upgrade_required")
        digest = fingerprint({"project_id": project_id, "expected_revision": expected_revision})

        async def replay(conn: AsyncConnection, conv: Any) -> ConversationView | None:
            saved = (await conn.execute(select(collab_project_changes).where(
                collab_project_changes.c.conversation_id == conversation_id,
                collab_project_changes.c.request_key == request_key,
            ))).mappings().first()
            if saved is None:
                return None
            if saved["principal_id"] != actor.principal_id or saved["request_hash"] != digest:
                raise ServiceError("key_conflict")
            return ConversationView.model_validate(saved["result"])

        async def operation(conn: AsyncConnection) -> ConversationView:
            conv = await self._authorized(conn, actor, workspace_id, conversation_id, manage=True)
            if self.validate_project is None:
                raise ServiceError("permission_denied", 403)
            await self.validate_project(conn, actor, project_id, workspace_id)
            previous = await replay(conn, conv)
            if previous is not None:
                return previous
            if conv["kind"] not in {"group", "direct"}:
                raise ServiceError("invalid_input", 422)
            if conv["revision"] != expected_revision:
                raise ServiceError("revision_conflict", 409)
            linked_segments = select(execution_segments.c.id).join(
                execution_threads, execution_threads.c.id == execution_segments.c.thread_id,
            ).where(execution_threads.c.conversation_id == conversation_id)
            linked_sessions = select(execution_segments.c.session_id).where(
                execution_segments.c.id.in_(linked_segments),
            )
            linked_runs = select(turns.c.run_id).where(
                turns.c.session_id.in_(linked_sessions),
            ).union(select(subagent_child_runs.c.run_id).where(
                subagent_child_runs.c.owner_session_id.in_(linked_sessions),
            ))
            checks = [
                select(collaboration_resource_requests.c.id).where(
                    collaboration_resource_requests.c.owner_run_id.in_(linked_runs),
                    collaboration_resource_requests.c.status.not_in(("released", "cancelled")),
                ),
                select(collab_deliveries.c.id).where(
                    collab_deliveries.c.conversation_id == conversation_id,
                    collab_deliveries.c.status.not_in(("completed", "failed", "cancelled")),
                ),
                select(execution_deliveries.c.delivery_id).where(
                    execution_deliveries.c.segment_id.in_(linked_segments),
                    execution_deliveries.c.status == "active",
                ),
                select(execution_threads.c.id).where(
                    execution_threads.c.conversation_id == conversation_id,
                    execution_threads.c.preparing_until > time.time(),
                ),
                select(turns.c.id).where(
                    turns.c.session_id.in_(select(execution_segments.c.session_id).where(
                        execution_segments.c.id.in_(linked_segments),
                    )), turns.c.status.in_(("queued", "running")),
                ),
                select(peer_workspace_preparations.c.id).where(
                    peer_workspace_preparations.c.segment_id.in_(linked_segments),
                    or_(peer_workspace_preparations.c.state.in_(("pending", "unknown")),
                        peer_workspace_preparations.c.active_action_id.is_not(None)),
                ),
                select(subagent_tasks.c.id).join(
                    subagent_trees, subagent_trees.c.id == subagent_tasks.c.tree_id,
                ).where(
                    subagent_trees.c.session_id.in_(select(execution_segments.c.session_id).where(
                        execution_segments.c.id.in_(linked_segments),
                    )), subagent_tasks.c.status.in_(ACTIVE_TASK_STATUS),
                ),
                select(peer_workspace_actions.c.id).where(
                    peer_workspace_actions.c.preparation_id.in_(
                        select(peer_workspace_preparations.c.id).where(
                            peer_workspace_preparations.c.segment_id.in_(linked_segments),
                        ),
                    ), peer_workspace_actions.c.state.in_(("accepted", "unknown")),
                ),
            ]
            if conv["project_id"] != project_id:
                for check in checks:
                    if await conn.scalar(check.exists().select()):
                        raise ServiceError("workspace_busy", 409)
                await conn.execute(update(collab_conversations).where(
                    collab_conversations.c.id == conversation_id,
                ).values(project_id=project_id, revision=conv["revision"] + 1))
                await self.repository.event_in_transaction(
                    conn, conversation_id, "project.changed", {"project_id": project_id},
                )
            result = conversation_view(await self.repository.conversation_in_transaction(
                conn, conversation_id,
            ))
            await conn.execute(insert(collab_project_changes).values(
                conversation_id=conversation_id, request_key=request_key,
                principal_id=actor.principal_id, request_hash=digest,
                project_id=project_id, result=result.model_dump(mode="json"),
                created_at=time.time(),
            ))
            return result

        async def confirm() -> ConversationView | None:
            async def read(conn: AsyncConnection) -> ConversationView | None:
                conv = await self._authorized(
                    conn, actor, workspace_id, conversation_id, manage=True,
                )
                return await replay(conn, conv)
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

    async def list_topics(
        self,
        actor: PrincipalContext,
        workspace_id: str,
        conversation_id: str,
        *,
        limit: int = 100,
    ) -> tuple[dict[str, Any], ...]:
        if not 1 <= limit <= 200:
            raise ServiceError("invalid_input", 422)

        async def read(conn: AsyncConnection) -> tuple[dict[str, Any], ...]:
            await self._authorized(conn, actor, workspace_id, conversation_id)
            rows = (
                (
                    await conn.execute(
                        select(collab_topics)
                        .where(collab_topics.c.conversation_id == conversation_id)
                        .order_by(collab_topics.c.created_at, collab_topics.c.id)
                        .limit(limit)
                    )
                )
                .mappings()
                .all()
            )
            return tuple(
                {
                    "id": row["id"],
                    "conversation_id": row["conversation_id"],
                    "title": row["title"],
                    "created_at": row["created_at"],
                }
                for row in rows
            )

        return await self.store.work_read(read)

    async def rename(
        self,
        actor: PrincipalContext,
        workspace_id: str,
        conversation_id: str,
        title: str,
        *,
        expected_revision: int,
    ) -> ConversationView:
        cleaned = title.strip()
        if not cleaned or len(title) > 256:
            raise ServiceError("invalid_input", 422)

        async def operation(conn: AsyncConnection) -> ConversationView:
            conv = await self._authorized(
                conn, actor, workspace_id, conversation_id, manage=True
            )
            if conv["revision"] != expected_revision:
                raise ServiceError("revision_conflict")
            if conv["title"] == title:
                return conversation_view(conv)
            next_revision = conv["revision"] + 1
            await conn.execute(
                update(collab_conversations)
                .where(collab_conversations.c.id == conversation_id)
                .values(title=title, revision=next_revision)
            )
            event = await self.repository.event_in_transaction(
                conn,
                conversation_id,
                "conversation.updated",
                {"title": title, "revision": next_revision},
            )
            return conversation_view({
                **conv,
                "title": title,
                "revision": next_revision,
                "event_seq": event.seq,
            })

        async def confirm() -> ConversationView | None:
            async def read(conn: AsyncConnection) -> ConversationView | None:
                conv = await self._authorized(
                    conn, actor, workspace_id, conversation_id, manage=True
                )
                if conv["title"] == title and conv["revision"] in {
                    expected_revision, expected_revision + 1,
                }:
                    return conversation_view(conv)
                return None

            return await self.store.work_read(read)

        return await self.store.work_write(operation, confirm)

    async def profiles(
        self,
        actor: PrincipalContext,
        workspace_id: str,
        conversation_id: str,
    ) -> tuple[ParticipantProfileView, ...]:
        """Resolve display names, avatars, and external platforms for conversation participants."""

        async def read(conn: AsyncConnection) -> tuple[ParticipantProfileView, ...]:
            await self._authorized(conn, actor, workspace_id, conversation_id)
            seen: dict[str, ParticipantRef] = {}
            member_rows = (
                (
                    await conn.execute(
                        select(collab_members.c.participant).where(
                            collab_members.c.conversation_id == conversation_id,
                        )
                    )
                )
                .scalars()
                .all()
            )
            for raw in member_rows:
                ref = ParticipantRef.model_validate(raw)
                seen.setdefault(participant_key(ref), ref)
            msg_rows = (
                (
                    await conn.execute(
                        select(collab_messages.c.id, collab_messages.c.body)
                        .where(collab_messages.c.conversation_id == conversation_id)
                        .order_by(collab_messages.c.seq.desc())
                        .limit(500)
                    )
                )
                .mappings()
                .all()
            )
            message_ids: set[str] = set()
            for row in msg_rows:
                message_ids.add(row["id"])
                body = row["body"]
                if isinstance(body, dict) and isinstance(body.get("sender"), dict):
                    try:
                        ref = ParticipantRef.model_validate(body["sender"])
                    except ValueError:
                        continue
                    seen.setdefault(participant_key(ref), ref)

            human_ids = {p.id for p in seen.values() if p.kind == "human"}
            agent_ids = {p.id for p in seen.values() if p.kind == "agent"}
            external_refs = [p for p in seen.values() if p.kind == "external"]
            install_ids = {p.installation_id for p in external_refs if p.installation_id}

            # External channel identity bindings (external_user -> bound Krim principal)
            bound_principals: dict[tuple[str, str], str] = {}
            if install_ids:
                ext_ids = {p.id for p in external_refs}
                ident_rows = (
                    (
                        await conn.execute(
                            select(
                                channel_identities.c.installation_id,
                                channel_identities.c.external_user_id,
                                channel_identities.c.principal_id,
                            ).where(
                                channel_identities.c.installation_id.in_(install_ids),
                                channel_identities.c.external_user_id.in_(ext_ids),
                                channel_identities.c.active == 1,
                            )
                        )
                    )
                    .mappings()
                    .all()
                )
                for row in ident_rows:
                    bound_principals[(row["installation_id"], row["external_user_id"])] = row[
                        "principal_id"
                    ]
                    human_ids.add(row["principal_id"])

            # Human display names & avatars
            account_names: dict[str, str] = {}
            account_avatars: dict[str, str] = {}
            if human_ids:
                acct_rows = (
                    (
                        await conn.execute(
                            select(accounts.c.principal_id, accounts.c.display_name).where(
                                accounts.c.principal_id.in_(human_ids)
                            )
                        )
                    )
                    .mappings()
                    .all()
                )
                for row in acct_rows:
                    account_names[row["principal_id"]] = row["display_name"]
                raw_avatars = await conn.scalar(
                    select(account_meta.c.body).where(account_meta.c.id == AVATARS_META_ID)
                )
                if isinstance(raw_avatars, dict):
                    for key, val in raw_avatars.items():
                        if isinstance(key, str) and isinstance(val, str) and val:
                            account_avatars[key] = val

            # Agent names & avatars (public display fields only; never role_prompt)
            agent_profiles: dict[str, tuple[str, str | None]] = {}
            if agent_ids:
                agent_rows = (
                    (
                        await conn.execute(
                            select(collab_agents.c.id, collab_agent_versions.c.body)
                            .join(
                                collab_agent_versions,
                                (collab_agent_versions.c.agent_id == collab_agents.c.id)
                                & (
                                    collab_agent_versions.c.version
                                    == collab_agents.c.current_version
                                ),
                            )
                            .where(
                                collab_agents.c.id.in_(agent_ids),
                                collab_agents.c.workspace_id == workspace_id,
                            )
                        )
                    )
                    .mappings()
                    .all()
                )
                for row in agent_rows:
                    body = row["body"]
                    if isinstance(body, dict):
                        name = str(body.get("name") or row["id"])
                        avatar = (
                            body["avatar_url"]
                            if isinstance(body.get("avatar_url"), str) and body["avatar_url"]
                            else None
                        )
                        agent_profiles[row["id"]] = (name, avatar)

            # External platforms & latest passerby display_name / original avatar_url from inbox
            install_providers: dict[str, str] = {}
            ext_profiles: dict[tuple[str, str], tuple[str | None, str | None]] = {}
            if install_ids:
                inst_rows = (
                    (
                        await conn.execute(
                            select(
                                channel_installations.c.id, channel_installations.c.provider
                            ).where(channel_installations.c.id.in_(install_ids))
                        )
                    )
                    .mappings()
                    .all()
                )
                for row in inst_rows:
                    install_providers[row["id"]] = row["provider"]

                inbox_rows = (
                    (
                        await conn.execute(
                            select(
                                channel_inbox.c.installation_id,
                                channel_inbox.c.accepted_message_id,
                                channel_inbox.c.event,
                            )
                            .where(channel_inbox.c.installation_id.in_(install_ids))
                            .order_by(channel_inbox.c.created_at.desc())
                            .limit(500)
                        )
                    )
                    .mappings()
                    .all()
                )
                target_ext_keys = {(p.installation_id or "", p.id) for p in external_refs}
                # Prefer events linked to messages in this conversation, then latest overall.
                for only_this_conv in (True, False):
                    for row in inbox_rows:
                        if only_this_conv and row["accepted_message_id"] not in message_ids:
                            continue
                        ev = row["event"]
                        if not isinstance(ev, dict):
                            continue
                        author_id = ev.get("author_id")
                        if not isinstance(author_id, str):
                            continue
                        pair = (row["installation_id"], author_id)
                        if pair not in target_ext_keys:
                            continue
                        prev_name, prev_avatar = ext_profiles.get(pair, (None, None))
                        ev_name = (
                            ev["author_display_name"]
                            if isinstance(ev.get("author_display_name"), str)
                            and ev["author_display_name"]
                            else None
                        )
                        ev_avatar = (
                            ev["author_avatar_url"]
                            if isinstance(ev.get("author_avatar_url"), str)
                            and ev["author_avatar_url"]
                            else None
                        )
                        next_name = prev_name or ev_name
                        next_avatar = prev_avatar or ev_avatar
                        if next_name is not None or next_avatar is not None:
                            ext_profiles[pair] = (next_name, next_avatar)

            result: list[ParticipantProfileView] = []
            for key in sorted(seen):
                ref = seen[key]
                if ref.kind == "human":
                    result.append(
                        ParticipantProfileView(
                            participant=ref,
                            display_name=account_names.get(ref.id, ref.id),
                            avatar_url=account_avatars.get(ref.id),
                        )
                    )
                elif ref.kind == "agent":
                    name, avatar = agent_profiles.get(ref.id, (ref.id, None))
                    result.append(
                        ParticipantProfileView(
                            participant=ref,
                            display_name=name,
                            avatar_url=avatar,
                        )
                    )
                else:
                    inst_id = ref.installation_id or ""
                    pair = (inst_id, ref.id)
                    ext_name, ext_avatar = ext_profiles.get(pair, (None, None))
                    bound = bound_principals.get(pair)
                    display_name = (
                        ext_name
                        or (account_names.get(bound) if bound else None)
                        or ref.id
                    )
                    avatar_url = ext_avatar or (account_avatars.get(bound) if bound else None)
                    result.append(
                        ParticipantProfileView(
                            participant=ref,
                            display_name=display_name,
                            avatar_url=avatar_url,
                            platform=install_providers.get(inst_id),
                        )
                    )
            return tuple(result)

        return await self.store.work_read(read)

    async def summaries(
        self,
        actor: PrincipalContext,
        workspace_id: str,
        *,
        after_id: str = "",
        limit: int = 100,
    ) -> tuple[ConversationSummaryView, ...]:
        """Lightweight sidebar summary for every visible conversation in a workspace."""
        self._actor(actor, workspace_id)
        if not 1 <= limit <= 200:
            raise ServiceError("invalid_input", 422)

        async def read(conn: AsyncConnection) -> tuple[ConversationSummaryView, ...]:
            self._actor(actor, workspace_id)
            conv_rows = (
                (
                    await conn.execute(
                        select(
                            collab_conversations.c.id,
                            collab_conversations.c.message_seq,
                            collab_conversations.c.created_at,
                        )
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
            if not conv_rows:
                return ()
            conv_ids = [row["id"] for row in conv_rows]

            member_counts: dict[str, int] = dict(
                (
                    await conn.execute(
                        select(
                            collab_members.c.conversation_id,
                            func.count(collab_members.c.participant_key),
                        )
                        .where(
                            collab_members.c.conversation_id.in_(conv_ids),
                            collab_members.c.status != "left",
                        )
                        .group_by(collab_members.c.conversation_id)
                    )
                ).all()
            )

            latest_pairs = [
                (row["id"], row["message_seq"]) for row in conv_rows if row["message_seq"] > 0
            ]
            latest_msgs: dict[str, Any] = {}
            if latest_pairs:
                msg_rows = (
                    (
                        await conn.execute(
                            select(
                                collab_messages.c.conversation_id,
                                collab_messages.c.body,
                                collab_messages.c.created_at,
                            ).where(
                                tuple_(
                                    collab_messages.c.conversation_id,
                                    collab_messages.c.seq,
                                ).in_(latest_pairs)
                            )
                        )
                    )
                    .mappings()
                    .all()
                )
                for row in msg_rows:
                    latest_msgs[row["conversation_id"]] = row

            providers: dict[str, str] = {}
            bind_rows = (
                (
                    await conn.execute(
                        select(
                            channel_endpoint_bindings.c.conversation_id,
                            channel_installations.c.provider,
                        )
                        .join(
                            channel_installations,
                            channel_installations.c.id
                            == channel_endpoint_bindings.c.installation_id,
                        )
                        .where(
                            channel_endpoint_bindings.c.conversation_id.in_(conv_ids),
                            channel_endpoint_bindings.c.active == 1,
                            channel_installations.c.active == 1,
                        )
                        .order_by(
                            channel_endpoint_bindings.c.created_at,
                            channel_endpoint_bindings.c.id,
                        )
                    )
                )
                .mappings()
                .all()
            )
            for row in bind_rows:
                providers.setdefault(row["conversation_id"], row["provider"])

            items: list[ConversationSummaryView] = []
            for row in conv_rows:
                cid = row["id"]
                msg = latest_msgs.get(cid)
                sender_kind: Literal["human", "agent", "external"] | None = None
                if msg is not None and isinstance(msg["body"], dict):
                    raw_sender = msg["body"].get("sender")
                    if isinstance(raw_sender, dict) and raw_sender.get("kind") in {
                        "human",
                        "agent",
                        "external",
                    }:
                        sender_kind = raw_sender["kind"]
                items.append(
                    ConversationSummaryView(
                        conversation_id=cid,
                        member_count=int(member_counts.get(cid, 0)),
                        last_message_preview=(
                            _message_preview(msg["body"]) if msg is not None else None
                        ),
                        last_message_at=(
                            float(msg["created_at"])
                            if msg is not None
                            else float(row["created_at"])
                        ),
                        last_sender_kind=sender_kind,
                        channel_provider=providers.get(cid),
                    )
                )
            return tuple(items)

        return await self.store.work_read(read)
