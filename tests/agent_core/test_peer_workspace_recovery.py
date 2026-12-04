"""Peer workspace recovery on the real application; no fabricated authority.

The only replaced transport is the existing LocalExecutionPort fixture. The
fixed bootstrap is denied through the real approval API; the same Run settles
its preparation and continues as the recovery Run (SDK catches the ordinary
bootstrap failure and starts recovery) — no second message revives anything.
The offline script drives collab_workspace_status / recover; classification
comes from durable facts (denial reply, no process, no resource, no started
bootstrap), finish is CAS-bound, non-deleting, quiet by the host's own
resource checks and idempotent on the same request. Descriptor forgery, a
revoked project grant and every surface escape are host-fatal rejections.
"""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, insert, select, update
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

from krim_agent.collaboration.execution.workspace_contracts import PeerWorkspaceSelectionRequest
from krim_agent.collaboration.workspaces.recovery import EVENT_ID, PeerWorkspaceRecovery
from krim_agent.contracts import ApprovalReply, ServiceError, StrictModel, encoded
from krim_agent.project_access.policy import resolve_project_access, set_project_access
from krim_agent.providers.types import ModelText, ModelToolCall
from krim_agent.sessions.types import ControlRequest
from krim_agent.storage.collaboration_resource_models import collaboration_resource_requests
from krim_agent.storage.development_models import development_operations
from krim_agent.storage.models import run_events
from krim_agent.tools.core import Invocation
from krim_agent.tools.session import SessionToolScope

SOURCE = "source-before\n"


class ProbeArgs(StrictModel):
    """Argument-free strict model; authorization checks the raw JSON itself."""


class Script:
    """Per-request step provider with optional gates for test synchronization."""

    def __init__(self, steps):
        self.steps = steps
        self.index = 0
        self.errors: list[str] = []
        self.gates: dict[int, asyncio.Event] = {}
        self.reached = {index: asyncio.Event() for index in range(len(steps))}

    async def stream(self, messages, tools):
        step_index = self.index
        self.index += 1
        self.reached[step_index].set()
        gate = self.gates.get(step_index)
        if gate is not None:
            await gate.wait()
        payloads = []
        for message in messages:
            if message.role != "tool":
                continue
            value = message.content
            payloads.append(value if isinstance(value, dict) else json.loads(value))
        try:
            produced = await self.steps[step_index](payloads)
        except AssertionError as error:
            self.errors.append(f"step {step_index}: {error}")
            raise
        if isinstance(produced, ModelText):
            yield produced
        else:
            for call in produced:
                yield call

    async def close(self):
        pass


async def _deny(world, session_id, turn_id, pending, *, key):
    view = await world.app.sessions.get(world.actor, world.workspace, session_id)
    await world.app.sessions.control(
        world.actor, world.workspace, session_id, "approval",
        ControlRequest(request_key=key, expected_revision=view.revision),
        turn_id=turn_id, request_id=pending["request_id"],
        approval=ApprovalReply(
            request_key=key, call_id=pending["call_id"], tool_hash=pending["tool_hash"],
            arguments_hash=pending["arguments_hash"], allow=False,
        ),
    )


async def _settled(world, delivery_id):
    async with asyncio.timeout(60):
        while True:
            row = await _preparation(world, delivery_id)
            if row["state"] in {"failed", "unknown"}:
                return row
            await asyncio.sleep(0.02)


async def _wait_descriptor(world, run_id):
    async with asyncio.timeout(60):
        while True:
            row = await world.app.store.work_read(lambda conn: conn.execute(select(
                run_events,
            ).where(run_events.c.run_id == run_id, run_events.c.event_id == EVENT_ID)))
            row = row.mappings().first()
            if row is not None:
                return dict(row["data"])
            assert world.app.collaboration.execution.failure is None
            await asyncio.sleep(0.02)


async def _wait_step(script, index):
    await asyncio.wait_for(script.reached[index].wait(), 60)


async def _drive(world, turn, prefix):
    """Approve real parks and wait for the CURRENT run's terminal view."""
    seen: list[dict] = []
    async with asyncio.timeout(120):
        while True:
            value = await _approval_or_terminal(world, turn.run_id)
            if not isinstance(value, dict):
                return value
            seen.append(value)
            await _approve(
                world, turn.session_id, turn.id, value, key=prefix + "-" + str(len(seen)),
            )


