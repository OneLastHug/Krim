"""Real assembled SDK chains for isolated peer -> direct readonly/writable child.

Run this on C0's assembled candidate. The environment fixture replaces only
Docker/runsc command transport; LocalReadRunner replaces only the new fixed Git
snapshot transport. SQL, ACL/grants, producer fences, preparation verification,
SDK model/tool loops, approvals, file CAS, action Runs and receipts remain real.
No test calls a child domain method in place of the SDK-issued operation.
"""
from __future__ import annotations

import asyncio
import hashlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select
from test_collaboration_e2e_authority import send, wait_delivery
from test_git_snapshot_adapter_v2 import LocalReadRunner
from test_peer_workspace_full_run import (
    _action_turn,
    _approval_or_terminal,
    _approve,
    _finish_approvals,
    _manual_before_submit,
    _ready,
)

from krim_agent.collaboration.execution.phases import current_executions
from krim_agent.collaboration.execution.workspace_contracts import (
    PeerWorkspaceActionRequest,
    PeerWorkspaceSelectionRequest,
)
from krim_agent.contracts import ApprovalReply, encoded, parse_json
from krim_agent.providers.types import ModelText, ModelToolCall
from krim_agent.storage import sessions as session_sql
from krim_agent.storage.development_models import development_operations
from krim_agent.storage.peer_workspace_models import peer_workspace_preparations
from krim_agent.storage.subagent_models import subagent_tasks, subagent_trees
from krim_agent.subagents.configuration import (
    SubagentProfileConfiguration,
    SubagentsConfiguration,
)
from krim_agent.subagents.workspace import WorkspacePatch

SHARED = "source-before\n"
PARENT = "parent-only-sentinel\n"
CHILD = "child-only-result\n"
VALUE = "value.txt"
_TERMINAL = {"completed", "failed", "aborted", "interrupted"}


def _tool_value(messages: Any, call_id: str) -> dict[str, Any] | None:
    for message in reversed(messages):
        if message.role == "tool" and message.call_id == call_id:
            value = parse_json(message.content)
            assert isinstance(value, dict), (call_id, value)
            if value.get("status") == "ok" and isinstance(value.get("value"), dict):
                value = value["value"]
            return value
    return None


def _successful(value: dict[str, Any], *, call: str) -> dict[str, Any]:
    assert value.get("status") not in {"denied", "failed", "unknown"}, (call, value)
    assert value.get("ok") is not False, (call, value)
    return value


