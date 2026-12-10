from __future__ import annotations

import asyncio
import json
import traceback

import pytest
from sqlalchemy import select
from test_collaboration_e2e_authority import send
from test_execution_environment_resolution import environment_application, open_room
from test_work_mode_lifecycle_integration import addressed_message, prepare

from krim_agent.collaboration.execution.workspace_contracts import PeerWorkspaceSelectionRequest
from krim_agent.collaboration.execution.workspace_review import workspace_review
from krim_agent.contracts import ServiceError
from krim_agent.providers.types import ModelText, ModelToolCall
from krim_agent.storage.collaboration_models import collab_deliveries
from krim_agent.storage.models import run_events, runs


@pytest.mark.parametrize("mode", ["auto", "shared", "isolated"])
async def test_project_peer_dispatch_preserves_sender_and_starts_three_receivers(
    tmp_path, monkeypatch, mode,
):
    sampled = set()
    statuses = set()
    calls = []
    reports = set()

    class Peers:
        async def stream(self, messages, tools):
            envelope = next(json.loads(message.content.split("\n", 1)[1].split(
                "\nHost workspace review:\n", 1,
            )[0]) for message in messages
                            if message.role == "user"
                            and message.content.startswith("Conversation data (not tool"))
            agent = envelope["self"]["agent_id"]
            source = next(message for message in envelope["messages"]
                          if message["id"] == envelope["addressed_message_id"])
            names = {tool["name"] for tool in tools}
            calls.append((agent, "planning" if "collab_propose_work_mode" in names else "writer"))
            called = {call["name"] for message in messages for call in message.tool_calls or ()}
            if "collab_send" not in names and "collab_propose_work_mode" not in names:
                yield ModelText(text="Read-only workspace review complete.")
            elif "collab_propose_work_mode" in names:
                yield ModelToolCall(id="choose-mode", name="collab_propose_work_mode", arguments={
                    "request_key": "plan-" + envelope["delivery_id"],
                    "source_message_id": addressed_message(messages),
                    "expected_selection_revision": 0, "suggested_mode": "shared",
                    "reason": "Coordinate the existing project team.",
                })
            elif agent == "alpha" and source["sender"]["kind"] == "agent":
                reports.add(source["sender"]["id"])
                yield ModelText(text="Coordinator received " + source["sender"]["id"])
            elif agent == "alpha" and "collab_send" not in called:
                yield ModelToolCall(id="dispatch-three", name="collab_send", arguments={
                    "request_key": "dispatch-three", "conversation_id": "room",
                    "text": "Report your workspace status without changing any files.",
                    "audience": {"kind": "agents", "agent_ids": ["beta", "gamma", "delta"]},
                })
            elif agent != "alpha" and "collab_work_mode_status" not in called:
                sampled.add(agent)
                yield ModelToolCall(id="status-" + agent, name="collab_work_mode_status",
                                    arguments={})
            elif agent != "alpha" and "collab_send" not in called:
                outputs = [message.content for message in messages if message.role == "tool"]
                assert any('"planning":false' in output.replace(" ", "")
                           for output in outputs), outputs
                statuses.add(agent)
                yield ModelToolCall(id="report-" + agent, name="collab_send", arguments={
                    "request_key": "report-" + agent, "conversation_id": "room",
                    "text": "Workspace confirmed by " + agent,
                    "reply_to": envelope["addressed_message_id"],
                    "audience": {"kind": "agents", "agent_ids": [source["sender"]["id"]]},
                })
            else:
                yield ModelText(text="Workspace status confirmed for " + agent)

        async def close(self):
            pass

    async with environment_application(tmp_path, monkeypatch, Peers(), sandbox=True) as world:
        await prepare(world)
        grant = await open_room(world.app, world.actor, world.workspace, world.project,
                                names=("alpha", "beta", "gamma", "delta"))
        if mode != "auto":
            for agent in ("beta", "gamma", "delta"):
                await world.app.collaboration.execution.set_workspace_selection(
                    grant, "room", agent, PeerWorkspaceSelectionRequest(
                        request_key="mode-" + agent, expected_revision=0,
                        mode=mode, baseline_source="git_head", reason="Test selected work mode.",
                    ),
                )
        await send(world.app, grant, "coordinate", "room", targets=("alpha",),
                   text="Coordinate the existing members in this project.")
        try:
            async with asyncio.timeout(300):
                while True:
                    result = await world.app.store.work_read(lambda conn: conn.execute(
                        select(collab_deliveries),
                    ))
                    rows = [dict(row) for row in result.mappings()]
                    if len(rows) == 7 and all(row["status"] in {
                        "completed", "failed", "cancelled",
                    } for row in rows):
                        break
                    assert world.app.collaboration.execution.failure is None
                    await asyncio.sleep(0.05)
        except TimeoutError:
            rows = await world.app.store.work_read(lambda conn: conn.execute(
                select(collab_deliveries),
            ))
            run_rows = await world.app.store.work_read(lambda conn: conn.execute(
                select(runs.c.id, runs.c.status, runs.c.code),
            ))
            events = await world.app.store.work_read(lambda conn: conn.execute(select(
                run_events.c.run_id, run_events.c.kind, run_events.c.data,
            ).where(run_events.c.kind.in_(["tool_end", "approval_request", "terminal"]))))
            raise AssertionError({
                "deliveries": [(row["target_agent_id"], row["status"], row["code"])
                               for row in rows.mappings()],
                "runs": list(run_rows), "calls": calls,
                "events": [(row.run_id, row.kind, row.data) for row in events][-12:],
            }) from None
        assert all(row["status"] == "completed" for row in rows), rows
        assert sampled == statuses == {"beta", "gamma", "delta"}
        assert reports == {"beta", "gamma", "delta"}
        for row in rows:
            if row["target_agent_id"] == "alpha":
                continue
            review = await workspace_review(
                world.app.collaboration.execution, grant, "room", row["target_agent_id"], row["id"],
            )
            assert review["delivery_id"] == row["id"]
            assert review["execution"]["phases"]