@asynccontextmanager
async def denied_bootstrap(tmp_path, monkeypatch, script):
    """Deny the fixed bootstrap; the SAME Run settles and becomes the recovery Run."""
    async with environment_application(tmp_path, monkeypatch, script, sandbox=True) as world:
        root = await _ready(world)
        _manual_before_submit(world, monkeypatch)
        grant = await open_room(world.app, world.actor, world.workspace, world.project)
        execution = world.app.collaboration.execution
        await execution.set_workspace_selection(
            grant, "room", "alpha", PeerWorkspaceSelectionRequest(
                request_key="recover-isolated", expected_revision=0, mode="isolated",
                access="write", reason="recover after interruption",
            ),
        )
        accepted = await send(
            world.app, grant, "recover-input", "room", targets=("alpha",), text="edit value.txt",
        )
        delivery_id = accepted.deliveries[0].id
        turn = await _launch(world, delivery_id)
        pending = await _approval_or_terminal(world, turn.run_id)
        assert isinstance(pending, dict) and pending["call_id"] == "bootstrap-" + turn.run_id
        await _deny(world, turn.session_id, turn.id, pending, key="deny-bootstrap")
        record = await _settled(world, delivery_id)
        assert record["state"] in {"failed", "unknown"}
        descriptor = await _wait_descriptor(world, turn.run_id)
        assert descriptor["original_run_id"] == turn.run_id  # same-run recovery
        yield SimpleNamespace(
            world=world, root=root, grant=grant, execution=execution,
            record=record, turn=turn, delivery=delivery_id,
            recovery=PeerWorkspaceRecovery(world.app.collaboration),
        )


async def test_denied_bootstrap_recovers_on_the_same_run_and_preserves(
    tmp_path, monkeypatch,
):
    revisions: dict[str, int] = {}
    directory_state: dict[str, bool] = {}

    async def step_status(payloads):
        assert payloads == []
        return [ModelToolCall(id="status-1", name="collab_workspace_status", arguments={})]

    async def step_recover(payloads):
        facts = payloads[-1]
        assert facts["format"] == "peer-workspace-recovery-facts/1"
        assert facts["classification"] == "denied_not_started"
        assert facts["denied"] is True and facts["bootstrap_started"] is False
        assert facts["operation"] is None or facts["operation"]["receipt_state"] != "completed"
        assert facts["process"] is None
        assert facts["prepared_event_seq"] is None and facts["active_resources"] == 0
        assert facts["phase"] in {"pending", "failed", "unknown"}
        assert facts["access"] == "write" and isinstance(facts["directory"], str)
        assert facts["descriptor_id"].startswith("peer-recovery-")
        assert isinstance(facts["preparation_revision"], int)
        assert facts["preparation_revision"] >= 1 and facts["replay_forbidden"] is True
        revisions["expected"] = facts["preparation_revision"]
        return [ModelToolCall(id="recover-1", name="collab_workspace_recover", arguments={
            "expected_revision": facts["preparation_revision"],
        })]

    async def step_replay(payloads):
        retired = payloads[-1]
        assert retired["retired"] is True and retired["replayed"] is False
        assert retired["preserved"] is True
        assert retired["classification"] == "denied_not_started"
        assert retired["revision"] == revisions["expected"] + 1
        return [ModelToolCall(id="recover-2", name="collab_workspace_recover", arguments={
            "expected_revision": revisions["expected"],
        })]

    async def step_done(payloads):
        replay = payloads[-1]
        assert replay["retired"] is True and replay["replayed"] is True
        return ModelText(text="已结束旧准备并保留现场")

    script = Script([step_status, step_recover, step_replay, step_done])
    async with denied_bootstrap(tmp_path, monkeypatch, script) as state:
        record = await _preparation(state.world, state.delivery)
        directory = record["intent"]["assignment"]["directory"]
        directory_state["before"] = (state.root / directory).exists()
        finished = await _drive(state.world, state.turn, "approve-recovery")
        assert finished.status == "completed", finished.code
        assert script.errors == [], script.errors
        row = await _preparation(state.world, state.delivery)
        assert row["state"] == "retired"
        receipt = row["receipt"]
        assert receipt["format"] == "peer-workspace-recovery-retire/1"
        assert receipt["preserved"] is True and receipt["removed_files"] == 0
        assert row["revision"] == revisions["expected"] + 1
        # 结束准备不删除现场：目录存在性与源文件内容保持原样。
        assert (state.root / directory).exists() == directory_state["before"]
        assert (state.root / "value.txt").read_text(encoding="utf-8") == SOURCE

        async def operation_state(conn):
            row = (await conn.execute(select(development_operations).where(
                development_operations.c.operation_id == "op-bootstrap-" + state.turn.run_id,
            ))).mappings().first()
            return None if row is None else row["receipt"].get("state")

        assert await state.world.app.store.work_read(operation_state) in {
            None, "accepted", "unknown",
        }  # 从未完成、从未有进程


