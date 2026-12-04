"""S6: real peer roots, SDK children, mailbox, budgets and publication traces."""
from __future__ import annotations

import asyncio
import json
import os
from collections import Counter
from pathlib import Path

import httpx
from sqlalchemy import select

from krim_agent.api.server import create_app
from krim_agent.collaboration.agents import AgentConfiguration
from krim_agent.collaboration.configuration import CollaborationConfiguration
from krim_agent.collaboration.contracts import (
    AudienceRequest,
    MessageOrigin,
    MessageRequest,
    ParticipantRef,
    TextBlock,
)
from krim_agent.collaboration.conversations import ConversationCreate
from krim_agent.composition import open_application
from krim_agent.config import Settings
from krim_agent.providers.types import ModelText, ModelToolCall
from krim_agent.security import LOCAL
from krim_agent.storage import sessions as session_sql
from krim_agent.storage.collaboration_models import collab_deliveries
from krim_agent.storage.subagent_budget_models import (
    subagent_budget_charges,
    subagent_budget_leases,
    subagent_budgets,
)
from krim_agent.storage.subagent_models import (
    subagent_child_runs,
    subagent_messages,
    subagent_results,
)
from krim_agent.subagents.configuration import (
    SubagentProfileConfiguration,
    SubagentsConfiguration,
)
from tests.agent_core.test_subagent_collaboration import message_inputs, result_notices

NAMES = ("alpha", "beta")


async def records(app, table):
    result = await app.store.work_read(lambda conn: conn.execute(select(table)))
    return [dict(row) for row in result.mappings()]


async def capture_child_details(app, mappings):
    web = create_app(application=app)
    samples = []
    async with web.router.lifespan_context(web):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=web), base_url="http://127.0.0.1",
        ) as client:
            for child in mappings:
                session_id = child["owner_session_id"]
                base = f"/v2/workspaces/local/sessions/{session_id}/subagents"
                listing = await client.get(base)
                assert listing.status_code == 200, listing.text
                assert child["agent_id"] in {
                    entry["agent_id"] for entry in listing.json()["subagents"]
                }
                detail = await client.get(f"{base}/{child['agent_id']}")
                assert detail.status_code == 200, detail.text
                data = detail.json()
                assert data["run_id"] == child["run_id"] and not data["events_truncated"]
                assert {"model_start", "terminal"} <= {event["kind"] for event in data["events"]}
                assert any(row["task_id"] == child["task_id"] for row in data["results"])
                other_session = next(row["owner_session_id"] for row in mappings if row != child)
                wrong_path = f"/v2/workspaces/local/sessions/{other_session}/subagents"
                wrong = await client.get(f"{wrong_path}/{child['agent_id']}")
                assert wrong.status_code == 404, wrong.text
                samples.append({
                    "session_id": session_id, "turn_id": child["owner_turn_id"],
                    "list_path": base, "detail_path": f"{base}/{child['agent_id']}",
                    "detail": data, "wrong_session": {"status": wrong.status_code,
                                                        "body": wrong.json()},
                })
    return samples


