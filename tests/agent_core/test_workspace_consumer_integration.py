"""Real writer -> read-only consumer -> approved host action -> same Run resume.

Reuse the existing development fixture: identity, grants, policy, Sessions/Runs,
workspace host, SQLite and action execution are real; only container transport
uses LocalExecutionPort. C0 runs after assembling phase2 and SDK wait recovery.
"""
from __future__ import annotations

import asyncio
import hashlib
import importlib
import json

import pytest
from sqlalchemy import select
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
    _preparation,
    _ready,
)

from krim_agent.collaboration.execution.workspace_contracts import PeerWorkspaceSelectionRequest
from krim_agent.contracts import ServiceError, fingerprint
from krim_agent.providers.types import ModelText, ModelToolCall
from krim_agent.storage import sessions as session_sql
from krim_agent.storage.collaboration_execution_models import execution_segments
from krim_agent.storage.peer_workspace_models import (
    peer_workspace_actions,
    peer_workspace_artifacts,
)

_REVIEW_TOOLS = {
    "collab_work_mode_status", "collab_workspace_status", "collab_workspace_collect",
    "collab_workspace_integrate", "collab_workspace_discard", "collab_workspace_action",
    "ask_user",
}


def _result(messages, call_id):
    values = [json.loads(item.content) for item in messages
              if item.role == "tool" and item.call_id == call_id]
    assert len(values) == 1, {"call_id": call_id, "results": values}
    assert isinstance(values[0], dict), values[0]
    return values[0]


class ConsumerScript:
    """Issue actual tools; host alone changes phase, approves and resumes Runs."""

    def __init__(self, *, integrate):
        self.integrate = integrate
        self.writer_calls = []
        self.consumer_calls = []
        self.artifact = None
        self.action = None
        self.resumed = False

    async def stream(self, messages, tools):
        names = {tool["name"] for tool in tools}
        if "write" in names:
            self.writer_calls.append(list(messages))
            assert len(self.writer_calls) <= 2, "writer must finish after its one native write"
            if len(self.writer_calls) == 1:
                yield ModelToolCall(id="consumer-source-write", name="write", arguments={
                    "path": "value.txt", "content": RESULT,
                    "expected_sha256": hashlib.sha256(SOURCE.encode()).hexdigest(),
                })
                return
            _result(messages, "consumer-source-write")
            yield ModelText(text="Writer finished; review the independent copy.")
            return

        assert names and names <= _REVIEW_TOOLS, names
        assert {"collab_work_mode_status", "collab_workspace_collect"} <= names
        self.consumer_calls.append({"tools": names, "messages": list(messages)})
        step = len(self.consumer_calls)
        if not self.integrate:
            assert step == 1
            yield ModelText(text="Read-only consumer has no project tool surface.")
            return
        if step == 1:
            yield ModelToolCall(id="consumer-status", name="collab_work_mode_status", arguments={})
            return
        if step == 2:
            status = _result(messages, "consumer-status")
            assert status["preparation"]["dirty"] is True, status
            yield ModelToolCall(id="consumer-collect", name="collab_workspace_collect", arguments={
                "request_key": "consumer-collect", "delivery_id": status["delivery_id"],
                "expected_preparation_revision": status["preparation"]["revision"],
            })
            return
        if step == 3:
            status = _result(messages, "consumer-status")
            self.artifact = _result(messages, "consumer-collect")
            assert [change["path"] for change in self.artifact["patch"]["changes"]] == ["value.txt"]
            yield ModelToolCall(
                id="consumer-integrate", name="collab_workspace_integrate", arguments={
                    "request_key": "consumer-integrate", "delivery_id": status["delivery_id"],
                    "artifact_id": self.artifact["id"],
                    "expected_patch_fingerprint": self.artifact["patch"]["fingerprint"],
                    "expected_write_revision": self.artifact["write_revision"],
                },
            )
            return
        assert step == 4, "consumer must not poll or resubmit the host action"
        self.action = _result(messages, "consumer-integrate")
        assert self.action["state"] == "accepted", self.action
        history = "\n".join(item.content for item in messages)
        assert "workspace_action_result" in history and self.action["id"] in history
        assert "replay_forbidden" in history and "completed" in history
        self.resumed = True
        yield ModelText(text="The host integration completed in the original consumer Run.")

    async def close(self):
        pass


