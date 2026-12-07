"""Workspace mode decisions use real project ACL and SQLite, never a copy command."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager

import pytest
from sqlalchemy import insert, select, update

from krim_agent.collaboration.contracts import (
    GrantContext,
    OutputAudience,
    ParticipantRef,
    PrincipalRef,
    WorkspaceRequest,
)
from krim_agent.collaboration.workspaces.adapters import SandboxLeaseBusy, project_resource
from krim_agent.collaboration.workspaces.service import (
    WorkspaceService,
    legacy_profile_mode,
)
from krim_agent.contracts import ServiceError
from krim_agent.security import Membership, PrincipalContext
from krim_agent.storage.account_models import accounts
from krim_agent.storage.collaboration_resource_models import (
    COLLABORATION_RESOURCE_TABLE_NAMES,
    collaboration_workspace_bindings,
    collaboration_workspace_current,
    collaboration_workspace_decisions,
    migrate_collaboration_resources,
)
from krim_agent.storage.project_membership_models import project_memberships
from krim_agent.storage.sandbox_models import sandbox_environments, sandbox_projects
from krim_agent.storage.sqlite import SQLiteStore
from krim_agent.subagents.workspace import WorkspaceAssignment, WorkspaceBaseline


class HostAuthority:
    def __init__(self, grant, principal):
        self.grant = grant
        self.principal = principal
        self.calls = 0
        self.receipts = set()
        self.block_switch = True

    def resolve(self, principal_id):
        if self.principal.principal_id != principal_id:
            raise ServiceError("unauthorized")
        return self.principal

    async def recheck(self, grant, *, connection=None):
        assert connection is not None  # No nested SQLiteStore work_read.
        self.calls += 1
        if grant != self.grant:
            raise ServiceError("permission_denied")

    async def verify(self, grant, assignment, baseline, operation_id, connection):
        await self.recheck(grant, connection=connection)
        if operation_id not in self.receipts:
            raise ServiceError("permission_denied")

    async def switch(self, previous, requested, grant, connection):
        await self.recheck(grant, connection=connection)
        if self.block_switch:
            raise ServiceError("workspace_busy")


def request(project_id, key="choose", agent="developer", **changes):
    return WorkspaceRequest.model_validate({
        "request_key": key, "project_id": project_id, "agent_id": agent,
        "reason": "Work on the team project.", **changes,
    })


@asynccontextmanager
async def setup(tmp_path):
    store = await SQLiteStore.open(tmp_path / "workspace.sqlite")
    project_id = str(uuid.uuid4())
    environment_id = str(uuid.uuid4())
    principal = PrincipalContext(
        "owner", 3, (Membership(workspace_id="workspace", role="admin"),),
    )
    grant = GrantContext(
        grant_id="grant", revision=1, workspace_id="workspace", owner_id="owner",
        principal=PrincipalRef(principal_id="owner", generation=3),
        requester=ParticipantRef(kind="human", id="owner"), project_id=project_id,
        output_audience=OutputAudience(conversation_id="group", visibility_revision=1),
    )
    async with store.engine.begin() as conn:
        await conn.execute(insert(accounts).values(
            principal_id="owner", display_name="Owner", status="active", platform_role="member",
            authorization_generation=3, revision=1, legacy=False, created_at=1.0, updated_at=1.0,
        ))
        await conn.execute(insert(sandbox_environments).values(
            environment_id=environment_id, principal_id="owner", quota_override={}, revision=1,
            status="ready", created_at=1.0, updated_at=1.0,
        ))
        await conn.execute(insert(sandbox_projects).values(
            project_id=project_id, environment_id=environment_id, principal_id="owner",
            workspace_id="workspace", title="Shared", generation=5, status="ready",
            created_at=1.0, updated_at=1.0,
        ))
        await conn.execute(insert(project_memberships).values(
            project_id=project_id, principal_id="owner", access="write", revision=1, updated_at=1.0,
        ))
    authority = HostAuthority(grant, principal)
    service = WorkspaceService(
        store, authorizer=authority, resolve_principal=authority.resolve,
        verify_isolated=authority.verify, safe_switch=authority.switch,
    )
    try:
        yield store, service, authority, grant, project_id
    finally:
        await store.close()


def isolated(project_id, agent="developer"):
    baseline = WorkspaceBaseline(
        mode="isolated_write", project_id=project_id, input_version=1,
        manifest=(), fingerprint="a" * 64,
    )
    assignment = WorkspaceAssignment(
        mode="isolated_write", agent_id=agent, source_project_id=project_id,
        workspace_project_id=project_id, directory=".krim/subagent-workspaces/" + agent,
        baseline_fingerprint=baseline.fingerprint, input_version=1,
    )
    return assignment, baseline


async def test_shared_default_same_project_but_separate_temporary_state(tmp_path):
    async with setup(tmp_path) as (_, service, host, grant, project):
        first = await service.select(request(project, agent="developer"), grant=grant)
        second = await service.select(request(project, key="test", agent="tester"), grant=grant)
        assert first.binding.project_workspace_id == second.binding.project_workspace_id == project
        assert first.binding.temporary_namespace != second.binding.temporary_namespace
        assert first.binding.mode == "shared"
        assert await service.select(request(project), grant=grant) == first
        assert (await service.location(first.binding, grant=grant)).directory == ""
        assert host.calls >= 4


async def test_same_request_key_different_intent_conflicts(tmp_path):
    async with setup(tmp_path) as (_, service, _, grant, project):
        await service.select(request(project), grant=grant)
        with pytest.raises(ServiceError) as error:
            await service.select(request(project, access="write"), grant=grant)
        assert error.value.code == "key_conflict"


async def test_readonly_planner_does_not_replace_active_writer_binding(tmp_path):
    async with setup(tmp_path) as (store, service, _, grant, project):
        writer = await service.select(request(project, key="writer", access="write"), grant=grant)
        planning = request(project, key="planner")
        reader = await service.select(planning, grant=grant, activate=False)
        assert reader.binding.access == "read"
        assert await service.select(planning, grant=grant, activate=False) == reader
        active = await store.work_read(lambda conn: conn.scalar(select(
            collaboration_workspace_current.c.binding_id,
        ).where(collaboration_workspace_current.c.authority_key == grant.context_key())))
        assert active == writer.binding.binding_id
        with pytest.raises(ServiceError, match="workspace_busy"):
            await service.select(request(project, key="switch"), grant=grant)
        with pytest.raises(ServiceError, match="key_conflict"):
            await service.select(planning, grant=grant)
        with pytest.raises(ServiceError, match="permission_denied"):
            await service.select(
                request(project, key="passive-write", access="write"),
                grant=grant, activate=False,
            )


async def test_busy_project_keeps_shared_and_never_silently_copies(tmp_path):
    async with setup(tmp_path) as (store, service, _, grant, project):
        async with store.engine.begin() as conn:
            await conn.execute(update(sandbox_projects).values(status="running", lease_id="job"))
        result = await service.select(request(project), grant=grant)
        assert result.binding.mode == "shared"
        async with store.engine.begin() as conn:
            assert await SandboxLeaseBusy()(project_resource(
                await service.location(result.binding, grant=grant),
            ), conn)


async def test_explicit_shared_overrides_agent_suggestion_and_stable_input(tmp_path):
    async with setup(tmp_path) as (_, service, _, grant, project):
        result = await service.select(request(
            project, requested_mode="shared", suggested_mode="isolated", stable_input=True,
            selection_source="user",
        ), grant=grant)
        assert result.binding.mode == "shared"
        assert result.selection_source == "user"


async def test_isolation_requires_prepared_authorized_copy_and_never_runs_it(tmp_path):
    async with setup(tmp_path) as (store, service, host, grant, project):
        with pytest.raises(ServiceError) as missing:
            await service.select(request(project, requested_mode="isolated"), grant=grant)
        assert missing.value.code == "workspace_contract_required"
        assignment, baseline = isolated(project)
        with pytest.raises(ServiceError):
            await service.register_isolated(
                agent_id="developer", grant=grant, assignment=assignment, baseline=baseline,
                operation_id="not-approved", access="read",
            )
        host.receipts.add("copy-receipt")
        binding = await service.register_isolated(
            agent_id="developer", grant=grant, assignment=assignment, baseline=baseline,
            operation_id="copy-receipt", access="read",
        )
        result = await service.select(request(
            project, requested_mode="isolated", selection_source="user",
        ), grant=grant)
        assert result.binding == binding
        location = await service.location(binding, grant=grant)
        assert location.assignment == assignment
        assert location.baseline == baseline
        assert project_resource(location, "src/app.py").path == (
            ".krim/subagent-workspaces/developer/src/app.py"
        )
        assert project_resource(location).resource_id == project
        # No copy operation or new sandbox project was fabricated by selection.
        async with store.engine.begin() as conn:
            assert len((await conn.execute(select(sandbox_projects))).all()) == 1
            assert len((await conn.execute(select(collaboration_workspace_bindings))).all()) == 1


async def test_auto_isolated_suggestion_and_stable_input_resolve_prepared_copy(tmp_path):
    async with setup(tmp_path) as (_, service, host, grant, project):
        assignment, baseline = isolated(project)
        host.receipts.add("prepared")
        binding = await service.register_isolated(
            agent_id="developer", grant=grant, assignment=assignment, baseline=baseline,
            operation_id="prepared", access="read",
        )
        suggested = await service.select(request(
            project, suggested_mode="isolated", selection_source="agent",
        ), grant=grant)
        stable = await service.select(
            request(project, key="stable", stable_input=True), grant=grant,
        )
        assert suggested.binding == stable.binding == binding


async def test_read_acl_never_becomes_shared_write_and_revocation_is_live(tmp_path):
    async with setup(tmp_path) as (store, service, _, grant, project):
        async with store.engine.begin() as conn:
            await conn.execute(update(project_memberships).values(access="read", revision=2))
        read = await service.select(request(project), grant=grant)
        with pytest.raises(ServiceError) as error:
            await service.select(request(project, key="write", access="write"), grant=grant)
        # project_readonly is not a registered host error code yet; the
        # constructor demotes it to execution_error while keeping 403. The
        # seam must deny instead of accepting; C0 can register the code later.
        assert error.value.status == 403
        assert error.value.code in {"permission_denied", "project_readonly", "execution_error"}
        async with store.engine.begin() as conn:
            await conn.execute(update(project_memberships).values(access="none", revision=3))
        with pytest.raises(ServiceError):
            await service.recheck(read.binding, grant=grant)


async def test_forged_grant_project_and_changed_account_generation_rejected(tmp_path):
    async with setup(tmp_path) as (_, service, host, grant, project):
        with pytest.raises(ServiceError):
            await service.select(request(project), grant=grant.model_copy(update={"revision": 99}))
        with pytest.raises(ServiceError):
            await service.select(request("another-project"), grant=grant)
        host.principal = PrincipalContext("owner", 4, host.principal.memberships)
        with pytest.raises(ServiceError):
            await service.select(request(project), grant=grant)


async def test_mode_switch_requires_safe_boundary_and_does_not_delete_old_state(tmp_path):
    async with setup(tmp_path) as (store, service, host, grant, project):
        shared = await service.select(request(project), grant=grant)
        assignment, baseline = isolated(project)
        host.receipts.add("prepared")
        binding = await service.register_isolated(
            agent_id="developer", grant=grant, assignment=assignment, baseline=baseline,
            operation_id="prepared", access="read",
        )
        with pytest.raises(ServiceError) as busy:
            await service.select(request(project, key="switch", requested_mode="isolated"),
                                 grant=grant)
        assert busy.value.code == "workspace_busy"
        host.block_switch = False
        result = await service.select(request(project, key="switch", requested_mode="isolated"),
                                      grant=grant)
        assert result.binding == binding
        await service.recheck(shared.binding, grant=grant)
        async with store.engine.begin() as conn:
            assert len((await conn.execute(select(collaboration_workspace_bindings))).all()) == 2


async def test_project_content_generation_can_advance_without_implicit_acl_change(tmp_path):
    async with setup(tmp_path) as (store, service, _, grant, project):
        result = await service.select(request(project), grant=grant)
        async with store.engine.begin() as conn:
            await conn.execute(update(sandbox_projects).values(generation=9))
        await service.recheck(result.binding, grant=grant)
        async with store.engine.begin() as conn:
            await conn.execute(update(project_memberships).values(revision=2))
        with pytest.raises(ServiceError):
            await service.recheck(result.binding, grant=grant)


async def test_legacy_profile_compatibility_does_not_widen_readonly(tmp_path):
    async with setup(tmp_path) as (_, service, _, grant, project):
        read = await service.select(request(project), grant=grant)
        write = await service.select(request(project, key="writer", agent="writer", access="write"),
                                     grant=grant)
        assert legacy_profile_mode(read.binding) == "shared_read_only"
        with pytest.raises(ServiceError) as error:
            legacy_profile_mode(write.binding)
        assert error.value.code == "subagent_capability"


async def test_retirement_stales_binding_and_migration_is_additive_idempotent(tmp_path):
    async with setup(tmp_path) as (store, service, _, grant, project):
        decision = await service.select(request(project), grant=grant)
        await service.retire(decision.binding, grant=grant)
        with pytest.raises(ServiceError):
            await service.recheck(decision.binding, grant=grant)
        async with store.engine.begin() as conn:
            await migrate_collaboration_resources(conn)
            await migrate_collaboration_resources(conn)
            tables = set((await conn.exec_driver_sql(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )).scalars())
            assert COLLABORATION_RESOURCE_TABLE_NAMES <= tables
            assert len((await conn.execute(select(collaboration_workspace_decisions))).all()) == 1
