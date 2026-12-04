"""Transactional persistence and durable ACL queries shared by S1 and C0.

These checks supplement account/project authorization; they never authenticate a
PrincipalContext or grant. Host authorizers must validate those before calling.
No method taking a connection acquires the store lock or commits independently.
"""

from __future__ import annotations

import time
import uuid
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from krim_agent.collaboration.contracts import (
    AgentRef,
    ConversationEvent,
    GrantContext,
    OutputAudience,
    ParticipantRef,
)
from krim_agent.contracts import ServiceError, fingerprint
from krim_agent.storage.collaboration_models import (
    collab_agent_versions,
    collab_agents,
    collab_conversations,
    collab_deliveries,
    collab_events,
    collab_grants,
    collab_members,
)

if TYPE_CHECKING:
    from krim_agent.storage.sqlite import SQLiteStore


def new_id() -> str:
    return uuid.uuid4().hex


def participant_key(participant: ParticipantRef) -> str:
    return fingerprint(participant.model_dump(mode="json"))


def grant_body(grant: GrantContext) -> dict[str, Any]:
    # Execution lineage is not an authority change.
    body = grant.model_dump(mode="json", exclude={"parent_run_id"})
    if body["tools"] is not None:
        body["tools"] = sorted(body["tools"])
    body["output_audience"]["endpoint_binding_ids"] = sorted(
        body["output_audience"]["endpoint_binding_ids"],
    )
    return body


