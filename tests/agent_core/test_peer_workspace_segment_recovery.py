"""Post-consumer segment rejoin carries the unknown-action disposition (N05).

Real stack: after the writer finishes a dirty isolated copy, the dispatcher
admits the read-only consumer continuation on its own segment and moves
``threads.current_segment_id`` there. These regressions prove that a follow-up
authorized delivery whose preparation is still in a recovery state — ready with
an active unknown action, or failed/unknown — rebinds to the SAME writer segment
and session through the durable consumer→source reservation (both the preset
isolated and the propose→continuation writer whose frozen key embeds the
continuation), that the recovery run receives the restricted recovery descriptor
and keeps it after the disposition (repeated start, write stays denied), and
that production ``finish_action`` closes the blocking ownership exactly once on
that live run. Selection drift still starts a new segment.
"""
from __future__ import annotations

import asyncio
import hashlib

import pytest
from sqlalchemy import select, update
from test_collaboration_e2e_authority import send, wait_delivery
from test_execution_environment_resolution import environment_application, open_room
from test_peer_workspace_full_run import (
    RESULT,
    SOURCE,
    _action_turn,
    _approval_or_terminal,
    _approve,
    _finish_approvals,
    _launch,
    _manual_before_submit,
    _ready,
)
from test_work_mode_lifecycle_integration import addressed_message

from krim_agent.collaboration.execution.workspace_contracts import (
    PeerWorkspaceActionRequest,
    PeerWorkspaceSelectionRequest,
)
from krim_agent.contracts import ApprovalReply, ServiceError, encoded
from krim_agent.providers.types import ModelText, ModelToolCall
from krim_agent.sessions.types import ControlRequest
from krim_agent.storage import sessions as session_sql
from krim_agent.storage.collaboration_execution_models import (
    execution_segments,
    execution_threads,
)
from krim_agent.storage.peer_workspace_models import peer_workspace_actions
from krim_agent.tools.core import Invocation
from krim_agent.tools.session import SessionToolScope

_REVIEW_TOOLS = {
    "collab_work_mode_status", "collab_workspace_status", "collab_workspace_collect",
    "collab_workspace_integrate", "collab_workspace_discard", "collab_workspace_action",
    "ask_user",
}
_PLANNER_TOOLS = {
    "read", "list", "find", "search", "collab_work_mode_status", "collab_propose_work_mode",
}


class SegmentScript:
    """Optional planner propose; writer writes once; consumer/later turns text."""

    def __init__(self, hold_later: asyncio.Event | None = None, propose: bool = False):
        self.propose = propose
        self.planner_calls = 0
        self.writer_calls = 0
        self.consumer_calls = 0
        self.hold = hold_later
        self.recovery_ready = asyncio.Event()

    async def stream(self, messages, tools):
        names = {tool["name"] for tool in tools}
        if self.consumer_calls and self.hold is not None:
            self.recovery_ready.set()
            await asyncio.wait_for(self.hold.wait(), 120)
            yield ModelText(text="Recovery turn finished.")
            return
        if self.propose and not self.planner_calls:
            assert names <= _PLANNER_TOOLS and "collab_propose_work_mode" in names, names
            self.planner_calls += 1
            yield ModelToolCall(
                id="segment-plan-isolated", name="collab_propose_work_mode", arguments={
                    "request_key": "segment-recovery-plan",
                    "source_message_id": addressed_message(messages),
                    "expected_selection_revision": 0, "suggested_mode": "isolated",
                    "reason": "Prove post-consumer recovery rejoin.",
                },
            )
            return
        if "write" in names and self.consumer_calls == 0:
            self.writer_calls += 1
            if self.writer_calls == 1:
                yield ModelToolCall(id="segment-writer-write", name="write", arguments={
                    "path": "value.txt", "content": RESULT,
                    "expected_sha256": hashlib.sha256(SOURCE.encode()).hexdigest(),
                })
                return
            yield ModelText(text="Writer finished.")
            return
        if names and names <= _REVIEW_TOOLS:
            self.consumer_calls += 1
            yield ModelText(text="Read-only consumer has nothing to request.")
            return
        if self.hold is not None:
            await asyncio.wait_for(self.hold.wait(), 120)
        yield ModelText(text="Recovery turn finished.")

    async def close(self):
        return None