class ParentScript:
    """Each transition consumes an actual SDK tool receipt from this Run."""

    def __init__(self, *, writable_child: bool) -> None:
        self.writable_child = writable_child
        self.calls = 0
        self.schemas: list[set[str]] = []
        self.spawned = asyncio.Event()
        self.allow_diff = asyncio.Event()
        self.action_submitted = asyncio.Event()
        self.allow_finish = asyncio.Event()
        self.spawn_receipt: dict[str, Any] | None = None
        self.diff_receipt: dict[str, Any] | None = None
        self.action_receipt: dict[str, Any] | None = None

    async def stream(self, messages: Any, tools: Any) -> AsyncIterator[Any]:
        self.calls += 1
        names = {tool["name"] for tool in tools}
        self.schemas.append(names)
        if "write" not in names:
            assert names and names <= {
                "collab_work_mode_status", "collab_workspace_status", "collab_workspace_collect",
                "collab_workspace_integrate", "collab_workspace_discard", "collab_workspace_action",
                "ask_user",
            }, names
            yield ModelText(text="Review complete; keep the parent copy for explicit integration")
            return
        write = _tool_value(messages, "sdk-parent-write")
        if write is None:
            assert "write" in names
            yield ModelToolCall(id="sdk-parent-write", name="write", arguments={
                "path": VALUE, "content": PARENT,
                "expected_sha256": hashlib.sha256(SHARED.encode()).hexdigest(),
            })
            return
        _successful(write, call="parent write")
        spawn = _tool_value(messages, "sdk-parent-spawn")
        if spawn is None:
            assert "spawn_agent" in names
            yield ModelToolCall(id="sdk-parent-spawn", name="spawn_agent", arguments={
                "name": "editor" if self.writable_child else "reader",
                "profile": "sdk-editor" if self.writable_child else "sdk-reader",
                "task": "Read and edit the parent sentinel" if self.writable_child
                        else "Read the parent sentinel, then test a forbidden write",
                "context": "fresh",
            })
            return
        self.spawn_receipt = _successful(spawn, call="spawn child")
        assert spawn.get("accepted") is True and spawn.get("task_id") and spawn.get("agent_id")
        self.spawned.set()
        if not self.writable_child:
            await self.allow_finish.wait()
            yield ModelText(text="Readonly child boundary inspected")
            return
        await self.allow_diff.wait()
        diff = _tool_value(messages, "sdk-child-diff")
        if diff is None:
            assert "workspace_diff" in names
            yield ModelToolCall(id="sdk-child-diff", name="workspace_diff", arguments={
                "task_id": spawn["task_id"],
            })
            return
        self.diff_receipt = _successful(diff, call="child workspace diff")
        patch = diff.get("patch")
        assert isinstance(patch, dict) and patch.get("fingerprint"), diff
        integrate = _tool_value(messages, "sdk-child-integrate")
        if integrate is None:
            assert "workspace_integrate" in names
            yield ModelToolCall(id="sdk-child-integrate", name="workspace_integrate", arguments={
                "task_id": spawn["task_id"], "expected_patch_fingerprint": patch["fingerprint"],
            })
            return
        self.action_receipt = _successful(integrate, call="request child integration")
        assert (integrate.get("state") == "accepted"
                and integrate.get("operation_session_id")), integrate
        self.action_submitted.set()
        await self.allow_finish.wait()
        yield ModelText(text="Child merged into parent; shared integration remains explicit")

    async def close(self) -> None:
        self.allow_diff.set()
        self.allow_finish.set()


class ReadonlyChildScript:
    def __init__(self) -> None:
        self.calls = 0
        self.schemas: list[set[str]] = []
        self.first_sample = asyncio.Event()
        self.allow_read = asyncio.Event()
        self.read_observed = asyncio.Event()
        self.allow_forbidden = asyncio.Event()
        self.forbidden_issued = asyncio.Event()
        self.read_receipt: dict[str, Any] | None = None
        self.followup_read = asyncio.Event()

    async def stream(self, messages: Any, tools: Any) -> AsyncIterator[Any]:
        if any("__child_followup_read__" in message.content for message in messages
               if message.role == "user"):
            names = {tool["name"] for tool in tools}
            assert "read" in names and "write" not in names
            result = _tool_value(messages, "sdk-followup-read")
            if result is None:
                yield ModelToolCall(id="sdk-followup-read", name="read", arguments={"path": VALUE})
            else:
                assert _successful(result, call="followup parent read")["text"] == PARENT
                self.followup_read.set()
                yield ModelText(text="Followup reads the same parent view")
            return
        self.calls += 1
        names = {tool["name"] for tool in tools}
        self.schemas.append(names)
        assert "read" in names
        assert not names & {"write", "edit", "shell", "spawn_agent", "git_commit"}, names
        self.first_sample.set()
        read = _tool_value(messages, "sdk-readonly-read")
        if read is None:
            await self.allow_read.wait()
            yield ModelToolCall(id="sdk-readonly-read", name="read", arguments={"path": VALUE})
            return
        self.read_receipt = _successful(read, call="readonly child read")
        assert read.get("text") == PARENT, read
        self.read_observed.set()
        await self.allow_forbidden.wait()
        self.forbidden_issued.set()
        # Deliberately hostile model output: the real SDK/admission path must
        # refuse an unexposed project write before any native write executes.
        yield ModelToolCall(id="sdk-readonly-forbidden-write", name="write", arguments={
            "path": VALUE, "content": "must never reach a project file\n",
            "expected_sha256": hashlib.sha256(PARENT.encode()).hexdigest(),
        })

    async def close(self) -> None:
        self.allow_read.set()
        self.allow_forbidden.set()