async def _isolated(world, grant):
    return await world.app.collaboration.execution.set_workspace_selection(
        grant, "room", "alpha", PeerWorkspaceSelectionRequest(
            request_key="consumer-isolated", expected_revision=0, mode="isolated",
            access="write", reason="Edit an independent copy, then review its artifact.",
        ),
    )


async def _phases(world, delivery_id):
    phases = importlib.import_module("krim_agent.collaboration.execution.phases")
    return await world.app.store.work_read(lambda conn: phases.history(conn, delivery_id))


async def _consumer_turn(world, delivery_id):
    async with asyncio.timeout(60):
        while True:
            history = await _phases(world, delivery_id)
            consumers = [phase for phase in history if phase["phase"] == 2]
            assert len(consumers) <= 1, history
            if consumers and consumers[0]["run_id"] is not None:
                return await session_sql.get_turn(world.app.store, consumers[0]["turn_id"])
            assert world.app.collaboration.execution.failure is None
            if history and history[-1]["status"] in {"failed", "cancelled"}:
                raise AssertionError(history)
            await asyncio.sleep(0.02)


async def _events(world, run_id):
    events = []
    cursor = 0
    while True:
        page = await world.app.service.events(run_id, from_seq=cursor)
        events.extend(page)
        if len(page) < 64:
            return events
        cursor = page[-1].seq + 1


async def _consumer_wait(world, turn):
    async with asyncio.timeout(60):
        while True:
            view = await world.app.service.get(turn.run_id)
            events = await _events(world, turn.run_id)
            waits = [event for event in events if event.kind == "workspace_action_wait"]
            assert not any(event.kind == "approval_request" for event in events), (
                "session review tools must remain allowed under the real manual policy",
                [(event.kind, event.data) for event in events][-15:],
            )
            if view.status == "awaiting" and waits:
                assert len(waits) == 1
                checkpoint = await world.app.store.read_checkpoint(turn.run_id)
                assert checkpoint is not None and checkpoint[0]["run_id"] == turn.run_id
                assert checkpoint[1] == waits[0].data["checkpoint_fingerprint"]
                assert not any(event.seq > waits[0].seq and event.kind in {
                    "model_start", "tool_intent", "tool_start", "tool_end",
                } for event in events)
                return waits[0]
            assert view.status not in {"completed", "failed", "aborted", "interrupted"}, {
                "run": view.model_dump(mode="json"),
                "events": [(event.kind, event.data) for event in events][-15:],
            }
            assert world.app.collaboration.execution.failure is None
            await asyncio.sleep(0.02)


async def _rows(world, table):
    result = await world.app.store.work_read(lambda conn: conn.execute(select(table)))
    return [dict(row) for row in result.mappings()]


async def _assert_offline_wait_recovery(world, tmp_path, consumer):
    import sqlite3

    from krim_agent.storage.sqlite import SQLiteStore

    for variant in ("complete", "missing_marker", "bad_checkpoint", "stopped", "terminal"):
        path = tmp_path / ("consumer-recovery-" + variant + ".sqlite")
        # SQLite backup includes the committed WAL while the live application
        # keeps running. Fault injection affects only the private offline copy.
        async with world.app.store.lock:
            with sqlite3.connect(tmp_path / "environment.sqlite") as source:
                with sqlite3.connect(path) as target:
                    source.backup(target)
        with sqlite3.connect(path) as target:
            target.execute("UPDATE runs SET status='running' WHERE id=?", (consumer.run_id,))
            if variant == "missing_marker":
                target.execute("DELETE FROM run_events WHERE run_id=? AND kind=?",
                               (consumer.run_id, "workspace_action_wait"))
            elif variant == "bad_checkpoint":
                target.execute("UPDATE park_checkpoints SET fingerprint=? WHERE run_id=?",
                               ("0" * 64, consumer.run_id))
            elif variant == "stopped":
                target.execute("UPDATE runs SET stop_requested=1 WHERE id=?", (consumer.run_id,))
            elif variant == "terminal":
                target.execute("UPDATE runs SET status='completed' WHERE id=?", (consumer.run_id,))
        store = await SQLiteStore.open(path)
        try:
            await store.recover()
            snapshot = await store.snapshot(consumer.run_id)
            expected = ("awaiting" if variant == "complete" else
                        "completed" if variant == "terminal" else "interrupted")
            assert snapshot.run.status == expected, (variant, snapshot.run)
            await store.recover()
            assert (await store.snapshot(consumer.run_id)).run.status == expected
            assert not any(event.kind == "workspace_action_wait_resolved"
                           for event in snapshot.events)
        finally:
            await store.close()