async def _phases(world, delivery_id):
    from krim_agent.collaboration.execution import phases

    return await world.app.store.work_read(lambda conn: phases.history(conn, delivery_id))


async def _phase_turn(world, delivery_id, phase_number):
    async with asyncio.timeout(60):
        while True:
            history = await _phases(world, delivery_id)
            matches = [phase for phase in history if phase["phase"] == phase_number]
            if matches and matches[0]["run_id"] is not None:
                return await session_sql.get_turn(world.app.store, matches[0]["turn_id"])
            assert world.app.collaboration.execution.failure is None
            if history and history[-1]["status"] in {"failed", "cancelled"}:
                raise AssertionError(history)
            await asyncio.sleep(0.02)


async def _consumer_turn(world, delivery_id):
    return await _phase_turn(world, delivery_id, 2)


async def _thread_pointer(world, segment_id):
    async def read(conn):
        thread_id = await conn.scalar(select(execution_segments.c.thread_id).where(
            execution_segments.c.id == segment_id,
        ))
        return await conn.scalar(select(execution_threads.c.current_segment_id).where(
            execution_threads.c.id == thread_id,
        ))

    return await world.app.store.work_read(read)


async def _segment_preparation(world, segment_id):
    from krim_agent.storage.peer_workspace_models import peer_workspace_preparations

    async def read(conn):
        return (await conn.execute(select(peer_workspace_preparations).where(
            peer_workspace_preparations.c.segment_id == segment_id,
        ))).mappings().one()

    return await world.app.store.work_read(read)


async def _action_row(world, action_id):
    async def read(conn):
        return (await conn.execute(select(peer_workspace_actions).where(
            peer_workspace_actions.c.id == action_id,
        ))).mappings().one()

    return await world.app.store.work_read(read)


async def _seed_unknown(world, action_id):
    """Declared test-only seed of the terminal-unknown fact; nothing dispatches."""

    async def write(conn):
        await conn.execute(update(peer_workspace_actions).where(
            peer_workspace_actions.c.id == action_id,
        ).values(state="unknown"))

    await world.app.store._write(write)


async def _run_writer(world, grant, *, input_key, text, propose):
    if not propose:
        await world.app.collaboration.execution.set_workspace_selection(
            grant, "room", "alpha", PeerWorkspaceSelectionRequest(
                request_key=input_key + "-isolated", expected_revision=0,
                mode="isolated", access="write", reason="Exercise the preset isolated path.",
            ),
        )
    accepted = await send(world.app, grant, input_key, "room",
                          targets=("alpha",), text=text)
    delivery_id = accepted.deliveries[0].id
    first = await _launch(world, delivery_id)
    if propose:
        writer = await _phase_turn(world, delivery_id, 1)
        pending = await _approval_or_terminal(world, writer.run_id)
        assert isinstance(pending, dict) and pending["call_id"] == (
            "bootstrap-" + writer.run_id), pending
        await _approve(world, writer.session_id, writer.id, pending,
                       key=input_key + "-bootstrap")
        approvals = await _finish_approvals(world, writer, prefix=input_key + "-write")
        assert any(item["name"] == "write" for item in approvals)
    else:
        writer = first
        approvals = await _finish_approvals(world, writer, prefix=input_key + "-writer")
        assert any(item["name"] == "write" for item in approvals)
    consumer = await _consumer_turn(world, delivery_id)
    await wait_delivery(delivery_id, world.app)
    history = await _phases(world, delivery_id)
    return delivery_id, writer, consumer, history