class WritableChildScript:
    def __init__(self) -> None:
        self.calls = 0
        self.schemas: list[set[str]] = []
        self.first_sample = asyncio.Event()
        self.allow_write = asyncio.Event()
        self.write_observed = asyncio.Event()
        self.allow_finish = asyncio.Event()
        self.write_receipt: dict[str, Any] | None = None

    async def stream(self, messages: Any, tools: Any) -> AsyncIterator[Any]:
        self.calls += 1
        names = {tool["name"] for tool in tools}
        self.schemas.append(names)
        assert {"read", "write"} <= names
        assert not names & {"shell", "spawn_agent", "browser_navigate", "git_commit"}, names
        self.first_sample.set()
        write = _tool_value(messages, "sdk-editor-write")
        if write is None:
            await self.allow_write.wait()
            yield ModelToolCall(id="sdk-editor-write", name="write", arguments={
                "path": VALUE, "content": CHILD,
                "expected_sha256": hashlib.sha256(PARENT.encode()).hexdigest(),
            })
            return
        self.write_receipt = _successful(write, call="isolated child write")
        self.write_observed.set()
        await self.allow_finish.wait()
        yield ModelText(text="Child copy complete; return its patch for explicit integration")

    async def close(self) -> None:
        self.allow_write.set()
        self.allow_finish.set()


@asynccontextmanager
async def _sdk_world(tmp_path: Any, monkeypatch: Any, parent: ParentScript, child: Any):
    import test_execution_environment_resolution as environment_fixture

    original_open = environment_fixture.open_application
    mode = "isolated_write" if parent.writable_child else "shared_read_only"
    profile = "sdk-editor" if parent.writable_child else "sdk-reader"
    configuration = SubagentsConfiguration(
        enabled=True,
        profiles={profile: SubagentProfileConfiguration(model="child", workspace=mode)},
        default_profile=profile, max_depth=1,
    )

    async def configured_open(*args: Any, **kwargs: Any) -> Any:
        assert "subagent_configuration" not in kwargs and "model_routes" not in kwargs
        return await original_open(*args, **kwargs, subagent_configuration=configuration,
                                   model_routes={"child": child})

    # Constructor-only injection: the original production assembly still
    # freezes the configured profiles/providers before accepting any Run.
    monkeypatch.setattr(environment_fixture, "open_application", configured_open)
    async with environment_fixture.environment_application(
        tmp_path, monkeypatch, parent, sandbox=True,
    ) as world:
        root = await _ready(world)
        snapshot_runner = LocalReadRunner(root)
        world.app.development.environments.runner = snapshot_runner
        manual_sessions = _manual_before_submit(world, monkeypatch)
        grant = await environment_fixture.open_room(
            world.app, world.actor, world.workspace, world.project,
        )
        from krim_agent.collaboration.agents import AgentConfiguration

        await world.app.collaboration.agents.configure(
            world.actor, world.workspace, "alpha",
            AgentConfiguration(name="alpha", role_prompt="Role alpha", may_delegate=True),
            expected_version=1,
        )
        execution = world.app.collaboration.execution
        assert world.app.subagents is not None
        assert world.app.subagents.child_workspace_host is execution.child_workspaces
        assert execution.child_workspaces.contract_ready is True
        await execution.set_workspace_selection(
            grant, "room", "alpha", PeerWorkspaceSelectionRequest(
                request_key="sdk-peer-isolated", expected_revision=0, mode="isolated",
                access="write", reason="Exercise parent and child copies in the real SDK",
            ),
        )
        try:
            yield SimpleNamespace(**vars(world), root=root, grant=grant, execution=execution,
                                  manual_sessions=manual_sessions, snapshot_runner=snapshot_runner)
        finally:
            await parent.close()
            await child.close()