class CollaborationRepository:
    def __init__(self, store: SQLiteStore) -> None:
        self.store = store

    async def conversation_in_transaction(
        self,
        connection: AsyncConnection,
        conversation_id: str,
    ) -> Any:
        row = (
            (
                await connection.execute(
                    select(collab_conversations).where(
                        collab_conversations.c.id == conversation_id,
                    )
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            raise ServiceError("not_found", 404)
        return row

    async def member_in_transaction(
        self,
        connection: AsyncConnection,
        conversation_id: str,
        participant: ParticipantRef,
    ) -> Any:
        row = (
            (
                await connection.execute(
                    select(collab_members).where(
                        collab_members.c.conversation_id == conversation_id,
                        collab_members.c.participant_key == participant_key(participant),
                    )
                )
            )
            .mappings()
            .first()
        )
        if row is None or row["status"] == "left":
            raise ServiceError("permission_denied", 403)
        return row

    async def _checked_grant_row(
        self, connection: AsyncConnection, grant: GrantContext,
    ) -> Any:
        conversation = collab_conversations
        member = collab_members
        row = (await connection.execute(select(
            collab_grants.c.revoked, collab_grants.c.revision, collab_grants.c.context,
            collab_grants.c.allowed_agent_ids,
            conversation.c.id.label("conversation_id"), conversation.c.workspace_id,
            conversation.c.owner_id, conversation.c.project_id, conversation.c.visibility_revision,
            member.c.status.label("requester_status"),
        ).select_from(collab_grants.outerjoin(
            conversation, conversation.c.id == grant.output_audience.conversation_id,
        ).outerjoin(member, (member.c.conversation_id == conversation.c.id)
                    & (member.c.participant_key == participant_key(grant.requester))))
            .where(collab_grants.c.id == grant.grant_id))).mappings().first()
        if (row is None or row["revoked"] or row["revision"] != grant.revision
                or row["context"] != grant_body(grant)):
            raise ServiceError("permission_denied", 403)
        if row["conversation_id"] is None:
            raise ServiceError("not_found", 404)
        if (row["workspace_id"] != grant.workspace_id or row["owner_id"] != grant.owner_id
                or row["project_id"] != grant.project_id
                or row["visibility_revision"] != grant.output_audience.visibility_revision
                or row["requester_status"] in {None, "left"}):
            raise ServiceError("permission_denied", 403)
        return row

    async def check_grant_in_transaction(
        self, connection: AsyncConnection, grant: GrantContext,
    ) -> None:
        await self._checked_grant_row(connection, grant)

    async def check_target_in_transaction(
        self,
        connection: AsyncConnection,
        grant: GrantContext,
        agent: AgentRef,
        *,
        operation: str = "wake",
    ) -> None:
        if operation not in {"wake", "message"}:
            raise ServiceError("invalid_input", 422)
        source = await self._checked_grant_row(connection, grant)
        policy = source["allowed_agent_ids"]
        if policy is not None and agent.agent_id not in policy:
            raise ServiceError("permission_denied", 403)
        member, versions = collab_members, collab_agent_versions
        row = (await connection.execute(select(
            collab_agents.c.status, collab_agents.c.workspace_id,
            member.c.status.label("member_status"), versions.c.version,
        ).select_from(collab_agents.join(versions, versions.c.agent_id == collab_agents.c.id)
            .join(member, member.c.participant_key == participant_key(
                ParticipantRef(kind="agent", id=agent.agent_id),
            )))
            .where(collab_agents.c.id == agent.agent_id, versions.c.version == agent.version,
                   member.c.conversation_id == source["conversation_id"]))).mappings().first()
        if (row is None or row["member_status"] == "left" or row["status"] == "archived"
                or row["workspace_id"] != grant.workspace_id):
            raise ServiceError("permission_denied", 403)

    async def check_publication_in_transaction(
        self,
        connection: AsyncConnection,
        grant: GrantContext,
        audience: OutputAudience,
    ) -> None:
        await self.check_grant_in_transaction(connection, grant)
        if audience != grant.output_audience:
            raise ServiceError("permission_denied", 403)

    async def validate_grant(
        self,
        connection: AsyncConnection,
        grant: GrantContext,
    ) -> None:
        """DomainAuthority adapter; borrow the host's existing transaction."""
        await self.check_grant_in_transaction(connection, grant)

    async def validate_target(
        self,
        connection: AsyncConnection,
        grant: GrantContext,
        agent: AgentRef,
        *,
        operation: Literal["wake", "message"],
    ) -> None:
        await self.check_target_in_transaction(connection, grant, agent, operation=operation)

    async def validate_publication(
        self,
        connection: AsyncConnection,
        grant: GrantContext,
        audience: OutputAudience,
    ) -> None:
        await self.check_publication_in_transaction(connection, grant, audience)

    async def put_grant_in_transaction(
        self,
        connection: AsyncConnection,
        grant: GrantContext,
        *,
        allowed_agent_ids: tuple[str, ...] | None = None,
    ) -> None:
        """Host-only issuance after account/project/endpoint authorization.

        Never expose as an HTTP body or model tool. Reissuing requires a higher
        revision; exact replay is harmless. Scope changes cancel older deliveries.
        """
        conv = await self.conversation_in_transaction(
            connection,
            grant.output_audience.conversation_id,
        )
        if (
            conv["workspace_id"] != grant.workspace_id
            or conv["owner_id"] != grant.owner_id
            or conv["project_id"] != grant.project_id
            or conv["visibility_revision"] != grant.output_audience.visibility_revision
        ):
            raise ServiceError("permission_denied", 403)
        await self.member_in_transaction(connection, conv["id"], grant.requester)
        if allowed_agent_ids is not None and len(set(allowed_agent_ids)) != len(allowed_agent_ids):
            raise ServiceError("invalid_input", 422)
        allowed = sorted(allowed_agent_ids) if allowed_agent_ids is not None else None
        old = (
            (
                await connection.execute(
                    select(collab_grants).where(
                        collab_grants.c.id == grant.grant_id,
                    )
                )
            )
            .mappings()
            .first()
        )
        values = dict(
            conversation_id=conv["id"],
            revision=grant.revision,
            context=grant_body(grant),
            allowed_agent_ids=allowed,
            revoked=False,
            updated_at=time.time(),
        )
        if old is not None:
            if old["revision"] == grant.revision:
                if (
                    old["context"] != values["context"]
                    or old["revoked"]
                    or old["allowed_agent_ids"] != allowed
                ):
                    raise ServiceError("key_conflict")
                return
            if old["revision"] > grant.revision or old["conversation_id"] != conv["id"]:
                raise ServiceError("revision_conflict")
            await connection.execute(
                update(collab_grants)
                .where(
                    collab_grants.c.id == grant.grant_id,
                )
                .values(**values)
            )
            await self._cancel_grant_deliveries(connection, grant.grant_id)
        else:
            await connection.execute(insert(collab_grants).values(id=grant.grant_id, **values))

    async def revoke_grant_in_transaction(
        self,
        connection: AsyncConnection,
        grant_id: str,
        *,
        expected_revision: int,
    ) -> None:
        row = (
            (
                await connection.execute(
                    select(collab_grants).where(
                        collab_grants.c.id == grant_id,
                    )
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            raise ServiceError("not_found", 404)
        if row["revision"] != expected_revision:
            raise ServiceError("revision_conflict")
        await connection.execute(
            update(collab_grants)
            .where(
                collab_grants.c.id == grant_id,
            )
            .values(revoked=True, updated_at=time.time())
        )
        await self._cancel_grant_deliveries(connection, grant_id)

    async def _cancel_grant_deliveries(
        self,
        connection: AsyncConnection,
        grant_id: str,
    ) -> None:
        rows = (
            (
                await connection.execute(
                    select(collab_deliveries).where(
                        collab_deliveries.c.status.not_in(("completed", "failed", "cancelled")),
                    )
                )
            )
            .mappings()
            .all()
        )
        for row in rows:
            if row["intent"]["grant"]["grant_id"] == grant_id:
                await connection.execute(
                    update(collab_deliveries)
                    .where(
                        collab_deliveries.c.id == row["id"],
                    )
                    .values(
                        status="cancelled",
                        epoch=row["epoch"] + 1,
                        worker_id=None,
                        expires_at=None,
                        code="permission_denied",
                    )
                )
                await self.event_in_transaction(
                    connection,
                    row["conversation_id"],
                    "delivery.cancelled",
                    {"delivery_id": row["id"]},
                )

    async def rotate_visibility_in_transaction(
        self,
        connection: AsyncConnection,
        conversation_id: str,
        *,
        expected_visibility_revision: int,
    ) -> int:
        """Host-only reader/endpoint change hook; caller owns external ACL validation."""
        conv = await self.conversation_in_transaction(connection, conversation_id)
        if conv["visibility_revision"] != expected_visibility_revision:
            raise ServiceError("revision_conflict")
        revision = expected_visibility_revision + 1
        await connection.execute(
            update(collab_conversations)
            .where(
                collab_conversations.c.id == conversation_id,
            )
            .values(visibility_revision=revision, revision=conv["revision"] + 1)
        )
        grant_ids = (
            (
                await connection.execute(
                    select(collab_grants.c.id).where(
                        collab_grants.c.conversation_id == conversation_id,
                    )
                )
            )
            .scalars()
            .all()
        )
        for grant_id in grant_ids:
            await self._cancel_grant_deliveries(connection, grant_id)
        await self.event_in_transaction(
            connection,
            conversation_id,
            "conversation.visibility_changed",
            {"visibility_revision": revision},
        )
        return revision

    async def event_in_transaction(
        self,
        connection: AsyncConnection,
        conversation_id: str,
        kind: str,
        data: Any,
    ) -> ConversationEvent:
        conv = await self.conversation_in_transaction(connection, conversation_id)
        seq = conv["event_seq"] + 1
        await connection.execute(
            update(collab_conversations)
            .where(
                collab_conversations.c.id == conversation_id,
            )
            .values(event_seq=seq)
        )
        event = ConversationEvent(
            id=new_id(),
            conversation_id=conversation_id,
            seq=seq,
            kind=kind,
            data=data,
            created_at=time.time(),
        )
        await connection.execute(
            insert(collab_events).values(
                id=event.id,
                conversation_id=conversation_id,
                seq=seq,
                body=event.model_dump(mode="json"),
                visibility_revision=conv["visibility_revision"],
            )
        )
        return event
