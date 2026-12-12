"""Host assembly for peer domains, reusing current identities and model choices.

Conversation members do not acquire the installer's project or tool authority.
Only authenticated HTTP actors get a human grant here. Channel and peer callers
use separately checked host entrypoints; no grant issuance API is exposed.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from krim_agent.collaboration.agents import AgentService
from krim_agent.collaboration.authority import HostCollaborationAuthorizer
from krim_agent.collaboration.channel_host import CollaborationChannelHost
from krim_agent.collaboration.channel_runtime import ChannelRuntime
from krim_agent.collaboration.configuration import CollaborationConfiguration
from krim_agent.collaboration.contracts import (
    GrantContext,
    MessageOrigin,
    MessageRequest,
    OutputAudience,
    ParticipantRef,
    PrincipalRef,
)
from krim_agent.collaboration.conversations import ConversationService
from krim_agent.collaboration.deliveries import DeliveryService
from krim_agent.collaboration.messages import MessageService
from krim_agent.collaboration.repository import CollaborationRepository, grant_body
from krim_agent.collaboration.workspaces.host import PeerWorkspaceHost
from krim_agent.collaboration.workspaces.service import WorkspaceService
from krim_agent.contracts import ServiceError, fingerprint
from krim_agent.execution_environments.resolver import ExecutionEnvironmentResolver
from krim_agent.model_gateway.contracts import GatewaySelection
from krim_agent.project_access.policy import resolve_project_access
from krim_agent.security import LOCAL, PrincipalContext
from krim_agent.storage.channel_models import channel_endpoint_bindings
from krim_agent.storage.collaboration_models import collab_grants

if TYPE_CHECKING:
    from krim_agent.collaboration.execution import ExecutionService
    from krim_agent.composition import Application


class CollaborationApplication:
    def __init__(self, application: Application, configuration: CollaborationConfiguration) -> None:
        if not configuration.enabled:
            raise ValueError("disabled collaboration must not be assembled")
        from krim_agent.api.collaboration import CollaborationDomain

        self.application = application
        self.configuration = configuration
        self.store = application.store
        self.closed = False
        self.repository = CollaborationRepository(self.store)
        self.channel_runtime: ChannelRuntime | None = None
        self.execution: ExecutionService | None = None
        self.channel_host = CollaborationChannelHost(self)
        identities = application.identities
        self.authorizer = HostCollaborationAuthorizer(
            self.store, self.repository,
            identities=identities if identities is not None and identities.managed else None,
            access_policy=application.access_policy,
            external_check=self.channel_host.check_grant,
        )
        self.agents = AgentService(
            self.store, validate_actor=self.validate_actor, validate_model=self.validate_model,
        )
        self.conversations = ConversationService(
            self.store, validate_actor=self.validate_actor, validate_project=self.validate_project,
        )
        self.messages = MessageService(self.store, self.authorizer)
        self.deliveries = DeliveryService(self.store, self.authorizer)
        self.messages.on_enqueued = self.notify_execution
        self.conversations.on_activity = self.notify_execution
        self.agents.on_activity = self.notify_execution
        from krim_agent.collaboration.workspaces.action_execution import (
            PeerWorkspaceActionExecution,
        )
        from krim_agent.collaboration.workspaces.recovery import PeerWorkspaceRecovery

        self.workspace_host = PeerWorkspaceHost(self)
        self.workspace_actions = PeerWorkspaceActionExecution(self)
        self.workspace_recovery = PeerWorkspaceRecovery(self)
        self.workspaces = WorkspaceService(
            self.store, authorizer=self.authorizer, resolve_principal=self.resolve_principal,
            verify_isolated=self.workspace_host.verify_isolated,
            verify_peer_isolated=self.workspace_host.verify_peer_isolated,
            safe_switch=self.workspace_host.safe_switch,
        )
        self.domain = CollaborationDomain(
            self.agents, self.conversations, self.messages, self.deliveries,
        )

    def _live(self) -> None:
        if self.closed:
            raise ServiceError("closed")
        if not self.store.healthy:
            raise ServiceError("storage_unavailable", 503)

    @property
    def environments(self) -> ExecutionEnvironmentResolver:
        """宿主统一执行环境解析器；装配缺失时不猜测环境。"""
        resolver = self.application.environments
        if resolver is None:
            raise ServiceError("environment_not_configured", 503)
        return resolver

    def resolve_principal(self, principal_id: str) -> PrincipalContext:
        self._live()
        identities = self.application.identities
        if identities is not None and identities.managed:
            return identities.resolve(principal_id)
        policy = self.application.access_policy
        if policy is not None:
            credential = next((
                item for item in policy.credentials if item.principal_id == principal_id
            ), None)
            if credential is None:
                raise ServiceError("unauthorized", 401)
            return PrincipalContext(
                credential.principal_id, credential.generation,
                credential.memberships, credential.legacy,
            )
        if principal_id == LOCAL.principal_id:
            return LOCAL
        raise ServiceError("unauthorized", 401)

    def validate_actor(self, actor: PrincipalContext) -> None:
        if actor != self.resolve_principal(actor.principal_id):
            raise ServiceError("unauthorized", 401)

    async def validate_model(self, actor: PrincipalContext, selection: GatewaySelection) -> None:
        self.validate_actor(actor)
        gateways = self.application.model_gateways
        if gateways is None:
            raise ServiceError("provider_not_configured", 503)
        # This resolves only existing account configuration; it does not perform
        # discovery/network I/O or create another model client.
        await gateways.resolve(actor.principal_id, selection, None)
        self.validate_actor(actor)

    async def validate_project(
        self, connection: AsyncConnection, actor: PrincipalContext,
        project_id: str, workspace_id: str,
    ) -> None:
        self.validate_actor(actor)
        access = await resolve_project_access(connection, actor, project_id)
        access.require()
        if access.workspace_id != workspace_id:
            raise ServiceError("permission_denied", 403)
        self.validate_actor(actor)

    def attach_channels(self) -> None:
        if not self.configuration.channels_enabled or self.application.channels is not None:
            return
        from krim_agent.channels.service import ChannelService

        # Provider adapters are installed by their own authorized integration.
        # The fake adapter is injected by tests, never silently used as a sender.
        channels = ChannelService(self.store, self.channel_host, self.messages, {})
        self.application.channels = channels
        self.messages.publication = channels.outbox
        self.messages.origin_admission = channels.inbox
        self.channel_runtime = ChannelRuntime(channels)

    def attach_execution(self) -> None:
        if self.execution is not None:
            return
        from krim_agent.collaboration.execution import ExecutionService

        self.execution = ExecutionService(self)
        self.execution.workspace_host = self.workspace_host
        execution = self.execution
        self.application.service.workspace_consumer_reconciler = (
            execution.reconcile_workspace_consumer_wait_in_transaction
        )
        from krim_agent.collaboration.execution.child_workspaces import ChildWorkspaceHost

        child_workspaces = ChildWorkspaceHost(execution, contract_ready=False)
        execution.child_workspaces = child_workspaces
        if self.application.subagents is not None:
            self.application.subagents.child_workspace_host = child_workspaces
            child_workspaces.contract_ready = True

        async def agent_admission(
            connection: AsyncConnection, request: MessageRequest, *, sender: ParticipantRef,
            origin: MessageOrigin, grant: GrantContext,
        ) -> None:
            await execution.agent_origin_admission(
                connection, request, sender=sender, origin=origin, grant=grant,
            )

        self.messages.agent_origin_admission = agent_admission
        host = self.application.service.session_tool_host
        if host is None:
            raise ServiceError("workspace_contract_required")
        async def authorize_transaction(conn: AsyncConnection, scope: Any) -> bool:
            if await self.workspace_actions.authorize_scope_in_transaction(conn, scope):
                return True
            return await execution.authorize_scope_in_transaction(conn, scope)

        async def authorize(scope: Any) -> None:
            await self.store.work_read(lambda conn: authorize_transaction(conn, scope))
            scope.check()

        async def model_ready(conn: AsyncConnection, scope: Any) -> None:
            await self.workspace_actions.authorize_model_ready_in_transaction(conn, scope)
            await execution.authorize_model_ready_in_transaction(conn, scope)

        host.bind_scope_authorizer(authorize, in_transaction=authorize_transaction)
        host.model_ready_in_transaction = model_ready
        self.store.turn_role_prompt = self.execution.role_prompt_in_transaction

    def notify_execution(self) -> None:
        if self.execution is not None:
            self.execution.wake.set()

    async def start(self) -> None:
        self._live()
        if self.execution is not None:
            await self.execution.start()
        if self.channel_runtime is not None:
            await self.channel_runtime.start()

    async def resolve_human_grant(
        self,
        actor: PrincipalContext,
        workspace_id: str,
        conversation_id: str,
        operation: Literal["read", "message", "control"],
    ) -> GrantContext:
        self.validate_actor(actor)
        actor.member(workspace_id, write=operation != "read")
        requester = ParticipantRef(kind="human", id=actor.principal_id)
        identity = "human-" + fingerprint({
            "actor": actor.principal_id, "conversation": conversation_id,
        })[:56]

        async def inspect(
            connection: AsyncConnection,
        ) -> tuple[GrantContext, bool, tuple[str, ...] | None]:
            self.validate_actor(actor)
            conv = await self.repository.conversation_in_transaction(connection, conversation_id)
            if conv["workspace_id"] != workspace_id:
                raise ServiceError("not_found", 404)
            await self.repository.member_in_transaction(connection, conversation_id, requester)
            if conv["project_id"] is not None:
                access = await resolve_project_access(connection, actor, conv["project_id"])
                access.require()
                if access.workspace_id != workspace_id:
                    raise ServiceError("permission_denied", 403)
            previous = (await connection.execute(select(collab_grants).where(
                collab_grants.c.id == identity,
            ))).mappings().first()
            if previous is not None and previous["revoked"]:
                # Merely reading/refreshing a conversation cannot undo a host
                # revocation. An explicit authorized grant change is required.
                raise ServiceError("permission_denied", 403)
            endpoint_ids: tuple[str, ...] = ()
            if self.application.channels is not None:
                endpoint_ids = tuple((await connection.execute(
                    select(channel_endpoint_bindings.c.id).where(
                        channel_endpoint_bindings.c.conversation_id == conversation_id,
                        channel_endpoint_bindings.c.active == 1,
                        channel_endpoint_bindings.c.outbound == 1,
                        channel_endpoint_bindings.c.visibility_revision
                        == conv["visibility_revision"],
                    ).order_by(channel_endpoint_bindings.c.id)
                )).scalars())
            revision = previous["revision"] if previous is not None else 1
            grant = GrantContext(
                grant_id=identity, revision=revision, workspace_id=workspace_id,
                owner_id=conv["owner_id"],
                principal=PrincipalRef(
                    principal_id=actor.principal_id, generation=actor.generation,
                ),
                requester=requester, project_id=conv["project_id"],
                output_audience=OutputAudience(
                    conversation_id=conversation_id,
                    visibility_revision=conv["visibility_revision"],
                    endpoint_binding_ids=endpoint_ids,
                ),
                # The host/profile and project still cap tools; per-agent
                # ceilings narrow them at execution, not at message display.
                tools=(
                    tuple(previous["context"]["tools"])
                    if previous is not None and previous["context"]["tools"] is not None
                    else None
                ),
                may_delegate=(
                    bool(previous["context"]["may_delegate"])
                    if previous is not None else self.application.subagents is not None
                ),
            )
            changed = previous is None or previous["context"] != grant_body(grant)
            if previous is not None and changed:
                grant = grant.model_copy(update={"revision": revision + 1})
            allowed = (
                tuple(previous["allowed_agent_ids"])
                if previous is not None and previous["allowed_agent_ids"] is not None
                else None
            )
            return grant, changed, allowed

        # Read-only fast path: skip work_write when the grant is unchanged (C-P4).
        async def fast_read(connection: AsyncConnection) -> GrantContext | None:
            grant, changed, _ = await inspect(connection)
            if changed:
                return None
            await self.authorizer.recheck(grant, connection=connection)
            self.validate_actor(actor)
            return grant

        existing = await self.store.work_read(fast_read)
        if existing is not None:
            return existing

        async def resolve(connection: AsyncConnection) -> GrantContext:
            grant, changed, allowed = await inspect(connection)
            if changed:
                await self.repository.put_grant_in_transaction(
                    connection, grant, allowed_agent_ids=allowed,
                )
            await self.authorizer.recheck(grant, connection=connection)
            self.validate_actor(actor)
            return grant

        async def confirm() -> GrantContext | None:
            async def read(connection: AsyncConnection) -> GrantContext | None:
                row = (await connection.execute(select(collab_grants).where(
                    collab_grants.c.id == identity,
                ))).mappings().first()
                if row is None or row["revoked"]:
                    return None
                grant = GrantContext.model_validate(row["context"])
                await self.authorizer.recheck(grant, connection=connection)
                if grant.requester != requester or grant.principal.generation != actor.generation:
                    return None
                return grant

            return await self.store.work_read(read)

        return await self.store.work_write(resolve, confirm)

    async def close(self) -> None:
        self.closed = True
        try:
            if self.channel_runtime is not None:
                await self.channel_runtime.close()
        finally:
            if self.execution is not None:
                await self.execution.close()