async def _debug_run(world: Any, run_id: str) -> dict[str, Any]:
    view = await world.app.service.get(run_id)
    events = []
    cursor = 0
    while True:
        page = await world.app.service.events(run_id, from_seq=cursor)
        events.extend(page)
        if len(page) < 64:
            break
        cursor = page[-1].seq + 1
    return {"run": view.model_dump(mode="json"),
            "events": [(event.kind, {
                key: value for key, value in event.data.items()
                if key not in {"context_manifest", "tool_snapshot"}
            }) for event in events][-18:]}


async def _signal(world: Any, signal: asyncio.Event, *, run_id: str, label: str) -> None:
    try:
        await asyncio.wait_for(signal.wait(), 60)
    except TimeoutError:
        pytest.fail(f"{label} was not reached: {await _debug_run(world, run_id)}")


async def _launch_current(world: Any, delivery_id: str) -> Any:
    async with asyncio.timeout(60):
        while True:
            turn_id = await world.app.store.work_read(lambda conn: conn.scalar(select(
                current_executions.c.turn_id,
            ).where(current_executions.c.delivery_id == delivery_id)))
            if turn_id is not None:
                turn = await session_sql.get_turn(world.app.store, turn_id)
                if turn.run_id is not None:
                    return turn
            assert world.execution.failure is None
            await asyncio.sleep(0.02)


async def _parent_preparation(world: Any, delivery_id: str) -> dict[str, Any]:
    async def read(conn: Any) -> Any:
        from krim_agent.collaboration.execution.phases import phase_history

        return dict((await conn.execute(select(peer_workspace_preparations).join(
            phase_history, phase_history.c.segment_id == peer_workspace_preparations.c.segment_id,
        ).where(phase_history.c.delivery_id == delivery_id,
                phase_history.c.phase.in_((0, 1))))).mappings().one())
    return await world.app.store.work_read(read)


async def _child_task(world: Any, task_id: str) -> dict[str, Any]:
    async with asyncio.timeout(60):
        while True:
            row = await world.app.store.work_read(lambda conn: conn.execute(select(
                subagent_tasks,
            ).join(subagent_trees, subagent_tasks.c.tree_id == subagent_trees.c.id).where(
                subagent_tasks.c.id == task_id,
                subagent_trees.c.workspace_id == world.workspace,
            )))
            task = row.mappings().one_or_none()
            if task is not None and task["run_id"] is not None:
                return dict(task)
            await asyncio.sleep(0.02)


async def _child_terminal(world: Any, task_id: str, run_id: str) -> Any:
    async with asyncio.timeout(60):
        while True:
            view = await world.app.service.get(run_id)
            result = await world.app.subagents.repository.result(task_id)
            if view.status in _TERMINAL and result is not None:
                return view
            await asyncio.sleep(0.02)


async def _approve_child(world: Any, turn: Any, task: Any, pending: Any, *, key: str) -> None:
    assert isinstance(pending, dict), pending
    await world.app.subagents.approval_reply(
        world.actor, world.workspace, turn.session_id, task["agent_id"], pending["request_id"],
        ApprovalReply(request_key=key, call_id=pending["call_id"],
                      tool_hash=pending["tool_hash"], arguments_hash=pending["arguments_hash"],
                      allow=True),
    )


async def _start_parent(world: Any, parent: ParentScript, child: Any) -> tuple[Any, str, Any, Any]:
    accepted = await send(world.app, world.grant, "sdk-parent-input", "room", targets=("alpha",),
                          text="Write the parent sentinel and delegate the child workspace task")
    delivery_id = accepted.deliveries[0].id
    turn = await _launch_current(world, delivery_id)
    pending = await _approval_or_terminal(world, turn.run_id)
    assert isinstance(pending, dict) and pending["name"] == "shell", pending
    assert pending["call_id"] == "bootstrap-" + turn.run_id
    assert parent.calls == child.calls == 0
    await _approve(world, turn.session_id, turn.id, pending, key="sdk-approve-parent-bootstrap")
    pending = await _approval_or_terminal(world, turn.run_id)
    assert isinstance(pending, dict) and pending["name"] == "write", pending
    assert (world.root / VALUE).read_bytes() == SHARED.encode()
    await _approve(world, turn.session_id, turn.id, pending, key="sdk-approve-parent-write")
    await _signal(world, parent.spawned, run_id=turn.run_id, label="parent spawn receipt")
    assert parent.spawn_receipt is not None
    task = await _child_task(world, parent.spawn_receipt["task_id"])
    preparation = await _parent_preparation(world, delivery_id)
    directory = preparation["intent"]["assignment"]["directory"]
    assert preparation["state"] == "ready"
    assert (world.root / directory / VALUE).read_bytes() == PARENT.encode()
    assert (world.root / VALUE).read_bytes() == SHARED.encode()
    assert task["parent_run_id"] == turn.run_id
    facts = task["input"]["child_workspace"]
    assert facts["source_view"]["directory"] == directory
    assert facts["target_view"]["agent_id"] == task["agent_id"]
    return turn, delivery_id, task, preparation