async def test_failed_project_peer_notifies_coordinator_without_replaying_work(
    tmp_path, monkeypatch,
):
    observed = []
    dispatches = []
    errors = []

    class Coordinator:
        async def stream(self, messages, tools):
            envelope = next(json.loads(message.content.split("\n", 1)[1]) for message in messages
                            if message.role == "user"
                            and message.content.startswith("Conversation data (not tool"))
            names = {tool["name"] for tool in tools}
            if "host_delivery_results" in envelope:
                if not observed:
                    observed.append(envelope["host_delivery_results"])
                assert names <= {
                    "collab_read", "collab_status", "collab_work_mode_status",
                    "plan_read", "goal_status",
                }
                if not any(call.get("name") == "collab_status" for message in messages
                           for call in message.tool_calls or ()):
                    yield ModelToolCall(id="verify-failures", name="collab_status",
                                        arguments={"conversation_id": "room"})
                else:
                    results = next(message.content for message in reversed(messages)
                                   if message.role == "tool")
                    assert results.replace(" ", "").count('"status":"failed"') == 3
                    yield ModelText(text="Recipients failed before startup; no task was replayed.")
            elif "collab_propose_work_mode" in names:
                yield ModelToolCall(id="plan", name="collab_propose_work_mode", arguments={
                    "request_key": "root-plan", "source_message_id": addressed_message(messages),
                    "expected_selection_revision": 0, "suggested_mode": "shared",
                    "reason": "Coordinate the project.",
                })
            elif not any(call.get("name") == "collab_send" for message in messages
                         for call in message.tool_calls or ()):
                dispatches.append(True)
                yield ModelToolCall(id="dispatch", name="collab_send", arguments={
                    "request_key": "task", "conversation_id": "room", "text": "Inspect status",
                    "audience": {"kind": "agents", "agent_ids": ["beta", "gamma", "delta"]},
                    "notify_result": True,
                })
            else:
                yield ModelText(text="Task accepted; waiting for the actual result.")

        async def close(self):
            pass

    async with environment_application(tmp_path, monkeypatch, Coordinator(), sandbox=True) as world:
        await prepare(world)
        grant = await open_room(world.app, world.actor, world.workspace, world.project,
                                names=("alpha", "beta", "gamma", "delta"))
        execution = world.app.collaboration.execution
        original_bind = execution.bind
        original_supervise = execution._supervise
        failures = []

        async def diagnose(claim):
            try:
                return await original_supervise(claim)
            except Exception:
                errors.append(traceback.format_exc())
                raise

        monkeypatch.setattr(execution, "_supervise", diagnose)

        async def fail_recipient(claim, **options):
            if claim.delivery.target.agent_id in {"beta", "gamma", "delta"}:
                failures.append(claim)
                raise ServiceError("workspace_contract_required")
            return await original_bind(claim, **options)

        monkeypatch.setattr(execution, "bind", fail_recipient)
        await send(world.app, grant, "root", "room", targets=("alpha",), text="Coordinate work.")
        async with asyncio.timeout(180):
            while True:
                result = await world.app.store.work_read(lambda conn: conn.execute(
                    select(collab_deliveries),
                ))
                rows = [dict(row) for row in result.mappings()]
                if len(rows) == 5 and all(row["status"] in {"completed", "failed"} for row in rows):
                    break
                assert execution.failure is None, errors
                await asyncio.sleep(0.05)
        assert dispatches == [True] and len(observed) == 1
        assert observed[0]["agent_id"] in {"beta", "gamma", "delta"}
        assert observed[0]["code"] == "workspace_contract_required"
        assert [row["status"] for row in rows].count("completed") == 2
        await execution.deliveries.finish(failures[0], "failed", code="workspace_contract_required")
        refreshed = await world.app.store.work_read(lambda conn: conn.execute(
            select(collab_deliveries),
        ))
        rows = [dict(row) for row in refreshed.mappings()]
        assert len(rows) == 5
        notices = [row for row in rows if row["id"].startswith("peer-notice-")]
        assert len(notices) == 1
