"""Real local supervisor: peers sharing a project cannot stop/read each other's process."""
from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select
from test_collaboration_e2e_authority import role_of, send, wait_delivery
from test_execution_environment_resolution import (
    environment_application,
    open_room,
    peer_session_id,
)

from krim_agent.providers.types import ModelText, ModelToolCall
from krim_agent.storage import execution_environments as sql
from krim_agent.storage import sessions as session_sql
from krim_agent.storage.models import turns


@pytest.mark.parametrize("foreign_tool", ["process_status", "read_output", "stop_process"])
async def test_peer_cannot_control_or_read_another_members_process(
    tmp_path, monkeypatch, foreign_tool,
):
    entered, release = asyncio.Event(), asyncio.Event()

    class Model:
        process_id = None
        port = None

        async def stream(self, messages, tools):
            who = role_of(messages)
            exchanges = any(message.tool_calls for message in messages)
            if who == "alpha" and not exchanges:
                yield ModelToolCall(id="service", name="shell", arguments={
                    "command": "sleep 90", "wait_seconds": 0.1, "lifecycle": "project_service",
                })
            elif who == "alpha":
                self.process_id = next(iter(self.port.process_workers))
                entered.set()
                await release.wait()
                yield ModelText(text="alpha service finished")
            elif not exchanges:
                arguments = {"process_id": self.process_id}
                if foreign_tool == "read_output":
                    arguments["cursor"] = 0
                yield ModelToolCall(id="foreign-control", name=foreign_tool, arguments=arguments)
            else:
                yield ModelText(text="beta received control result")

        async def close(self):
            pass

    model = Model()
    async with environment_application(tmp_path, monkeypatch, model, sandbox=True) as w:
        model.port = w.port
        await w.app.development.prepare_project(w.actor, w.project, request_key="prepare")
        await sql.set_preference(w.app.store, principal=w.actor, project_id=w.project,
                                 mode="development", expected_revision=0)
        grant = await open_room(w.app, w.actor, w.workspace, w.project, names=("alpha", "beta"))
        alpha = await send(w.app, grant, "start-alpha", "room", targets=("alpha",),
                           text="Start your project service, retain it until explicitly stopped.")
        process = None
        try:
            await asyncio.wait_for(entered.wait(), 60)
            process = await w.app.development.repositories.processes.get(model.process_id)
            beta = await send(w.app, grant, "foreign-beta", "room", targets=("beta",),
                              text="Attempt the supplied process control ID.")
            rejected = await wait_delivery(beta.deliveries[0].id, w.app, status="failed")
            assert rejected["code"] == "permission_denied"
            beta_sid = await peer_session_id(w.app, beta.deliveries[0].id)
            assert beta_sid != process.handle.ownership.session_id
            run_id = await w.app.store.work_read(lambda conn: conn.scalar(
                select(turns.c.run_id).where(turns.c.session_id == beta_sid),
            ))
            events = await w.app.service.events(run_id)
            controlled = [event.data for event in events
                          if event.kind == "tool_end" and event.data.get("name") == foreign_tool]
            assert controlled and controlled[-1]["code"] == "permission_denied", controlled
            worker = w.port.process_workers[model.process_id]
            assert worker.processes[model.process_id].status()["state"] == "running"
        finally:
            if process is not None:
                with w.app.development.host_cleanup():
                    await w.app.development.terminal.cancel(process.handle)
            release.set()
        completed = await wait_delivery(alpha.deliveries[0].id, w.app)
        turn = await session_sql.get_turn(w.app.store, completed["launch"]["turn_id"])
        assert (await w.app.service.get(turn.run_id)).status == "completed"
