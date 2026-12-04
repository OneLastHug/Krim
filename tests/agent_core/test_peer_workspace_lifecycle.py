"""R3 transaction state over SQLite with real foreign keys and immutable artifacts."""
from __future__ import annotations

from contextlib import asynccontextmanager

import pytest
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import create_async_engine
from test_peer_workspace_artifacts import AGENT, PROJECT, setup

from krim_agent.collaboration.execution.lifecycle_models import (
    PEER_WORKSPACE_TABLES,
    peer_workspace_preparations,
)
from krim_agent.collaboration.execution.workspace import PeerWorkspaceSnapshot
from krim_agent.collaboration.execution.workspace_contracts import (
    PeerPreparationEvidence,
    PeerWorkspaceActionRequest,
    PeerWorkspaceIntent,
    PeerWorkspaceSelectionRequest,
    workspace_copy_id,
)
from krim_agent.collaboration.execution.workspace_lifecycle import PeerWorkspaceLifecycle
from krim_agent.collaboration.workspaces.service import WorkspaceLocation
from krim_agent.contracts import ServiceError
from krim_agent.storage.collaboration_execution_models import execution_segments, execution_threads
from krim_agent.storage.collaboration_models import collab_agents, collab_conversations
from krim_agent.storage.models import metadata, runs, sessions, turns


@asynccontextmanager
async def lifecycle_database(tmp_path):
    engine = create_async_engine("sqlite+aiosqlite:///" + str(tmp_path / "lifecycle.sqlite"))
    async with engine.begin() as conn:
        await conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        await conn.run_sync(lambda sync: metadata.create_all(sync, tables=[
            runs, sessions, turns, collab_agents, collab_conversations,
            execution_threads, execution_segments, *PEER_WORKSPACE_TABLES,
        ]))
        await conn.execute(insert(collab_agents).values(
            id=AGENT, workspace_id="workspace", owner_id="owner", current_version=1,
            status="active", created_at=1.0,
        ))
        await conn.execute(insert(collab_conversations).values(
            id="group", workspace_id="workspace", owner_id="owner", project_id=PROJECT,
            kind="group", title="Peers", revision=1, membership_revision=1,
            visibility_revision=1, message_seq=0, event_seq=0, created_at=1.0,
        ))
        await conn.execute(insert(execution_threads).values(
            id="thread", conversation_id="group", agent_id=AGENT, topic_key="", generation=1,
        ))
        await conn.execute(insert(execution_segments).values(
            id="segment", thread_id="thread", generation=1, context_key="0" * 64,
            grant={}, agent={}, created_at=1.0,
        ))
        await conn.execute(insert(runs).values(
            id="root-run", request_key="root-run", request_hash="0" * 64,
            request={}, target={}, status="completed", trace_id="0" * 32,
            root_span_id="0" * 16, created_at=1.0, stop_requested=False,
        ))
    try:
        yield engine
    finally:
        await engine.dispose()