async def test_peer_children_have_separate_mailboxes_budgets_and_public_traces(tmp_path):
    entered = {name: asyncio.Event() for name in NAMES}
    sent = {name: asyncio.Event() for name in NAMES}
    release = asyncio.Event()
    worker_histories = {name: [] for name in NAMES}
    root_histories = {name: [] for name in NAMES}

    class Roots:
        async def stream(self, messages, tools):
            history = list(messages)
            role = next(name for name in NAMES if any(
                item.role == "system" and "S6 role " + name in item.content
                for item in history
            ))
            root_histories[role].append(history)
            called = {call.get("name") for item in history for call in item.tool_calls or ()}
            if "spawn_agent" not in called:
                yield ModelToolCall(
                    id="spawn-" + role, name="spawn_agent",
                    arguments={"task": "Collect evidence child-" + role,
                               "name": "worker", "profile": "worker"},
                )
            elif "send_message" not in called:
                await asyncio.wait_for(entered[role].wait(), 60)
                yield ModelToolCall(
                    id="steer-" + role, name="send_message",
                    arguments={"target": "lead/worker", "text": "steer-" + role,
                               "send_key": "steer-once-" + role},
                )
            elif not result_notices(history):
                sent[role].set()
                yield ModelToolCall(
                    id="wait-" + str(len(root_histories[role])), name="wait_agent",
                    arguments={"seconds": 30},
                )
            else:
                notice = result_notices(history)
                assert len(notice) == 1, notice
                assert "report-" + role in notice[0]["result"]["output"]["text"]
                yield ModelText(text="peer-report-" + role + " @beta is ordinary output")

        async def close(self):
            pass

    class Children:
        async def stream(self, messages, tools):
            history = list(messages)
            role = next(name for name in NAMES if "child-" + name in str(history))
            worker_histories[role].append(history)
            if len(worker_histories[role]) == 1:
                entered[role].set()
                await asyncio.wait_for(release.wait(), 60)
                yield ModelText(text="draft-" + role)
            else:
                inputs = message_inputs(history)
                assert sum(item["body"].get("text") == "steer-" + role
                           for item in inputs) == 1, inputs
                other = next(name for name in NAMES if name != role)
                assert "steer-" + other not in str(history)
                yield ModelText(text=json.dumps({"artifact": "report-" + role,
                                                "findings": ["evidence-" + role]}))

        async def close(self):
            pass

    path = tmp_path / "peer-children.sqlite"
    app = await open_application(
        path, settings=Settings(database=path, run_timeout=120, max_steps=24),
        provider=Roots(), model_routes={"worker": Children()},
        collaboration_configuration=CollaborationConfiguration(enabled=True),
        subagent_configuration=SubagentsConfiguration(
            enabled=True, profiles={"worker": SubagentProfileConfiguration(model="worker")},
            default_profile="worker", max_requests_per_tree=24,
        ),
    )
    try:
        c = app.collaboration
        for name in NAMES:
            await c.agents.create(
                LOCAL, "local", AgentConfiguration(
                    name=name, role_prompt="S6 role " + name, may_delegate=True,
                ), agent_id=name,
            )
        await c.conversations.create(
            LOCAL, "local", ConversationCreate(
                title="S6 peers", participants=tuple(
                    ParticipantRef(kind="agent", id=name) for name in NAMES
                ),
            ), conversation_id="s6-room",
        )
        grant = await c.resolve_human_grant(LOCAL, "local", "s6-room", "message")
        for index in range(3):
            background = await c.messages.accept(
                MessageRequest(request_key="background-" + str(index),
                               conversation_id="s6-room", content=(TextBlock(text="context"),)),
                sender=grant.requester, origin=MessageOrigin(source="krim"), grant=grant,
            )
            assert background.deliveries == ()
        assert await records(app, collab_deliveries) == []
        request = MessageRequest(
            request_key="both", conversation_id="s6-room",
            content=(TextBlock(text="Delegate and collect separate reports"),),
            audience=AudienceRequest(kind="agents", agent_ids=NAMES),
        )
        accepted = await c.messages.accept(
            request, sender=grant.requester, origin=MessageOrigin(source="krim"), grant=grant,
        )
        await asyncio.wait_for(asyncio.gather(*(event.wait() for event in sent.values())), 75)
        mappings = await records(app, subagent_child_runs)
        assert len(mappings) == 2 and len({row["tree_id"] for row in mappings}) == 2
        assert len({row["owner_session_id"] for row in mappings}) == 2
        for row in mappings:
            assert (await app.service.get(row["run_id"])).status == "running"
        release.set()
        async with asyncio.timeout(90):
            while True:
                deliveries = await records(app, collab_deliveries)
                if len(deliveries) == 2 and all(row["status"] in {
                    "completed", "cancelled", "failed",
                } for row in deliveries):
                    break
                assert c.execution.failure is None
                await asyncio.sleep(0.05)
        assert all(row["status"] == "completed" for row in deliveries), deliveries
        history = await c.messages.messages(
            grant, conversation_id="s6-room", after_seq=0, through_seq=100,
        )
        replies = [message for message in history if message.sender.kind == "agent"]
        assert len(history) == 6 and len(replies) == 2
        assert {message.sender.id for message in replies} == set(NAMES)
        assert all(message.audience.agent_ids == () for message in replies)
        assert len({row["launch"]["session_id"] for row in deliveries}) == 2
        budgets = await records(app, subagent_budgets)
        charges = await records(app, subagent_budget_charges)
        leases = await records(app, subagent_budget_leases)
        results = await records(app, subagent_results)
        mailbox = await records(app, subagent_messages)
        assert len(budgets) == 2 and len(results) == 2
        for delivery in deliveries:
            role = delivery["target_agent_id"]
            turn = await session_sql.get_turn(app.store, delivery["launch"]["turn_id"])
            child = next(row for row in mappings if row["owner_turn_id"] == turn.id)
            result = next(row for row in results if row["run_id"] == child["run_id"])
            assert result["stop_reason"] == "completed"
            assert "report-" + role in result["output"]["text"]
            assert len(worker_histories[role]) == 2
            budget = next(row for row in budgets if row["tree_id"] == child["tree_id"])
            tree_charges = [row for row in charges if row["tree_id"] == child["tree_id"]]
            assert budget["request_limit"] == 24
            root_events = await app.service.events(turn.run_id)
            child_events = await app.service.events(child["run_id"])
            root_requests = sum(event.kind == "model_start" for event in root_events)
            child_requests = sum(event.kind == "model_start" for event in child_events)
            # The initial root sample predates the budget row and is seeded into spent.
            assert budget["spent"] == root_requests + child_requests <= 24
            assert Counter(row["run_id"] for row in tree_charges) == {
                turn.run_id: root_requests - 1,
                child["run_id"]: child_requests,
            }
            assert all(row["status"] == "released" for row in leases
                       if row["tree_id"] == child["tree_id"])
            steer = [row for row in mailbox if row["body"].get("text") == "steer-" + role]
            assert len(steer) == 1 and steer[0]["tree_id"] == child["tree_id"]
            assert steer[0]["checkpoint_id"] is not None
            for name in ("spawn_agent", "send_message"):
                receipts = [event.data for event in root_events if event.kind == "tool_end"
                            and event.data.get("name") == name]
                assert len(receipts) == 1 and receipts[0]["value"]["ok"] is True, receipts
            assert len([event for event in child_events if event.kind == "model_start"]) == 2
            reply = next(message for message in replies if message.sender.id == role)
            assert reply.id == delivery["reply_message_id"]
            assert reply.origin.source_run_id == turn.run_id
            other = next(name for name in NAMES if name != role)
            assert "report-" + other not in str(root_histories[role][-1])
        replay = await c.messages.accept(
            request, sender=grant.requester, origin=MessageOrigin(source="krim"), grant=grant,
        )
        assert replay.replayed and replay.message.id == accepted.message.id
        assert len(await records(app, collab_deliveries)) == 2
        assert len(await records(app, subagent_child_runs)) == 2
        samples = await capture_child_details(app, mappings)
        output = Path(os.environ.get("KRIM_S6_SAMPLE_DIR", str(tmp_path)))
        await asyncio.to_thread(output.mkdir, parents=True, exist_ok=True)
        with (output / "s7-child-samples.json").open("x", encoding="utf-8") as stream:
            stream.write(json.dumps(samples, ensure_ascii=False, indent=2) + "\n")
    finally:
        release.set()
        await asyncio.wait_for(app.close(), 45)
