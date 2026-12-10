"""Peer isolated full service flow; local transport, real host/approval/ledgers.

Only the existing environment_application fixture replaces Docker/runsc transport
with LocalExecutionPort. No host/verifier/authority or operation is fabricated.
C0 runs this file after integrating schema27 and its public SDK/action seams.
"""
from __future__ import annotations

import asyncio
import hashlib

import pytest
from sqlalchemy import select
from test_collaboration_e2e_authority import send, wait_delivery
from test_execution_environment_resolution import environment_application, open_room

from krim_agent.collaboration.execution.workspace_contracts import (
    PeerWorkspaceActionRequest,
    PeerWorkspaceSelectionRequest,
)
from krim_agent.contracts import ApprovalReply
from krim_agent.providers.types import ModelText, ModelToolCall
from krim_agent.sessions.types import ControlRequest
from krim_agent.storage import execution_environments as environment_sql
from krim_agent.storage import execution_policy as policy_sql
from krim_agent.storage import sessions as session_sql
from krim_agent.storage.collaboration_execution_models import execution_deliveries
from krim_agent.storage.development_models import development_operations
from krim_agent.storage.peer_workspace_models import (
    peer_workspace_actions,
    peer_workspace_preparations,
)

SOURCE = "source-before\n"
RESULT = "isolated-after\n"


class WriteOnce:
    """Offline model requests one native write; the host prepares the copy first."""

    def __init__(self):
        self.calls = 0

    async def stream(self, messages, tools):
        self.calls += 1
        if {tool["name"] for tool in tools} <= {
            "collab_work_mode_status", "collab_workspace_status", "collab_workspace_collect",
            "collab_workspace_integrate", "collab_workspace_discard", "collab_workspace_action",
            "ask_user",
        }:
            yield ModelText(text="Review complete; preserve the independent artifact")
        elif any(message.role == "tool" for message in messages):
            yield ModelText(text="workspace write finished")
        else:
            yield ModelToolCall(id="peer-write", name="write", arguments={
                "path": "value.txt", "content": RESULT,
                "expected_sha256": hashlib.sha256(SOURCE.encode()).hexdigest(),
            })

    async def close(self):
        pass


async def _ready(world):
    handle = await world.app.development.prepare_project(
        world.actor, world.project, request_key="prepare-peer-project",
    )
    await environment_sql.set_preference(
        world.app.store, principal=world.actor, project_id=world.project,
        mode="development", expected_revision=0,
    )
    record = await world.app.development.repositories.environments.resolve(handle)
    (record.content_path / "value.txt").write_text(SOURCE, encoding="utf-8")
    return record.content_path


def _manual_before_submit(world, monkeypatch):
    """Configure through real policy service before each new Session can submit.

    The wrapper calls the original create unchanged, then the production policy
    API. It neither replaces authorization nor delays/pauses any runtime task.
    """
    original = world.app.sessions.create
    configured = set()

    async def create(principal, workspace, request, **options):
        session = await original(principal, workspace, request, **options)
        if session.id not in configured and request.project_id is not None:
            policy = await policy_sql.get_policy(
                world.app.store, principal=principal, workspace=workspace, session_id=session.id,
            )
            await policy_sql.set_mode(
                world.app.store, principal=principal, workspace=workspace, session_id=session.id,
                request_key="full-run-manual-" + session.id,
                expected_revision=policy.revision, mode="manual",
            )
            configured.add(session.id)
        return session

    monkeypatch.setattr(world.app.sessions, "create", create)
    return configured


async def _launch(world, delivery_id):
    async with asyncio.timeout(60):
        while True:
            row = await world.app.store.work_read(lambda conn: conn.scalar(select(
                execution_deliveries.c.turn_id,
            ).where(execution_deliveries.c.delivery_id == delivery_id)))
            if row is not None:
                turn = await session_sql.get_turn(world.app.store, row)
                if turn.run_id is not None:
                    return turn
            assert world.app.collaboration.execution.failure is None
            await asyncio.sleep(0.02)