async def ready_lifecycle(tmp_path, conn):
    _, directory, location, grant, environment, state, artifact_ops = await setup(tmp_path)
    checks = []

    async def check(connection, current, conversation, agent, action):
        assert connection is conn and current == grant
        assert conversation == "group" and agent == AGENT
        checks.append(action)
        if not state["allowed"]:
            raise ServiceError("permission_denied", 403)

    async def verify(connection, current, intent, evidence):
        assert connection is conn and current == grant
        assert intent.run_id == evidence.run_id == "root-run"
        if evidence.operation_id != "op-bootstrap-root-run":
            raise ServiceError("completion_unverified")

    lifecycle = PeerWorkspaceLifecycle(check=check, verify_preparation=verify)
    request = PeerWorkspaceSelectionRequest(
        request_key="choose", expected_revision=0, mode="isolated", reason="parallel edit",
    )
    selection = await lifecycle.set_selection(conn, grant, "group", AGENT, request)
    copy_id = workspace_copy_id(
        segment_id="segment", grant=grant, selection_revision=selection.revision,
        environment=environment,
    )
    assignment = location.assignment.model_copy(update={
        "agent_id": copy_id, "directory": ".krim/subagent-workspaces/" + copy_id,
    })
    location = WorkspaceLocation(
        location.binding, assignment.directory, assignment, location.baseline,
    )
    directory.rename(directory.parent / copy_id)
    state["snapshot"] = PeerWorkspaceSnapshot.from_location(
        location, grant=grant, agent_id=AGENT, workspace_agent_id=copy_id,
        environment=environment,
    )
    await conn.execute(insert(sessions).values(
        id="peer-session", workspace_id="workspace", owner_id="owner",
        create_key="peer-session", request_hash="0" * 64, title="Peer",
        target_key="target-development", target={}, context_policy={}, revision=1,
        status="active", dispatch_paused=False, created_at=1.0,
    ))
    await conn.execute(insert(turns).values(
        id="root-turn", session_id="peer-session", workspace_id="workspace", owner_id="owner",
        request_key="root-turn", request_hash="0" * 64, text="work", status="completed",
        ordinal=1, accepted_revision=1, run_id="root-run", projection_version="test/1",
        created_at=1.0,
    ))
    await conn.execute(update(execution_segments).where(
        execution_segments.c.id == "segment",
    ).values(grant=grant.model_dump(mode="json"), session_id="peer-session"))
    intent = PeerWorkspaceIntent(
        preparation_id="prepare", segment_id="segment", agent_id=AGENT,
        workspace_agent_id=copy_id, selection_id=selection.id,
        selection_revision=selection.revision,
        grant_context_key=grant.context_key(), environment=environment,
        assignment=location.assignment, baseline=location.baseline,
    )
    await lifecycle.create_preparation(conn, grant, "group", intent)
    await lifecycle.bind_run(conn, "prepare", "root-run")
    evidence = PeerPreparationEvidence(
        run_id="root-run", operation_id="op-bootstrap-root-run", call_id="bootstrap-root-run",
        request_digest="0" * 64, result_ref="bootstrap-root-run", workspace_prepared_seq=1,
        manifest_fingerprint="0" * 64,
    )
    await lifecycle.record_prepared(conn, grant, "group", "prepare", evidence, location.binding)
    return lifecycle, grant, request, location, evidence, state, artifact_ops


@pytest.mark.asyncio
async def test_selection_is_cas_and_key_bound(tmp_path):
    async with lifecycle_database(tmp_path) as engine, engine.begin() as conn:
        lifecycle, grant, request, _, _, _, _ = await ready_lifecycle(tmp_path, conn)
        replay = await lifecycle.set_selection(conn, grant, "group", AGENT, request)
        assert replay.revision == 1
        with pytest.raises(ServiceError, match="key_conflict"):
            await lifecycle.set_selection(conn, grant, "group", AGENT,
                                          request.model_copy(update={"mode": "shared"}))
        with pytest.raises(ServiceError, match="revision_conflict"):
            await lifecycle.set_selection(conn, grant, "group", AGENT,
                                          request.model_copy(update={"request_key": "other"}))


@pytest.mark.asyncio
async def test_preparation_requires_actual_host_verifier_and_same_run(tmp_path):
    async with lifecycle_database(tmp_path) as engine, engine.begin() as conn:
        lifecycle, grant, _, location, evidence, _, _ = await ready_lifecycle(tmp_path, conn)
        replay = await lifecycle.record_prepared(
            conn, grant, "group", "prepare", evidence, location.binding,
        )
        assert replay.intent.phase == "ready"
        with pytest.raises(ServiceError, match="completion_unverified"):
            await lifecycle.record_prepared(
                conn, grant, "group", "prepare",
                evidence.model_copy(update={"operation_id": "fabricated"}), location.binding,
            )
        with pytest.raises(ServiceError, match="permission_denied"):
            await lifecycle.record_prepared(
                conn, grant, "group", "prepare",
                evidence.model_copy(update={"run_id": "other"}), location.binding,
            )