async def _unknown_action(world, grant, delivery_id, writer_segment, tag):
    execution = world.app.collaboration.execution
    artifact = await execution.collect_workspace_artifact(
        grant, delivery_id, request_key=f"collect-{tag}",
        expected_preparation_revision=(await _segment_preparation(
            world, writer_segment))["revision"],
    )
    action = await execution.artifact_operation(
        grant, delivery_id, PeerWorkspaceActionRequest(
            kind="integrate", request_key=f"integrate-{tag}",
            artifact_id=artifact.id,
            expected_patch_fingerprint=artifact.patch.fingerprint,
            expected_write_revision=artifact.write_revision,
        ),
    )
    control = await _action_turn(world, action.id)
    pending = await _approval_or_terminal(world, control.run_id)
    assert isinstance(pending, dict) and pending["name"] == "workspace_action", pending
    await _seed_unknown(world, action.id)
    view = await world.app.sessions.get(world.actor, world.workspace, control.session_id)
    await world.app.sessions.control(
        world.actor, world.workspace, control.session_id, "approval",
        ControlRequest(request_key=f"deny-{tag}", expected_revision=view.revision),
        turn_id=control.id, request_id=pending["request_id"],
        approval=ApprovalReply(
            request_key=f"deny-{tag}", call_id=pending["call_id"],
            tool_hash=pending["tool_hash"], arguments_hash=pending["arguments_hash"],
            allow=False,
        ),
    )
    async with asyncio.timeout(60):
        while True:
            control_view = await world.app.service.get(control.run_id)
            if control_view.status in {"completed", "failed", "aborted", "interrupted"}:
                break
            await asyncio.sleep(0.02)
    assert control_view.status == "failed" and control_view.code == "execution_unknown"
    row = await _action_row(world, action.id)
    assert row["state"] == "unknown" and row["operation_run_id"] == control.run_id, row
    record = await _segment_preparation(world, writer_segment)
    assert record["active_action_id"] == action.id
    revision = record["revision"]  # measured after the unknown fact settled
    return action, control, revision


async def _wait_terminal(world, run_id):
    async with asyncio.timeout(60):
        while True:
            view = await world.app.service.get(run_id)
            if view.status in {"completed", "failed", "aborted", "interrupted"}:
                return view
            await asyncio.sleep(0.02)


async def _assert_disposition(world, grant, writer_segment, action, control, later_turn,
                              revision, recovery):
    closed = await recovery.finish_action(later_turn.run_id, action.id, revision)
    assert closed["closed"] is True and closed["replayed"] is False, closed
    replayed = await recovery.finish_action(later_turn.run_id, action.id, revision)
    assert replayed["closed"] is True and replayed["replayed"] is True, replayed
    row = await _action_row(world, action.id)
    assert row["state"] == "unknown" and row["operation_run_id"] == control.run_id
    record = await _segment_preparation(world, writer_segment)
    assert record["active_action_id"] is None
    assert record["revision"] == revision + 1
    assert record["receipt"]["closed_action_id"] == action.id
    assert record["receipt"]["closed_action_run_id"] == later_turn.run_id
    assert record["receipt"]["disposition_format"] == \
        "peer-workspace-action-disposition/1"
    # Repeated start keeps the restricted recovery descriptor; the dispositioned
    # context stays limited to the recovery tools until this run ends.
    again = await recovery.start(later_turn.run_id)
    assert again is not None, again
    async def read_context(conn):
        return await recovery.context_in_transaction(conn, later_turn.run_id)
    context = await world.app.store.work_read(read_context)
    assert context["dispositioned"] is True and context["tools_allowed"] is False
    assert context["active_unknown"] is False
    facts = await recovery.facts(later_turn.run_id)
    assert facts["descriptor_id"] and facts["classification"] == "unknown"
    assert facts["active_action_id"] is None
    # Behavioral guard: the dispositioned recovery run keeps the restricted
    # surface — status/recover allowed, ordinary writes denied for real.
    registry = world.app.service.bindings["target-development"].loop.executor.registry

    def scope():
        return SessionToolScope(
            world.actor, grant.workspace_id, later_turn.session_id,
            later_turn.id, later_turn.run_id, grant.project_id, lambda: None,
        )

    def call(name, arguments):
        spec = registry.get(name)
        invocation = Invocation(
            run_id=later_turn.run_id, call_id="probe-" + name, span_id="probe",
            step_index=0, name=name, arguments_json=encoded(arguments),
            tool_hash=spec.fingerprint,
        )

        async def read(conn):
            return await recovery.authorize_tool_in_transaction(
                conn, scope(), invocation, spec,
            )

        return world.app.store.work_read(read)

    assert await call("collab_workspace_status", {}) is True
    directory = record["intent"]["assignment"]["directory"]
    for name, arguments in (
        ("write", {"path": "escape.txt", "content": "x"}),
        ("write", {"path": directory + "/value.txt", "content": "x"}),
        ("shell", {"command": "echo hi"}),
    ):
        with pytest.raises(ServiceError, match="permission_denied"):
            await call(name, arguments)


