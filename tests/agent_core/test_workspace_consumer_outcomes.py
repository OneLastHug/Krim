"""Real consumer conflict and denied action outcomes, without seeded receipts.

The existing development fixture replaces container transport only. Conflict
changes the real source file after the writer finishes and collection closes;
denial uses the ordinary SessionService approval API. C0 runs these tests on
its assembled consumer version. No synthetic unknown result is constructed.
"""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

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
from test_workspace_consumer_integration import (
    _REVIEW_TOOLS,
    ConsumerScript,
    _assert_readonly_consumer,
    _consumer_turn,
    _consumer_wait,
    _events,
    _isolated,
    _result,
    _rows,
)

from krim_agent.contracts import ApprovalReply, fingerprint
from krim_agent.providers.types import ModelText, ModelToolCall
from krim_agent.sessions.types import ControlRequest
from krim_agent.storage.development_models import development_operations
from krim_agent.storage.peer_workspace_models import (
    peer_workspace_actions,
    peer_workspace_artifacts,
)

CONCURRENT_SOURCE = "source-changed-after-writer\n"


class OutcomeScript(ConsumerScript):
    """Reuse actual writer/review tools and stop only at a deterministic input gate."""

    def __init__(self, *, conflict):
        super().__init__(integrate=True)
        self.conflict = conflict
        self.integrate_ready = asyncio.Event()
        self.release_integrate = asyncio.Event()
        self.host_facts = None

    async def stream(self, messages, tools):
        names = {tool["name"] for tool in tools}
        if "write" not in names and len(self.consumer_calls) == 3:
            assert names and names <= _REVIEW_TOOLS, names
            self.consumer_calls.append({"tools": names, "messages": list(messages)})
            self.action = _result(messages, "consumer-integrate")
            assert self.action["state"] == "accepted", self.action
            facts = []
            for message in messages:
                if message.role != "user":
                    continue
                try:
                    value = json.loads(message.content)
                except json.JSONDecodeError:
                    continue
                if (isinstance(value, dict)
                        and value.get("host_operation") == "workspace_action_result"):
                    facts.append(value)
            assert len(facts) == 1, facts
            self.host_facts = facts[0]
            assert self.host_facts["action_id"] == self.action["id"]
            assert self.host_facts["state"] == "failed", self.host_facts
            assert self.host_facts["replay_forbidden"] is True
            if self.conflict:
                outcome = self.host_facts["outcome"]
                assert outcome["state"] == "failed" and outcome["code"] == "workspace_conflict"
                assert outcome["conflicts"] == ["value.txt"]
                assert outcome["applied"] == [] and outcome["pending"] == ["value.txt"]
            else:
                assert self.host_facts["outcome"] is None
            self.resumed = True
            yield ModelText(text="The original host action failed; its result is preserved.")
            return

        assert not self.resumed, "the consumer must not poll or resubmit after its terminal result"
        async for event in super().stream(messages, tools):
            if isinstance(event, ModelToolCall) and event.name == "collab_workspace_integrate":
                # Collection has actually returned. The test may now change the
                # source before this real integrate invocation reaches the host.
                self.integrate_ready.set()
                await asyncio.wait_for(self.release_integrate.wait(), 60)
            yield event