async def _all_events(world, run_id):
    events = []
    cursor = 0
    while True:
        page = await world.app.service.events(run_id, from_seq=cursor)
        events.extend(page)
        if len(page) < 64:
            return events
        cursor = page[-1].seq + 1


async def _approval_or_terminal(world, run_id):
    async with asyncio.timeout(60):
        while True:
            view = await world.app.service.get(run_id)
            if view.status == "awaiting":
                events = await _all_events(world, run_id)
                replies = {event.data.get("request_id") for event in events
                           if event.kind == "approval_reply"}
                pending = [event.data for event in events if event.kind == "approval_request"
                           and event.data["request_id"] not in replies]
                if pending:
                    checkpoint = await world.app.store.read_checkpoint(run_id)
                    assert checkpoint is not None
                    return pending[-1]
            if view.status in {"completed", "failed", "aborted", "interrupted"}:
                return view
            await asyncio.sleep(0.02)


async def _approve(world, session_id, turn_id, pending, *, key):
    view = await world.app.sessions.get(world.actor, world.workspace, session_id)
    await world.app.sessions.control(
        world.actor, world.workspace, session_id, "approval",
        ControlRequest(request_key=key, expected_revision=view.revision),
        turn_id=turn_id, request_id=pending["request_id"],
        approval=ApprovalReply(
            request_key=key, call_id=pending["call_id"], tool_hash=pending["tool_hash"],
            arguments_hash=pending["arguments_hash"], allow=True,
        ),
    )


async def _finish_approvals(world, turn, *, prefix):
    approved = []
    async with asyncio.timeout(90):
        while True:
            value = await _approval_or_terminal(world, turn.run_id)
            if not isinstance(value, dict):
                events = await _all_events(world, turn.run_id)
                assert value.status == "completed", {
                    "run": value.model_dump(mode="json"),
                    "events": [(event.kind, event.data) for event in events][-15:],
                }
                return approved
            approved.append(value)
            await _approve(
                world, turn.session_id, turn.id, value,
                key=prefix + "-" + str(len(approved)),
            )


async def _preparation(world, delivery_id):
    async def read(conn):
        segment_id = await conn.scalar(select(execution_deliveries.c.segment_id).where(
            execution_deliveries.c.delivery_id == delivery_id,
        ))
        return (await conn.execute(select(peer_workspace_preparations).where(
            peer_workspace_preparations.c.segment_id == segment_id,
        ))).mappings().one()
    return await world.app.store.work_read(read)


async def _action_turn(world, action_id):
    async with asyncio.timeout(60):
        while True:
            row = await world.app.store.work_read(lambda conn: conn.scalar(select(
                peer_workspace_actions.c.operation_turn_id,
            ).where(peer_workspace_actions.c.id == action_id)))
            if row is not None:
                turn = await session_sql.get_turn(world.app.store, row)
                if turn.run_id is not None:
                    return turn
            await asyncio.sleep(0.02)


