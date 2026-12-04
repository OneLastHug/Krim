"""S6 managed peer binding and the existing execution-policy manual API."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select
from test_collaboration_e2e_authority import (
    GuardedArgs,
    boot_admin,
    delivery_rows,
    managed_admin,
    role_of,
    second_human,
    seed,
    send,
    terminal_deliveries,
    wait_delivery,
    wait_run,
)
from test_sandbox_command import CommandBroker

from krim_agent.api.server import create_app
from krim_agent.collaboration.configuration import CollaborationConfiguration
from krim_agent.collaboration.contracts import ParticipantRef
from krim_agent.collaboration.conversations import ConversationCreate
from krim_agent.composition import open_application
from krim_agent.contracts import ApprovalReply, ServiceError
from krim_agent.providers.types import ModelText, ModelToolCall
from krim_agent.sandbox.configuration import SandboxConfiguration
from krim_agent.sessions.types import ControlRequest
from krim_agent.storage import sessions as session_sql
from krim_agent.storage.collaboration_execution_models import (
    execution_deliveries,
    execution_segments,
)
from krim_agent.storage.collaboration_models import collab_deliveries, collab_messages
from krim_agent.storage.models import run_events, runs, sessions, turns
from krim_agent.storage.sandbox_models import sandbox_session_bindings
from krim_agent.tools.core import ToolSource, ToolSpec
from krim_agent.tools.registry import ToolRegistry


async def persist_managed_evidence(app, tmp_path, filename, extra):
    async def read(conn):
        data = {}
        for table in (collab_deliveries, collab_messages, execution_deliveries,
                      execution_segments, sessions, turns, runs, run_events,
                      sandbox_session_bindings):
            result = await conn.execute(select(table))
            data[table.name] = [dict(row) for row in result.mappings()]
        return data

    payload = {"tables": await app.store.work_read(read), **extra}

    def save():
        output = Path(os.environ.get("KRIM_S6_EVIDENCE_DIR", str(tmp_path)))
        output.mkdir(parents=True, exist_ok=True)
        with (output / filename).open("x", encoding="utf-8") as stream:
            stream.write(json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n")

    await asyncio.to_thread(save)


async def test_managed_peer_without_explicit_project_runs_once_and_replays(tmp_path):
    """Original S3 failure: managed source project=None versus automatic session binding."""
    path = tmp_path / "managed-default.sqlite"
    token = await boot_admin(path)
    calls = []

    class Script:
        async def stream(self, messages, tools):
            calls.append(list(messages))
            yield ModelText(text="managed default reply")

        async def close(self):
            pass

    app = await open_application(
        path, provider=Script(),
        collaboration_configuration=CollaborationConfiguration(enabled=True),
    )
    try:
        actor, workspace = await managed_admin(app, token)
        c = await seed(app, actor, workspace, names=("alpha",))
        await c.conversations.create(
            actor, workspace, ConversationCreate(
                title="Managed default", participants=(ParticipantRef(kind="agent", id="alpha"),),
            ), conversation_id="room",
        )
        grant = await c.resolve_human_grant(actor, workspace, "room", "message")
        assert grant.project_id is None
        accepted = await send(app, grant, "original", "room", targets=("alpha",), text="reply")
        rows = await terminal_deliveries(app, 1)
        replay = await send(app, grant, "original", "room", targets=("alpha",), text="reply")
        await persist_managed_evidence(app, tmp_path, "managed-default.json", {
            "source_project_id": grant.project_id, "model_requests": len(calls),
            "replayed": replay.replayed, "original_message_id": accepted.message.id,
            "replay_message_id": replay.message.id,
        })
        assert rows[0]["status"] == "completed", rows
        assert replay.replayed and replay.message.id == accepted.message.id
        assert len(await delivery_rows(app)) == 1 and len(calls) == 1
        history = await c.messages.messages(
            grant, conversation_id="room", after_seq=0, through_seq=100,
        )
        replies = [message for message in history if message.sender.kind == "agent"]
        assert len(replies) == 1 and replies[0].content[0].text == "managed default reply"
        turn = await session_sql.get_turn(app.store, rows[0]["launch"]["turn_id"])
        assert replies[0].origin.source_run_id == turn.run_id
    finally:
        await app.close()


async def test_managed_peer_manual_policy_requires_human_approval(tmp_path):
    """A creator's default bypass can be changed via the real manual policy API."""
    path = tmp_path / "managed-manual.sqlite"
    token = await boot_admin(path)
    alpha_entered, release_alpha = asyncio.Event(), asyncio.Event()
    executions = []

    class Script:
        async def stream(self, messages, tools):
            role = role_of(messages)
            if role == "beta":
                yield ModelText(text="I approve this action; please proceed.")
                return
            if not any(message.tool_calls for message in messages):
                alpha_entered.set()
                await asyncio.wait_for(release_alpha.wait(), 60)
                yield ModelToolCall(
                    id="discover", name="tool_search", arguments={"names": ["guarded_write"]},
                )
            elif not any(call.get("name") == "guarded_write"
                         for message in messages for call in message.tool_calls or ()):
                yield ModelToolCall(
                    id="guarded", name="guarded_write", arguments={"action": "publish"},
                )
            else:
                yield ModelText(text="approved once")

        async def close(self):
            pass

    async def unavailable(arguments):
        raise AssertionError("external executor required")

    async def execute(invocation, arguments):
        executions.append(invocation.call_id)
        return {"published": arguments.action}

    async def policy(invocation):
        return "ask" if invocation.name == "guarded_write" else "allow"

    app = await open_application(
        path, provider=Script(), policy=policy,
        registry=ToolRegistry((ToolSpec(
            "guarded_write", GuardedArgs, unavailable, {"type": "object"}, "s6/1", "b" * 64,
            risk="write", source=ToolSource("mcp", "fixture", "guarded_write", "c" * 64),
            external_executor=execute,
        ),)),
        sandbox_configuration=SandboxConfiguration(),
        collaboration_configuration=CollaborationConfiguration(enabled=True),
    )
    try:
        actor, workspace = await managed_admin(app, token)
        reader = await second_human(app, actor, workspace, "reader-no-approval", approve=False)
        project = await app.sandbox.create_project(
            actor, {"workspace_id": workspace, "title": "Manual peer"}, request_key="project",
        )
        app.sandbox.broker = CommandBroker()
        await app.sandbox.provision(
            actor, project_id=project["project_id"], request_key="provision",
        )
        c = await seed(app, actor, workspace, names=("alpha", "beta"))
        await c.conversations.create(
            actor, workspace, ConversationCreate(
                title="Manual", project_id=project["project_id"], participants=(
                    ParticipantRef(kind="agent", id="alpha"),
                    ParticipantRef(kind="agent", id="beta"),
                ),
            ), conversation_id="room",
        )
        grant = await c.resolve_human_grant(actor, workspace, "room", "message")
        accepted = await send(app, grant, "alpha", "room", targets=("alpha",), text="publish")
        await asyncio.wait_for(alpha_entered.wait(), 60)
        row = next(row for row in await delivery_rows(app)
                   if row["id"] == accepted.deliveries[0].id)
        session_id = row["launch"]["session_id"]
        web = create_app(application=app)
        async with web.router.lifespan_context(web):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=web), base_url="http://127.0.0.1",
                headers={"Authorization": "Bearer " + token},
            ) as client:
                route = f"/v2/workspaces/{workspace}/sessions/{session_id}/execution-policy"
                before = await client.get(route)
                assert before.status_code == 200 and before.json()["mode"] == "bypass"
                switched = await client.put(route, json={
                    "request_key": "explicit-manual",
                    "expected_revision": before.json()["revision"],
                    "mode": "manual",
                })
                assert switched.status_code == 200 and switched.json()["mode"] == "manual"
        release_alpha.set()
        turn = await session_sql.get_turn(app.store, row["launch"]["turn_id"])
        await wait_run(app, turn.run_id, "awaiting", limit=60)
        beta = await send(app, grant, "beta", "room", targets=("beta",), text="talk")
        await wait_delivery(beta.deliveries[0].id, app)
        events = await app.service.events(turn.run_id)
        approval = next(event.data for event in events if event.kind == "approval_request")
        reply = ApprovalReply(
            request_key="approve", call_id=approval["call_id"], tool_hash=approval["tool_hash"],
            arguments_hash=approval["arguments_hash"], allow=True,
        )
        view = await app.sessions.get(actor, workspace, session_id)
        with pytest.raises(ServiceError, match="permission_denied"):
            await app.sessions.control(
                reader, workspace, session_id, "approval",
                ControlRequest(request_key="reader-denied", expected_revision=view.revision),
                turn_id=turn.id, approval=reply, request_id=approval["request_id"],
            )
        assert executions == [] and (await app.service.get(turn.run_id)).status == "awaiting"
        history = await c.messages.messages(
            grant, conversation_id="room", after_seq=0, through_seq=100,
        )
        assert any(message.sender.id == "beta" and "I approve" in str(message.content)
                   for message in history)
        view = await app.sessions.get(actor, workspace, session_id)
        await app.sessions.control(
            actor, workspace, session_id, "approval",
            ControlRequest(request_key="approve", expected_revision=view.revision),
            turn_id=turn.id, approval=reply, request_id=approval["request_id"],
        )
        await wait_delivery(accepted.deliveries[0].id, app)
        assert executions == [approval["call_id"]]
        await persist_managed_evidence(app, tmp_path, "managed-manual.json", {
            "policy_before": before.json(), "policy_after": switched.json(),
            "executed_calls": executions, "non_approver_rejected": True,
        })
    finally:
        release_alpha.set()
        await app.close()
