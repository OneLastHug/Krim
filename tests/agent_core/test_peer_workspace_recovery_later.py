"""Cross-Run peer workspace recovery consumers on the real application.

Same-Run recovery is covered by ``test_peer_workspace_recovery.py``. This file
exercises the later consumers on the real service stack: a user-cancelled
recovery Run followed by a NEW authorized message on the same segment, the
persisted denial fence that keeps a retired ``denied_not_started`` preparation
from re-requesting the same bootstrap under new segment/run identities until
the owner explicitly changes the workspace selection, and a completed copy
whose registration bookkeeping is missing being repaired by re-registration
only — the bootstrap is never executed a second time. All authority flows
through the real approval/policy chain; the only replaced transport is the
existing LocalExecutionPort fixture. The third scenario seeds its state by
rewinding the registration columns of one real, fully registered run and says
so explicitly; it is not presented as a crash simulation.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

from sqlalchemy import select, update
from test_collaboration_e2e_authority import send
from test_execution_environment_resolution import environment_application, open_room
from test_peer_workspace_full_run import (
    _approval_or_terminal,
    _approve,
    _launch,
    _manual_before_submit,
    _preparation,
    _ready,
)
from test_peer_workspace_recovery import (
    SOURCE,
    Script,
    _deny,
    _drive,
    _settled,
    _wait_descriptor,
)

from krim_agent.collaboration.execution.workspace_contracts import PeerWorkspaceSelectionRequest
from krim_agent.contracts import TERMINAL
from krim_agent.providers.types import ModelText, ModelToolCall
from krim_agent.sessions.types import ControlRequest
from krim_agent.storage.collaboration_execution_models import execution_segments
from krim_agent.storage.collaboration_models import collab_deliveries
from krim_agent.storage.development_models import development_operations
from krim_agent.storage.models import run_events
from krim_agent.storage.peer_workspace_models import peer_workspace_preparations


async def _terminal(world, run_id):
    async with asyncio.timeout(90):
        while True:
            view = await world.app.service.get(run_id)
            if view.status in TERMINAL:
                return view
            await asyncio.sleep(0.02)


async def _delivery(world, delivery_id):
    row = None
    try:
        async with asyncio.timeout(60):
            while True:
                async def read(conn):
                    return (await conn.execute(select(collab_deliveries).where(
                        collab_deliveries.c.id == delivery_id,
                    ))).mappings().one()

                row = await world.app.store.work_read(read)
                if row["status"] in {"completed", "failed", "cancelled"}:
                    return row
                await asyncio.sleep(0.02)
    except TimeoutError:
        execution = world.app.collaboration.execution
        tasks = {key: [str(frame.f_code.co_name) + ":" + str(frame.f_lineno)
                       for frame in task.get_stack()]
                 for key, task in execution.tasks.items()}
        raise AssertionError({"delivery": dict(row) if row else None,
                              "failure": execution.failure, "tasks": tasks}) from None


async def _descriptor(world, run_id):
    async def read(conn):
        row = (await conn.execute(select(run_events).where(
            run_events.c.run_id == run_id,
            run_events.c.event_id == "peer-workspace-recovery",
        ))).mappings().first()
        return None if row is None else dict(row["data"])

    return await world.app.store.work_read(read)


async def _prepared_events(world, run_id):
    async def read(conn):
        rows = (await conn.execute(select(run_events.c.seq).where(
            run_events.c.run_id == run_id,
            run_events.c.kind == "workspace_prepared",
        ))).all()
        return len(rows)

    return await world.app.store.work_read(read)


def _bootstrap_runs(world):
    return [item for item in world.port.requests
            if item.operation_id.startswith("op-bootstrap-")]


async def _operation_state(world, run_id):
    async def read(conn):
        row = (await conn.execute(select(development_operations).where(
            development_operations.c.operation_id == "op-bootstrap-" + run_id,
        ))).mappings().first()
        return None if row is None else dict(row["receipt"])

    return await world.app.store.work_read(read)


async def _segment_workspace(world, segment_id):
    async def read(conn):
        return await conn.scalar(select(execution_segments.c.workspace).where(
            execution_segments.c.id == segment_id,
        ))

    return await world.app.store.work_read(read)


async def _segment_of(world, delivery_id):
    from krim_agent.storage.collaboration_execution_models import execution_deliveries

    async def read(conn):
        return await conn.scalar(select(execution_deliveries.c.segment_id).where(
            execution_deliveries.c.delivery_id == delivery_id,
        ))

    return await world.app.store.work_read(read)


async def _cancel_turn(world, turn, key):
    view = await world.app.sessions.get(world.actor, world.workspace, turn.session_id)
    await world.app.sessions.control(
        world.actor, world.workspace, turn.session_id, "cancel_turn",
        ControlRequest(request_key=key, expected_revision=view.revision),
        turn_id=turn.id,
    )


@asynccontextmanager
async def _denied_room(tmp_path, monkeypatch, script):
    """Deny the fixed bootstrap and wait until the same Run carries recovery."""
    async with environment_application(tmp_path, monkeypatch, script, sandbox=True) as world:
        root = await _ready(world)
        _manual_before_submit(world, monkeypatch)
        grant = await open_room(world.app, world.actor, world.workspace, world.project)
        execution = world.app.collaboration.execution
        selection = await execution.set_workspace_selection(
            grant, "room", "alpha", PeerWorkspaceSelectionRequest(
                request_key="later-isolated", expected_revision=0, mode="isolated",
                access="write", reason="later consumer coverage",
            ),
        )
        accepted = await send(
            world.app, grant, "later-input", "room", targets=("alpha",), text="edit value.txt",
        )
        delivery_id = accepted.deliveries[0].id
        turn = await _launch(world, delivery_id)
        pending = await _approval_or_terminal(world, turn.run_id)
        assert isinstance(pending, dict) and pending["call_id"] == "bootstrap-" + turn.run_id
        await _deny(world, turn.session_id, turn.id, pending, key="deny-bootstrap")
        record = await _settled(world, delivery_id)
        assert record["state"] in {"failed", "unknown"}
        descriptor = await _wait_descriptor(world, turn.run_id)
        assert descriptor["original_run_id"] == turn.run_id  # same-run recovery first
        yield SimpleNamespace(
            world=world, root=root, grant=grant, execution=execution,
            selection=selection, record=record, turn=turn, delivery=delivery_id,
            descriptor=descriptor,
        )


async def test_cancelled_recovery_run_is_taken_over_by_a_new_message(tmp_path, monkeypatch):
    gate = asyncio.Event()
    seen_run1 = {}

    async def step_held(payloads):
        await gate.wait()
        return []

    async def step_ask_status(payloads):
        # Host recovery facts arrive as a user-role host message, not a tool
        # result; the surface must be queried explicitly first.
        assert payloads == []
        return [ModelToolCall(id="status-new", name="collab_workspace_status", arguments={})]

    async def step_recover(payloads):
        facts = payloads[-1]
        assert facts["format"] == "peer-workspace-recovery-facts/1"
        assert facts["classification"] == "denied_not_started"
        assert facts["original_run"]["run_id"] == seen_run1["id"]
        assert facts["denied"] is True and facts["bootstrap_started"] is False
        return [ModelToolCall(id="recover-new", name="collab_workspace_recover", arguments={
            "expected_revision": facts["preparation_revision"],
        })]

    async def step_done(payloads):
        retired = payloads[-1]
        assert retired["retired"] is True and retired["replayed"] is False
        assert retired["classification"] == "denied_not_started"
        return ModelText(text="新消息已按持久事实结束旧准备")

    script = Script([step_held, step_ask_status, step_recover, step_done])
    script.gates = {0: gate}
    async with _denied_room(tmp_path, monkeypatch, script) as state:
        world, turn = state.world, state.turn
        seen_run1["id"] = turn.run_id
        directory = state.record["intent"]["assignment"]["directory"]
        existed = (state.root / directory).exists()

        # Hold until the recovery provider is entered, then cancel explicitly;
        # nothing revives the cancelled Run.
        await asyncio.wait_for(script.reached[0].wait(), 60)
        await _cancel_turn(world, turn, "cancel-recovery-run")
        run1_view = await _terminal(world, turn.run_id)
        assert run1_view.status in {"aborted", "interrupted", "failed"}
        gate.set()
        descriptor1 = await _descriptor(world, turn.run_id)
        assert descriptor1 is not None and descriptor1["run_id"] == turn.run_id

        # A NEW authorized message on the same segment becomes the recovery Run.
        retry = await send(
            world.app, state.grant, "recover-after-cancel", "room",
            targets=("alpha",), text="continue",
        )
        turn2 = await _launch(world, retry.deliveries[0].id)
        assert turn2.session_id == turn.session_id
        descriptor2 = await _wait_descriptor(world, turn2.run_id)
        assert descriptor2["original_run_id"] == turn.run_id  # cross-run, not a revival
        still = await world.app.service.get(turn.run_id)
        assert still.status == run1_view.status and still.status in TERMINAL

        finished = await _drive(world, turn2, "approve-recovery")
        assert finished.status == "completed", finished.code

        row = await _preparation(world, state.delivery)
        assert row["state"] == "retired"
        receipt = row["receipt"]
        assert receipt["format"] == "peer-workspace-recovery-retire/1"
        assert receipt["descriptor_id"] == descriptor2["descriptor_id"]
        assert receipt["classification"] == "denied_not_started"
        assert receipt["preserved"] is True and receipt["removed_files"] == 0
        # 结束准备不删除现场，也不执行任何 bootstrap。
        assert (state.root / directory).exists() == existed
        assert (state.root / "value.txt").read_text(encoding="utf-8") == SOURCE
        assert _bootstrap_runs(world) == []
        operation = await _operation_state(world, turn.run_id)
        assert operation is None or operation.get("state") == "accepted"
        # The cancelled Run keeps its own descriptor; the old Run never restarts.
        final = await world.app.service.get(turn.run_id)
        assert final.status == run1_view.status


async def test_retired_denial_blocks_same_selection_until_owner_switches_shared(
    tmp_path, monkeypatch,
):
    async def step_ask_status(payloads):
        # Recovery facts live in a user-role host message; query the surface
        # explicitly instead of reading them from tool payloads.
        assert payloads == []
        return [ModelToolCall(id="status-1", name="collab_workspace_status", arguments={})]

    async def step_recover(payloads):
        facts = payloads[-1]
        assert facts["classification"] == "denied_not_started"
        return [ModelToolCall(id="recover-1", name="collab_workspace_recover", arguments={
            "expected_revision": facts["preparation_revision"],
        })]

    async def step_done(payloads):
        retired = payloads[-1]
        assert retired["retired"] is True and retired["classification"] == "denied_not_started"
        return ModelText(text="旧准备已结束，拒绝保留")

    async def step_shared_done(payloads):
        # The shared continuation samples once more and finishes without tools.
        assert payloads == []
        return ModelText(text="shared peer 正常完成")

    script = Script([step_ask_status, step_recover, step_done, step_shared_done])
    async with _denied_room(tmp_path, monkeypatch, script) as state:
        world, grant, execution = state.world, state.grant, state.execution
        finished = await _drive(world, state.turn, "approve-recovery")
        assert finished.status == "completed", finished.code
        assert script.errors == [], script.errors
        prep = await _preparation(world, state.delivery)
        assert prep["state"] == "retired"
        assert prep["receipt"]["classification"] == "denied_not_started"

        # Same selection, new message: the frozen denial receipt keeps the peer
        # from silently re-requesting the bootstrap under new identities.
        blocked = await send(
            world.app, grant, "recover-again", "room", targets=("alpha",), text="retry",
        )
        row = await _delivery(world, blocked.deliveries[0].id)
        assert row["status"] == "failed" and row["code"] == "approval_denied"
        assert _bootstrap_runs(world) == []
        prep = await _preparation(world, state.delivery)
        assert prep["state"] == "retired"

        # The owner explicitly moves the peer to the shared workspace; the peer
        # then continues over the shared project without any bootstrap.
        await execution.set_workspace_selection(
            grant, "room", "alpha", PeerWorkspaceSelectionRequest(
                request_key="switch-shared", expected_revision=state.selection.revision,
                mode="shared", access="write",
                reason="owner explicitly retires the isolated attempt",
            ),
        )
        third = await send(
            world.app, grant, "shared-continue", "room", targets=("alpha",), text="continue",
        )
        turn3 = await _launch(world, third.deliveries[0].id)
        finished3 = await _terminal(world, turn3.run_id)
        assert finished3.status == "completed", finished3.code
        assert _bootstrap_runs(world) == []
        prep = await _preparation(world, state.delivery)
        assert prep["state"] == "retired"
        assert prep["receipt"]["classification"] == "denied_not_started"


async def test_completed_unregistered_copy_is_repaired_without_rerunning_bootstrap(
    tmp_path, monkeypatch,
):
    async def step_done(payloads):
        return ModelText(text="副本已就绪" if payloads == [] else "补登记完成，无需再次复制")

    script = Script([step_done, step_done])
    async with environment_application(tmp_path, monkeypatch, script, sandbox=True) as world:
        root = await _ready(world)
        _manual_before_submit(world, monkeypatch)
        grant = await open_room(world.app, world.actor, world.workspace, world.project)
        execution = world.app.collaboration.execution
        await execution.set_workspace_selection(
            grant, "room", "alpha", PeerWorkspaceSelectionRequest(
                request_key="repair-isolated", expected_revision=0, mode="isolated",
                access="write", reason="completed copy re-registration",
            ),
        )
        accepted = await send(
            world.app, grant, "repair-input", "room", targets=("alpha",), text="edit value.txt",
        )
        delivery_id = accepted.deliveries[0].id
        turn = await _launch(world, delivery_id)
        pending = await _approval_or_terminal(world, turn.run_id)
        assert isinstance(pending, dict) and pending["call_id"] == "bootstrap-" + turn.run_id
        await _approve(world, turn.session_id, turn.id, pending, key="approve-bootstrap")
        finished = await _terminal(world, turn.run_id)
        assert finished.status == "completed", finished.code

        # Real fully registered happy path: ready preparation, completed
        # receipt, one prepared event, one bootstrap process, pristine copy.
        row = await _preparation(world, delivery_id)
        assert row["state"] == "ready" and row["run_id"] == turn.run_id
        revision = row["revision"]
        directory = row["intent"]["assignment"]["directory"]
        assert await _prepared_events(world, turn.run_id) == 1
        assert len(_bootstrap_runs(world)) == 1
        assert (root / directory / "value.txt").read_text(encoding="utf-8") == SOURCE
        segment_id = await _segment_of(world, delivery_id)
        assert await _segment_workspace(world, segment_id) is not None

        # Explicit test-only seed of "completed copy, missing registration":
        # every real receipt/event/binding row stays, only the registration
        # columns are rewound. This is a seeded shape, not a crash simulation.
        async def seed(conn):
            await conn.execute(update(peer_workspace_preparations).where(
                peer_workspace_preparations.c.segment_id == segment_id,
            ).values(state="unknown", receipt=None, workspace_binding=None,
                     clean_write_revision=None))
            await conn.execute(update(execution_segments).where(
                execution_segments.c.id == segment_id,
            ).values(workspace=None))

        await world.app.store._write(seed)
        seeded = await _preparation(world, delivery_id)
        assert seeded["state"] == "unknown" and seeded["receipt"] is None
        assert seeded["workspace_binding"] is None
        assert await _segment_workspace(world, segment_id) is None

        # The next authorized message repairs by re-registration only.
        retry = await send(
            world.app, grant, "repair-retry", "room", targets=("alpha",), text="continue",
        )
        turn2 = await _launch(world, retry.deliveries[0].id)
        finished2 = await _terminal(world, turn2.run_id)
        assert finished2.status == "completed", finished2.code

        repaired = await _preparation(world, delivery_id)
        assert repaired["state"] == "ready"
        assert repaired["revision"] == revision + 1
        assert repaired["workspace_binding"] is not None
        evidence = repaired["receipt"]
        assert evidence["run_id"] == turn.run_id
        assert evidence["operation_id"] == "op-bootstrap-" + turn.run_id
        assert await _segment_workspace(world, segment_id) is not None
        # The bootstrap ran exactly once, on the original Run; nothing reran.
        assert await _prepared_events(world, turn.run_id) == 1
        assert len(_bootstrap_runs(world)) == 1
        receipt = await _operation_state(world, turn.run_id)
        assert receipt["state"] == "completed"
        assert receipt["identity"]["ownership"]["run_id"] == turn.run_id
        assert (root / directory / "value.txt").read_text(encoding="utf-8") == SOURCE
        assert (root / "value.txt").read_text(encoding="utf-8") == SOURCE