@pytest.mark.asyncio
async def test_artifact_action_blocks_writes_and_never_reexecutes(tmp_path):
    async with lifecycle_database(tmp_path) as engine, engine.begin() as conn:
        lifecycle, grant, _, _, _, _, artifact_ops = await ready_lifecycle(tmp_path, conn)
        assert await lifecycle.mark_write(conn, "prepare") == 1
        patch = await artifact_ops.collect()
        artifact = await lifecycle.save_artifact(
            conn, "prepare", request_key="collect", source_run_id="root-run",
            expected_write_revision=1, patch=patch,
        )
        request = PeerWorkspaceActionRequest(
            request_key="dispose", artifact_id=artifact.id, kind="discard",
            expected_patch_fingerprint=patch.fingerprint, expected_write_revision=1,
        )
        action, execute = await lifecycle.begin_action(conn, "prepare", request, grant=grant)
        assert execute
        replay, execute = await lifecycle.begin_action(conn, "prepare", request, grant=grant)
        assert replay == action and not execute
        with pytest.raises(ServiceError, match="workspace_busy"):
            await lifecycle.mark_write(conn, "prepare")
        done = await lifecycle.finish_action(conn, action.id, state="completed", removed_files=2)
        assert done.state == "completed"
        prepared = await lifecycle.get_preparation(conn, "prepare")
        assert prepared.intent.phase == "retired"
        assert prepared.clean_write_revision == prepared.last_write_revision == 1
        with pytest.raises(ServiceError, match="workspace_busy"):
            await lifecycle.mark_write(conn, "prepare")
        assert not (await lifecycle.begin_action(conn, "prepare", request, grant=grant))[1]


@pytest.mark.asyncio
async def test_unknown_action_keeps_freeze_and_dirty_fact(tmp_path):
    async with lifecycle_database(tmp_path) as engine, engine.begin() as conn:
        lifecycle, grant, _, _, _, _, artifact_ops = await ready_lifecycle(tmp_path, conn)
        await lifecycle.mark_write(conn, "prepare")
        patch = await artifact_ops.collect()
        artifact = await lifecycle.save_artifact(
            conn, "prepare", request_key="collect", source_run_id="root-run",
            expected_write_revision=1, patch=patch,
        )
        request = PeerWorkspaceActionRequest(
            request_key="merge", artifact_id=artifact.id, kind="integrate",
            expected_patch_fingerprint=patch.fingerprint, expected_write_revision=1,
        )
        action, _ = await lifecycle.begin_action(conn, "prepare", request, grant=grant)
        unknown = await lifecycle.finish_action(conn, action.id, state="unknown")
        assert unknown.state == "unknown"
        prepared = await lifecycle.get_preparation(conn, "prepare")
        assert prepared.clean_write_revision is None
        active = await conn.scalar(select(peer_workspace_preparations.c.active_action_id))
        assert active == action.id
        assert not (await lifecycle.begin_action(conn, "prepare", request, grant=grant))[1]
        with pytest.raises(ServiceError, match="workspace_busy"):
            await lifecycle.mark_write(conn, "prepare")
        context = await lifecycle.action_context(conn, action_id=action.id)
        assert context.action == unknown
        assert context.source_grant == context.requesting_grant == grant
        with pytest.raises(ServiceError, match="key_conflict"):
            await lifecycle.begin_action(
                conn, "prepare", request, grant=grant.model_copy(update={"revision": 2}),
            )


@pytest.mark.asyncio
async def test_copy_identity_is_distinct_for_segments_and_selection(tmp_path):
    _, _, location, grant, environment, _, _ = await setup(tmp_path)
    first = workspace_copy_id(
        segment_id="one", grant=grant, selection_revision=1, environment=environment,
    )
    second = workspace_copy_id(
        segment_id="two", grant=grant, selection_revision=1, environment=environment,
    )
    assert first != second
    assignment = location.assignment.model_copy(update={
        "agent_id": first, "directory": ".krim/subagent-workspaces/" + first,
    })
    snapshot = PeerWorkspaceSnapshot.from_location(
        WorkspaceLocation(location.binding, assignment.directory, assignment, location.baseline),
        grant=grant, agent_id=AGENT, workspace_agent_id=first, environment=environment,
    )
    assert snapshot.agent_id == AGENT and snapshot.assignment.agent_id == first
