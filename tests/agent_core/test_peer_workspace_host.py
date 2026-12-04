"""Real-store checks for the peer workspace host callbacks.

These cases seed the shared SQLite schema directly (rows are foundation facts,
not authorization booleans) and exercise the real HostCollaborationAuthorizer,
CollaborationRepository and the schema27 peer tables registered by the store.
Full bootstrap→manifest→inspect→register chains run through the execution
fixture in the C0 integration phase; here the rules are proven on real rows.
"""
from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any

import pytest

from krim_agent.collaboration.authority import HostCollaborationAuthorizer
from krim_agent.collaboration.contracts import (
    AgentRef,
    AgentVersion,
    GrantContext,
    OutputAudience,
    ParticipantRef,
    PrincipalRef,
    WorkspaceBinding,
)
from krim_agent.collaboration.repository import CollaborationRepository, participant_key
from krim_agent.collaboration.workspaces.host import PeerWorkspaceHost
from krim_agent.contracts import ServiceError
from krim_agent.storage.account_models import accounts
from krim_agent.storage.collaboration_execution_models import (
    execution_segments,
    execution_threads,
)
from krim_agent.storage.collaboration_models import (
    collab_agent_versions,
    collab_agents,
    collab_conversations,
    collab_members,
)
from krim_agent.storage.models import runs
from krim_agent.storage.peer_workspace_models import peer_workspace_preparations
from krim_agent.storage.project_membership_models import project_memberships
from krim_agent.storage.sandbox_models import (
    sandbox_environments,
    sandbox_projects,
)
from krim_agent.storage.sqlite import SQLiteStore

CONVERSATION = "conv-1"
AGENT = "agent-1"
WORKSPACE = "local"
PROJECT = "project-1"
PREPARATION = "prep-1"
SEGMENT = "seg-1"
THREAD = "thread-1"
RUN = "run-1"


def _grant(*, grant_id: str = "grant-1", project_id: str | None = None,
           requester: ParticipantRef | None = None) -> GrantContext:
    return GrantContext(
        grant_id=grant_id,
        revision=1,
        workspace_id=WORKSPACE,
        owner_id=WORKSPACE,
        principal=PrincipalRef(principal_id=WORKSPACE, generation=1),
        requester=requester or ParticipantRef(kind="human", id=WORKSPACE),
        output_audience=OutputAudience(conversation_id=CONVERSATION, visibility_revision=1),
        project_id=project_id,
    )


async def _write(store: SQLiteStore, operation: Any) -> Any:
    async def run(conn: Any) -> Any:
        return await operation(conn)

    async def confirm() -> None:
        return None

    return await store.work_write(run, confirm)


async def _seed(
    store: SQLiteStore,
    *,
    agent_member: bool = True,
    requester: ParticipantRef | None = None,
    project_id: str | None = None,
) -> GrantContext:
    grant = _grant(requester=requester, project_id=project_id)
    repository = CollaborationRepository(store)
    now = time.time()

    async def seed(conn: Any) -> None:
        await conn.execute(collab_conversations.insert().values(
            id=CONVERSATION, workspace_id=WORKSPACE, owner_id=WORKSPACE,
            project_id=project_id, kind="group", title="peer workspace",
            revision=1, membership_revision=1, visibility_revision=1,
            message_seq=0, event_seq=0, created_at=now,
        ))
        await conn.execute(collab_agents.insert().values(
            id=AGENT, workspace_id=WORKSPACE, owner_id=WORKSPACE,
            current_version=1, status="active", created_at=now,
        ))
        await conn.execute(collab_agent_versions.insert().values(
            agent_id=AGENT, version=1, created_at=now,
            body=AgentVersion(
                agent=AgentRef(agent_id=AGENT, version=1), name="Alpha",
                role_prompt="Do the peer work.", may_delegate=False,
            ).model_dump(mode="json"),
        ))
        human = grant.requester
        await conn.execute(collab_members.insert().values(
            conversation_id=CONVERSATION, participant_key=participant_key(human),
            participant=human.model_dump(mode="json"), kind=human.kind,
            participant_id=human.id, status="active", role="manager",
            joined_visibility_revision=1, created_at=now,
        ))
        if agent_member:
            agent = ParticipantRef(kind="agent", id=AGENT)
            await conn.execute(collab_members.insert().values(
                conversation_id=CONVERSATION, participant_key=participant_key(agent),
                participant=agent.model_dump(mode="json"), kind="agent",
                participant_id=AGENT, status="active", role="member",
                joined_visibility_revision=1, created_at=now,
            ))
        await repository.put_grant_in_transaction(conn, grant)

    await _write(store, seed)
    return grant