async def test_descriptor_forgery_revoked_grant_and_finish_validation_are_rejected(
    tmp_path, monkeypatch,
):
    gate = asyncio.Event()

    async def step_status(payloads):
        await gate.wait()
        return [ModelToolCall(id="status-1", name="collab_workspace_status", arguments={})]

    script = Script([step_status])
    async with denied_bootstrap(tmp_path, monkeypatch, script) as state:
        descriptor = await _wait_descriptor(state.world, state.turn.run_id)
        recovery = state.recovery

        # finish 只保留：非删除请求在进入上下文前就被拒绝。
        with pytest.raises(ServiceError, match="invalid_input"):
            await recovery.finish(state.turn.run_id, descriptor["preparation_revision"],
                                  preserve=False)
        # CAS：错误的 expected_revision 不能结束准备。
        with pytest.raises(ServiceError, match="revision_conflict"):
            await recovery.finish(state.turn.run_id,
                                  descriptor["preparation_revision"] + 5)

        async def tamper(conn):
            forged = dict(descriptor)
            forged["agent_id"] = "peer-two"
            await conn.execute(update(run_events).where(
                run_events.c.run_id == state.turn.run_id,
                run_events.c.event_id == EVENT_ID,
            ).values(data=forged))

        await state.world.app.store._write(tamper)
        with pytest.raises(ServiceError, match="facts_corrupt"):
            await recovery.facts(state.turn.run_id)

        async def restore(conn):
            await conn.execute(update(run_events).where(
                run_events.c.run_id == state.turn.run_id,
                run_events.c.event_id == EVENT_ID,
            ).values(data=descriptor))

        await state.world.app.store._write(restore)
        payload = await recovery.facts(state.turn.run_id)
        assert payload["classification"] == "denied_not_started"

        async def read_revision(conn):
            access = await resolve_project_access(
                conn, state.world.actor, state.world.project,
            )
            return access.revision

        revision = await state.world.app.store.work_read(read_revision)

        async def revoke(conn):
            await set_project_access(
                conn, state.world.actor, state.world.project,
                state.world.actor.principal_id, "none", expected_revision=revision,
            )

        await state.world.app.store._write(revoke)
        with pytest.raises(ServiceError, match="permission_denied"):
            await recovery.facts(state.turn.run_id)
        gate.set()
        finished = await _drive(state.world, state.turn, "approve-recovery")
        assert finished.status == "failed", finished.code
        assert finished.code == "permission_denied"


async def test_finish_rejects_cas_drift_and_active_resources_then_replays(
    tmp_path, monkeypatch,
):
    gates = {2: asyncio.Event(), 3: asyncio.Event()}
    revisions: dict[str, int] = {}

    async def step_status(payloads):
        assert payloads == []
        return [ModelToolCall(id="status-1", name="collab_workspace_status", arguments={})]

    async def step_cas(payloads):
        facts = payloads[-1]
        assert facts["format"] == "peer-workspace-recovery-facts/1"
        revisions["expected"] = facts["preparation_revision"]
        return [ModelToolCall(id="recover-cas", name="collab_workspace_recover", arguments={
            "expected_revision": facts["preparation_revision"] + 5,
        })]

    async def step_busy(payloads):
        conflict = payloads[-1]
        assert conflict.get("code") == "revision_conflict", conflict
        return [ModelToolCall(id="recover-busy", name="collab_workspace_recover", arguments={
            "expected_revision": revisions["expected"],
        })]

    async def step_retry(payloads):
        busy = payloads[-1]
        assert busy.get("code") == "workspace_busy", busy
        return [ModelToolCall(id="recover-final", name="collab_workspace_recover", arguments={
            "expected_revision": revisions["expected"],
        })]

    async def step_replay(payloads):
        retired = payloads[-1]
        assert retired["retired"] is True and retired["replayed"] is False
        assert retired["expected_revision"] == revisions["expected"]
        return [ModelToolCall(id="recover-again", name="collab_workspace_recover", arguments={
            "expected_revision": revisions["expected"],
        })]

    async def step_done(payloads):
        replay = payloads[-1]
        assert replay["retired"] is True and replay["replayed"] is True
        return ModelText(text="完成")

    script = Script([
        step_status, step_cas, step_busy, step_retry, step_replay, step_done,
    ])
    script.gates = gates
    async with denied_bootstrap(tmp_path, monkeypatch, script) as state:
        descriptor = await _wait_descriptor(state.world, state.turn.run_id)

        async def seed_job(conn):
            await conn.execute(insert(collaboration_resource_requests).values(
                id="recover-block", owner_run_id=descriptor["original_run_id"],
                request_key="recover-test", request_hash="0" * 64,
                claim={"request_key": "recover-test",
                       "owner_run_id": descriptor["original_run_id"],
                       "producer_epoch": 1, "locks": []},
                checks=[], status="job", lease_epoch=1, expires_at=None,
                wait_expires_at=None, job_id="development:recover-test",
                created_at=1.0, updated_at=1.0,
            ))

        await state.world.app.store._write(seed_job)
        driver = asyncio.create_task(_drive(state.world, state.turn, "approve-recovery"))
        await _wait_step(script, 2)
        gates[2].set()
        await _wait_step(script, 3)

        async def release(conn):
            await conn.execute(delete(collaboration_resource_requests).where(
                collaboration_resource_requests.c.id == "recover-block",
            ))

        await state.world.app.store._write(release)
        gates[3].set()
        finished = await driver
        assert finished.status == "completed", finished.code
        assert script.errors == [], script.errors
        row = await _preparation(state.world, state.delivery)
        assert row["state"] == "retired"
        assert row["revision"] == revisions["expected"] + 1
        assert (state.root / "value.txt").read_text(encoding="utf-8") == SOURCE


