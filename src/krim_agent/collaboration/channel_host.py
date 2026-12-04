"""ChannelHost bound to real conversation membership and account/project grants.

The first implementation requires a verified account binding and explicit
conversation membership. Unbound external speakers never borrow the installer's
tools. The host keeps one external endpoint per conversation by default; bridge
publication requires a future explicit policy, not another matching room name.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from krim_agent.channels.contracts import (
    EndpointBinding,
    EndpointCreate,
    ExternalIdentity,
    InstallationRecord,
)
from krim_agent.collaboration.channel_contracts import VerifiedChannelEvent
from krim_agent.collaboration.contracts import (
    GrantContext,
    MessageRecord,
    OutputAudience,
    ParticipantRef,
    PrincipalRef,
)
from krim_agent.contracts import ServiceError, fingerprint
from krim_agent.project_access.policy import resolve_project_access
from krim_agent.security import PrincipalContext
from krim_agent.storage.channel_models import (
    channel_endpoint_bindings,
    channel_identities,
    channel_installations,
)
from krim_agent.storage.collaboration_models import collab_grants, collab_topics

if TYPE_CHECKING:
    from krim_agent.collaboration.application import CollaborationApplication


class CollaborationChannelHost:
    def __init__(self, collaboration: CollaborationApplication) -> None:
        self.collaboration = collaboration
        self.repository = collaboration.repository

    async def principal(
        self, actor: PrincipalContext, *, connection: AsyncConnection,
    ) -> None:
        self.collaboration.validate_actor(actor)

    async def identity_generation(
        self, principal_id: str, *, connection: AsyncConnection,
    ) -> int:
        return self.collaboration.resolve_principal(principal_id).generation

    async def _project(
        self, connection: AsyncConnection, actor: PrincipalContext, conversation: Any,
    ) -> None:
        actor.member(conversation["workspace_id"])
        if conversation["project_id"] is not None:
            access = await resolve_project_access(connection, actor, conversation["project_id"])
            access.require()
            if access.workspace_id != conversation["workspace_id"]:
                raise ServiceError("permission_denied", 403)

    async def manage_endpoint(
        self,
        actor: PrincipalContext,
        installation: InstallationRecord,
        binding: EndpointCreate,
        *,
        connection: AsyncConnection,
        replay: bool = False,
    ) -> None:
        await self.principal(actor, connection=connection)
        conv = await self.repository.conversation_in_transaction(
            connection, binding.conversation_id,
        )
        member = await self.repository.member_in_transaction(
            connection, conv["id"], ParticipantRef(kind="human", id=actor.principal_id),
        )
        if (member["role"] != "manager" or conv["workspace_id"] != installation.workspace_id
                or installation.owner_id != actor.principal_id
                or binding.endpoint.kind != conv["kind"]):
            raise ServiceError("permission_denied", 403)
        actor.member(conv["workspace_id"], write=True)
        await self._project(connection, actor, conv)
        if binding.outbound and not binding.confirm_external_publication:
            raise ServiceError("permission_denied", 403)
        if binding.topic_id is not None and await connection.scalar(
            select(collab_topics.c.id).where(
                collab_topics.c.id == binding.topic_id,
                collab_topics.c.conversation_id == conv["id"],
            )
        ) is None:
            raise ServiceError("not_found", 404)
        others = (await connection.execute(select(channel_endpoint_bindings.c.id).where(
            channel_endpoint_bindings.c.conversation_id == conv["id"],
            channel_endpoint_bindings.c.active == 1,
            channel_endpoint_bindings.c.id != binding.id,
        ))).all()
        if others:
            raise ServiceError("permission_denied", 403)
        if replay:
            if conv["visibility_revision"] != binding.visibility_revision:
                raise ServiceError("revision_conflict")
        else:
            if binding.visibility_revision != conv["visibility_revision"] + 1:
                raise ServiceError("revision_conflict")
            await self.repository.rotate_visibility_in_transaction(
                connection, conv["id"],
                expected_visibility_revision=conv["visibility_revision"],
            )
        self.collaboration.validate_actor(actor)

    async def unmanage_endpoint(
        self,
        actor: PrincipalContext,
        installation: InstallationRecord,
        binding: EndpointBinding,
        *,
        connection: AsyncConnection,
    ) -> None:
        await self.principal(actor, connection=connection)
        conv = await self.repository.conversation_in_transaction(
            connection, binding.conversation_id,
        )
        member = await self.repository.member_in_transaction(
            connection, conv["id"], ParticipantRef(kind="human", id=actor.principal_id),
        )
        if (member["role"] != "manager" or conv["workspace_id"] != installation.workspace_id
                or installation.owner_id != actor.principal_id
                or binding.endpoint.installation_id != installation.installation.id):
            raise ServiceError("permission_denied", 403)
        actor.member(conv["workspace_id"], write=True)
        await self._project(connection, actor, conv)
        revision = await self.repository.rotate_visibility_in_transaction(
            connection, conv["id"],
            expected_visibility_revision=conv["visibility_revision"],
        )
        channels = self.collaboration.application.channels
        if channels is None:
            raise ServiceError("provider_not_configured", 503)
        # Fence old workers before S4 marks the endpoint inactive. All changes,
        # including the visibility rotation, use the unbind transaction.
        await channels.installations.refresh_visibility_in_transaction(
            connection, binding.id, expected_binding_revision=binding.revision,
            expected_visibility_revision=binding.visibility_revision,
            new_visibility_revision=revision,
        )
        self.collaboration.validate_actor(actor)

    async def check_grant(
        self, connection: AsyncConnection, grant: GrantContext,
    ) -> None:
        """Recheck endpoint and verified speaker facts without reacquiring Store."""
        audience = grant.output_audience
        for identifier in audience.endpoint_binding_ids:
            row = (await connection.execute(select(
                channel_endpoint_bindings,
                channel_installations.c.workspace_id,
                channel_installations.c.active.label("installation_active"),
            ).join(channel_installations, channel_installations.c.id
                   == channel_endpoint_bindings.c.installation_id).where(
                channel_endpoint_bindings.c.id == identifier,
            ))).mappings().first()
            if (row is None or not row["active"] or not row["installation_active"]
                    or not row["outbound"] or row["workspace_id"] != grant.workspace_id
                    or row["conversation_id"] != audience.conversation_id
                    or row["visibility_revision"] != audience.visibility_revision):
                raise ServiceError("permission_denied", 403)
        sender = grant.requester
        if sender.kind != "external":
            return
        if self.collaboration.application.channels is None:
            raise ServiceError("permission_denied", 403)
        identity = (await connection.execute(select(channel_identities).where(
            channel_identities.c.installation_id == sender.installation_id,
            channel_identities.c.external_user_id == sender.id,
        ))).mappings().first()
        installation = (await connection.execute(select(channel_installations).where(
            channel_installations.c.id == sender.installation_id,
        ))).mappings().first()
        if (identity is None or not identity["active"]
                or identity["principal_id"] != grant.principal.principal_id
                or installation is None or not installation["active"]
                or installation["workspace_id"] != grant.workspace_id):
            raise ServiceError("permission_denied", 403)
        bindings = (await connection.execute(select(channel_endpoint_bindings).where(
            channel_endpoint_bindings.c.installation_id == sender.installation_id,
            channel_endpoint_bindings.c.conversation_id == audience.conversation_id,
            channel_endpoint_bindings.c.visibility_revision == audience.visibility_revision,
            channel_endpoint_bindings.c.active == 1,
            channel_endpoint_bindings.c.inbound == 1,
        ))).mappings().all()
        if len(bindings) != 1:
            raise ServiceError("permission_denied", 403)
        binding = bindings[0]
        expected = (binding["id"],) if binding["outbound"] else ()
        if audience.endpoint_binding_ids != expected:
            raise ServiceError("permission_denied", 403)

    async def inbound_grant(
        self,
        installation: InstallationRecord,
        binding: EndpointBinding,
        event: VerifiedChannelEvent,
        identity: ExternalIdentity | None,
        *,
        connection: AsyncConnection,
    ) -> GrantContext:
        if (identity is None or not identity.active or identity.sender != event.sender()
                or not installation.active or not binding.active or not binding.inbound
                or event.installation_id != installation.installation.id
                or binding.endpoint != event.endpoint):
            raise ServiceError("permission_denied", 403)
        actor = self.collaboration.resolve_principal(identity.principal_id)
        conv = await self.repository.conversation_in_transaction(
            connection, binding.conversation_id,
        )
        if (conv["workspace_id"] != installation.workspace_id
                or conv["visibility_revision"] != binding.visibility_revision):
            raise ServiceError("permission_denied", 403)
        actor.member(conv["workspace_id"], write=True)
        await self._project(connection, actor, conv)
        await self.repository.member_in_transaction(connection, conv["id"], identity.sender)
        identifier = "external-" + fingerprint({
            "binding": binding.id, "speaker": identity.sender.model_dump(mode="json"),
        })[:52]
        previous = (await connection.execute(select(collab_grants).where(
            collab_grants.c.id == identifier,
        ))).mappings().first()
        if previous is None or previous["revoked"]:
            # An account challenge proves identity, not permission to make that
            # account's project/tools available to a platform group. Provision
            # an explicit external grant before enabling the binding's input.
            raise ServiceError("permission_denied", 403)
        grant = GrantContext.model_validate(previous["context"])
        if (grant.principal != PrincipalRef(
            principal_id=actor.principal_id, generation=actor.generation,
        ) or grant.requester != identity.sender or grant.workspace_id != installation.workspace_id
                or grant.output_audience != OutputAudience(
                    conversation_id=binding.conversation_id,
                    visibility_revision=binding.visibility_revision,
                    endpoint_binding_ids=(binding.id,) if binding.outbound else (),
                )):
            raise ServiceError("permission_denied", 403)
        await self.collaboration.authorizer.recheck(grant, connection=connection)
        return grant

    async def publish(
        self,
        installation: InstallationRecord,
        binding: EndpointBinding,
        message: MessageRecord,
        *,
        connection: AsyncConnection,
    ) -> None:
        conv = await self.repository.conversation_in_transaction(
            connection, message.conversation_id,
        )
        if (not installation.active or not binding.active or not binding.outbound
                or binding.endpoint.installation_id != installation.installation.id
                or conv["workspace_id"] != installation.workspace_id
                or conv["visibility_revision"] != binding.visibility_revision
                or message.output_audience.visibility_revision != binding.visibility_revision
                or message.conversation_id != binding.conversation_id
                or message.topic_id != binding.topic_id
                or binding.id not in message.output_audience.endpoint_binding_ids):
            raise ServiceError("permission_denied", 403)
        await self.repository.member_in_transaction(connection, conv["id"], message.sender)
        if message.sender.kind == "agent":
            execution = self.collaboration.execution
            if execution is None:
                raise ServiceError("permission_denied", 403)
            grant = await execution.publication_grant_in_transaction(connection, message)
            await self.collaboration.authorizer.publication(
                grant, message.output_audience, connection=connection,
            )
            return
        rows = (await connection.execute(select(collab_grants).where(
            collab_grants.c.conversation_id == conv["id"], collab_grants.c.revoked.is_(False),
        ))).mappings().all()
        for row in rows:
            grant = GrantContext.model_validate(row["context"])
            if (grant.output_audience != message.output_audience
                    or grant.requester != message.sender):
                continue
            if message.sender.kind == "human":
                if grant.requester != message.sender or (
                    grant.principal.principal_id != message.sender.id
                ):
                    continue
            elif message.sender.kind == "external":
                if (grant.requester != message.sender
                        or message.origin.installation_id != message.sender.installation_id):
                    continue
            await self.collaboration.authorizer.publication(
                grant, message.output_audience, connection=connection,
            )
            return
        raise ServiceError("permission_denied", 403)