async def test_sdk_readonly_child_reads_parent_copy_and_cannot_dispatch_write(
    tmp_path, monkeypatch,
):
    parent, child = ParentScript(writable_child=False), ReadonlyChildScript()
    async with _sdk_world(tmp_path, monkeypatch, parent, child) as world:
        turn, delivery_id, task, preparation = await _start_parent(world, parent, child)
        child_run_id = task["run_id"]
        await _signal(world, child.first_sample, run_id=child_run_id, label="readonly child sample")
        facts = task["input"]["child_workspace"]
        directory = preparation["intent"]["assignment"]["directory"]
        assert facts["assignment"]["mode"] == "shared_read_only"
        assert facts["target_view"]["directory"] == directory
        assert facts["target_view"]["access"] == "read"
        before = await world.app.service.events(child_run_id)
        assert not any(event.kind == "workspace_prepared" for event in before)
        assert not any(event.kind == "approval_request" and event.data.get("name") == "shell"
                       for event in before)
        child.allow_read.set()
        await _signal(world, child.read_observed, run_id=child_run_id, label="parent sentinel read")
        assert child.read_receipt["text"] == PARENT
        assert all("write" not in schema and "edit" not in schema for schema in child.schemas)
        child.allow_forbidden.set()
        await _signal(
            world, child.forbidden_issued, run_id=child_run_id, label="hostile model call",
        )
        view = await _child_terminal(world, task["id"], child_run_id)
        assert view.status == "failed", await _debug_run(world, child_run_id)
        events = await world.app.service.events(child_run_id)
        assert not any(event.kind == "tool_end" and event.data.get("name") == "write"
                       and event.data.get("executor_started") is True for event in events)
        assert not any(event.kind == "approval_request" and event.data.get("name") == "write"
                       for event in events)
        operations = await world.app.store.work_read(lambda conn: conn.scalar(select(
            development_operations.c.operation_id,
        ).where(development_operations.c.run_id == child_run_id)))
        assert operations is None
        assert (world.root / directory / VALUE).read_bytes() == PARENT.encode()
        assert (world.root / VALUE).read_bytes() == SHARED.encode()
        followup = await world.app.subagents.host_send_message(
            world.actor, world.workspace, turn.session_id, task["agent_id"],
            text="__child_followup_read__", new_task=True, request_key="readonly-followup",
        )
        replay = await world.app.subagents.host_send_message(
            world.actor, world.workspace, turn.session_id, task["agent_id"],
            text="__child_followup_read__", new_task=True, request_key="readonly-followup",
        )
        assert replay["message_id"] == followup["message_id"]
        async with asyncio.timeout(60):
            await child.followup_read.wait()
        current = await world.app.subagents.repository.get_agent(task["agent_id"])
        next_task = await world.app.subagents.repository.task(current["task"]["task_id"])
        assert next_task["task_id"] != task["id"]
        assert next_task["parent_run_id"] == turn.run_id
        assert next_task["input"]["child_workspace"] == facts
        completed = await _child_terminal(world, next_task["task_id"], next_task["run_id"])
        assert completed.status == "completed", await _debug_run(world, next_task["run_id"])
        parent.allow_finish.set()
        await wait_delivery(delivery_id, world.app)
        assert (await world.app.service.get(turn.run_id)).status == "completed"