@pytest.mark.parametrize("kind", ["integrate", "discard"])
async def test_peer_isolated_real_bootstrap_write_collect_and_control_run(
    tmp_path, monkeypatch, kind,
):
    model = WriteOnce()
    async with environment_application(tmp_path, monkeypatch, model, sandbox=True) as world:
        root = await _ready(world)
        manual_sessions = _manual_before_submit(world, monkeypatch)
        grant = await open_room(world.app, world.actor, world.workspace, world.project)
        execution = world.app.collaboration.execution
        assert execution.workspace_host is not None
        request = PeerWorkspaceSelectionRequest(
            request_key="choose-isolated", expected_revision=0, mode="isolated",
            access="write", reason="independent edit",
        )
        selection = await execution.set_workspace_selection(grant, "room", "alpha", request)
        assert (await execution.workspace_selection(grant, "room", "alpha")) == selection
        accepted = await send(
            world.app, grant, "peer-input", "room", targets=("alpha",), text="edit value.txt",
        )
        delivery_id = accepted.deliveries[0].id
        turn = await _launch(world, delivery_id)
        assert turn.session_id in manual_sessions
        pending = await _approval_or_terminal(world, turn.run_id)
        assert isinstance(pending, dict), pending
        assert pending["name"] == "shell" and pending["call_id"] == "bootstrap-" + turn.run_id
        assert model.calls == 0
        assert world.port.requests == []
        assert (root / "value.txt").read_text(encoding="utf-8") == SOURCE
        checkpoint = await world.app.store.read_checkpoint(turn.run_id)
        assert checkpoint[0]["format"] == "isolated-bootstrap/1"
        await _approve(world, turn.session_id, turn.id, pending, key="approve-bootstrap")
        approvals = await _finish_approvals(world, turn, prefix="approve-peer-write")
        assert any(item["name"] == "write" for item in approvals)
        await wait_delivery(delivery_id, world.app)
        record = await _preparation(world, delivery_id)
        assert record["state"] == "ready" and record["run_id"] == turn.run_id
        assert record["last_write_revision"] > 0 and record["clean_write_revision"] is None
        directory = record["intent"]["assignment"]["directory"]
        assert (root / directory / "value.txt").read_text(encoding="utf-8") == RESULT
        assert (root / "value.txt").read_text(encoding="utf-8") == SOURCE
        events = await world.app.service.events(turn.run_id)
        prepared = [event for event in events if event.kind == "workspace_prepared"]
        assert len(prepared) == 1 and prepared[0].data["directory"] == directory
        bootstrap_processes = [item for item in world.port.requests
                               if item.operation_id == "op-bootstrap-" + turn.run_id]
        assert len(bootstrap_processes) == 1
        receipt = await world.app.store.work_read(lambda conn: conn.scalar(select(
            development_operations.c.receipt,
        ).where(development_operations.c.operation_id == "op-bootstrap-" + turn.run_id)))
        assert receipt["state"] == "completed"
        assert receipt["identity"]["ownership"]["run_id"] == turn.run_id
        assert receipt["identity"]["environment"]["project_id"] == world.project
        artifact = await execution.collect_workspace_artifact(
            grant, delivery_id, request_key="collect-once",
            expected_preparation_revision=record["revision"],
        )
        assert [change.path for change in artifact.patch.changes] == ["value.txt"]
        assert artifact.patch.changes[0].content == RESULT
        before_control = model.calls
        action_request = PeerWorkspaceActionRequest(
            request_key="explicit-" + kind, artifact_id=artifact.id, kind=kind,
            expected_patch_fingerprint=artifact.patch.fingerprint,
            expected_write_revision=artifact.write_revision,
        )
        action = await execution.artifact_operation(grant, delivery_id, action_request)
        control = await _action_turn(world, action.id)
        assert control.session_id != turn.session_id
        assert control.run_id != turn.run_id and control.session_id in manual_sessions
        pending_action = await _approval_or_terminal(world, control.run_id)
        assert isinstance(pending_action, dict), pending_action
        assert pending_action["name"] == "workspace_action"
        assert pending_action["arguments"]["patch_fingerprint"] == artifact.patch.fingerprint
        assert (root / "value.txt").read_text(encoding="utf-8") == SOURCE
        assert (root / directory / "value.txt").read_text(encoding="utf-8") == RESULT
        assert model.calls == before_control
        await _approve(
            world, control.session_id, control.id, pending_action, key="approve-action",
        )
        await _finish_approvals(world, control, prefix="approve-action-file")
        result = await execution.workspace_action(grant, action.id)
        assert result.state == "completed", result
        assert (result.operation_session_id, result.operation_turn_id, result.operation_run_id) == (
            control.session_id, control.id, control.run_id,
        )
        control_events = await world.app.service.events(control.run_id)
        assert not any(event.kind == "model_start" for event in control_events)
        assert any(event.kind == "workspace_action_result" for event in control_events)
        assert model.calls == before_control
        if kind == "integrate":
            assert result.outcome.state == "integrated"
            assert result.outcome.applied == ("value.txt",)
            assert (root / "value.txt").read_text(encoding="utf-8") == RESULT
        else:
            assert result.removed_files == 1
            assert not (root / directory / "value.txt").exists()
            assert (root / "value.txt").read_text(encoding="utf-8") == SOURCE
        requests_after = len(world.port.requests)
        replay = await execution.artifact_operation(grant, delivery_id, action_request)
        assert replay.id == result.id and replay.state == "completed"
        assert len(world.port.requests) == requests_after and model.calls == before_control


