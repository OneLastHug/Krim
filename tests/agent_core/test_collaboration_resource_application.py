"""Resource coordination through real Application, Session, Run and ToolExecutor."""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest
from pydantic import JsonValue
from sqlalchemy import select
from test_account_api import initialize

from krim_agent.collaboration.configuration import CollaborationConfiguration
from krim_agent.composition import open_application
from krim_agent.contracts import RunRequest, StrictModel
from krim_agent.providers.types import ModelText, ModelToolCall
from krim_agent.runtime.collaboration_resource_host import CollaborationResourceHost
from krim_agent.sandbox.configuration import SandboxConfiguration
from krim_agent.sessions.types import SessionCreate, TurnRequest
from krim_agent.storage.collaboration_resource_models import (
    collaboration_resource_requests as resources,
)
from krim_agent.tools.core import ToolSource, ToolSpec
from krim_agent.tools.registry import ToolRegistry


class Args(StrictModel):
    marker: str


class Script:
    async def stream(self, messages, tools) -> AsyncIterator[ModelText | ModelToolCall]:
        if "resource_probe" not in {tool["name"] for tool in tools}:
            yield ModelToolCall(
                id="discover", name="tool_search", arguments={"names": ["resource_probe"]},
            )
        elif any(message.tool_calls and any(
            call.get("name") == "resource_probe" for call in message.tool_calls
        ) for message in messages):
            yield ModelText(text="done")
        else:
            marker = next(message.content for message in reversed(messages)
                          if message.role == "user" and message.content in {
                              "holder", "queued", "cancelled", "other",
                          })
            yield ModelToolCall(id="probe", name="resource_probe", arguments={"marker": marker})

    async def close(self):
        pass


async def unavailable(args):
    raise AssertionError("use the registered external executor")


async def allow(invocation):
    return "allow"


async def wait_rows(app, predicate):
    async with asyncio.timeout(30):
        while True:
            rows = await app.store.work_read(lambda conn: conn.execute(select(resources)))
            values = [dict(row) for row in rows.mappings()]
            if predicate(values):
                return values
            await asyncio.sleep(0.02)


async def test_application_shares_one_project_queue_and_cancel_keeps_other_projects_live(tmp_path):
    path = tmp_path / "application.sqlite"
    token = await initialize(path)
    holder_entered, release = asyncio.Event(), asyncio.Event()
    other_entered, queued_entered = asyncio.Event(), asyncio.Event()
    effects = []

    async def execute(invocation, args) -> JsonValue:
        effects.append(args.marker)
        if args.marker == "holder":
            holder_entered.set()
            await release.wait()
        elif args.marker == "other":
            other_entered.set()
        elif args.marker == "queued":
            queued_entered.set()
        return {"marker": args.marker}

    definition = ToolSpec(
        "resource_probe", Args, unavailable, {"type": "object"}, "test/1", "a" * 64,
        risk="write", source=ToolSource("mcp", "fixture", "probe", "b" * 64),
        external_executor=execute,
    )
    app = await open_application(
        path, provider=Script(), registry=ToolRegistry((definition,)), policy=allow,
        sandbox_configuration=SandboxConfiguration(),
        collaboration_configuration=CollaborationConfiguration(enabled=True),
    )
    try:
        actor = app.identities.authenticate("Bearer " + str(token))
        workspace = actor.memberships[0].workspace_id
        project = await app.sandbox.create_project(
            actor, {"workspace_id": workspace, "title": "Shared"}, request_key="shared",
        )
        other = await app.sandbox.create_project(
            actor, {"workspace_id": workspace, "title": "Other"}, request_key="other",
        )
        from test_sandbox_command import CommandBroker

        app.sandbox.broker = CommandBroker()
        for selected in (project, other):
            await app.sandbox.provision(
                actor, project_id=selected["project_id"],
                request_key="prepare-" + selected["project_id"],
            )

        async def submit(marker, selected):
            session = await app.sessions.create(
                actor, workspace, SessionCreate(request_key=marker, project_id=selected),
            )
            turn = await app.sessions.submit(
                actor, workspace, session.id,
                TurnRequest(request_key=marker, text=marker, expected_revision=session.revision),
            )
            return session, turn

        first_session, first = await submit("holder", project["project_id"])
        async with asyncio.timeout(30):
            while not holder_entered.is_set():
                current = await app.sessions.turn(actor, workspace, first_session.id, first.id)
                assert current.status in {"queued", "running"}, current
                await asyncio.sleep(0.02)
        second_session, second = await submit("queued", project["project_id"])
        _, cancelled = await submit("cancelled", project["project_id"])
        third_session, third = await submit("other", other["project_id"])
        rows = await wait_rows(
            app, lambda rows: sum(row["status"] == "waiting" for row in rows) == 2,
        )
        assert not queued_entered.is_set()
        await asyncio.wait_for(other_entered.wait(), 30)
        waiting_runs = {row["owner_run_id"] for row in rows if row["status"] == "waiting"}
        async with asyncio.timeout(30):
            while True:
                candidate = await app.sessions.turn(
                    actor, workspace, first_session.id, first.id,
                )
                if candidate.run_id:
                    holder_run = candidate.run_id
                    break
                await asyncio.sleep(0.02)
        assert holder_run not in waiting_runs
        run_rows = await app.store.work_read(lambda conn: conn.execute(
            select(resources.c.owner_run_id).where(resources.c.status == "waiting"),
        ))
        assert len(run_rows.all()) == 2
        from krim_agent.storage import sessions as sql

        async with asyncio.timeout(30):
            while True:
                current = await sql.get_turn(app.store, cancelled.id)
                if current.run_id is not None:
                    break
                await asyncio.sleep(0.02)
        result = await app.service.cancel(current.run_id)
        assert result.status == "aborted"
        assert not release.is_set() and "cancelled" not in effects
        assert (await app.service.get(holder_run)).status == "running"
        release.set()
        await asyncio.wait_for(queued_entered.wait(), 30)
        for session, turn in ((first_session, first), (second_session, second),
                              (third_session, third)):
            finished = await app.sessions.wait(actor, workspace, session.id, turn.id)
            assert finished.status == "completed", finished.code
        assert effects.index("holder") < effects.index("queued")
        assert effects.index("other") < effects.index("queued")
        assert "cancelled" not in effects
        final = await wait_rows(app, lambda rows: all(
            row["status"] in {"released", "cancelled"} for row in rows
        ))
        assert sum(row["status"] == "cancelled" for row in final) == 1
        assert sum(row["status"] == "released" for row in final) >= 3
        assert app.collaboration_resources is not None
        assert app.collaboration_resources.coordinator.fine_grained is False
    finally:
        release.set()
        await app.close()
    assert app.collaboration_resources.closed and app.store.closed


