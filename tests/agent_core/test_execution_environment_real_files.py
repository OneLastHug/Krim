"""Real local file/shell flow and same-Code-session service control.

Uses the production SDK, file worker, terminal, supervisor and ledgers. Local
execution replaces the container transport only; no isolation claim is made.
"""
from __future__ import annotations

import asyncio

from sqlalchemy import select
from test_collaboration_e2e_authority import send, wait_delivery
from test_execution_environment_resolution import (
    create_session,
    environment_application,
    open_room,
    peer_session_id,
)

from krim_agent.providers.types import ModelText, ModelToolCall
from krim_agent.sessions.types import TurnRequest
from krim_agent.storage import execution_environments as sql
from krim_agent.storage import sessions as session_sql
from krim_agent.storage.models import turns


async def ready(world):
    await world.app.development.prepare_project(world.actor, world.project, request_key="prepare")
    await sql.set_preference(world.app.store, principal=world.actor, project_id=world.project,
                             mode="development", expected_revision=0)


async def test_peer_writes_runs_and_reads_the_registered_project(tmp_path, monkeypatch):
    program = (
        "from pathlib import Path\n"
        "Path('result.txt').write_text('unified')\nprint('unified')\n"
    )

    class Model:
        async def stream(self, messages, tools):
            completed = sum(message.role == "tool" for message in messages)
            steps = [
                ("write", {"path": "program.py", "content": program, "expected_sha256": None}),
                ("shell", {"command": "python3 program.py", "wait_seconds": 1.0}),
                ("read", {"path": "result.txt"}),
            ]
            if completed < len(steps):
                name, arguments = steps[completed]
                yield ModelToolCall(id="step-" + str(completed), name=name, arguments=arguments)
            else:
                yield ModelText(text="文件、命令和读取已完成")

        async def close(self):
            pass

    async with environment_application(tmp_path, monkeypatch, Model(), sandbox=True) as w:
        await ready(w)
        grant = await open_room(w.app, w.actor, w.workspace, w.project)
        accepted = await send(
            w.app, grant, "real-files", "room", targets=("alpha",), text="开发测试",
        )
        result = await wait_delivery(accepted.deliveries[0].id, w.app)
        sid = await peer_session_id(w.app, accepted.deliveries[0].id)
        run_id = await w.app.store.work_read(lambda conn: conn.scalar(
            select(turns.c.run_id).where(turns.c.session_id == sid),
        ))
        events = await w.app.service.events(run_id)
        ends = [event.data for event in events if event.kind == "tool_end"]
        assert [event["name"] for event in ends] == ["write", "shell", "read"]
        assert all(event["status"] == "ok" and event["executor_started"] for event in ends), ends
        worker = w.port.workers[w.project]
        assert await asyncio.to_thread((worker.project / "result.txt").read_text) == "unified"
        assert await asyncio.to_thread((worker.project / "program.py").read_text) == program
        assert len(w.port.requests) == 2  # native fixed file worker and the user's shell command
        assert result["status"] == "completed"


async def test_code_same_session_can_stop_its_service_from_a_later_run(tmp_path, monkeypatch):
    class Model:
        process_id = None
        port = None

        async def stream(self, messages, tools):
            current = max(index for index, message in enumerate(messages) if message.role == "user")
            input_text = messages[current].content
            suffix = messages[current + 1:]
            if any(message.role == "tool" for message in suffix):
                yield ModelText(text="done")
            elif input_text == "stop-service":
                self.process_id = next(iter(self.port.process_workers))
                yield ModelToolCall(id="stop", name="stop_process", arguments={
                    "process_id": self.process_id,
                })
            else:
                yield ModelToolCall(id="start", name="shell", arguments={
                    "command": "sleep 90", "wait_seconds": 0.1, "lifecycle": "project_service",
                })

        async def close(self):
            pass

    model = Model()
    async with environment_application(tmp_path, monkeypatch, model, sandbox=True) as w:
        model.port = w.port
        await ready(w)
        session = await create_session(w.app, w.actor, w.workspace, w.project)
        process = None
        try:
            start = await w.app.sessions.submit(w.actor, w.workspace, session.id, TurnRequest(
                request_key="start", expected_revision=session.revision, text="start-service",
            ))
            started = await w.app.sessions.wait(w.actor, w.workspace, session.id, start.id)
            assert started.status == "completed"
            pid = next(iter(w.port.process_workers))
            process = await w.app.development.repositories.processes.get(pid)
            worker = w.port.process_workers[pid]
            assert worker.processes[pid].status()["state"] == "running"
            refreshed = await session_sql.get_session(w.app.store, session.id)
            stop = await w.app.sessions.submit(w.actor, w.workspace, session.id, TurnRequest(
                request_key="stop", expected_revision=refreshed.revision, text="stop-service",
            ))
            finished = await w.app.sessions.wait(w.actor, w.workspace, session.id, stop.id)
            assert finished.status == "completed", finished
            events = await w.app.service.events(finished.run_id)
            result = next(event.data for event in events if event.kind == "tool_end"
                          and event.data.get("name") == "stop_process")
            assert result["status"] == "ok"
            assert worker.processes[pid].status()["state"] in {"cancelled", "exited"}
            assert process.handle.ownership.run_id != finished.run_id
        finally:
            if process is not None:
                with w.app.development.host_cleanup():
                    await w.app.development.terminal.cancel(process.handle)