async def test_readonly_isolated_peer_rejects_native_write_without_source_mutation(
    tmp_path, monkeypatch,
):
    model = WriteOnce()
    async with environment_application(tmp_path, monkeypatch, model, sandbox=True) as world:
        root = await _ready(world)
        _manual_before_submit(world, monkeypatch)
        grant = await open_room(world.app, world.actor, world.workspace, world.project)
        execution = world.app.collaboration.execution
        await execution.set_workspace_selection(
            grant, "room", "alpha", PeerWorkspaceSelectionRequest(
                request_key="readonly-isolated", expected_revision=0, mode="isolated",
                access="read", reason="inspect an independent snapshot",
            ),
        )
        accepted = await send(
            world.app, grant, "readonly-input", "room", targets=("alpha",), text="try write",
        )
        turn = await _launch(world, accepted.deliveries[0].id)
        pending = await _approval_or_terminal(world, turn.run_id)
        assert isinstance(pending, dict) and pending["call_id"] == "bootstrap-" + turn.run_id
        await _approve(world, turn.session_id, turn.id, pending, key="approve-readonly-copy")
        async with asyncio.timeout(60):
            while True:
                view = await world.app.service.get(turn.run_id)
                if view.status in {"completed", "failed", "aborted", "interrupted"}:
                    break
                events = await world.app.service.events(turn.run_id)
                assert not any(
                    event.kind == "approval_request" and event.data.get("name") == "write"
                    for event in events
                ), "read-only write must be denied before approval"
                await asyncio.sleep(0.02)
        record = await _preparation(world, accepted.deliveries[0].id)
        directory = record["intent"]["assignment"]["directory"]
        assert (root / "value.txt").read_text(encoding="utf-8") == SOURCE
        assert (root / directory / "value.txt").read_text(encoding="utf-8") == SOURCE
        events = await world.app.service.events(turn.run_id)
        assert view.status == "failed" and view.code == "permission_denied", view
        assert model.calls > 0 and record["state"] == "ready"
        assert record["workspace_binding"]["access"] == "read"
        assert not any(event.kind == "tool_intent"
                       and event.data.get("call_id") != "bootstrap-" + turn.run_id
                       for event in events)
        assert not any(event.kind == "approval_request" and event.data.get("name") == "write"
                       for event in events)
        ends = [event.data for event in events
                if event.kind == "tool_end" and event.data.get("name") == "write"]
        assert all(item["executor_started"] is False and item["status"] in {"denied", "failed"}
                   for item in ends)
        assert all(item.operation_id == "op-bootstrap-" + turn.run_id
                   for item in world.port.requests)


async def test_no_project_isolated_selection_never_starts_bootstrap_or_model(tmp_path, monkeypatch):
    model = WriteOnce()
    async with environment_application(tmp_path, monkeypatch, model, sandbox=True) as world:
        # A different ready/default-capable project must not become an implicit grant.
        await _ready(world)
        grant = await open_room(world.app, world.actor, world.workspace, None)
        execution = world.app.collaboration.execution
        await execution.set_workspace_selection(
            grant, "room", "alpha", PeerWorkspaceSelectionRequest(
                request_key="no-project-isolated", expected_revision=0, mode="isolated",
                access="write", reason="must not borrow an account project",
            ),
        )
        accepted = await send(
            world.app, grant, "no-project-input", "room", targets=("alpha",), text="try isolated",
        )
        result = await wait_delivery(accepted.deliveries[0].id, world.app, status="failed")
        assert result["code"] in {"permission_denied", "workspace_contract_required"}
        assert model.calls == 0 and world.port.requests == []
        assert await world.app.store.work_read(lambda conn: conn.scalar(select(
            execution_deliveries.c.turn_id,
        ).where(execution_deliveries.c.delivery_id == result["id"]))) is None
