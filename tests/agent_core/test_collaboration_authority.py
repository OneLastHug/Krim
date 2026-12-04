"""Account/project ceilings over real SQLite, with a narrow domain ACL probe.

S1's durable conversation/grant checks are tested by its own suite and combined
later. The probe here only isolates the C0 host-side ceiling and transaction
ownership; no test bypass is used by application assembly.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Literal

import pytest
from sqlalchemy.ext.asyncio import AsyncConnection

from krim_agent.accounts.models import SetMembershipsBody
from krim_agent.accounts.service import IdentityService
from krim_agent.collaboration.authority import HostCollaborationAuthorizer
from krim_agent.collaboration.contracts import (
    AgentRef,
    AgentVersion,
    GrantContext,
    OutputAudience,
    ParticipantRef,
    PrincipalRef,
)
from krim_agent.contracts import ServiceError, StrictModel
from krim_agent.project_access.policy import set_project_access
from krim_agent.sandbox.configuration import SandboxConfiguration
from krim_agent.sandbox.service import SandboxService
from krim_agent.security import LOCAL, AccessPolicy, Credential, Membership
from krim_agent.storage.sqlite import SQLiteStore
from krim_agent.tools.core import ToolSpec


class DomainProbe:
    def __init__(self) -> None:
        self.connections: list[AsyncConnection] = []
        self.denied = False
        self.on_validate = None
        self.targets: list[tuple[str, str]] = []

    async def validate_grant(self, connection: AsyncConnection, grant: GrantContext) -> None:
        self.connections.append(connection)
        if self.denied:
            raise ServiceError("permission_denied", 403)
        if self.on_validate is not None:
            self.on_validate()

    async def validate_target(
        self, connection: AsyncConnection, grant: GrantContext, agent: AgentRef,
        *, operation: Literal["wake", "message"],
    ) -> None:
        self.connections.append(connection)
        self.targets.append((agent.agent_id, operation))

    async def validate_publication(
        self, connection: AsyncConnection, grant: GrantContext, audience: OutputAudience,
    ) -> None:
        self.connections.append(connection)


def local_grant(**changes: object) -> GrantContext:
    values = {
        "grant_id": "domain-grant", "revision": 1, "workspace_id": "local", "owner_id": "local",
        "principal": PrincipalRef(principal_id="local", generation=1),
        "requester": ParticipantRef(kind="human", id="local"),
        "output_audience": OutputAudience(conversation_id="room", visibility_revision=1),
    }
    values.update(changes)
    return GrantContext.model_validate(values)


async def test_authorization_borrows_current_transaction_without_store_lock_reentry(
    tmp_path: Path,
) -> None:
    store = await SQLiteStore.open(tmp_path / "authority.sqlite")
    domain = DomainProbe()
    host = HostCollaborationAuthorizer(store, domain)
    grant = local_grant()
    try:
        async def operation(connection: AsyncConnection) -> None:
            await host.recheck(grant, connection=connection)
            await host.target(grant, AgentRef(agent_id="reviewer", version=1),
                              operation="wake", connection=connection)
            await host.publication(grant, grant.output_audience, connection=connection)
            assert domain.connections and all(item is connection for item in domain.connections)

        await asyncio.wait_for(store.work_write(operation, lambda: asyncio.sleep(0)), 2)
        assert domain.targets == [("reviewer", "wake")]
    finally:
        await store.close()


async def test_local_account_cannot_make_a_serialized_grant_override_domain_denial(
    tmp_path: Path,
) -> None:
    store = await SQLiteStore.open(tmp_path / "authority.sqlite")
    domain = DomainProbe()
    domain.denied = True
    try:
        with pytest.raises(ServiceError, match="permission_denied"):
            await HostCollaborationAuthorizer(store, domain).recheck(local_grant())
        # Account administrators do not bypass the conversation domain.
        assert LOCAL.memberships[0].role == "admin"
    finally:
        await store.close()


async def test_unknown_principal_and_old_generation_are_rejected_before_domain(
    tmp_path: Path,
) -> None:
    store = await SQLiteStore.open(tmp_path / "authority.sqlite")
    domain = DomainProbe()
    host = HostCollaborationAuthorizer(store, domain)
    try:
        for principal in (
            PrincipalRef(principal_id="invented-owner", generation=1),
            PrincipalRef(principal_id="local", generation=2),
        ):
            with pytest.raises(ServiceError, match="unauthorized"):
                await host.recheck(local_grant(principal=principal))
        assert domain.connections == []
    finally:
        await store.close()


async def test_publication_does_not_widen_the_grant_reader_scope(tmp_path: Path) -> None:
    store = await SQLiteStore.open(tmp_path / "authority.sqlite")
    try:
        host = HostCollaborationAuthorizer(store, DomainProbe())
        changed = OutputAudience(
            conversation_id="room", visibility_revision=1, endpoint_binding_ids=("external",),
        )
        with pytest.raises(ServiceError, match="permission_denied"):
            await host.publication(local_grant(), changed)
    finally:
        await store.close()


async def test_configured_viewer_can_read_but_not_wake_or_publish(tmp_path: Path) -> None:
    store = await SQLiteStore.open(tmp_path / "authority.sqlite")
    policy = AccessPolicy(credentials=(
        Credential(principal_id="viewer", token="fixture-key", generation=4,
                   memberships=(Membership(workspace_id="local", role="viewer"),)),
    ))
    grant = local_grant(principal=PrincipalRef(principal_id="viewer", generation=4))
    host = HostCollaborationAuthorizer(store, DomainProbe(), access_policy=policy)
    try:
        await host.recheck(grant)
        with pytest.raises(ServiceError, match="permission_denied"):
            await host.target(grant, AgentRef(agent_id="reviewer", version=1), operation="wake")
        with pytest.raises(ServiceError, match="permission_denied"):
            await host.publication(grant, grant.output_audience)
    finally:
        await store.close()


async def test_old_generation_is_denied_after_real_membership_mutation(tmp_path: Path) -> None:
    store = await SQLiteStore.open(tmp_path / "authority.sqlite")
    identities = await IdentityService.open(store)
    boot = await identities.bootstrap("Authority fixture", request_key="boot")
    actor = identities.authenticate("Bearer " + str(boot.token))
    workspace = actor.memberships[0].workspace_id
    grant = local_grant(
        workspace_id=workspace, owner_id=actor.principal_id,
        principal=PrincipalRef(principal_id=actor.principal_id, generation=actor.generation),
        requester=ParticipantRef(kind="human", id=actor.principal_id),
    )
    domain = DomainProbe()
    host = HostCollaborationAuthorizer(store, domain, identities=identities)
    try:
        await host.recheck(grant)
        await identities.set_memberships(
            actor, actor.principal_id,
            SetMembershipsBody(memberships=actor.memberships,
                               expected_generation=actor.generation),
            request_key="change-membership",
        )
        with pytest.raises(ServiceError, match="unauthorized"):
            await host.recheck(grant)
    finally:
        await identities.close()
        await store.close()


class ToolArguments(StrictModel):
    pass


def read_tool(name: str = "read_file") -> ToolSpec:
    async def unavailable(_: object) -> object:
        raise AssertionError

    return ToolSpec(
        name=name, parameters=ToolArguments, executor=unavailable,
        output_schema={"type": "object"}, version="fixture", implementation_digest="a" * 64,
    )


def write_tool(name: str) -> ToolSpec:
    """Minimal scoped sandbox-tool shape; the validator is never invoked here."""

    async def execute(_: object, parsed: object, context: object) -> object:
        raise AssertionError

    return ToolSpec(
        name=name, parameters=ToolArguments, executor=read_tool(name).executor,
        output_schema={"type": "object"}, version="fixture", implementation_digest="b" * 64,
        scoped_executor=execute, capability="write", risk="write",
    )


async def test_tool_ceiling_and_delegation_require_agent_and_grant_permission(
    tmp_path: Path,
) -> None:
    store = await SQLiteStore.open(tmp_path / "authority.sqlite")
    try:
        host = HostCollaborationAuthorizer(store, DomainProbe())
        version = AgentVersion(
            agent=AgentRef(agent_id="reviewer", version=1), name="Reviewer", role_prompt="Review.",
            tools=("read_file",), may_delegate=True,
        )
        grant = local_grant(tools=("read_file",), may_delegate=True)
        await host.tool(grant, version, read_tool("read_file"))
        # A ceiling list must name the concrete tool; an unlisted tool is denied
        # even when its own risk/capability would otherwise be permitted.
        with pytest.raises(ServiceError, match="permission_denied"):
            await host.tool(grant, version, write_tool("sandbox_write"))
        # The agent ceiling can further narrow the grant: a tool outside the
        # agent's list is denied even when the grant would allow it.
        with pytest.raises(ServiceError, match="permission_denied"):
            await host.tool(grant, AgentVersion.model_validate({
                **version.model_dump(mode="json"), "tools": ("sandbox_read",),
            }), read_tool("read_file"))
        with pytest.raises(ServiceError, match="permission_denied"):
            await host.tool(grant, AgentVersion.model_validate({
                **version.model_dump(mode="json"), "may_delegate": False,
            }), read_tool("spawn_agent"))
    finally:
        await store.close()


async def test_project_read_access_rejects_writes_for_shared_peers(tmp_path: Path) -> None:
    store = await SQLiteStore.open(tmp_path / "authority.sqlite")
    identities = await IdentityService.open(store)
    boot = await identities.bootstrap("Tool fixture", request_key="boot")
    actor = identities.authenticate("Bearer " + str(boot.token))
    sandbox = SandboxService(store, identities, SandboxConfiguration())
    workspace = actor.memberships[0].workspace_id
    project = await sandbox.create_project(
        actor, {"workspace_id": workspace, "title": "Tool project"}, request_key="project",
    )
    grant = local_grant(
        workspace_id=workspace, owner_id=actor.principal_id, project_id=project["project_id"],
        principal=PrincipalRef(principal_id=actor.principal_id, generation=actor.generation),
        requester=ParticipantRef(kind="human", id=actor.principal_id),
    )
    host = HostCollaborationAuthorizer(store, DomainProbe(), identities=identities)
    version = AgentVersion(
        agent=AgentRef(agent_id="editor", version=1), name="Editor", role_prompt="Edit.",
    )
    try:
        await host.tool(grant, version, read_tool("read_file"))

        async def demote(connection: AsyncConnection) -> None:
            await set_project_access(
                connection, actor, project["project_id"], actor.principal_id, "read",
                expected_revision=1,
            )

        await store.work_write(demote, lambda: asyncio.sleep(0))
        # Project ACL decides writes: a read-only member keeps read/session
        # tools but gets the existing project_readonly rejection on writes.
        await host.tool(grant, version, read_tool("read_file"))
        with pytest.raises(ServiceError, match="project_readonly") as denied:
            await host.tool(grant, version, write_tool("sandbox_write"))
        assert denied.value.status == 403
        assert store.healthy
        await host.tool(grant, version, read_tool("plan_read"))
        from krim_agent.project_access.policy import resolve_project_access

        async def verify_access(connection: AsyncConnection):
            return await resolve_project_access(connection, actor, project["project_id"])

        snapshot = await store.work_read(verify_access)
        assert snapshot.access == "read" and snapshot.revision == 2
    finally:
        await sandbox.close()
        await identities.close()
        await store.close()
