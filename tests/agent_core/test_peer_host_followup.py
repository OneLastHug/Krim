"""Real peer host follow-up regression; requires C0's public helper wiring."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from sqlalchemy import select, update

from krim_agent.collaboration.agents import AgentConfiguration
from krim_agent.collaboration.execution.host_followup import resolve_host_followup
from krim_agent.collaboration.execution.workspace_contracts import PeerWorkspaceSelectionRequest
from krim_agent.contracts import ServiceError, fingerprint
from krim_agent.providers.types import ModelText, ModelToolCall
from krim_agent.sessions.types import ControlRequest
from krim_agent.storage.collaboration_execution_models import execution_deliveries
from krim_agent.storage.collaboration_models import collab_deliveries, collab_grants
from krim_agent.subagents.configuration import SubagentProfileConfiguration, SubagentsConfiguration
from tests.agent_core.test_collaboration_e2e_authority import send, wait_delivery
from tests.agent_core.test_host_followup_lifecycle import assert_old_read_only, task_ids
from tests.agent_core.test_peer_workspace_full_run import _ready
from tests.agent_core.test_subagent_collaboration import Step
from tests.agent_core.test_subagent_scoped_live import (
    LiveScripted,
    child_at,
    client_for,
    handle,
    roots_hold,
    terminal_task,
    wait_for,
)


@pytest.mark.parametrize(
    "fault",
    [
        "executes",
        "revoked-source",
        "revoked-reader",
        "root-stop",
        "epoch",
        "worker",
        "old-task",
    ],
)
async def test_peer_host_followup_after_completed_delivery(tmp_path, monkeypatch, fault):
    import test_execution_environment_resolution as environment

    root_gate, root_entered, child_gate, child_entered = (asyncio.Event() for _ in range(4))
    root = roots_hold(root_gate, root_entered, ("helper", "worker"))
    worker = LiveScripted(
        [
            Step(deltas=(ModelText(text="initial complete"),)),
            Step(
                entered=child_entered,
                wait=(child_gate,),
                deltas=(
                    ModelToolCall(
                        id="followup-read",
                        name="read",
                        arguments={"path": "value.txt"},
                    ),
                ),
            ),
            Step(deltas=(ModelText(text="follow-up complete"),)),
        ]
    )
    original = environment.open_application

    async def configured_open(*args: Any, **kwargs: Any):
        return await original(
            *args,
            **kwargs,
            model_routes={"worker": worker},
            subagent_configuration=SubagentsConfiguration(
                enabled=True,
                profiles={
                    "worker": SubagentProfileConfiguration(
                        model="worker",
                    )
                },
                default_profile="worker",
                max_requests_per_tree=40,
            ),
        )

    monkeypatch.setattr(environment, "open_application", configured_open)
    async with environment.environment_application(tmp_path, monkeypatch, root, sandbox=True) as w:
        app = w.app
        await _ready(w)
        grant = await environment.open_room(app, w.actor, w.workspace, w.project)
        await app.collaboration.agents.configure(
            w.actor,
            w.workspace,
            "alpha",
            AgentConfiguration(name="alpha", role_prompt="Role alpha", may_delegate=True),
            expected_version=1,
        )
        await app.collaboration.execution.set_workspace_selection(
            grant,
            "room",
            "alpha",
            PeerWorkspaceSelectionRequest(
                request_key="host-followup-shared",
                expected_revision=0,
                mode="shared",
                access="write",
                reason="Exercise shared phase-zero host child follow-up",
            ),
        )
        accepted = await send(app, grant, "initial", "room", targets=("alpha",), text="delegate")
        delivery_id = accepted.deliveries[0].id

        async def session_id():
            async def read(conn):
                from krim_agent.storage.collaboration_execution_models import execution_segments

                return await conn.scalar(
                    select(execution_segments.c.session_id)
                    .join(
                        execution_deliveries,
                        execution_deliveries.c.segment_id == execution_segments.c.id,
                    )
                    .where(execution_deliveries.c.delivery_id == delivery_id)
                )

            return await app.store.work_read(read)

        try:
            await asyncio.wait_for(root_entered.wait(), 60)
            sid = await wait_for(session_id)
            member = await wait_for(lambda: child_at(app, sid, "helper"))
            old_run, old_task = member["task"]["run_id"], member["current_task_id"]
            base = f"/v2/workspaces/{w.workspace}/sessions/{sid}/subagents/{member['agent_id']}"
            async with client_for(app) as client:
                client.headers["authorization"] = "Bearer " + w.token
                scope = await client.get(base + "/scope", params={"run_id": old_run})
                assert scope.status_code == 200, scope.text
                case = {
                    "client": client,
                    "base": base,
                    "handle": handle(scope.json()),
                    "params": {"run_id": old_run, "root_turn_id": scope.json()["root_turn_id"]},
                }
                await wait_for(lambda: terminal_task(app, old_task), seconds=60)
                if fault == "root-stop":
                    view = await app.sessions.get(w.actor, w.workspace, sid)
                    stopped = await app.sessions.control(
                        w.actor,
                        w.workspace,
                        sid,
                        "cancel_turn",
                        ControlRequest(
                            request_key="stop-peer-root", expected_revision=view.revision
                        ),
                        turn_id=case["params"]["root_turn_id"],
                    )
                    assert stopped.status == "completed"
                    before = await task_ids(app, member["agent_id"])
                    denied = await client.post(
                        base + "/messages",
                        json={
                            "request_key": "stopped-peer-followup",
                            "new_task": True,
                            "text": "late",
                        },
                    )
                    assert denied.status_code in {403, 409}, denied.text
                    assert await task_ids(app, member["agent_id"]) == before
                    assert worker.requests == 1 and not child_entered.is_set()
                    root_view = await app.sessions.turn(
                        w.actor,
                        w.workspace,
                        sid,
                        case["params"]["root_turn_id"],
                    )
                    assert (await app.service.get(root_view.run_id)).stop_requested
                    await assert_old_read_only(case)
                    return
                root_gate.set()
                await wait_delivery(delivery_id, app)

                async def delivery(conn):
                    return dict(
                        (
                            await conn.execute(
                                select(collab_deliveries).where(
                                    collab_deliveries.c.id == delivery_id,
                                )
                            )
                        )
                        .mappings()
                        .one()
                    )

                original_delivery = await app.store.work_read(delivery)

                # Expire only the delivery clock fixture, never a permission or success flag.
                async def expire(conn):
                    await conn.execute(
                        update(collab_deliveries)
                        .where(
                            collab_deliveries.c.id == delivery_id,
                        )
                        .values(expires_at=0)
                    )

                await app.store.work_write(expire, lambda: asyncio.sleep(0, result=None))
                if fault == "revoked-source":

                    async def revoke_source(conn):
                        await conn.execute(
                            update(collab_grants)
                            .where(
                                collab_grants.c.id == grant.grant_id,
                            )
                            .values(revoked=True)
                        )

                    await app.store.work_write(revoke_source, lambda: asyncio.sleep(0, result=None))
                if fault == "revoked-reader":
                    reader_id = (
                        "human-"
                        + fingerprint(
                            {
                                "actor": w.actor.principal_id,
                                "conversation": "room",
                            }
                        )[:56]
                    )

                    async def revoke_reader(conn):
                        found = await conn.scalar(
                            select(collab_grants.c.id).where(
                                collab_grants.c.id == reader_id,
                                collab_grants.c.revoked.is_(False),
                            )
                        )
                        assert found == reader_id
                        await conn.execute(
                            update(collab_grants)
                            .where(
                                collab_grants.c.id == reader_id,
                            )
                            .values(revoked=True)
                        )

                    await app.store.work_write(revoke_reader, lambda: asyncio.sleep(0, result=None))
                if fault in {"epoch", "worker"}:

                    async def drift_claim(conn):
                        change = (
                            {"epoch": original_delivery["epoch"] + 1}
                            if fault == "epoch"
                            else {"worker_id": "other-host-worker"}
                        )
                        await conn.execute(
                            update(collab_deliveries)
                            .where(
                                collab_deliveries.c.id == delivery_id,
                            )
                            .values(**change)
                        )

                    await app.store.work_write(drift_claim, lambda: asyncio.sleep(0, result=None))
                before = await task_ids(app, member["agent_id"])
                body = {"request_key": "peer-host-followup", "new_task": True, "text": "read value"}
                posted = await client.post(base + "/messages", json=body)
                if fault in {"revoked-source", "revoked-reader", "epoch", "worker"}:
                    assert posted.status_code in {403, 409}, posted.text
                    assert await task_ids(app, member["agent_id"]) == before
                    assert worker.requests == 1 and not child_entered.is_set()
                    return
                assert posted.status_code == 202, posted.text
                await asyncio.wait_for(child_entered.wait(), 60)
                replay = await client.post(base + "/messages", json=body)
                assert replay.status_code == 202, replay.text
                assert replay.json()["message_id"] == posted.json()["message_id"]
                current = await app.subagents.repository.get_agent(member["agent_id"])
                rid = current["task"]["run_id"]
                assert await task_ids(app, member["agent_id"]) == before | {
                    current["current_task_id"]
                }
                proof = await app.store.work_read(
                    lambda conn: resolve_host_followup(
                        app.collaboration.execution,
                        conn,
                        rid,
                    )
                )
                assert proof is not None and proof.child["task_id"] == current["current_task_id"]
                await assert_old_read_only(case)
                if fault == "old-task":
                    # The real initial task is historical; no task/receipt row is forged.
                    with pytest.raises(ServiceError):
                        await app.store.work_read(
                            lambda conn: resolve_host_followup(
                                app.collaboration.execution,
                                conn,
                                old_run,
                            )
                        )
                    assert await task_ids(app, member["agent_id"]) == before | {
                        current["current_task_id"],
                    }
                    assert not (await app.service.get(rid)).stop_requested
                with pytest.raises(ServiceError):
                    await app.collaboration.execution.peer_grant(rid)
                child_gate.set()
                finished = await wait_for(
                    lambda: terminal_task(app, current["current_task_id"]), seconds=60
                )
                assert finished["status"] == "completed"
                events = await app.service.events(rid)
                assert any(e.kind == "model_start" for e in events)
                assert any(
                    e.kind == "tool_end"
                    and e.data.get("name") == "read"
                    and e.data.get("status") == "ok"
                    for e in events
                ), events
                final_delivery = await app.store.work_read(delivery)
                for key in ("status", "epoch", "worker_id", "reply_message_id"):
                    assert final_delivery[key] == original_delivery[key]
                assert final_delivery["expires_at"] == 0
        finally:
            root_gate.set()
            child_gate.set()