async def test_direct_isolated_unknown_rejoins_writer_segment_after_consumer(
    tmp_path, monkeypatch,
):
    hold = asyncio.Event()
    model = SegmentScript(hold_later=hold)
    async with environment_application(tmp_path, monkeypatch, model, sandbox=True) as world:
        root = await _ready(world)
        _manual_before_submit(world, monkeypatch)
        grant = await open_room(world.app, world.actor, world.workspace, world.project)
        delivery_id, writer, consumer, history = await _run_writer(
            world, grant, input_key="segment-recovery-input",
            text="Edit value.txt in the selected copy.", propose=False,
        )
        writer_segment, consumer_segment = history[0]["segment_id"], history[1]["segment_id"]
        assert writer_segment != consumer_segment
        assert (await _thread_pointer(world, writer_segment)) == consumer_segment
        assert (await world.app.service.get(writer.run_id)).status == "completed"
        assert (await world.app.service.get(consumer.run_id)).status == "completed"

        action, control, revision = await _unknown_action(
            world, grant, delivery_id, writer_segment, "direct-recovery")

        later = await send(world.app, grant, "segment-recovery-continue", "room",
                           targets=("alpha",), text="检查上次的写入并收尾。")
        later_turn = await _launch(world, later.deliveries[0].id)
        later_history = await _phases(world, later.deliveries[0].id)
        assert later_history[0]["segment_id"] == writer_segment, later_history
        assert later_turn.session_id == writer.session_id
        assert later_history[0]["is_current"] is True

        await asyncio.wait_for(model.recovery_ready.wait(), 60)
        recovery = world.app.collaboration.workspace_recovery
        await _assert_disposition(world, grant, writer_segment, action, control,
                                  later_turn, revision, recovery)

        hold.set()
        later_view = await _wait_terminal(world, later_turn.run_id)
        assert later_view.status == "completed", later_view
        await wait_delivery(later.deliveries[0].id, world.app)
        final_history = await _phases(world, later.deliveries[0].id)
        assert final_history[0]["segment_id"] == writer_segment
        assert final_history[-1]["phase"] == 2
        assert (await _thread_pointer(world, writer_segment)) == final_history[-1]["segment_id"]
        assert (await _action_row(world, action.id))["state"] == "unknown"
        assert (root / "value.txt").read_text(encoding="utf-8") == SOURCE


