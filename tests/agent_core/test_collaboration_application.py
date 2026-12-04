"""Real assembly joins S1 durable grants to existing account/project ceilings."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from sqlalchemy import select

from krim_agent.accounts.models import CreateAccountBody
from krim_agent.accounts.service import IdentityService
from krim_agent.collaboration.agents import AgentConfiguration
from krim_agent.collaboration.configuration import CollaborationConfiguration
from krim_agent.collaboration.contracts import (
    AudienceRequest,
    MessageOrigin,
    MessageRequest,
    ParticipantRef,
    TextBlock,
)
from krim_agent.collaboration.conversations import ConversationCreate
from krim_agent.composition import open_application
from krim_agent.contracts import ServiceError
from krim_agent.project_access.policy import set_project_access
from krim_agent.sandbox.configuration import SandboxConfiguration
from krim_agent.security import LOCAL, Membership, PrincipalContext
from krim_agent.storage.collaboration_models import collab_grants
from krim_agent.storage.sqlite import SQLiteStore
from tests.agent_core.test_collaboration_authority import write_tool
from tests.support.fake_provider import FakeProvider


async def seed(app):
    collaboration = app.collaboration
    assert collaboration is not None
    await collaboration.agents.create(
        LOCAL, "local", AgentConfiguration(name="Peer", role_prompt="Inspect."), agent_id="peer",
    )
    await collaboration.conversations.create(
        LOCAL, "local", ConversationCreate(
            title="Team", participants=(ParticipantRef(kind="agent", id="peer"),),
        ), conversation_id="room",
    )
    return collaboration


async def test_legacy_assembly_stays_disabled(tmp_path: Path):
    async with await open_application(tmp_path / "disabled.sqlite", provider=FakeProvider()) as app:
        assert app.collaboration is None


async def test_enabled_assembly_issues_only_host_grants_and_routes_explicit_messages(
    tmp_path: Path,
):
    async with await open_application(
        tmp_path / "enabled.sqlite", provider=FakeProvider(),
        collaboration_configuration=CollaborationConfiguration(enabled=True),
    ) as app:
        c = await seed(app)
        grant = await c.resolve_human_grant(LOCAL, "local", "room", "message")
        accepted = await c.messages.accept(
            MessageRequest(request_key="background", conversation_id="room",
                           content=(TextBlock(text="Background"),)),
            sender=grant.requester, origin=MessageOrigin(source="krim"), grant=grant,
        )
        assert accepted.deliveries == ()
        scheduled = await c.messages.accept(
            MessageRequest(request_key="directed", conversation_id="room",
                           content=(TextBlock(text="Inspect"),),
                           audience=AudienceRequest(kind="agents", agent_ids=("peer",))),
            sender=grant.requester, origin=MessageOrigin(source="krim"), grant=grant,
        )
        assert len(scheduled.deliveries) == 1
        assert (await c.resolve_human_grant(LOCAL, "local", "room", "read")) == grant
        outsider = PrincipalContext("unknown", 1, (Membership(workspace_id="local"),))
        with pytest.raises(ServiceError, match="unauthorized"):
            await c.resolve_human_grant(outsider, "local", "room", "read")


async def test_refresh_preserves_explicit_tool_ceiling_and_cannot_unrevoke_grant(tmp_path: Path):
    async with await open_application(
        tmp_path / "grant.sqlite", provider=FakeProvider(),
        collaboration_configuration=CollaborationConfiguration(enabled=True),
    ) as app:
        c = await seed(app)
        grant = await c.resolve_human_grant(LOCAL, "local", "room", "message")
        narrowed = grant.model_copy(update={"revision": grant.revision + 1, "tools": (),
                                          "may_delegate": False})

        async def narrow(conn):
            await c.repository.put_grant_in_transaction(conn, narrowed, allowed_agent_ids=("peer",))

        await app.store.work_write(narrow, lambda: asyncio.sleep(0))
        refreshed = await c.resolve_human_grant(LOCAL, "local", "room", "read")
        assert refreshed.tools == () and not refreshed.may_delegate
        assert refreshed.revision == narrowed.revision
        allowed = await app.store.work_read(lambda conn: conn.scalar(
            select(collab_grants.c.allowed_agent_ids).where(collab_grants.c.id == grant.grant_id)
        ))
        assert allowed == ["peer"]

        async def revoke(conn):
            await c.repository.revoke_grant_in_transaction(
                conn, grant.grant_id, expected_revision=narrowed.revision,
            )

        await app.store.work_write(revoke, lambda: asyncio.sleep(0))
        with pytest.raises(ServiceError, match="permission_denied"):
            await c.resolve_human_grant(LOCAL, "local", "room", "read")


async def test_real_domain_and_project_acl_compose_without_grant_or_admin_bypass(tmp_path: Path):
    database = tmp_path / "managed-domain.sqlite"
    store = await SQLiteStore.open(database)
    identities = await IdentityService.open(store)
    boot = await identities.bootstrap("Managed fixture", request_key="boot")
    token = str(boot.token)
    await identities.close()
    await store.close()
    async with await open_application(
        database, provider=FakeProvider(), sandbox_configuration=SandboxConfiguration(),
        collaboration_configuration=CollaborationConfiguration(enabled=True),
    ) as app:
        actor = app.identities.authenticate("Bearer " + token)
        c = app.collaboration
        workspace = actor.memberships[0].workspace_id
        project = await app.sandbox.create_project(
            actor, {"workspace_id": workspace, "title": "Shared fixture"}, request_key="project",
        )
        peer = await c.agents.create(
            actor, workspace, AgentConfiguration(name="Editor", role_prompt="Edit."),
            agent_id="peer",
        )
        await c.conversations.create(
            actor, workspace, ConversationCreate(
                title="Project group", project_id=project["project_id"],
                participants=(ParticipantRef(kind="agent", id="peer"),),
            ), conversation_id="managed-room",
        )
        grant = await c.resolve_human_grant(actor, workspace, "managed-room", "message")
        await c.authorizer.tool(grant, peer.configuration, write_tool("sandbox_write"))

        async def demote(conn):
            await set_project_access(
                conn, actor, project["project_id"], actor.principal_id, "read", expected_revision=1,
            )

        await app.store.work_write(demote, lambda: asyncio.sleep(0))
        with pytest.raises(ServiceError, match="project_readonly"):
            await c.authorizer.tool(grant, peer.configuration, write_tool("sandbox_write"))
        other = await app.identities.create_account(
            actor, CreateAccountBody(
                display_name="Other member", memberships=(Membership(workspace_id=workspace),),
            ), request_key="other-account",
        )
        issued = await app.identities.issue_key(
            actor, other.account.principal_id, {}, request_key="other-key",
        )
        outsider = app.identities.authenticate("Bearer " + str(issued.token))
        with pytest.raises(ServiceError, match="permission_denied"):
            await c.resolve_human_grant(outsider, workspace, "managed-room", "message")