async def test_sdk_isolated_child_patch_needs_child_to_parent_then_parent_to_shared_approvals(
    tmp_path, monkeypatch,
):
    parent, child = ParentScript(writable_child=True), WritableChildScript()
    async with _sdk_world(tmp_path, monkeypatch, parent, child) as world:
        turn, delivery_id, task, preparation = await _start_parent(world, parent, child)
        parent_directory = preparation["intent"]["assignment"]["directory"]
        facts = task["input"]["child_workspace"]
        child_directory = facts["target_view"]["directory"]
        assert child_directory != parent_directory
        assert facts["baseline"]["baseline_source"] == "parent_snapshot"
        assert facts["assignment"]["source_view_id"] == facts["source_view"]["id"]
        pending = await _approval_or_terminal(world, task["run_id"])
        assert isinstance(pending, dict) and pending["name"] == "shell", pending
        assert pending["call_id"] == "bootstrap-" + task["run_id"]
        assert child.calls == 0
        assert not (world.root / child_directory).exists()
        await _approve_child(world, turn, task, pending, key="sdk-approve-child-bootstrap")
        await _signal(
            world, child.first_sample, run_id=task["run_id"], label="writable child sample",
        )
        assert (world.root / child_directory / VALUE).read_bytes() == PARENT.encode()
        assert (world.root / parent_directory / VALUE).read_bytes() == PARENT.encode()
        child.allow_write.set()
        pending = await _approval_or_terminal(world, task["run_id"])
        assert isinstance(pending, dict) and pending["name"] == "write", (
            await _debug_run(world, task["run_id"]),
        )
        assert pending["arguments"]["path"] == VALUE
        assert (world.root / child_directory / VALUE).read_bytes() == PARENT.encode()
        await _approve_child(world, turn, task, pending, key="sdk-approve-child-write")
        await _signal(
            world, child.write_observed, run_id=task["run_id"], label="child write receipt",
        )
        assert (world.root / child_directory / VALUE).read_bytes() == CHILD.encode()
        assert (world.root / parent_directory / VALUE).read_bytes() == PARENT.encode()
        assert (world.root / VALUE).read_bytes() == SHARED.encode()
        child.allow_finish.set()
        settled = await _child_terminal(world, task["id"], task["run_id"])
        assert settled.status == "completed", await _debug_run(world, task["run_id"])
        child_events = await world.app.service.events(task["run_id"])
        prepared = [event for event in child_events if event.kind == "workspace_prepared"]
        assert len(prepared) == 1 and prepared[0].data["directory"] == child_directory
        patch_event = next(
            event for event in reversed(child_events) if event.kind == "workspace_patch"
        )
        patch = WorkspacePatch.model_validate_json(encoded(
            patch_event.data.get("patch", patch_event.data),
        ))
        assert patch.directory == child_directory
        assert [change.path for change in patch.changes] == [VALUE]
        assert patch.changes[0].content == CHILD
        assert patch.changes[0].base_sha256 == hashlib.sha256(PARENT.encode()).hexdigest()
        assert not any(event.kind == "model_start" for event in child_events
                       if event.seq < prepared[0].seq)
        parent.allow_diff.set()
        pending = await _approval_or_terminal(world, turn.run_id)
        assert isinstance(pending, dict) and pending["name"] == "workspace_integrate", (
            await _debug_run(world, turn.run_id),
        )
        assert parent.diff_receipt is not None
        assert parent.diff_receipt["patch"]["fingerprint"] == patch.fingerprint
        assert parent.diff_receipt["patch"]["changes"][0]["content"] == CHILD
        assert pending["arguments"]["task_id"] == task["id"]
        assert pending["arguments"]["expected_patch_fingerprint"] == patch.fingerprint
        await _approve(world, turn.session_id, turn.id, pending, key="sdk-approve-merge-request")
        await _signal(
            world, parent.action_submitted, run_id=turn.run_id, label="fixed child action",
        )
        child_action = parent.action_receipt
        assert child_action["operation_session_id"] != turn.session_id
        control = await _action_turn(world, child_action["id"])
        pending = await _approval_or_terminal(world, control.run_id)
        assert isinstance(pending, dict) and pending["name"] == "workspace_action", (
            await _debug_run(world, control.run_id),
        )
        assert pending["arguments"]["patch_fingerprint"] == patch.fingerprint
        assert (world.root / parent_directory / VALUE).read_bytes() == PARENT.encode()
        assert (world.root / VALUE).read_bytes() == SHARED.encode()
        before_control = parent.calls, child.calls
        await _approve(
            world, control.session_id, control.id, pending, key="sdk-approve-child-action",
        )
        try:
            await _finish_approvals(world, control, prefix="sdk-child-action-file")
        except TimeoutError:
            stacks = []
            for pending_task in asyncio.all_tasks():
                frames = []
                coroutine = pending_task.get_coro()
                while coroutine is not None and len(frames) < 18:
                    frame = getattr(coroutine, "cr_frame", None)
                    if frame is not None:
                        frames.append((frame.f_code.co_filename, frame.f_lineno,
                                       frame.f_code.co_name))
                    coroutine = getattr(coroutine, "cr_await", None)
                stacks.append({"task": pending_task.get_name(), "frames": frames})
            pytest.fail(str({"control": await _debug_run(world, control.run_id),
                             "parent": await _debug_run(world, turn.run_id), "tasks": stacks}))
        assert (parent.calls, child.calls) == before_control
        result = await world.execution.workspace_action(world.grant, child_action["id"])
        assert result.state == "completed" and result.outcome.state == "integrated"
        assert result.outcome.applied == (VALUE,)
        assert (world.root / parent_directory / VALUE).read_bytes() == CHILD.encode()
        assert (world.root / VALUE).read_bytes() == SHARED.encode()
        control_events = await world.app.service.events(control.run_id)
        assert not any(event.kind == "model_start" for event in control_events)
        assert any(event.kind == "workspace_action_result" for event in control_events)
        parent_after_merge = await _parent_preparation(world, delivery_id)
        assert parent_after_merge["state"] == "ready"
        assert parent_after_merge["clean_write_revision"] is None
        parent.allow_finish.set()
        await wait_delivery(delivery_id, world.app)
        parent_ready = await _parent_preparation(world, delivery_id)
        top_artifact = await world.execution.collect_workspace_artifact(
            world.grant, delivery_id, request_key="sdk-top-collect",
            expected_preparation_revision=parent_ready["revision"],
        )
        assert top_artifact.patch.directory == parent_directory
        assert top_artifact.patch.changes[0].content == CHILD
        top_action = await world.execution.artifact_operation(
            world.grant, delivery_id, PeerWorkspaceActionRequest(
                request_key="sdk-top-integrate", artifact_id=top_artifact.id, kind="integrate",
                expected_patch_fingerprint=top_artifact.patch.fingerprint,
                expected_write_revision=top_artifact.write_revision,
            ),
        )
        top_control = await _action_turn(world, top_action.id)
        pending = await _approval_or_terminal(world, top_control.run_id)
        assert isinstance(pending, dict) and pending["name"] == "workspace_action", (
            await _debug_run(world, control.run_id),
        )
        assert (world.root / VALUE).read_bytes() == SHARED.encode()
        calls_before_top = parent.calls, child.calls
        await _approve(world, top_control.session_id, top_control.id, pending,
                       key="sdk-approve-top-integrate")
        await _finish_approvals(world, top_control, prefix="sdk-top-action-file")
        assert (parent.calls, child.calls) == calls_before_top
        final = await world.execution.workspace_action(world.grant, top_action.id)
        assert final.state == "completed" and final.outcome.state == "integrated"
        assert (world.root / VALUE).read_bytes() == CHILD.encode()
        assert not any(event.kind == "model_start"
                       for event in await world.app.service.events(top_control.run_id))
