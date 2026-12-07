import asyncio
from dataclasses import replace

import httpx
import pytest

from krim_agent.api.server import create_app
from krim_agent.composition import open_application
from krim_agent.config import Settings
from krim_agent.development.configuration import DevelopmentConfiguration
from krim_agent.development.service import DevelopmentService
from krim_agent.sandbox.configuration import SandboxConfiguration
from tests.agent_core.test_account_api import initialize
from tests.coding_agent.test_development_entrypoint import ProjectBroker


class NoModel:
    async def stream(self, messages, tools):
        raise AssertionError("a dependency button must not sample the model")
        yield

    async def close(self):
        pass


@pytest.mark.parametrize("allow", [True, False])
async def test_button_uses_real_approval_and_hidden_session_without_model(
    tmp_path, monkeypatch, allow,
):
    path = tmp_path / "application.sqlite"
    token = await initialize(path)
    environments = tmp_path / "environments"
    environments.mkdir(mode=0o700)

    async def supervisor(_self):
        return

    monkeypatch.setattr(DevelopmentService, "start_supervisor", supervisor)
    app = await open_application(
        path, settings=Settings(database=path), provider=NoModel(),
        sandbox_configuration=SandboxConfiguration(broker_socket=tmp_path / "fixture.sock"),
        development_configuration=DevelopmentConfiguration(
            image_id="sha256:" + "a" * 64, broker_environments_root=environments,
            private_state_root=tmp_path / "private",
        ),
    )
    development = app.development
    assert development is not None
    broker = ProjectBroker(environments)
    app.sandbox.broker = broker

    async def start(handle):
        record = await development.repositories.environments.resolve(handle)
        ready = replace(record, revision=record.revision + 1,
                        environment=record.environment.model_copy(update={"state": "ready"}))
        await development.repositories.environments.compare_and_swap(record, ready)
        return ready.environment

    monkeypatch.setattr(development.environments, "start", start)
    async def stop_run(_ownership):
        return

    monkeypatch.setattr(development.terminal, "stop_run", stop_run)
    calls = []

    async def manifests(scope, cwd):
        return "a" * 64

    async def prepare(scope, body, identity, approval):
        calls.append((scope, body, identity, approval))
        return {"id": identity.operation_id, "state": "ready"}

    async def get(actor, project, task, **kwargs):
        return {"id": task, "state": "ready", "tests_run": False}

    monkeypatch.setattr(development.dependencies, "manifests", manifests)
    monkeypatch.setattr(development.dependencies, "prepare", prepare)
    monkeypatch.setattr(development.dependencies, "get", get)
    try:
        api = create_app(application=app)
        async with (
            api.router.lifespan_context(api),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=api), base_url="http://127.0.0.1",
                headers={"Authorization": "Bearer " + token},
            ) as client,
        ):
            response = await client.get("/v2/me")
            assert response.status_code == 200, response.text
            me = response.json()
            workspace = me["workspaces"][0]["workspace_id"]
            project = (await client.post("/v2/me/sandbox/projects", json={
                "request_key": "project", "workspace_id": workspace, "title": "dependencies",
            })).json()["project_id"]
            base = f"/v2/me/development/projects/{project}"
            ready = await client.post(base + "/prepare", json={"request_key": "prepare"})
            assert ready.status_code == 200, ready.text
            configured = await client.put(base + "/dependency-settings", json={
                "request_key": "standard", "expected_revision": 0, "mode": "standard",
                "hosts": [], "duration_days": 7,
            })
            assert configured.status_code == 200, configured.text
            body = {"request_key": "install", "cwd": ".", "manager": "auto"}
            response = await client.post(base + "/dependency-preparations", json=body)
            assert response.status_code == 200, response.text
            original = response.json()
            replay = await client.post(base + "/dependency-preparations", json=body)
            assert replay.status_code == 200, replay.text
            assert replay.json()["turn_id"] == original["turn_id"]
            actor = app.identities.authenticate("Bearer " + token)
            async with asyncio.timeout(15):
                while True:
                    turn = await app.sessions.turn(actor, workspace, original["session_id"],
                                                   original["turn_id"])
                    run = await app.service.get(turn.run_id) if turn.run_id else None
                    if run is not None and run.status in {"awaiting", "failed", "completed"}:
                        break
                    await asyncio.sleep(.01)
            assert run.status == "awaiting", run.code
            assert not calls
            pending = await app.service.approvals(run.id)
            assert len(pending) == 1
            assert pending[0]["project_access"]["project_id"] == project
            from krim_agent.contracts import ApprovalReply

            approval = pending[0]
            await app.service.reply_approval(run.id, approval["request_id"], ApprovalReply(
                request_key="reply", call_id=approval["call_id"],
                tool_hash=approval["tool_hash"], arguments_hash=approval["arguments_hash"],
                allow=allow,
            ))
            settled = await asyncio.wait_for(app.service.wait(run.id), 15)
            assert settled.status == ("completed" if allow else "failed"), settled.code
            assert len(calls) == (1 if allow else 0)
            listed = await app.sessions.list(actor, workspace)
            assert original["session_id"] not in {session.id for session in listed}
            if allow:
                assert calls[0][0].environment.project_id == project
                assert calls[0][3] == approval["request_id"]
    finally:
        await app.close()
        broker.files.close()
