"""Schema28 candidate tests for C0's assembled planner/continuation seams.

Real development identity, grants, SQLite, Sessions/Runs and scripted model;
only the existing fixture's process transport replaces container execution.
This file must run after C0 integrates the new lifecycle mixin and phases.
"""
from __future__ import annotations

import json

import pytest
from sqlalchemy import select, update
from test_collaboration_e2e_authority import send, wait_delivery
from test_execution_environment_resolution import environment_application, open_room

from krim_agent.contracts import ServiceError, fingerprint
from krim_agent.providers.types import ModelText, ModelToolCall
from krim_agent.storage import execution_environments as environment_sql
from krim_agent.storage.collaboration_execution_models import execution_deliveries
from krim_agent.storage.models import turns
from krim_agent.storage.peer_workspace_models import peer_workspace_selections
from krim_agent.storage.project_membership_models import project_memberships


async def prepare(world):
    # This module tests the explicit legacy 'auto' Phase 0 planning workflow.
    world.app.collaboration.configuration = world.app.collaboration.configuration.model_copy(
        update={"default_work_mode": "auto"},
    )
    await world.app.development.prepare_project(
        world.actor, world.project, request_key="mode-lifecycle-development",
    )
    await environment_sql.set_preference(
        world.app.store, principal=world.actor, project_id=world.project,
        mode="development", expected_revision=0,
    )


@pytest.mark.parametrize("preview_state,process_state,expected", [
    ("ready", "cancelled", "stopped"), ("pending", "exited", "stopped"),
    ("ready", "failed", "stopped"), ("ready", "unknown", "unknown"),
    ("ready", "running", "ready"), ("revoked", "running", "revoked"),
])
def test_preview_index_never_presents_terminated_service_as_ready(
    preview_state, process_state, expected,
):
    from krim_agent.collaboration.execution.workspace_review import _preview_index

    assert _preview_index({"preview_id": "preview", "port": 8000, "state": preview_state,
                           "process_state": process_state}) == {
        "preview_id": "preview", "port": 8000, "state": expected,
    }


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


async def test_peer_preview_listing_is_bound_to_authorized_delivery_and_run(tmp_path, monkeypatch):
    class Script:
        async def stream(self, messages, tools):
            yield ModelText(text="Shared execution finished.")

        async def close(self):
            pass

    from krim_agent.collaboration.execution import phases
    from krim_agent.collaboration.execution.workspace_review import _delivery, execution_previews

    async with environment_application(tmp_path, monkeypatch, Script(), sandbox=False) as world:
        await prepare(world)
        grant = await open_room(world.app, world.actor, world.workspace, world.project)
        accepted = await send(world.app, grant, "preview-scope", "room", targets=("alpha",),
                              text="Use shared mode.")
        delivery_id = accepted.deliveries[0].id
        await wait_delivery(delivery_id, world.app)
        history = await world.app.store.work_read(lambda conn: phases.history(conn, delivery_id))
        run_id = history[0]["run_id"]
        execution = world.app.collaboration.execution
        assert await execution_previews(execution, grant, "room", "alpha", delivery_id, run_id) == {
            "run_id": run_id, "previews": [],
        }
        with pytest.raises(ServiceError, match="not_found"):
            await execution_previews(execution, grant, "room", "alpha", delivery_id, "other-run")
        with pytest.raises(ServiceError):
            await execution_previews(execution, grant, "room", "other-agent", delivery_id, run_id)
        with pytest.raises(ServiceError):
            await execution_previews(execution, grant, "other-room", "alpha", delivery_id, run_id)

        async def changed_environment(*args, **kwargs):
            raise ServiceError("environment_binding_changed")

        monkeypatch.setattr(world.app.environments, "check_session", changed_environment)
        assert await execution_previews(execution, grant, "room", "alpha", delivery_id, run_id) == {
            "run_id": run_id, "previews": [],
        }
        with pytest.raises(ServiceError, match="environment_binding_changed"):
            await world.app.store.work_read(lambda conn: _delivery(
                execution, conn, grant, "room", "alpha", delivery_id,
            ))


@pytest.mark.parametrize("readonly", [False, True])
async def test_automatic_preference_replans_each_new_task_with_live_modes(
    tmp_path, monkeypatch, readonly,
):
    from test_workspace_consumer_integration import _result

    plans = []

    class Automatic:
        async def stream(self, messages, tools):
            names = {tool["name"] for tool in tools}
            called = {call["name"] for message in messages for call in message.tool_calls or ()}
            if "collab_propose_work_mode" in names:
                if "collab_work_mode_status" not in called:
                    yield ModelToolCall(id="current-mode", name="collab_work_mode_status",
                                        arguments={})
                else:
                    status = _result(messages, "current-mode")
                    assert status["configured_mode"] == "auto"
                    assert status["planning_guidance"]["required_next_tool"] == (
                        "collab_propose_work_mode"
                    )
                    assert status["planning_guidance"]["task_not_started"] is True
                    assert status["planning_guidance"]["source_message_id"] == (
                        addressed_message(messages)
                    )
                    expected_modes = ["shared"] if readonly else ["isolated", "shared"]
                    assert status["available_modes"] == expected_modes
                    mode = "isolated" if not readonly and plans else "shared"
                    plans.append(mode)
                    yield ModelToolCall(id="select", name="collab_propose_work_mode", arguments={
                        "request_key": "plan-" + addressed_message(messages),
                        "source_message_id": addressed_message(messages),
                        "expected_selection_revision": status["selection"]["revision"]
                        if status["selection"] else 0,
                        "suggested_mode": mode, "reason": "Choose for this task, not permanently.",
                    })
            else:
                yield ModelText(text="Task finished.")

        async def close(self):
            pass

    async with environment_application(tmp_path, monkeypatch, Automatic(), sandbox=True) as world:
        await prepare(world)
        if readonly:
            async def restrict(conn):
                await conn.execute(update(project_memberships).where(
                    project_memberships.c.project_id == world.project,
                    project_memberships.c.principal_id == world.actor.principal_id,
                ).values(access="read", revision=project_memberships.c.revision + 1))

            await world.app.store._write(restrict)
        grant = await open_room(world.app, world.actor, world.workspace, world.project)
        for key in ("first-task", "second-task"):
            accepted = await send(world.app, grant, key, "room", targets=("alpha",), text=key)
            await wait_delivery(accepted.deliveries[0].id, world.app)
        assert plans == (["shared", "shared"] if readonly else ["shared", "isolated"])
        selected = await world.app.collaboration.execution.workspace_selection(
            grant, "room", "alpha",
        )
        assert selected.request.selection_source == "agent"
        assert selected.request.access == ("read" if readonly else "write")


async def test_finishing_readonly_planning_without_choice_never_completes_task(
    tmp_path, monkeypatch,
):
    class MissingChoice:
        async def stream(self, messages, tools):
            assert "collab_propose_work_mode" in {tool["name"] for tool in tools}
            assert any("temporary planning restrictions" in message.content for message in messages)
            yield ModelText(text="No write or shell tools, cannot implement the task.")

        async def close(self):
            pass

    async with environment_application(
        tmp_path, monkeypatch, MissingChoice(), sandbox=True,
    ) as world:
        await prepare(world)
        grant = await open_room(world.app, world.actor, world.workspace, world.project)
        accepted = await send(world.app, grant, "missing-mode", "room", targets=("alpha",),
                              text="Implement the requested application.")
        row = await wait_delivery(accepted.deliveries[0].id, world.app, status="failed")
        assert row["code"] == "work_mode_selection_required"
        assert row["reply_message_id"] is None