async def _seed_project(store: SQLiteStore, project_id: str = PROJECT) -> None:
    """Foundation rows a project-scoped grant resolves against."""
    now = time.time()

    async def seed(conn: Any) -> None:
        await conn.execute(accounts.insert().values(
            principal_id=WORKSPACE, display_name="local", status="active",
            platform_role="admin", authorization_generation=1, revision=1,
            legacy=True, created_at=now, updated_at=now,
        ))
        await conn.execute(sandbox_environments.insert().values(
            environment_id="env-1", principal_id=WORKSPACE, profile_name=None,
            quota_override={}, revision=1, status="ready",
            created_at=now, updated_at=now,
        ))
        await conn.execute(sandbox_projects.insert().values(
            project_id=project_id, environment_id="env-1", principal_id=WORKSPACE,
            workspace_id=WORKSPACE, title="peer", generation=1, status="ready",
            lease_id=None, lease_expires_at=None, created_at=now, updated_at=now,
        ))
        await conn.execute(project_memberships.insert().values(
            project_id=project_id, principal_id=WORKSPACE, access="write",
            revision=1, updated_at=now,
        ))

    await _write(store, seed)


async def _seed_preparation(
    store: SQLiteStore,
    grant: GrantContext,
    *,
    state: str = "ready",
    clean: int | None = 1,
    last: int = 2,
    run_id: str | None = None,
) -> None:
    now = time.time()

    async def seed(conn: Any) -> None:
        await conn.execute(execution_threads.insert().values(
            id=THREAD, conversation_id=CONVERSATION, agent_id=AGENT,
            topic_key="topic-1", generation=1,
        ))
        await conn.execute(execution_segments.insert().values(
            id=SEGMENT, thread_id=THREAD, generation=1, context_key="0" * 64,
            grant=grant.model_dump(mode="json"),
            agent={"agent": {"agent_id": AGENT, "version": 1}}, created_at=now,
        ))
        await conn.execute(peer_workspace_preparations.insert().values(
            id=PREPARATION, segment_id=SEGMENT, selection_id=None,
            selection_revision=0, agent_id=AGENT, workspace_agent_id="peer-x",
            authority_key=grant.context_key(), grant=grant.model_dump(mode="json"),
            intent={"preparation_id": PREPARATION}, state=state,
            workspace_binding=None, run_id=run_id, receipt=None,
            revision=1, last_write_revision=last, clean_write_revision=clean,
            active_action_id=None, created_at=now, updated_at=now,
        ))

    await _write(store, seed)


async def _seed_run(
    store: SQLiteStore, run_id: str = RUN, *, status: str = "running",
    stop: bool = False,
) -> None:
    now = time.time()

    async def seed(conn: Any) -> None:
        await conn.execute(runs.insert().values(
            id=run_id, request_key="rk-" + run_id, request_hash="0" * 64,
            request={}, target={"tools": []}, status=status,
            trace_id="t" * 32, root_span_id="s" * 16, created_at=now,
            stop_requested=stop,
        ))

    await _write(store, seed)


def _host(store: SQLiteStore) -> PeerWorkspaceHost:
    repository = CollaborationRepository(store)
    authorizer = HostCollaborationAuthorizer(store, repository)
    collaboration = SimpleNamespace(
        store=store, authorizer=authorizer,
        application=SimpleNamespace(development=None),
    )
    return PeerWorkspaceHost(collaboration)


async def _check(host: PeerWorkspaceHost, grant: GrantContext,
                 operation: str) -> None:
    await host.store.work_read(
        lambda conn: host.check_workspace(conn, grant, CONVERSATION, AGENT, operation),
    )