@asynccontextmanager
async def _pending_outcome(tmp_path, monkeypatch, *, conflict):
    model = OutcomeScript(conflict=conflict)
    async with environment_application(tmp_path, monkeypatch, model, sandbox=True) as world:
        try:
            root = await _ready(world)
            _manual_before_submit(world, monkeypatch)
            grant = await open_room(world.app, world.actor, world.workspace, world.project)
            await _isolated(world, grant)
            accepted = await send(
                world.app, grant, "consumer-outcome-input", "room", targets=("alpha",),
                text="Edit value.txt in the selected independent copy.",
            )
            delivery_id = accepted.deliveries[0].id
            writer = await _launch(world, delivery_id)
            approvals = await _finish_approvals(world, writer, prefix="outcome-writer")
            assert any(item["call_id"] == "bootstrap-" + writer.run_id for item in approvals)
            assert any(item["name"] == "write" for item in approvals)
            consumer = await _consumer_turn(world, delivery_id)
            await asyncio.wait_for(model.integrate_ready.wait(), 60)
            assert (await world.app.service.get(writer.run_id)).status == "completed"
            assert len(model.consumer_calls) == 3 and not model.resumed
            assert await _rows(world, peer_workspace_actions) == []
            artifacts = await _rows(world, peer_workspace_artifacts)
            assert len(artifacts) == 1 and model.artifact is not None
            artifact = artifacts[0]
            assert artifact["id"] == model.artifact["id"]
            assert artifact["source_run_id"] == writer.run_id
            record = await _preparation(world, delivery_id)
            assert record["intent"]["baseline"]["baseline_source"] is not None
            directory = record["intent"]["assignment"]["directory"]
            assert (root / directory / "value.txt").read_text(encoding="utf-8") == RESULT
            assert (root / "value.txt").read_text(encoding="utf-8") == SOURCE
            if conflict:
                (root / "value.txt").write_text(CONCURRENT_SOURCE, encoding="utf-8")
            model.release_integrate.set()
            marker = await _consumer_wait(world, consumer)
            actions = await _rows(world, peer_workspace_actions)
            assert len(actions) == 1
            action = actions[0]
            assert action["artifact_id"] == artifact["id"] and action["state"] == "accepted"
            assert marker.data["action_id"] == action["id"]
            assert marker.data["provider_call_id"] == "consumer-integrate"
            await _assert_readonly_consumer(world, delivery_id, writer, consumer)
            control = await _action_turn(world, action["id"])
            pending = await _approval_or_terminal(world, control.run_id)
            assert isinstance(pending, dict) and pending["name"] == "workspace_action", pending
            assert pending["arguments"]["action_id"] == action["id"]
            assert pending["arguments"]["patch_fingerprint"] == artifact["patch_fingerprint"]
            assert (await world.app.service.get(consumer.run_id)).status == "awaiting"
            assert len(model.consumer_calls) == 3 and not model.resumed
            yield SimpleNamespace(
                world=world, root=root, grant=grant, model=model, delivery_id=delivery_id,
                writer=writer, consumer=consumer, marker=marker, artifact=artifact,
                action=action, control=control, pending=pending, directory=directory,
                source_text=CONCURRENT_SOURCE if conflict else SOURCE,
            )
        finally:
            model.release_integrate.set()


async def _deny(value):
    world, turn, pending = value.world, value.control, value.pending
    session = await world.app.sessions.get(world.actor, world.workspace, turn.session_id)
    await world.app.sessions.control(
        world.actor, world.workspace, turn.session_id, "approval",
        ControlRequest(request_key="deny-consumer-action", expected_revision=session.revision),
        turn_id=turn.id, request_id=pending["request_id"],
        approval=ApprovalReply(
            request_key="deny-consumer-action", call_id=pending["call_id"],
            tool_hash=pending["tool_hash"], arguments_hash=pending["arguments_hash"],
            allow=False,
        ),
    )


