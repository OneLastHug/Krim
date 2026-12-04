"""Capability read model uses actual parked approvals and distinct policy-allow facts."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest
from test_collaboration_e2e_authority import wait_run
from test_execution_environment_resolution import Script, create_session, environment_application

from krim_agent.execution_environments.views import session_capabilities
from krim_agent.sessions.types import TurnRequest
from krim_agent.storage import execution_environments as environment_sql
from krim_agent.storage import execution_policy
from krim_agent.storage import sessions as session_sql


@pytest.mark.parametrize("mode_release", [False, True])
async def test_capability_view_reports_real_approval_without_inventing_user_consent(
    tmp_path, monkeypatch, mode_release,
):
    entered = asyncio.Event()

    class Model(Script):
        async def stream(self, messages, tools):
            entered.set()
            async for item in super().stream(messages, tools):
                yield item

    provider = Model(tool="shell", arguments={"command": "printf confirm"})
    async with environment_application(tmp_path, monkeypatch, provider, sandbox=True) as w:
        await w.app.development.prepare_project(w.actor, w.project, request_key="prepare")
        await environment_sql.set_preference(
            w.app.store, principal=w.actor, project_id=w.project,
            mode="development", expected_revision=0,
        )
        session = await create_session(w.app, w.actor, w.workspace, w.project)
        policy = await execution_policy.get_policy(
            w.app.store, principal=w.actor, workspace=w.workspace, session_id=session.id,
        )
        policy = await execution_policy.set_mode(
            w.app.store, principal=w.actor, workspace=w.workspace, session_id=session.id,
            request_key="manual", expected_revision=policy.revision, mode="manual",
        )
        turn = await w.app.sessions.submit(w.actor, w.workspace, session.id, TurnRequest(
            request_key="approval", text="Run only after confirmation.", expected_revision=0,
        ))
        await asyncio.wait_for(entered.wait(), 60)
        turn = await session_sql.get_turn(w.app.store, turn.id)
        await wait_run(w.app, turn.run_id, "awaiting", limit=60)
        try:
            view = await session_capabilities(w.app, w.actor, w.workspace, session.id)
            assert view["run_status"] == "awaiting"
            assert len(view["pending_approvals"]) == 1
            pending = view["pending_approvals"][0]
            assert pending["name"] == "shell"
            assert pending["arguments"]["command"] == "printf confirm"
            assert pending["arguments_hash"] and pending["tool_hash"] and pending["request_id"]
            assert not w.port.requests
            if mode_release:
                # Pause only the resume notification to inspect the durable gap.
                # The real policy recheck and event write still run unmodified.
                async def hold_resume(*args):
                    return False
                monkeypatch.setattr(w.app.service, "_trigger_resume", hold_resume)
                await execution_policy.set_mode(
                    w.app.store, principal=w.actor, workspace=w.workspace, session_id=session.id,
                    request_key="bypass", expected_revision=policy.revision, mode="bypass",
                )
                await w.app.service.execution_policy_changed(session.id)
                released = await session_capabilities(w.app, w.actor, w.workspace, session.id)
                assert released["run_status"] == "awaiting"
                assert released["pending_approvals"] == []
                events = await w.app.service.events(turn.run_id)
                assert any(event.kind == "execution_policy_allow" for event in events)
                assert not any(event.kind == "approval_reply" for event in events)
                assert not w.port.requests
            elif output := os.environ.get("KRIM_ENV_EVIDENCE_DIR"):
                def save():
                    target = Path(output)
                    target.mkdir(parents=True, exist_ok=True)
                    with (target / "approval-capabilities.json").open("x") as stream:
                        json.dump(view, stream, ensure_ascii=False, indent=2)
                await asyncio.to_thread(save)
        finally:
            await w.app.service.cancel(turn.run_id)
