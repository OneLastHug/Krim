"""Partial integrate recovery and unknown-action disposition on the real stack.

Only the existing ``environment_application``/``LocalExecutionPort`` fixture
replaces container transport; grants, approvals, the file worker, operation
receipts and resource coordination stay real. The offline provider scripts the
peer model only.

Test 1 runs a real integrate whose FIRST change (a.txt) is applied through the
approved native file worker and whose SECOND change (b.txt) is rejected by a
deterministic narrow fault injection that raises ``sandbox_limit`` at the
``DevelopmentActionPort.write`` boundary BEFORE any admission or effect — this
is an injected deterministic refusal, NOT a crash simulation, and it fabricates
no unknown receipt. The failed outcome (applied=a.txt, pending=b.txt) then
drives a remainder collect that must deliver only b.txt, bound to the failed
action; a new explicitly approved action applies exactly that remainder. The
old action request replays as its recorded failure and never re-dispatches.

Test 2 seeds (declared test-only SQL seed, not a crash simulation) an unknown
terminal action: the real parked control run is denied through the approval
API (no dispatch, no finish call), an active resource row is inserted, and
``finish_action`` must refuse until quiet, then close only the blocking
ownership while keeping the action row ``unknown`` and never re-dispatching
the original operation.
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, insert, select, update
from test_collaboration_e2e_authority import send, wait_delivery
from test_execution_environment_resolution import environment_application, open_room
from test_peer_workspace_full_run import (
    _action_turn,
    _approval_or_terminal,
    _approve,
    _launch,
    _manual_before_submit,
    _preparation,
    _ready,
)

from krim_agent.collaboration.execution.workspace_contracts import (
    PeerWorkspaceActionRequest,
    PeerWorkspaceSelectionRequest,
)
from krim_agent.collaboration.workspaces.action_port import DevelopmentActionPort
from krim_agent.contracts import ApprovalReply, ServiceError
from krim_agent.providers.types import ModelText, ModelToolCall
from krim_agent.sessions.types import ControlRequest
from krim_agent.storage.collaboration_resource_models import collaboration_resource_requests
from krim_agent.storage.peer_workspace_models import peer_workspace_actions

SOURCE = "source-before\n"
A_TXT = "alpha-change\n"
B_TXT = "beta-change\n"


class TwoWrites:
    """Offline peer model: write a.txt, then b.txt, then finish."""

    def __init__(self):
        self.calls = 0

    async def stream(self, messages, tools):
        self.calls += 1
        seen_tool = any(message.role == "tool" for message in messages)
        if self.calls == 1:
            assert not seen_tool
            yield ModelToolCall(id="peer-a", name="write", arguments={
                "path": "a.txt", "content": A_TXT,
            })
        elif self.calls == 2:
            assert seen_tool
            yield ModelToolCall(id="peer-b", name="write", arguments={
                "path": "b.txt", "content": B_TXT,
            })
        else:
            yield ModelText(text="copy ready")

    async def close(self):
        pass


class OneWriteThenQuiet:
    """Offline peer model: one copy write, then plain text; call 3 may hold."""

    def __init__(self, hold_call3: asyncio.Event | None = None):
        self.calls = 0
        self.hold = hold_call3

    async def stream(self, messages, tools):
        names = {tool["name"] for tool in tools}
        if names and names <= {
            "collab_work_mode_status", "collab_workspace_status", "collab_workspace_collect",
            "collab_workspace_integrate", "collab_workspace_discard", "collab_workspace_action",
            "ask_user",
        }:
            yield ModelText(text="Read-only consumer finished without changing the copy.")
            return
        self.calls += 1
        seen_tool = any(message.role == "tool" for message in messages)
        if self.calls == 1:
            assert not seen_tool
            yield ModelToolCall(id="peer-copy", name="write", arguments={
                "path": "value.txt", "content": A_TXT,
            })
        else:
            if self.calls == 3 and self.hold is not None:
                await asyncio.wait_for(self.hold.wait(), 120)
            yield ModelText(text="done")

    async def close(self):
        pass


async def _isolated_copy(tmp_path, monkeypatch, provider, *, request_key):
    """Real bootstrap + peer copy writes; yields the prepared world once."""
    async with environment_application(tmp_path, monkeypatch, provider, sandbox=True) as world:
        root = await _ready(world)
        _manual_before_submit(world, monkeypatch)
        grant = await open_room(world.app, world.actor, world.workspace, world.project)
        execution = world.app.collaboration.execution
        await execution.set_workspace_selection(
            grant, "room", "alpha", PeerWorkspaceSelectionRequest(
                request_key=request_key, expected_revision=0, mode="isolated",
                access="write", reason="partial action recovery coverage",
            ),
        )
        accepted = await send(
            world.app, grant, request_key + "-input", "room",
            targets=("alpha",), text="edit the copy",
        )
        delivery_id = accepted.deliveries[0].id
        turn = await _launch(world, delivery_id)
        pending = await _approval_or_terminal(world, turn.run_id)
        assert isinstance(pending, dict) and pending["call_id"] == "bootstrap-" + turn.run_id
        await _approve(world, turn.session_id, turn.id, pending, key="approve-bootstrap")
        approved = []
        async with asyncio.timeout(90):
            while True:
                value = await _approval_or_terminal(world, turn.run_id)
                if not isinstance(value, dict):
                    assert value.status == "completed", value
                    break
                approved.append(value)
                await _approve(
                    world, turn.session_id, turn.id, value,
                    key="approve-peer-" + str(len(approved)),
                )
        await wait_delivery(delivery_id, world.app)
        yield SimpleNamespace(
            world=world, root=root, grant=grant, execution=execution,
            delivery_id=delivery_id, turn=turn, approved=approved,
        )


def _mutation_requests(world, needle):
    """Terminal submits whose payload mentions ``needle``, bootstrap excluded."""
    found = []
    for request in world.port.requests:
        if request.operation_id.startswith("op-bootstrap-"):
            continue
        if needle in json.dumps(request.model_dump(mode="json")):
            found.append(request)
    return found


async def _action_row(world, action_id):
    async def read(conn):
        return (await conn.execute(select(peer_workspace_actions).where(
            peer_workspace_actions.c.id == action_id,
        ))).mappings().one()

    return await world.app.store.work_read(read)


async def _seed_unknown(world, action_id, control_run_id):
    async def write(conn):
        await conn.execute(update(peer_workspace_actions).where(
            peer_workspace_actions.c.id == action_id,
        ).values(state="unknown"))
        await conn.execute(insert(collaboration_resource_requests).values(
            id="unknown-block", owner_run_id=control_run_id,
            request_key="unknown-test", request_hash="0" * 64,
            claim={"request_key": "unknown-test", "owner_run_id": control_run_id,
                   "producer_epoch": 1, "locks": []},
            checks=[], status="job", lease_epoch=1, expires_at=None,
            wait_expires_at=None, job_id="development:unknown-test",
            created_at=1.0, updated_at=1.0,
        ))

    await world.app.store._write(write)


async def _run_action(state, delivery_id, request, *, prefix):
    """Schedule one explicit action and drive its real approval parks."""
    world = state.world
    action = await state.execution.artifact_operation(state.grant, delivery_id, request)
    control = await _action_turn(world, action.id)
    approved = []
    async with asyncio.timeout(90):
        while True:
            value = await _approval_or_terminal(world, control.run_id)
            if not isinstance(value, dict):
                return action, control, value, approved
            approved.append(value)
            await _approve(
                world, control.session_id, control.id, value,
                key=prefix + "-" + str(len(approved)),
            )


@pytest.mark.parametrize("changed", [False, True])
async def test_partial_integrate_collects_verified_remainder_and_applies_it_once(
    tmp_path, monkeypatch, changed,
):
    provider = TwoWrites()
    injected = {"raised": False}
    source_writes = []

    async def injected_write(self, project_id, path, content, *, expected_sha256=None):
        if path == "b.txt" and not injected["raised"]:
            # Deterministic narrow fault BEFORE admission/effect: no fake
            # unknown receipt, no fabricated execution fact. This is an
            # injected refusal, not a crash reproduction.
            injected["raised"] = True
            raise ServiceError("sandbox_limit", 429)
        result = await original_write(self, project_id, path, content,
                                      expected_sha256=expected_sha256)
        source_writes.append(path)
        return result

    original_write = DevelopmentActionPort.write
    monkeypatch.setattr(DevelopmentActionPort, "write", injected_write)

    async for state in _isolated_copy(tmp_path, monkeypatch, provider,
                                      request_key="partial-isolated"):
        world, root = state.world, state.root
        grant, execution = state.grant, state.execution
        delivery_id = state.delivery_id

        record = await _preparation(world, delivery_id)
        directory = record["intent"]["assignment"]["directory"]
        copy = root / directory
        assert (copy / "a.txt").read_text(encoding="utf-8") == A_TXT
        assert (copy / "b.txt").read_text(encoding="utf-8") == B_TXT
        assert (root / "value.txt").read_text(encoding="utf-8") == SOURCE
        assert not (root / "a.txt").exists() and not (root / "b.txt").exists()

        artifact1 = await execution.collect_workspace_artifact(
            grant, delivery_id, request_key="collect-full",
            expected_preparation_revision=record["revision"],
        )
        assert [change.path for change in artifact1.patch.changes] == ["a.txt", "b.txt"]

        action_request_1 = PeerWorkspaceActionRequest(
            request_key="integrate-partial", artifact_id=artifact1.id, kind="integrate",
            expected_patch_fingerprint=artifact1.patch.fingerprint,
            expected_write_revision=artifact1.write_revision,
        )
        action1, control1, terminal1, approved1 = await _run_action(
            state, delivery_id, action_request_1, prefix="approve-action1",
        )
        assert injected["raised"] is True
        # The fixed host step completed recording a partial business failure;
        # the action outcome below, not Run completion, reports integration.
        assert terminal1.status == "completed", terminal1
        assert [item["name"] for item in approved1] == ["workspace_action"]
        assert source_writes == ["a.txt"]

        result1 = await execution.workspace_action(grant, action1.id)
        assert result1.state == "failed", result1
        assert result1.outcome is not None
        assert result1.outcome.state == "failed"
        assert result1.outcome.applied == ("a.txt",)
        assert result1.outcome.pending == ("b.txt",)
        assert result1.outcome.code == "sandbox_limit"
        # A's confirmed write survives in the source; B never landed.
        assert (root / "a.txt").read_text(encoding="utf-8") == A_TXT
        assert not (root / "b.txt").exists()
        assert (copy / "a.txt").read_text(encoding="utf-8") == A_TXT

        record = await _preparation(world, delivery_id)
        assert record["state"] == "ready" and record["active_action_id"] is None

        # A repeated identical request replays the recorded failure: no new
        # control run, no new terminal submit, no re-apply of A.
        requests_before_replay = len(world.port.requests)
        replay = await execution.artifact_operation(grant, delivery_id, action_request_1)
        assert replay.id == action1.id and replay.state == "failed"
        assert len(world.port.requests) == requests_before_replay
        assert source_writes.count("a.txt") == 1

        expected_b = B_TXT
        if changed:
            # Independent authorized changes after the partial action require a
            # new review of today's full diff, rather than the old remainder.
            (root / "a.txt").write_text("external-a\n", encoding="utf-8")
            expected_b = "repaired-b\n"
            (copy / "b.txt").write_text(expected_b, encoding="utf-8")
        artifact2 = await execution.collect_workspace_artifact(
            grant, delivery_id, request_key="collect-remainder",
            expected_preparation_revision=record["revision"],
        )
        assert [change.path for change in artifact2.patch.changes] == (
            ["a.txt", "b.txt"] if changed else ["b.txt"]
        )
        assert artifact2.recovery_kind == ("review_current" if changed else "remaining")
        change = next(item for item in artifact2.patch.changes if item.path == "b.txt")
        assert change.content == expected_b and change.kind == "added"
        assert artifact2.recovery_from_action_id == action1.id
        assert artifact2.recovery_baseline is not None
        assert (artifact2.recovery_baseline.fingerprint
                != record["intent"]["baseline"]["fingerprint"])

        action_request_2 = PeerWorkspaceActionRequest(
            request_key="integrate-remainder", artifact_id=artifact2.id, kind="integrate",
            expected_patch_fingerprint=artifact2.patch.fingerprint,
            expected_write_revision=artifact2.write_revision,
        )
        action2, control2, terminal2, approved2 = await _run_action(
            state, delivery_id, action_request_2, prefix="approve-action2",
        )
        assert terminal2.status == "completed", terminal2
        assert [item["name"] for item in approved2] == ["workspace_action"]
        result2 = await execution.workspace_action(grant, action2.id)
        assert result2.state == "completed" and result2.outcome.state == "integrated"
        assert result2.outcome.applied == (("a.txt", "b.txt") if changed else ("b.txt",))

        # A was written exactly once (its request count did not grow); B's
        # remainder write added exactly one b.txt submit.
        assert source_writes.count("a.txt") == (2 if changed else 1)
        assert source_writes == (["a.txt", "a.txt", "b.txt"] if changed else ["a.txt", "b.txt"])
        assert len(world.port.requests) == requests_before_replay + (2 if changed else 1)
        assert (root / "a.txt").read_text(encoding="utf-8") == A_TXT
        assert (root / "b.txt").read_text(encoding="utf-8") == expected_b
        assert (root / "value.txt").read_text(encoding="utf-8") == SOURCE
        assert (copy / "a.txt").read_text(encoding="utf-8") == A_TXT
        assert (copy / "b.txt").read_text(encoding="utf-8") == expected_b


async def test_unknown_action_disposition_requires_quiet_and_never_redispatches(
    tmp_path, monkeypatch,
):
    hold = asyncio.Event()
    provider = OneWriteThenQuiet(hold_call3=hold)
    async for state in _isolated_copy(tmp_path, monkeypatch, provider,
                                      request_key="unknown-isolated"):
        world, grant, execution = state.world, state.grant, state.execution
        delivery_id = state.delivery_id

        record = await _preparation(world, delivery_id)
        artifact = await execution.collect_workspace_artifact(
            grant, delivery_id, request_key="collect-unknown",
            expected_preparation_revision=record["revision"],
        )
        request = PeerWorkspaceActionRequest(
            request_key="integrate-unknown", artifact_id=artifact.id, kind="integrate",
            expected_patch_fingerprint=artifact.patch.fingerprint,
            expected_write_revision=artifact.write_revision,
        )
        action = await execution.artifact_operation(grant, delivery_id, request)
        control = await _action_turn(world, action.id)

        pending = await _approval_or_terminal(world, control.run_id)
        assert isinstance(pending, dict)
        row = await _action_row(world, action.id)
        assert row["operation_run_id"] == control.run_id
        # Declared test-only seed of the terminal-unknown fact (the real
        # unknown paths are covered by the action-runner matrix).
        await _seed_unknown(world, action.id, control.run_id)

        # Deny the parked outer approval through the real API: the control run
        # fails without entering the runner, so nothing is dispatched and the
        # seeded unknown row keeps its blocking ownership.
        view = await world.app.sessions.get(world.actor, world.workspace, control.session_id)
        await world.app.sessions.control(
            world.actor, world.workspace, control.session_id, "approval",
            ControlRequest(request_key="deny-unknown", expected_revision=view.revision),
            turn_id=control.id, request_id=pending["request_id"],
            approval=ApprovalReply(
                request_key="deny-unknown", call_id=pending["call_id"],
                tool_hash=pending["tool_hash"], arguments_hash=pending["arguments_hash"],
                allow=False,
            ),
        )
        async with asyncio.timeout(60):
            while True:
                view = await world.app.service.get(control.run_id)
                if view.status in {"completed", "failed", "aborted", "interrupted"}:
                    break
                await asyncio.sleep(0.02)
        assert view.status == "failed" and view.code == "execution_unknown"
        row = await _action_row(world, action.id)
        assert row["state"] == "unknown" and row["operation_run_id"] == control.run_id
        record = await _preparation(world, delivery_id)
        assert record["active_action_id"] == action.id
        revision = record["revision"]
        assert not [item for item in world.port.requests
                    if item.operation_id.startswith("op-wsfile-")]

        # A later authorized message on the same segment carries the live
        # delivery authority that finish_action rechecks; its provider step
        # holds until disposition is done.
        later = await send(
            world.app, grant, "unknown-continue", "room",
            targets=("alpha",), text="continue",
        )
        later_turn = await _launch(world, later.deliveries[0].id)
        recovery = world.app.collaboration.workspace_recovery

        try:
            await recovery.finish_action(later_turn.run_id, action.id, revision)
            raise AssertionError("active resource must block disposition")
        except ServiceError as error:
            assert error.code == "workspace_busy", error.code

        async def release(conn):
            await conn.execute(delete(collaboration_resource_requests).where(
                collaboration_resource_requests.c.id == "unknown-block",
            ))

        await world.app.store._write(release)
        closed = await recovery.finish_action(later_turn.run_id, action.id, revision)
        assert closed["closed"] is True and closed["replayed"] is False
        row = await _action_row(world, action.id)
        assert row["state"] == "unknown"  # the unknown fact itself is preserved
        assert row["operation_run_id"] == control.run_id
        record = await _preparation(world, delivery_id)
        assert record["active_action_id"] is None
        assert record["revision"] == revision + 1
        assert record["receipt"]["closed_action_id"] == action.id

        replayed = await recovery.finish_action(later_turn.run_id, action.id, revision)
        assert replayed["closed"] is True and replayed["replayed"] is True

        # The original operation was never dispatched and is not re-dispatched
        # by the disposition.
        assert not [item for item in world.port.requests
                    if item.operation_id.startswith("op-wsfile-")]
        hold.set()
        async with asyncio.timeout(60):
            while True:
                later_view = await world.app.service.get(later_turn.run_id)
                if later_view.status in {"completed", "failed", "aborted", "interrupted"}:
                    break
                await asyncio.sleep(0.02)
        assert later_view.status == "completed", later_view
        await wait_delivery(later.deliveries[0].id, world.app)
        record = await _preparation(world, delivery_id)
        current_artifact = await execution.collect_workspace_artifact(
            grant, delivery_id, request_key="collect-after-unknown",
            expected_preparation_revision=record["revision"],
        )
        assert current_artifact.recovery_kind == "review_current"
        assert current_artifact.recovery_from_action_id == action.id
        assert (await execution.workspace_action(grant, action.id)).state == "unknown"
        assert not [item for item in world.port.requests
                    if item.operation_id.startswith("op-wsfile-")]