async def _assert_readonly_consumer(world, delivery_id, writer, consumer):
    history = await _phases(world, delivery_id)
    assert [phase["phase"] for phase in history] == [0, 2], history
    assert history[0]["run_id"] == writer.run_id
    assert history[1]["run_id"] == consumer.run_id
    assert history[0]["turn_id"] == writer.id and history[1]["turn_id"] == consumer.id
    assert history[0]["is_current"] is False and history[1]["is_current"] is True
    assert writer.run_id != consumer.run_id and writer.session_id != consumer.session_id
    assert history[0]["segment_id"] != history[1]["segment_id"]
    segment = await world.app.store.work_read(lambda conn: conn.scalar(select(
        execution_segments.c.workspace,
    ).where(execution_segments.c.id == history[1]["segment_id"])))
    assert segment is None, "consumer must never inherit the old writable binding"
    assert (await world.app.service.get(writer.run_id)).status == "completed"
    assert (await session_sql.get_turn(world.app.store, writer.id)).status == "completed"
    consumer_events = await _events(world, consumer.run_id)
    assert not any(event.kind == "workspace_prepared" for event in consumer_events)
    assert len([request for request in world.port.requests
                if request.operation_id.startswith("op-bootstrap-")]) == 1


async def test_consumer_collects_writer_artifact_and_resumes_same_run_after_host_approval(
    tmp_path, monkeypatch,
):
    model = ConsumerScript(integrate=True)
    async with environment_application(tmp_path, monkeypatch, model, sandbox=True) as world:
        root = await _ready(world)
        manual_sessions = _manual_before_submit(world, monkeypatch)
        grant = await open_room(world.app, world.actor, world.workspace, world.project)
        await _isolated(world, grant)
        accepted = await send(world.app, grant, "consumer-input", "room", targets=("alpha",),
                              text="Edit value.txt in the selected independent copy.")
        delivery_id = accepted.deliveries[0].id
        writer = await _launch(world, delivery_id)
        approvals = await _finish_approvals(world, writer, prefix="consumer-writer")
        assert any(item["call_id"] == "bootstrap-" + writer.run_id for item in approvals)
        assert any(item["name"] == "write" for item in approvals)
        consumer = await _consumer_turn(world, delivery_id)
        marker = await _consumer_wait(world, consumer)
        await _assert_offline_wait_recovery(world, tmp_path, consumer)
        await _assert_readonly_consumer(world, delivery_id, writer, consumer)
        assert len(model.writer_calls) == 2 and len(model.consumer_calls) == 3
        assert not model.resumed
        artifacts = await _rows(world, peer_workspace_artifacts)
        actions = await _rows(world, peer_workspace_actions)
        assert len(artifacts) == len(actions) == 1
        artifact, action = artifacts[0], actions[0]
        assert model.artifact is not None
        assert artifact["id"] == model.artifact["id"]
        assert artifact["source_run_id"] == writer.run_id
        assert artifact["source_run_id"] != consumer.run_id
        assert action["artifact_id"] == artifact["id"] and action["state"] == "accepted"
        assert marker.data["action_id"] == action["id"]
        assert marker.data["provider_call_id"] == "consumer-integrate"
        assert marker.data["consumer_run_id"] == consumer.run_id
        record = await _preparation(world, delivery_id)
        directory = record["intent"]["assignment"]["directory"]
        assert (root / directory / "value.txt").read_text(encoding="utf-8") == RESULT
        assert (root / "value.txt").read_text(encoding="utf-8") == SOURCE

        control = await _action_turn(world, action["id"])
        assert len({writer.run_id, consumer.run_id, control.run_id}) == 3
        assert control.session_id in manual_sessions
        pending = await _approval_or_terminal(world, control.run_id)
        assert isinstance(pending, dict) and pending["name"] == "workspace_action", pending
        assert pending["arguments"]["patch_fingerprint"] == artifact["patch_fingerprint"]
        assert (await world.app.service.get(consumer.run_id)).status == "awaiting"
        assert len(model.consumer_calls) == 3
        await _approve(
            world, control.session_id, control.id, pending, key="consumer-approve-action",
        )
        await _finish_approvals(world, control, prefix="consumer-action-file")
        await wait_delivery(delivery_id, world.app)

        result = await world.app.collaboration.execution.workspace_action(grant, action["id"])
        assert result.state == "completed" and result.outcome.state == "integrated", result
        assert result.outcome.applied == ("value.txt",)
        assert (result.operation_session_id, result.operation_turn_id, result.operation_run_id) == (
            control.session_id, control.id, control.run_id,
        )
        assert (root / "value.txt").read_text(encoding="utf-8") == RESULT
        assert model.resumed and len(model.consumer_calls) == 4
        assert model.action["id"] == result.id
        assert (await world.app.service.get(consumer.run_id)).status == "completed"
        await _assert_readonly_consumer(world, delivery_id, writer, consumer)
        events = await _events(world, consumer.run_id)
        waits = [event for event in events if event.kind == "workspace_action_wait"]
        resolved = [event for event in events if event.kind == "workspace_action_wait_resolved"]
        assert len(waits) == len(resolved) == 1
        assert resolved[0].data["wait_id"] == marker.data["wait_id"]
        assert resolved[0].data["action_id"] == result.id
        assert resolved[0].data["state"] == "completed"
        assert resolved[0].data["result_fingerprint"] == fingerprint({
            "state": result.state, "outcome": result.outcome.model_dump(mode="json"),
            "removed_files": result.removed_files,
        })
        assert resolved[0].seq > marker.seq
        assert any(event.kind == "model_start" and event.seq > resolved[0].seq for event in events)
        integrate_calls = [event for event in events if event.kind == "tool_end"
                           and event.data.get("name") == "collab_workspace_integrate"]
        assert len(integrate_calls) == 1 and integrate_calls[0].seq < marker.seq
        assert not any(event.kind == "model_start"
                       for event in await _events(world, control.run_id))
        assert [row["id"] for row in await _rows(world, peer_workspace_actions)] == [result.id]
        assert len(await _rows(world, peer_workspace_artifacts)) == 1