async def _assert_failed_result(value):
    world, model = value.world, value.model
    try:
        async with asyncio.timeout(15):
            while True:
                result = await world.app.collaboration.execution.workspace_action(
                    value.grant, value.action["id"],
                )
                if result.state != "accepted":
                    break
                assert world.app.collaboration.execution.failure is None
                await asyncio.sleep(0.02)
    except TimeoutError:
        control = await world.app.service.get(value.control.run_id)
        raise AssertionError({
            "action": result.model_dump(mode="json"),
            "control": control.model_dump(mode="json"),
        }) from None
    assert result.state == "failed", result
    await wait_delivery(value.delivery_id, world.app)
    assert result.request.model_dump(mode="json") == value.action["request"]
    assert (result.operation_session_id, result.operation_turn_id, result.operation_run_id) == (
        value.control.session_id, value.control.id, value.control.run_id,
    )
    outcome = result.outcome.model_dump(mode="json") if result.outcome is not None else None
    assert model.resumed and len(model.writer_calls) == 2 and len(model.consumer_calls) == 4
    assert model.host_facts == {
        "host_operation": "workspace_action_result", "wait_id": value.marker.data["wait_id"],
        "preparation_id": value.action["preparation_id"], "action_id": result.id,
        "state": result.state, "outcome": outcome, "removed_files": result.removed_files,
        "replay_forbidden": True,
    }
    assert model.action["id"] == result.id
    assert (await world.app.service.get(value.consumer.run_id)).status == "completed"
    await _assert_readonly_consumer(world, value.delivery_id, value.writer, value.consumer)
    events = await _events(world, value.consumer.run_id)
    waits = [event for event in events if event.kind == "workspace_action_wait"]
    resolved = [event for event in events if event.kind == "workspace_action_wait_resolved"]
    assert len(waits) == len(resolved) == 1
    assert resolved[0].data == {
        "wait_id": value.marker.data["wait_id"], "action_id": result.id, "state": result.state,
        "result_fingerprint": fingerprint({
            "state": result.state, "outcome": outcome, "removed_files": result.removed_files,
        }),
    }
    assert resolved[0].seq > waits[0].seq
    assert not any(event.kind in {"model_start", "tool_intent", "tool_start", "tool_end"}
                   and waits[0].seq < event.seq < resolved[0].seq for event in events)
    assert any(event.kind == "model_start" and event.seq > resolved[0].seq for event in events)
    integrate = [event for event in events if event.kind == "tool_end"
                 and event.data.get("name") == "collab_workspace_integrate"]
    assert len(integrate) == 1 and integrate[0].seq < waits[0].seq
    actions = await _rows(world, peer_workspace_actions)
    assert len(actions) == 1 and actions[0]["id"] == result.id
    assert actions[0]["state"] == "failed" and actions[0]["request"] == value.action["request"]
    assert await _rows(world, peer_workspace_artifacts) == [value.artifact]
    assert (value.root / "value.txt").read_text(encoding="utf-8") == value.source_text
    assert (value.root / value.directory / "value.txt").read_text(encoding="utf-8") == RESULT
    preparation = await _preparation(world, value.delivery_id)
    assert preparation["state"] == "ready" and preparation["active_action_id"] is None
    assert preparation["clean_write_revision"] != preparation["last_write_revision"]
    control_events = await _events(world, value.control.run_id)
    assert not any(event.kind == "model_start" for event in control_events)
    return result, control_events


async def test_consumer_receives_real_same_file_conflict_without_replaying_action(
    tmp_path, monkeypatch,
):
    async with _pending_outcome(tmp_path, monkeypatch, conflict=True) as value:
        await _approve(
            value.world, value.control.session_id, value.control.id, value.pending,
            key="approve-consumer-conflict",
        )
        await _finish_approvals(value.world, value.control, prefix="conflict-action-file")
        result, control_events = await _assert_failed_result(value)
        assert result.outcome is not None
        assert result.outcome.state == "failed" and result.outcome.code == "workspace_conflict"
        assert result.outcome.conflicts == ("value.txt",)
        assert result.outcome.applied == () and result.outcome.pending == ("value.txt",)
        evidence = [event.data for event in control_events
                    if event.kind == "workspace_action_result"]
        assert len(evidence) == 1 and evidence[0]["state"] == "failed"
        assert evidence[0]["outcome"] == result.outcome.model_dump(mode="json")
        receipt = await value.world.app.store.work_read(lambda conn: conn.scalar(select(
            development_operations.c.receipt,
        ).where(development_operations.c.operation_id == "op-wsaction-" + result.id)))
        assert receipt["state"] == "failed"


async def test_consumer_receives_denied_host_action_in_same_run_without_dispatch(
    tmp_path, monkeypatch,
):
    async with _pending_outcome(tmp_path, monkeypatch, conflict=False) as value:
        requests_before = len(value.world.port.requests)
        await _deny(value)
        terminal = await _approval_or_terminal(value.world, value.control.run_id)
        assert not isinstance(terminal, dict), terminal
        assert terminal.status == "failed" and terminal.code == "approval_denied", terminal
        result, control_events = await _assert_failed_result(value)
        assert result.outcome is None and result.removed_files is None
        replies = [event for event in control_events if event.kind == "approval_reply"]
        assert len(replies) == 1 and replies[0].data["request_id"] == value.pending["request_id"]
        assert replies[0].data["reply"]["allow"] is False
        assert replies[0].data["reply"]["call_id"] == value.pending["call_id"]
        assert not any(event.kind == "workspace_action_started" for event in control_events)
        assert len(value.world.port.requests) == requests_before
        receipts = await value.world.app.store.work_read(lambda conn: conn.execute(select(
            development_operations.c.operation_id,
        ).where(development_operations.c.run_id == value.control.run_id)))
        assert list(receipts.scalars()) == [], "denied host action must not admit a mutation"
