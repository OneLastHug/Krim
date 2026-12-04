"""Live account/project ceilings composed with the conversation domain's ACL.

The domain checks borrow the current store transaction. Identity snapshots are
synchronous, so a message transaction never reacquires SQLiteStore's lock.
Serialized grant fields are compared with durable authority by DomainAuthority;
constructing a GrantContext does not authenticate its caller.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Literal, Protocol, TypeVar

from sqlalchemy.ext.asyncio import AsyncConnection

from krim_agent.collaboration.contracts import AgentRef, AgentVersion, GrantContext, OutputAudience
from krim_agent.contracts import ServiceError
from krim_agent.project_access.execution import is_readonly
from krim_agent.project_access.policy import resolve_project_access
from krim_agent.security import LOCAL, AccessPolicy, PrincipalContext
from krim_agent.tools.core import ToolSpec

if TYPE_CHECKING:
    from krim_agent.storage.sqlite import SQLiteStore

T = TypeVar("T")


class LiveIdentities(Protocol):
    """The existing IdentityService API, with no credentials in grants."""

    def resolve(self, principal_id: str) -> PrincipalContext: ...

    def validate(self, principal: PrincipalContext) -> PrincipalContext: ...


class DomainAuthority(Protocol):
    """S1 supplies durable grant, membership and recipient checks.

    validate_grant loads by grant_id and compares the full security scope, not
    just id/revision. It checks current requester membership, readers, expiry,
    revocation and owner/workspace binding. All reads use the supplied connection.
    """

    async def validate_grant(
        self, connection: AsyncConnection, grant: GrantContext,
    ) -> None: ...

    async def validate_target(
        self,
        connection: AsyncConnection,
        grant: GrantContext,
        agent: AgentRef,
        *,
        operation: Literal["wake", "message"],
    ) -> None: ...

    async def validate_publication(
        self, connection: AsyncConnection, grant: GrantContext, audience: OutputAudience,
    ) -> None: ...


class HostCollaborationAuthorizer:
    """Account/project ceilings AND S1's current conversation authorization.

    The domain is required; there is no permissive fallback for an unregistered
    grant. Passing connection avoids a nested store read during message commit.
    """

    def __init__(
        self,
        store: SQLiteStore,
        domain: DomainAuthority,
        *,
        identities: LiveIdentities | None = None,
        access_policy: AccessPolicy | None = None,
        external_check: Callable[[AsyncConnection, GrantContext], Awaitable[None]] | None = None,
    ) -> None:
        self.store = store
        self.domain = domain
        self.identities = identities
        self.access_policy = access_policy
        self.external_check = external_check

    def principal(self, grant: GrantContext) -> PrincipalContext:
        if self.identities is not None:
            actor = self.identities.resolve(grant.principal.principal_id)
            self.identities.validate(actor)
        elif self.access_policy is not None:
            credential = next((
                item for item in self.access_policy.credentials
                if item.principal_id == grant.principal.principal_id
            ), None)
            if credential is None:
                raise ServiceError("unauthorized", 401)
            actor = PrincipalContext(
                credential.principal_id, credential.generation,
                credential.memberships, credential.legacy,
            )
        elif grant.principal.principal_id == LOCAL.principal_id:
            actor = LOCAL
        else:
            raise ServiceError("unauthorized", 401)
        if actor.generation != grant.principal.generation:
            raise ServiceError("unauthorized", 401)
        actor.member(grant.workspace_id)
        return actor

    async def _checked(
        self,
        grant: GrantContext,
        connection: AsyncConnection | None,
        operation: Callable[[AsyncConnection, PrincipalContext], Awaitable[T]],
    ) -> T:
        actor = self.principal(grant)

        async def check(conn: AsyncConnection) -> T:
            await self.domain.validate_grant(conn, grant)
            if grant.requester.kind == "external" or grant.output_audience.endpoint_binding_ids:
                if self.external_check is None:
                    raise ServiceError("permission_denied", 403)
                await self.external_check(conn, grant)
            if grant.project_id is not None:
                access = await resolve_project_access(conn, actor, grant.project_id)
                access.require()
                if access.workspace_id != grant.workspace_id:
                    raise ServiceError("permission_denied", 403)
            result = await operation(conn, actor)
            # Identity changes can race any await, even inside a DB transaction.
            if self.principal(grant) != actor:
                raise ServiceError("unauthorized", 401)
            return result

        if connection is not None:
            return await check(connection)
        return await self.store.work_read(check)

    async def recheck(
        self, grant: GrantContext, *, connection: AsyncConnection | None = None,
    ) -> None:
        async def operation(conn: AsyncConnection, actor: PrincipalContext) -> None:
            return None

        await self._checked(grant, connection, operation)

    async def target(
        self,
        grant: GrantContext,
        agent: AgentRef,
        *,
        operation: Literal["wake", "message"],
        connection: AsyncConnection | None = None,
    ) -> None:
        async def check(conn: AsyncConnection, actor: PrincipalContext) -> None:
            actor.member(grant.workspace_id, write=True)
            await self.domain.validate_target(conn, grant, agent, operation=operation)

        await self._checked(grant, connection, check)

    async def tool(
        self,
        grant: GrantContext,
        agent: AgentVersion,
        spec: ToolSpec,
        *,
        trusted_readonly_names: frozenset[str] = frozenset(),
        connection: AsyncConnection | None = None,
    ) -> None:
        """A ceiling only; the existing session approval policy still decides.

        Both wrapper and target names must be allowed, avoiding a permissive
        alias hiding a tool outside the grant. Unreviewed MCP reads are treated
        as potentially mutating by the existing is_readonly implementation.
        """
        readonly = is_readonly(spec, trusted_readonly_names)

        async def check(conn: AsyncConnection, actor: PrincipalContext) -> None:
            actor.member(grant.workspace_id, write=True)
            await self.domain.validate_target(conn, grant, agent.agent, operation="wake")
            current: ToolSpec | None = spec
            seen: set[int] = set()
            while current is not None:
                if id(current) in seen:
                    raise ServiceError("tool_binding_changed")
                seen.add(id(current))
                for allowed in (grant.tools, agent.tools):
                    if allowed is not None and current.name not in allowed:
                        raise ServiceError("permission_denied", 403)
                if current.name == "spawn_agent" and not (
                    grant.may_delegate and agent.may_delegate
                ):
                    raise ServiceError("permission_denied", 403)
                current = current.binding_target
            session_state = spec.capability in {"session_read", "session_state"}
            if grant.project_id is not None:
                access = await resolve_project_access(conn, actor, grant.project_id)
                access.require(write=not session_state and not readonly)

        await self._checked(grant, connection, check)

    async def publication(
        self,
        grant: GrantContext,
        audience: OutputAudience,
        *,
        connection: AsyncConnection | None = None,
    ) -> None:
        async def check(conn: AsyncConnection, actor: PrincipalContext) -> None:
            actor.member(grant.workspace_id, write=True)
            if audience != grant.output_audience:
                raise ServiceError("permission_denied", 403)
            await self.domain.validate_publication(conn, grant, audience)

        await self._checked(grant, connection, check)
