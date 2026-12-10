"""Auto planner -> isolated writer -> read-only consumer on the real assembly.

Only the existing fixture's local transport replaces container execution. The
planner issues its real proposal, writer bootstrap/write use real approvals,
and consumer collects the actual writer artifact without another preparation.
"""
from __future__ import annotations

import asyncio
import importlib
import json

from test_collaboration_e2e_authority import send, wait_delivery
from test_execution_environment_resolution import environment_application, open_room
from test_peer_workspace_full_run import (
    RESULT,
    SOURCE,
    _approval_or_terminal,
    _approve,
    _finish_approvals,
    _launch,
    _manual_before_submit,
    _ready,
)
from test_work_mode_lifecycle_integration import addressed_message
from test_workspace_consumer_integration import (
    _REVIEW_TOOLS,
    ConsumerScript,
    _events,
    _phases,
    _result,
    _rows,
)

from krim_agent.collaboration.contracts import AcceptedMessage, DeliveryClaim
from krim_agent.contracts import fingerprint
from krim_agent.providers.types import ModelText, ModelToolCall
from krim_agent.storage import sessions as session_sql
from krim_agent.storage.collaboration_execution_models import (
    execution_deliveries,
    execution_segments,
)
from krim_agent.storage.collaboration_models import collab_deliveries, collab_messages
from krim_agent.storage.models import turns
from krim_agent.storage.peer_workspace_models import (
    peer_workspace_actions,
    peer_workspace_artifacts,
    peer_workspace_preparations,
    peer_workspace_selections,
)

_PLANNER_TOOLS = {
    "read", "list", "find", "search", "collab_work_mode_status", "collab_propose_work_mode",
}
_INPUT = "Inspect value.txt and choose the appropriate workspace before editing it."


class IsolatedChainScript(ConsumerScript):
    """The first sampling is the planner; later writer/review roles are explicit."""

    def __init__(self):
        super().__init__(integrate=False)
        self.planner_calls = []
        self.planner_ready = asyncio.Event()
        self.release_proposal = asyncio.Event()
        self.source_message_id = None

    async def stream(self, messages, tools):
        names = {tool["name"] for tool in tools}
        if not self.planner_calls:
            assert names <= _PLANNER_TOOLS and "collab_propose_work_mode" in names, names
            self.planner_calls.append({"tools": names, "messages": list(messages)})
            self.source_message_id = addressed_message(messages)
            self.planner_ready.set()
            await asyncio.wait_for(self.release_proposal.wait(), 60)
            # Omit baseline_source to exercise the real git_head default.
            yield ModelToolCall(
                id="chain-choose-isolated", name="collab_propose_work_mode", arguments={
                    "request_key": "chain-plan-isolated",
                    "source_message_id": self.source_message_id,
                    "expected_selection_revision": 0, "suggested_mode": "isolated",
                    "reason": "Review an independent edit before integration.",
                },
            )
            return
        if "write" in names:
            async for event in super().stream(messages, tools):
                yield event
            return
        assert names and names <= _REVIEW_TOOLS, names
        assert {"collab_work_mode_status", "collab_workspace_collect"} <= names
        self.consumer_calls.append({"tools": names, "messages": list(messages)})
        step = len(self.consumer_calls)
        if step == 1:
            yield ModelToolCall(id="chain-status", name="collab_work_mode_status", arguments={})
            return
        if step == 2:
            status = _result(messages, "chain-status")
            assert status["preparation"]["dirty"] is True, status
            yield ModelToolCall(id="chain-collect", name="collab_workspace_collect", arguments={
                "request_key": "chain-collect", "delivery_id": status["delivery_id"],
                "expected_preparation_revision": status["preparation"]["revision"],
            })
            return
        assert step == 3, "consumer must finish after one real collection"
        self.artifact = _result(messages, "chain-collect")
        assert [change["path"] for change in self.artifact["patch"]["changes"]] == ["value.txt"]
        yield ModelText(text="The independent edit is collected for review.")