@pytest.mark.asyncio
async def test_read_and_select_pass_with_current_member_grant(tmp_path):
    store = await SQLiteStore.open(tmp_path / "host.sqlite")
    try:
        grant = await _seed(store)
        host = _host(store)
        await _check(host, grant, "read")
        await _check(host, grant, "select")
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_removed_agent_membership_is_denied(tmp_path):
    store = await SQLiteStore.open(tmp_path / "host.sqlite")
    try:
        grant = await _seed(store, agent_member=False)
        with pytest.raises(ServiceError) as denied:
            await _check(_host(store), grant, "read")
        assert denied.value.code == "permission_denied"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_revoked_grant_is_denied(tmp_path):
    store = await SQLiteStore.open(tmp_path / "host.sqlite")
    try:
        grant = await _seed(store)
        repository = CollaborationRepository(store)

        async def revoke(conn: Any) -> None:
            await repository.revoke_grant_in_transaction(
                conn, grant.grant_id, expected_revision=1,
            )

        await _write(store, revoke)
        with pytest.raises(ServiceError) as denied:
            await _check(_host(store), grant, "read")
        assert denied.value.code == "permission_denied"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_prepare_requires_a_project_binding(tmp_path):
    store = await SQLiteStore.open(tmp_path / "host.sqlite")
    try:
        grant = await _seed(store)
        with pytest.raises(ServiceError) as denied:
            await _check(_host(store), grant, "prepare")
        assert denied.value.code == "permission_denied"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_artifact_operations_require_a_project_grant(tmp_path):
    store = await SQLiteStore.open(tmp_path / "host.sqlite")
    try:
        grant = await _seed(store)
        with pytest.raises(ServiceError) as denied:
            await _check(_host(store), grant, "collect")
        assert denied.value.code == "permission_denied"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_unknown_operation_is_rejected(tmp_path):
    store = await SQLiteStore.open(tmp_path / "host.sqlite")
    try:
        grant = await _seed(store)
        with pytest.raises(ServiceError) as invalid:
            await _check(_host(store), grant, "publish")
        assert invalid.value.code == "invalid_input"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_dirty_copy_allows_collect_and_blocks_select(tmp_path):
    """Dirty is the object collect delivers; selection away stays busy."""
    store = await SQLiteStore.open(tmp_path / "host.sqlite")
    try:
        await _seed_project(store)
        grant = await _seed(store, project_id=PROJECT)
        host = _host(store)
        await _seed_preparation(store, grant, clean=1, last=2)
        for operation in ("collect", "integrate", "discard"):
            await _check(host, grant, operation)
        with pytest.raises(ServiceError) as busy:
            await _check(host, grant, "select")
        assert busy.value.code == "workspace_busy"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_pending_or_acting_preparation_blocks_artifact_operations(tmp_path):
    store = await SQLiteStore.open(tmp_path / "host.sqlite")
    try:
        await _seed_project(store)
        grant = await _seed(store, project_id=PROJECT)
        host = _host(store)
        await _seed_preparation(store, grant, state="pending", clean=None, last=0)
        for operation in ("collect", "integrate", "discard", "select"):
            with pytest.raises(ServiceError) as busy:
                await _check(host, grant, operation)
            assert busy.value.code == "workspace_busy"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_run_quiescence_blocks_active_and_allows_settled(tmp_path):
    store = await SQLiteStore.open(tmp_path / "host.sqlite")
    try:
        await _seed(store)
        host = _host(store)
        await _seed_run(store)
        with pytest.raises(ServiceError) as busy:
            await store.work_read(lambda conn: host._require_runs_quiet(conn, {RUN}))
        assert busy.value.code == "workspace_busy"

        async def settle(conn: Any) -> None:
            await conn.execute(runs.update().where(runs.c.id == RUN).values(
                status="completed", stop_requested=False,
            ))

        await _write(store, settle)
        await store.work_read(lambda conn: host._require_runs_quiet(conn, {RUN}))

        async def stop(conn: Any) -> None:
            await conn.execute(runs.update().where(runs.c.id == RUN).values(
                stop_requested=True,
            ))

        await _write(store, stop)
        # A completed Run's historical stop bit does not make it active again.
        # Surviving processes/resources are checked independently above.
        await store.work_read(lambda conn: host._require_runs_quiet(conn, {RUN}))
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_verify_preparation_denies_a_projectless_grant(tmp_path):
    store = await SQLiteStore.open(tmp_path / "host.sqlite")
    try:
        grant = await _seed(store)
        host = _host(store)
        with pytest.raises(ServiceError) as denied:
            await host.store.work_read(
                lambda conn: host.verify_preparation(conn, grant, None, None),
            )
        assert denied.value.code == "permission_denied"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_verify_isolated_denies_a_projectless_grant(tmp_path):
    store = await SQLiteStore.open(tmp_path / "host.sqlite")
    try:
        grant = await _seed(store)
        assignment = SimpleNamespace(
            source_project_id="project-1", workspace_project_id="project-1", agent_id="peer-x",
        )
        baseline = SimpleNamespace(fingerprint="0" * 64)
        with pytest.raises(ServiceError) as denied:
            await store.work_read(lambda conn: _host(store).verify_isolated(
                grant, assignment, baseline, "op-bootstrap-run-1", conn,
            ))
        assert denied.value.code == "permission_denied"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_switch_denies_project_mismatch_for_any_binding(tmp_path):
    store = await SQLiteStore.open(tmp_path / "host.sqlite")
    try:
        grant = await _seed(store)
        host = _host(store)
        shared = WorkspaceBinding(
            binding_id="workspace-shared", project_id=PROJECT,
            project_workspace_id=PROJECT, mode="shared", access="write",
            revision=1, temporary_namespace="tmp-shared",
        )
        requested = shared.model_copy(update={"binding_id": "workspace-next"})
        isolated = shared.model_copy(update={
            "binding_id": "workspace-iso", "mode": "isolated",
            "baseline_fingerprint": "0" * 64,
        })

        for previous in (shared, isolated):
            async def switch(conn: Any, previous: WorkspaceBinding = previous) -> None:
                await host.safe_switch(previous, requested, grant, conn)

            with pytest.raises(ServiceError) as denied:
                await store.work_read(switch)
            assert denied.value.code == "permission_denied"
    finally:
        await store.close()