async def test_propose_continuation_unknown_rejoins_frozen_writer_segment(
    tmp_path, monkeypatch,
):
    hold = asyncio.Event()
    model = SegmentScript(hold_later=hold, propose=True)
    async with environment_application(tmp_path, monkeypatch, model, sandbox=True) as world:
        await _ready(world)
        _manual_before_submit(world, monkeypatch)
        grant = await open_room(world.app, world.actor, world.workspace, world.project)
        assert await world.app.collaboration.execution.workspace_selection(
            grant, "room", "alpha") is None
        delivery_id, writer, consumer, history = await _run_writer(
            world, grant, input_key="segment-recovery-plan-input",
            text="Inspect value.txt and choose the appropriate workspace before editing it.",
            propose=True,
        )
        assert [phase["phase"] for phase in history] == [0, 1, 2], history
        writer_segment = history[1]["segment_id"]
        consumer_segment = history[2]["segment_id"]
        assert writer_segment != history[0]["segment_id"]
        assert (await _thread_pointer(world, writer_segment)) == consumer_segment

        action, control, revision = await _unknown_action(
            world, grant, delivery_id, writer_segment, "plan-recovery")

        later = await send(world.app, grant, "segment-recovery-plan-continue", "room",
                           targets=("alpha",), text="检查上次的写入并收尾。")
        later_turn = await _launch(world, later.deliveries[0].id)
        later_history = await _phases(world, later.deliveries[0].id)
        assert later_history[0]["segment_id"] == writer_segment, later_history
        assert later_turn.session_id == writer.session_id

        await asyncio.wait_for(model.recovery_ready.wait(), 60)
        recovery = world.app.collaboration.workspace_recovery
        await _assert_disposition(world, grant, writer_segment, action, control,
                                  later_turn, revision, recovery)

        hold.set()
        later_view = await _wait_terminal(world, later_turn.run_id)
        assert later_view.status == "completed", later_view
        await wait_delivery(later.deliveries[0].id, world.app)
        final_history = await _phases(world, later.deliveries[0].id)
        assert final_history[0]["segment_id"] == writer_segment
        assert final_history[-1]["phase"] == 2
        assert (await _thread_pointer(world, writer_segment)) == final_history[-1]["segment_id"]
        assert (await _action_row(world, action.id))["state"] == "unknown"


async def test_selection_drift_keeps_new_segment(tmp_path, monkeypatch):
    model = SegmentScript()
    async with environment_application(tmp_path, monkeypatch, model, sandbox=True) as world:
        await _ready(world)
        _manual_before_submit(world, monkeypatch)
        grant = await open_room(world.app, world.actor, world.workspace, world.project)
        delivery_id, writer, _consumer, history = await _run_writer(
            world, grant, input_key="segment-drift-input",
            text="Edit value.txt in the selected copy.", propose=False,
        )
        writer_segment, consumer_segment = history[0]["segment_id"], history[1]["segment_id"]
        execution = world.app.collaboration.execution
        record = await _segment_preparation(world, writer_segment)
        artifact = await execution.collect_workspace_artifact(
            grant, delivery_id, request_key="selection-drift-collect",
            expected_preparation_revision=record["revision"],
        )
        discard = await execution.artifact_operation(
            grant, delivery_id, PeerWorkspaceActionRequest(
                request_key="selection-drift-discard", artifact_id=artifact.id, kind="discard",
                expected_patch_fingerprint=artifact.patch.fingerprint,
                expected_write_revision=artifact.write_revision,
            ),
        )
        control = await _action_turn(world, discard.id)
        await _finish_approvals(world, control, prefix="selection-drift-discard")
        await world.app.collaboration.execution.set_workspace_selection(
            grant, "room", "alpha", PeerWorkspaceSelectionRequest(
                request_key="segment-recovery-isolated-2", expected_revision=1,
                mode="isolated", access="write", reason="Drift the selection identity.",
            ),
        )
        later = await send(world.app, grant, "segment-drift-continue", "room",
                           targets=("alpha",), text="继续任务。")
        later_turn = await _launch(world, later.deliveries[0].id)
        later_history = await _phases(world, later.deliveries[0].id)
        assert later_history[0]["segment_id"] not in {writer_segment, consumer_segment}
        assert (await _thread_pointer(world, writer_segment)) == (
            later_history[0]["segment_id"])
        pending = await _approval_or_terminal(world, later_turn.run_id)
        assert isinstance(pending, dict) and pending["call_id"] == (
            "bootstrap-" + later_turn.run_id)
        await _approve(world, later_turn.session_id, later_turn.id, pending,
                       key="drift-bootstrap")
        await _finish_approvals(world, later_turn, prefix="drift-finish")
        await wait_delivery(later.deliveries[0].id, world.app)