async def test_recovery_surface_rejects_escapes_and_foreign_processes(
    tmp_path, monkeypatch,
):
    gate = asyncio.Event()
    seen_directory: dict[str, str] = {}

    async def step_status(payloads):
        await gate.wait()
        return [ModelToolCall(id="status-1", name="collab_workspace_status", arguments={})]

    async def step_done(payloads):
        facts = payloads[-1]
        assert facts["format"] == "peer-workspace-recovery-facts/1"
        return ModelText(text="检查完成")

    script = Script([step_status, step_done])
    async with denied_bootstrap(tmp_path, monkeypatch, script) as state:
        descriptor = await _wait_descriptor(state.world, state.turn.run_id)
        recovery = state.recovery
        directory = descriptor["directory"]
        seen_directory["value"] = directory
        registry = state.world.app.service.bindings["target-development"].loop.executor.registry

        def scope():
            return SessionToolScope(
                state.world.actor, state.grant.workspace_id, state.turn.session_id,
                state.turn.id, state.turn.run_id, state.grant.project_id, lambda: None,
            )

        def call(name, arguments):
            spec = registry.get(name)
            invocation = Invocation(
                run_id=state.turn.run_id, call_id="probe-" + name, span_id="probe",
                step_index=0, name=name, arguments_json=encoded(arguments),
                tool_hash=spec.fingerprint,
            )

            async def read(conn):
                return await recovery.authorize_tool_in_transaction(
                    conn, scope(), invocation, spec,
                )

            return state.world.app.store.work_read(read)

        allowed = await call("collab_workspace_status", {})
        assert allowed is True
        assert await call("collab_workspace_recover",
                          {"expected_revision": descriptor["preparation_revision"]}) is True
        # 副本目录内的写允许（真实 CAS 仍由原生效门禁把守）。
        copy_write = await call("write", {"path": directory + "/value.txt", "content": "x"})
        assert copy_write is True
        # 源根写入、shell、`..` 逃逸、外部进程一律拒绝。
        for name, arguments in (
            ("write", {"path": "escape.txt", "content": "x"}),
            ("edit", {"path": "value.txt", "old_string": "a", "new_string": "b",
                      "expected_sha256": "0" * 64}),
            ("shell", {"command": "echo hi"}),
            ("write", {"path": directory + "/../escape.txt", "content": "x"}),
            ("read", {"path": directory + "/../../secret"}),
            ("list", {"path": ".krim"}),
            ("list", {"path": ".krim-cache"}),
            ("search", {"path": ".", "query": "secret"}),
            ("process_status", {"process_id": "foreign-process"}),
            ("stop_process", {"process_id": "op-bootstrap-other"}),
            ("write_stdin", {"process_id": "whatever", "data": "x"}),
        ):
            with pytest.raises(ServiceError, match="permission_denied"):
                await call(name, arguments)
        with pytest.raises(ServiceError, match="unknown_tool"):
            registry.get("spawn_agent")
        gate.set()
        finished = await _drive(state.world, state.turn, "approve-recovery")
        assert finished.status == "completed", finished.code
        assert script.errors == [], script.errors
        assert (state.root / "value.txt").read_text(encoding="utf-8") == SOURCE