@pytest.mark.parametrize("tool", ["sandbox_command_run", "sandbox_task_start"])
async def test_sandbox_job_is_transferred_before_rpc_and_released_from_real_clean_ledger(
    tmp_path, wire, monkeypatch, tool,
):
    from test_sandbox_command import approval, command_app, finished

    async with command_app(
        tmp_path, wire, monkeypatch, tool_name=tool, collaboration_enabled=True,
    ) as (app, broker, _, _, run, request):
        original = broker.call
        observed = []

        async def call(action, **arguments):
            if action in {"command_start", "command_start_background"}:
                job = "sandbox:" + arguments["operation_id"]
                rows = await app.store.work_read(lambda conn: conn.execute(
                    select(resources).where(resources.c.job_id == job),
                ))
                resource = rows.mappings().one()
                assert resource["status"] == "job" and resource["owner_run_id"] == run
                assert resource["lease_epoch"] == 2
                observed.append(job)
            return await original(action, **arguments)

        broker.call = call
        await app.service.reply_approval(run, request["request_id"], approval(request))
        result = await finished(app, run)
        assert result.status == "completed", (result.code, await app.service.events(run))
        assert len(observed) == len(broker.starts) == 1
        rows = await wait_rows(app, lambda rows: any(
            row["job_id"] == observed[0] and row["status"] == "released" for row in rows
        ))
        assert not any(row["status"] in {"held", "job", "quarantined"} for row in rows)


async def test_resource_recovery_precedes_session_dispatch_and_close_follows_run_cleanup(
    tmp_path, monkeypatch,
):
    from krim_agent.sessions.service import SessionService

    order = []
    original_recover = CollaborationResourceHost.recover
    original_close = CollaborationResourceHost.close
    original_sessions = SessionService.__init__

    async def recover(self):
        assert not self.runtime.tasks
        order.append("recover")
        return await original_recover(self)

    def sessions(self, *args, **kwargs):
        assert order == ["recover"]
        order.append("sessions")
        original_sessions(self, *args, **kwargs)

    async def close(self):
        assert self.runtime.closed
        assert not any(not task.done() for task in self.runtime.tasks.values())
        assert not self.store.closed
        order.append("resource_close")
        await original_close(self)

    monkeypatch.setattr(CollaborationResourceHost, "recover", recover)
    monkeypatch.setattr(CollaborationResourceHost, "close", close)
    monkeypatch.setattr(SessionService, "__init__", sessions)
    app = await open_application(
        tmp_path / "lifecycle.sqlite",
        collaboration_configuration=CollaborationConfiguration(enabled=True),
    )
    await app.close()
    assert order == ["recover", "sessions", "resource_close"] and app.store.closed


async def test_disabled_collaboration_does_not_change_direct_run_tools(tmp_path):
    from tests.support.fake_provider import FakeProvider

    app = await open_application(tmp_path / "disabled.sqlite", provider=FakeProvider())
    try:
        assert app.collaboration_resources is None
        # No new resource scope is imposed on a legacy non-session Run.
        run = await app.service.start(RunRequest(text="task", request_key="direct"))
        async with asyncio.timeout(20):
            while True:
                view = await app.service.get(run.id)
                if view.status not in {"queued", "running"}:
                    break
                await asyncio.sleep(0.02)
        assert view.code != "workspace_contract_required"
    finally:
        await app.close()
