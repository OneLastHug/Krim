"""Real host follow-up lifecycle: terminal roots never authorize old Run handles."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from sqlalchemy import select

from krim_agent.providers.types import ModelText, ModelToolCall
from krim_agent.security import LOCAL
from krim_agent.sessions.types import ControlRequest, TurnRequest
from krim_agent.storage.subagent_models import subagent_tasks
from tests.agent_core.test_subagent_collaboration import Step, first_turn, settle
from tests.agent_core.test_subagent_scoped_live import (
    LiveScripted,
    child_at,
    client_for,
    handle,
    open_live,
    roots_hold,
    terminal_task,
    wait_for,
)


async def task_ids(app: Any, agent_id: str) -> set[str]:
    async def read(conn: Any) -> set[str]:
        rows = await conn.execute(
            select(subagent_tasks.c.id).where(subagent_tasks.c.agent_id == agent_id)
        )
        return set(rows.scalars())

    return await app.store.work_read(read)


async def assert_old_read_only(case: dict[str, Any]) -> None:
    client, base, params = case["client"], case["base"], case["params"]
    scope = await client.get(base + "/scope", params=params)
    assert scope.status_code == 200, scope.text
    assert scope.json()["capabilities"] == {"read": True, "write": False, "approve": False}
    for suffix, body in (
        ("messages", {**case["handle"], "request_key": "stale-guidance", "text": "late"}),
        ("interrupt", case["handle"]),
        ("close", case["handle"]),
    ):
        denied = await client.post(base + "/scoped/" + suffix, params=params, json=body)
        assert denied.status_code == 409, denied.text


@pytest.fixture
async def live_case(tmp_path: Any):
    names = (
        "root root_entered worker worker_entered follow follow_entered new_root new_root_entered"
    )
    gates = {key: asyncio.Event() for key in names.split()}
    root = roots_hold(gates["root"], gates["root_entered"], ("helper", "worker"))
    worker = LiveScripted(
        [
            Step(
                entered=gates["worker_entered"],
                wait=(gates["worker"],),
                deltas=(ModelText(text="initial child complete"),),
            ),
            Step(
                entered=gates["follow_entered"],
                wait=(gates["follow"],),
                deltas=(ModelText(text="follow-up complete"),),
            ),
        ]
    )
    app = await open_live(tmp_path / "host-lifecycle.sqlite", root, {"worker": worker})
    try:
        session, turn = await first_turn(app, "delegate", "host-lifecycle")
        entered = asyncio.gather(gates["root_entered"].wait(), gates["worker_entered"].wait())
        await asyncio.wait_for(entered, 30)
        member = await wait_for(lambda: child_at(app, session.id, "helper"))
        base = f"/v2/workspaces/local/sessions/{session.id}/subagents/{member['agent_id']}"
        params = {"root_turn_id": turn.id, "run_id": member["task"]["run_id"]}
        async with client_for(app) as client:
            scope = await client.get(base + "/scope", params=params)
            assert scope.status_code == 200, scope.text
            assert scope.json()["capabilities"]["write"] is True
            yield dict(
                app=app,
                root=root,
                client=client,
                session=session,
                turn=turn,
                member=member,
                base=base,
                params=params,
                handle=handle(scope.json()),
                gates=gates,
            )
    finally:
        for gate in gates.values():
            gate.set()
        await asyncio.wait_for(app.close(), 30)


async def test_host_followup_after_natural_root_completion_keeps_old_run_read_only(live_case):
    c = live_case
    app, member, gates = c["app"], c["member"], c["gates"]
    gates["worker"].set()
    await wait_for(lambda: terminal_task(app, member["current_task_id"]))
    gates["root"].set()
    _, root_run = await settle(app, c["session"].id, c["turn"].id, limit=45)
    assert root_run.status == "completed" and not root_run.stop_requested
    await asyncio.wait_for(app.service.wait(root_run.id), 30)
    closed = await app.subagents.repository.tree(member["tree_id"])
    assert closed["status"] == "closed" and closed["close_reason"] == "root-input-closed"
    before = await task_ids(app, member["agent_id"])
    body = {"request_key": "natural-followup", "text": "continue", "new_task": True}
    first = await c["client"].post(c["base"] + "/messages", json=body)
    assert first.status_code == 202, first.text
    await asyncio.wait_for(gates["follow_entered"].wait(), 30)
    again = await c["client"].post(c["base"] + "/messages", json=body)
    assert again.status_code == 202, again.text
    assert again.json()["message_id"] == first.json()["message_id"]
    after = await task_ids(app, member["agent_id"])
    current = await app.subagents.repository.get_agent(member["agent_id"])
    assert after - before == {current["current_task_id"]}
    assert before <= after and current["task"]["run_id"] != c["params"]["run_id"]
    reopened = await app.subagents.repository.tree(member["tree_id"])
    assert reopened["status"] == "open" and reopened["close_reason"] == "host-followup"
    assert reopened["root_run_id"] == root_run.id
    assert reopened["input_version"] == closed["input_version"] + 1
    await assert_old_read_only(c)
    assert (await app.service.get(root_run.id)).status == "completed"
    assert (await app.subagents.repository.get_agent(member["agent_id"]))[
        "current_task_id"
    ] == current["current_task_id"]
    assert (await app.service.get(current["task"]["run_id"])).stop_requested is False
    gates["follow"].set()
    await wait_for(lambda: terminal_task(app, current["current_task_id"]))


async def test_host_followup_refuses_stopped_root_until_new_session_turn(live_case):
    c = live_case
    app, member, session = c["app"], c["member"], c["session"]
    view = await app.sessions.get(LOCAL, "local", session.id)
    stopped = await app.sessions.control(
        LOCAL,
        "local",
        session.id,
        "cancel_turn",
        ControlRequest(request_key="stop-root", expected_revision=view.revision),
        turn_id=c["turn"].id,
    )
    assert stopped.status == "completed"
    _, old_root = await settle(app, session.id, c["turn"].id, limit=45)
    assert old_root.stop_requested and old_root.status != "completed"
    assert (await app.subagents.repository.tree(member["tree_id"]))["status"] == "closed"
    await wait_for(lambda: terminal_task(app, member["current_task_id"]))
    before = await task_ids(app, member["agent_id"])
    body = {"request_key": "stopped-followup", "text": "continue", "new_task": True}
    denied = await c["client"].post(c["base"] + "/messages", json=body)
    assert denied.status_code == 409, denied.text
    assert await task_ids(app, member["agent_id"]) == before
    await assert_old_read_only(c)
    root = c["root"]
    root.steps[root.requests :] = [
        Step(deltas=(ModelToolCall(id="new-turn-list", name="list_agents", arguments={}),)),
        Step(
            entered=c["gates"]["new_root_entered"],
            wait=(c["gates"]["new_root"],),
            deltas=(ModelText(text="new root complete"),),
        ),
    ]
    view = await app.sessions.get(LOCAL, "local", session.id)
    request = TurnRequest(
        text="continue in a new turn",
        request_key="new-parent-turn",
        expected_revision=view.revision,
    )
    turn = await app.sessions.submit(LOCAL, "local", session.id, request)
    await asyncio.wait_for(c["gates"]["new_root_entered"].wait(), 30)
    current_turn = await app.sessions.turn(LOCAL, "local", session.id, turn.id)
    assert current_turn.run_id and current_turn.run_id != old_root.id
    rebound = await app.subagents.repository.tree(member["tree_id"])
    assert rebound["status"] == "open" and rebound["root_run_id"] == current_turn.run_id
    assert rebound["root_turn_id"] == turn.id
    body["request_key"] = "new-turn-followup"
    accepted = await c["client"].post(c["base"] + "/messages", json=body)
    assert accepted.status_code == 202, accepted.text
    await asyncio.wait_for(c["gates"]["follow_entered"].wait(), 30)
    current = await app.subagents.repository.get_agent(member["agent_id"])
    assert (await task_ids(app, member["agent_id"])) - before == {current["current_task_id"]}
    assert current["activation"]["activation_id"] != c["handle"]["activation_id"]
    snapshot = await app.store.snapshot(current["task"]["run_id"])
    assert snapshot.run.status == "running" and not snapshot.run.stop_requested
    await assert_old_read_only(c)
    assert not (await app.service.get(current["task"]["run_id"])).stop_requested
    c["gates"]["follow"].set()
    await wait_for(lambda: terminal_task(app, current["current_task_id"]))
    c["gates"]["new_root"].set()
    _, new_root = await settle(app, session.id, turn.id, limit=45)
    assert new_root.status == "completed"