async def test_active_writer_blocks_collect_then_consumer_has_no_project_tools(
    tmp_path, monkeypatch,
):
    model = ConsumerScript(integrate=False)
    async with environment_application(tmp_path, monkeypatch, model, sandbox=True) as world:
        root = await _ready(world)
        _manual_before_submit(world, monkeypatch)
        grant = await open_room(world.app, world.actor, world.workspace, world.project)
        await _isolated(world, grant)
        accepted = await send(world.app, grant, "active-writer-input", "room", targets=("alpha",),
                              text="Edit value.txt in the selected independent copy.")
        delivery_id = accepted.deliveries[0].id
        writer = await _launch(world, delivery_id)
        bootstrap = await _approval_or_terminal(world, writer.run_id)
        assert isinstance(bootstrap, dict) and bootstrap["call_id"] == "bootstrap-" + writer.run_id
        await _approve(world, writer.session_id, writer.id, bootstrap, key="busy-approve-bootstrap")
        write = await _approval_or_terminal(world, writer.run_id)
        assert isinstance(write, dict) and write["name"] == "write", write
        preparation = await _preparation(world, delivery_id)
        with pytest.raises(ServiceError) as blocked:
            await world.app.collaboration.execution.collect_workspace_artifact(
                grant, delivery_id, request_key="collect-active-writer",
                expected_preparation_revision=preparation["revision"],
            )
        assert blocked.value.code == "workspace_busy"
        assert await _rows(world, peer_workspace_artifacts) == []
        assert await _rows(world, peer_workspace_actions) == []
        assert (root / "value.txt").read_text(encoding="utf-8") == SOURCE
        assert not model.consumer_calls
        assert [phase["phase"] for phase in await _phases(world, delivery_id)] == [0]
        await _approve(world, writer.session_id, writer.id, write, key="busy-approve-write")
        await _finish_approvals(world, writer, prefix="busy-finish-writer")
        await wait_delivery(delivery_id, world.app)
        consumer = await _consumer_turn(world, delivery_id)
        await _assert_readonly_consumer(world, delivery_id, writer, consumer)
        assert len(model.consumer_calls) == 1
        assert model.consumer_calls[0]["tools"] <= _REVIEW_TOOLS
        assert (await world.app.service.get(consumer.run_id)).status == "completed"
        assert await _rows(world, peer_workspace_artifacts) == []
        assert await _rows(world, peer_workspace_actions) == []
        assert (root / "value.txt").read_text(encoding="utf-8") == SOURCE