async def test_new_grant_cannot_hide_older_dirty_workspace(tmp_path):
    store = await SQLiteStore.open(tmp_path / "old-grant.sqlite")
    try:
        await _seed_project(store)
        original = await _seed(store, project_id=PROJECT)
        await _seed_preparation(store, original, clean=None, last=1)
        current = _grant(grant_id="current-grant", project_id=PROJECT)
        repository = CollaborationRepository(store)
        await _write(store, lambda conn: repository.put_grant_in_transaction(conn, current))
        with pytest.raises(ServiceError, match="workspace_busy"):
            await _check(_host(store), current, "select")
    finally:
        await store.close()


async def test_preparing_shared_turn_blocks_switch_until_reservation_expires(tmp_path):
    store = await SQLiteStore.open(tmp_path / "switch.sqlite")
    try:
        grant = await _seed(store)
        async def reserve(conn):
            await conn.execute(execution_threads.insert().values(
                id=THREAD, conversation_id=CONVERSATION, agent_id=AGENT,
                topic_key="", generation=1, preparing_delivery_id="delivery",
                preparing_epoch=1, preparing_until=time.time() + 60,
            ))
        await _write(store, reserve)
        with pytest.raises(ServiceError, match="workspace_busy"):
            await _check(_host(store), grant, "select")
        async def expire(conn):
            await conn.execute(execution_threads.update().values(preparing_until=0))
        await _write(store, expire)
        await _check(_host(store), grant, "select")
    finally:
        await store.close()


@pytest.mark.parametrize("missing", ("project", "directory"))
async def test_inspection_requires_project_and_copy_directory(tmp_path, missing):
    store = await SQLiteStore.open(tmp_path / "missing-inspection-scope.sqlite")
    try:
        grant = _grant(project_id=None if missing == "project" else PROJECT)
        intent = SimpleNamespace(
            run_id=RUN, assignment=SimpleNamespace(
                directory=None if missing == "directory" else ".krim/subagents/copy",
            ),
        )
        with pytest.raises(ServiceError, match="workspace_contract_required"):
            await _host(store).inspect_preparation(RUN, intent, grant)
    finally:
        await store.close()


@pytest.mark.parametrize("missing", ("run", "directory"))
async def test_preparation_tool_rejects_missing_run_or_copy_directory(tmp_path, missing):
    store = await SQLiteStore.open(tmp_path / "missing-tool-scope.sqlite")
    try:
        intent = SimpleNamespace(
            phase="pending", run_id=None if missing == "run" else RUN,
            assignment=SimpleNamespace(
                directory=None if missing == "directory" else ".krim/subagents/copy",
            ),
        )
        host = _host(store)
        allowed = await store.work_read(lambda conn: host.preparation_tool_allowed(
            conn, SimpleNamespace(run_id=intent.run_id), intent, None, None,
        ))
        assert allowed is False
    finally:
        await store.close()
