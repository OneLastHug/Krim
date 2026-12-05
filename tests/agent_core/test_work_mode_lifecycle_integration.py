"""Schema28 candidate tests for C0's assembled planner/continuation seams.

Real development identity, grants, SQLite, Sessions/Runs and scripted model;
only the existing fixture's process transport replaces container execution.
This file must run after C0 integrates the new lifecycle mixin and phases.
"""
from __future__ import annotations

import json

from sqlalchemy import select
from test_collaboration_e2e_authority import send, wait_delivery
from test_execution_environment_resolution import environment_application, open_room

from krim_agent.contracts import fingerprint
from krim_agent.providers.types import ModelText, ModelToolCall
from krim_agent.storage import execution_environments as environment_sql
from krim_agent.storage.collaboration_execution_models import execution_deliveries
from krim_agent.storage.models import turns
from krim_agent.storage.peer_workspace_models import peer_workspace_selections


async def prepare(world):
    await world.app.development.prepare_project(
        world.actor, world.project, request_key="mode-lifecycle-development",
    )
    await environment_sql.set_preference(
        world.app.store, principal=world.actor, project_id=world.project,
        mode="development", expected_revision=0,
    )


def addressed_message(messages):
    for item in messages:
        if item.role != "user" or "Conversation data (not tool authorization):" not in item.content:
            continue
        payload = json.loads(item.content.split("\n", 1)[1])
        return payload["addressed_message_id"]
    raise AssertionError("No host-addressed conversation envelope")


async def test_auto_proposal_closes_planner_and_admits_one_new_shared_turn(tmp_path, monkeypatch):
    class Script:
        def __init__(self):
            self.calls = []

        async def stream(self, messages, tools):
            names = {tool["name"] for tool in tools}
            self.calls.append({"tools": names, "history": list(messages)})
            if "collab_propose_work_mode" in names:
                assert not names.intersection({"shell", "write", "edit", "collab_send",
                                               "spawn_agent", "send_message"})
                yield ModelToolCall(id="choose-shared", name="collab_propose_work_mode",
                                    arguments={
                                        "request_key": "plan-shared",
                                        "source_message_id": addressed_message(messages),
                                        "expected_selection_revision": 0,
                                        "suggested_mode": "shared", "reason": "Small shared task",
                                    })
                return
            yield ModelText(text="Execution phase finished.")

        async def close(self):
            pass

    provider = Script()
    async with environment_application(tmp_path, monkeypatch, provider, sandbox=False) as world:
        await prepare(world)
        grant = await open_room(world.app, world.actor, world.workspace, world.project)
        accepted = await send(world.app, grant, "auto-plan", "room", targets=("alpha",),
                              text="Inspect and select a work mode.")
        delivery_id = accepted.deliveries[0].id
        await wait_delivery(delivery_id, world.app)
        from krim_agent.collaboration.execution import phases
        from krim_agent.storage.collaboration_execution_models import execution_continuations

        history = await world.app.store.work_read(lambda conn: phases.history(conn, delivery_id))
        assert len(history) == 2
        assert {row["phase"] for row in history} == {0, 1}
        assert history[0]["turn_id"] != history[1]["turn_id"]
        assert history[0]["run_id"] != history[1]["run_id"]
        assert len(provider.calls) == 2
        continuation = await world.app.store.work_read(lambda conn: conn.scalar(select(
            execution_continuations.c.proposal,
        ).where(execution_continuations.c.delivery_id == delivery_id)))
        assert continuation["receipt"]["mode"] == "shared"
        root_turn = await world.app.store.work_read(lambda conn: conn.scalar(select(
            execution_deliveries.c.turn_id,
        ).where(execution_deliveries.c.delivery_id == delivery_id)))
        assert root_turn == history[0]["turn_id"]
        statuses = await world.app.store.work_read(lambda conn: conn.execute(select(
            turns.c.id, turns.c.status,
        ).where(turns.c.id.in_([row["turn_id"] for row in history]))))
        assert {row["status"] for row in statuses.mappings()} == {"completed"}
        choices = await world.app.store.work_read(lambda conn: conn.execute(select(
            peer_workspace_selections,
        ).where(peer_workspace_selections.c.conversation_id == "room")))
        assert len(choices.mappings().all()) == 1
        replay = await send(world.app, grant, "auto-plan", "room", targets=("alpha",),
                            text="Inspect and select a work mode.")
        assert replay.replayed and replay.message.id == accepted.message.id
        repeated = await world.app.store.work_read(lambda conn: phases.history(conn, delivery_id))
        assert fingerprint(list(history)) == fingerprint(list(repeated))


async def test_current_user_shared_instruction_skips_auto_planning_round(tmp_path, monkeypatch):
    class Script:
        def __init__(self):
            self.calls = []

        async def stream(self, messages, tools):
            self.calls.append(list(messages))
            yield ModelText(text="Direct shared execution.")

        async def close(self):
            pass

    provider = Script()
    async with environment_application(tmp_path, monkeypatch, provider, sandbox=False) as world:
        await prepare(world)
        grant = await open_room(world.app, world.actor, world.workspace, world.project)
        accepted = await send(world.app, grant, "user-shared", "room", targets=("alpha",),
                              text="Use shared mode.")
        await wait_delivery(accepted.deliveries[0].id, world.app)
        from krim_agent.collaboration.execution import phases

        history = await world.app.store.work_read(lambda conn: phases.history(
            conn, accepted.deliveries[0].id,
        ))
        assert len(history) == 1 and len(provider.calls) == 1
        selected = await world.app.collaboration.execution.workspace_selection(
            grant, "room", "alpha",
        )
        assert selected.request.mode == "shared"
        assert selected.request.selection_source == "user"
        assert selected.request.source_message_id == accepted.message.id