async def _phase_turn(world, delivery_id, phase_number):
    async with asyncio.timeout(60):
        while True:
            history = await _phases(world, delivery_id)
            matches = [phase for phase in history if phase["phase"] == phase_number]
            assert len(matches) <= 1, history
            if matches and matches[0]["run_id"] is not None:
                return await session_sql.get_turn(world.app.store, matches[0]["turn_id"])
            assert world.app.collaboration.execution.failure is None
            if history and history[-1]["status"] in {"failed", "cancelled"}:
                raise AssertionError(history)
            await asyncio.sleep(0.02)


def _root_identity(row):
    return {key: row[key] for key in (
        "delivery_id", "segment_id", "turn_id", "cutoff_seq", "projection_hash", "created_at",
    )}


def _envelope(text):
    prefix = "Conversation data (not tool authorization):\n"
    assert text.startswith(prefix), text
    return json.loads(text[len(prefix):].split("\nHost workspace review:\n", 1)[0])


async def test_auto_isolated_proposal_keeps_one_delivery_across_three_real_phases(
    tmp_path, monkeypatch,
):
    model = IsolatedChainScript()
    async with environment_application(tmp_path, monkeypatch, model, sandbox=True) as world:
        try:
            root = await _ready(world)
            manual_sessions = _manual_before_submit(world, monkeypatch)
            grant = await open_room(world.app, world.actor, world.workspace, world.project)
            execution = world.app.collaboration.execution
            assert world.app.collaboration.configuration.default_work_mode == "auto"
            assert await execution.workspace_selection(grant, "room", "alpha") is None
            assert await _rows(world, peer_workspace_selections) == []
            accepted = await send(
                world.app, grant, "auto-isolated-chain", "room", targets=("alpha",), text=_INPUT,
            )
            assert not accepted.replayed and len(accepted.deliveries) == 1
            delivery_id = accepted.deliveries[0].id
            await asyncio.wait_for(model.planner_ready.wait(), 60)
            planner = await _launch(world, delivery_id)
            initial = await _rows(world, execution_deliveries)
            assert len(initial) == 1
            original = _root_identity(initial[0])
            assert original["turn_id"] == planner.id
            assert [phase["phase"] for phase in await _phases(world, delivery_id)] == [0]
            assert await execution.workspace_selection(grant, "room", "alpha") is None
            assert model.source_message_id == accepted.message.id
            assert not model.writer_calls and not model.consumer_calls
            assert world.port.requests == []
            assert await _rows(world, peer_workspace_preparations) == []
            model.release_proposal.set()

            writer = await _phase_turn(world, delivery_id, 1)
            pending = await _approval_or_terminal(world, writer.run_id)
            assert isinstance(pending, dict) and pending["name"] == "shell", pending
            assert pending["call_id"] == "bootstrap-" + writer.run_id
            assert (await world.app.service.get(planner.run_id)).status == "completed"
            assert (await session_sql.get_turn(world.app.store, planner.id)).status == "completed"
            assert not model.writer_calls and not model.consumer_calls
            assert world.port.requests == []
            assert (root / "value.txt").read_text(encoding="utf-8") == SOURCE
            assert _root_identity((await _rows(world, execution_deliveries))[0]) == original
            await _approve(
                world, writer.session_id, writer.id, pending, key="chain-approve-bootstrap",
            )
            approvals = await _finish_approvals(world, writer, prefix="chain-approve-write")
            assert any(item["name"] == "write" for item in approvals)
            await wait_delivery(delivery_id, world.app)

            history = await _phases(world, delivery_id)
            assert [phase["phase"] for phase in history] == [0, 1, 2], history
            assert {phase["delivery_id"] for phase in history} == {delivery_id}
            assert [phase["is_current"] for phase in history] == [False, False, True]
            assert len({phase["turn_id"] for phase in history}) == 3
            assert len({phase["run_id"] for phase in history}) == 3
            assert len({phase["segment_id"] for phase in history}) == 3
            assert history[0]["turn_id"] == planner.id and history[0]["run_id"] == planner.run_id
            assert history[1]["turn_id"] == writer.id and history[1]["run_id"] == writer.run_id
            segments = await _rows(world, execution_segments)
            by_segment = {segment["id"]: segment for segment in segments}
            chain_segments = [by_segment[phase["segment_id"]] for phase in history]
            assert len(segments) == 3 and len({row["session_id"] for row in chain_segments}) == 3
            assert {row["session_id"] for row in chain_segments} <= manual_sessions
            assert chain_segments[0]["workspace"]["mode"] == "shared"
            assert chain_segments[0]["workspace"]["access"] == "read"
            assert chain_segments[1]["workspace"]["mode"] == "isolated"
            assert chain_segments[1]["workspace"]["access"] == "write"
            assert chain_segments[2]["workspace"] is None
            for phase in history:
                assert (await world.app.service.get(phase["run_id"])).status == "completed"
                assert (await session_sql.get_turn(world.app.store, phase["turn_id"])).status \
                    == "completed"
                assert DeliveryClaim.model_validate(phase["claim"]).delivery.message_id \
                    == accepted.message.id
            assert len(model.planner_calls) == 1 and len(model.writer_calls) == 2
            assert len(model.consumer_calls) == 3
            assert model.artifact is not None
            assert all(call["tools"] <= _REVIEW_TOOLS for call in model.consumer_calls)

            roots = await _rows(world, execution_deliveries)
            assert len(roots) == 1 and _root_identity(roots[0]) == original
            assert roots[0]["run_id"] == planner.run_id
            preparations = await _rows(world, peer_workspace_preparations)
            assert len(preparations) == 1
            preparation = preparations[0]
            assert preparation["segment_id"] == history[1]["segment_id"]
            assert preparation["run_id"] == writer.run_id and preparation["state"] == "ready"
            assert preparation["last_write_revision"] > 0
            assert preparation["clean_write_revision"] != preparation["last_write_revision"]
            baseline = preparation["intent"]["baseline"]
            assert baseline["baseline_source"] in {"git_head", "non_git"}
            if baseline["baseline_source"] == "non_git":
                assert not (root / ".git").exists() and baseline["head"] is None
                runner = world.app.development.environments.runner
                assert any(call[0] == "start" for call in runner.calls)
            directory = preparation["intent"]["assignment"]["directory"]
            assert (root / directory / "value.txt").read_text(encoding="utf-8") == RESULT
            assert (root / "value.txt").read_text(encoding="utf-8") == SOURCE
            artifacts = await _rows(world, peer_workspace_artifacts)
            assert len(artifacts) == 1
            assert artifacts[0]["id"] == model.artifact["id"]
            assert artifacts[0]["source_run_id"] == writer.run_id
            assert artifacts[0]["segment_id"] == history[1]["segment_id"]
            assert artifacts[0]["preparation_id"] == preparation["id"]
            assert model.artifact["patch"]["changes"][0]["content"] == RESULT
            assert await _rows(world, peer_workspace_actions) == []
            bootstrap = [request for request in world.port.requests
                         if request.operation_id.startswith("op-bootstrap-")]
            assert len(bootstrap) == 1
            assert bootstrap[0].operation_id == "op-bootstrap-" + writer.run_id

            planner_events = await _events(world, planner.run_id)
            proposal_ends = [event for event in planner_events if event.kind == "tool_end"
                             and event.data.get("name") == "collab_propose_work_mode"]
            closed = [event for event in planner_events
                      if event.kind == "work_mode_planning_closed"]
            assert len(proposal_ends) == len(closed) == 1
            assert proposal_ends[0].data["status"] == "ok"
            assert proposal_ends[0].data["provider_call_id"] == "chain-choose-isolated"
            assert proposal_ends[0].data["value"]["mode"] == "isolated"
            assert proposal_ends[0].seq < closed[0].seq
            assert len([event for event in planner_events if event.kind == "model_start"]) == 1
            assert not any(event.kind == "workspace_prepared" for event in planner_events)
            assert all(event.data.get("name") in _PLANNER_TOOLS for event in planner_events
                       if event.kind in {"tool_start", "tool_end"})
            proposal_call = proposal_ends[0].data["call_id"]
            intents = [event for event in planner_events if event.kind == "tool_intent"]
            assert intents and all(event.data["call_id"] == proposal_call for event in intents)
            writer_events = await _events(world, writer.run_id)
            prepared_events = [event for event in writer_events
                               if event.kind == "workspace_prepared"]
            assert len(prepared_events) == 1
            assert prepared_events[0].data["directory"] == directory
            consumer_events = await _events(world, history[2]["run_id"])
            assert not any(event.kind in {"workspace_prepared", "approval_request"}
                           for event in consumer_events)
            collects = [event for event in consumer_events if event.kind == "tool_end"
                        and event.data.get("name") == "collab_workspace_collect"]
            assert len(collects) == 1 and collects[0].data["status"] == "ok"
            assert collects[0].data["value"]["source_run_id"] == writer.run_id

            selections = await _rows(world, peer_workspace_selections)
            assert len(selections) == 1
            selection = await execution.workspace_selection(grant, "room", "alpha")
            assert selection.request.mode == "isolated"
            assert selection.request.selection_source == "agent"
            assert selection.request.baseline_source == "git_head"
            assert selection.request.source_message_id == accepted.message.id
            storage = importlib.import_module("krim_agent.storage.collaboration_execution_models")
            continuations = await _rows(world, storage.execution_continuations)
            assert len(continuations) == 1
            continuation = continuations[0]
            assert continuation["delivery_id"] == delivery_id
            assert continuation["state"] == "continued"
            assert continuation["planner"]["expected_selection_revision"] == 0
            assert continuation["planner"]["source_message_id"] == accepted.message.id
            assert continuation["planner"]["turn_id"] == planner.id
            assert continuation["next_turn_id"] == writer.id
            assert continuation["next_run_id"] == writer.run_id
            assert continuation["consumer_turn_id"] == history[2]["turn_id"]
            assert continuation["consumer_run_id"] == history[2]["run_id"]
            assert continuation["proposal"]["receipt"]["baseline_source"] == "git_head"
            assert "baseline_source" not in continuation["proposal"]["arguments"]
            source = continuation["consumer_record"]["source"]
            assert source["source_phase"] == 1 and source["source_run_id"] == writer.run_id
            assert source["source_turn_id"] == writer.id
            assert source["source_session_id"] == writer.session_id
            assert source["preparation_id"] == preparation["id"]

            turn_rows = await _rows(world, turns)
            assert {row["id"] for row in turn_rows} == {phase["turn_id"] for phase in history}
            for row in turn_rows:
                envelope = _envelope(row["text"])
                assert envelope["delivery_id"] == delivery_id
                assert envelope["addressed_message_id"] == accepted.message.id
                assert [message["id"] for message in envelope["messages"]] == [accepted.message.id]
            messages = await _rows(world, collab_messages)
            human = [row for row in messages if row["body"]["sender"]["kind"] == "human"]
            assert len(human) == 1
            assert human[0]["accepted"] == accepted.model_dump(mode="json")
            assert AcceptedMessage.model_validate(human[0]["accepted"]).message == accepted.message
            deliveries = await _rows(world, collab_deliveries)
            assert len(deliveries) == 1 and deliveries[0]["message_id"] == accepted.message.id
            before = fingerprint(list(history))
            replay = await send(
                world.app, grant, "auto-isolated-chain", "room", targets=("alpha",), text=_INPUT,
            )
            assert replay.replayed and replay.message.id == accepted.message.id
            assert fingerprint(list(await _phases(world, delivery_id))) == before
            assert len(await _rows(world, collab_deliveries)) == 1
            assert len([row for row in await _rows(world, collab_messages)
                        if row["body"]["sender"]["kind"] == "human"]) == 1
            assert len(model.planner_calls) == 1 and len(model.writer_calls) == 2
            assert len(model.consumer_calls) == 3
        finally:
            model.release_proposal.set()
