"""Internal session creation can preserve a source with no project authority."""

from contextlib import asynccontextmanager

import httpx
import pytest
from sqlalchemy import func, select, update

from krim_agent.api.server import create_app
from krim_agent.composition import open_application
from krim_agent.config import Settings
from krim_agent.contracts import ServiceError, fingerprint
from krim_agent.providers.types import ModelText
from krim_agent.sessions.types import SessionCreate
from krim_agent.storage.execution_policy_models import session_execution_policies
from krim_agent.storage.models import sessions
from krim_agent.storage.project_membership_models import project_defaults, project_memberships
from krim_agent.storage.sandbox_models import sandbox_projects, sandbox_session_bindings
from tests.agent_core.test_account_api import initialize


class Script:
    async def stream(self, messages, tools):
        yield ModelText(text="done")

    async def close(self):
        pass


@asynccontextmanager
async def client_for(path, token):
    async with await open_application(
        path, settings=Settings(database=path), provider=Script(),
    ) as app:
        api = create_app(application=app)
        async with (
            api.router.lifespan_context(api),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=api), base_url="http://127.0.0.1",
                headers={"Authorization": "Bearer " + token},
            ) as client,
        ):
            yield app, client


async def identity(app, client):
    me = (await client.get("/v2/me")).json()
    return app.identities.resolve(me["principal_id"]), me["workspaces"][0]["workspace_id"]


async def binding(app, session_id):
    return await app.store.work_read(lambda conn: conn.scalar(
        select(sandbox_session_bindings.c.project_id).where(
            sandbox_session_bindings.c.session_id == session_id,
        )
    ))


async def test_internal_no_project_does_not_create_default_or_grant_bypass(tmp_path):
    path = tmp_path / "explicit-none.sqlite"
    token = await initialize(path)
    async with client_for(path, token) as (app, client):
        actor, workspace = await identity(app, client)
        before = await app.store.work_read(lambda conn: conn.scalar(
            select(func.count()).select_from(sandbox_projects)
        ))
        request = SessionCreate(request_key="no-project")
        first = await app.sessions.create(actor, workspace, request, use_default_project=False)
        replay = await app.sessions.create(actor, workspace, request, use_default_project=False)
        assert replay.id == first.id
        assert await binding(app, first.id) is None
        async def inspect(conn):
            return (
                await conn.scalar(select(func.count()).select_from(sandbox_projects)),
                await conn.scalar(select(func.count()).select_from(sandbox_session_bindings)
                                  .where(sandbox_session_bindings.c.session_id == first.id)),
                await conn.scalar(select(session_execution_policies.c.mode).where(
                    session_execution_policies.c.session_id == first.id,
                )),
            )
        assert await app.store.work_read(inspect) == (before, 0, "manual")
        document = request.model_dump(mode="json")
        document.pop("project_id", None)
        document["use_default_project"] = False
        digest = await app.store.work_read(lambda conn: conn.scalar(
            select(sessions.c.request_hash).where(sessions.c.id == first.id)
        ))
        assert digest == fingerprint(document)


@pytest.mark.parametrize("first_mode", [True, False])
async def test_internal_default_choice_is_part_of_create_key(tmp_path, first_mode):
    path = tmp_path / "create-key.sqlite"
    token = await initialize(path)
    async with client_for(path, token) as (app, client):
        actor, workspace = await identity(app, client)
        request = SessionCreate(request_key="same-key")
        first = await app.sessions.create(
            actor, workspace, request, use_default_project=first_mode,
        )
        with pytest.raises(ServiceError) as error:
            await app.sessions.create(
                actor, workspace, request, use_default_project=not first_mode,
            )
        assert error.value.code == "key_conflict"
        assert (await binding(app, first.id) is not None) is first_mode
        assert (await app.sessions.create(
            actor, workspace, request, use_default_project=first_mode,
        )).id == first.id
        if first_mode:
            document = request.model_dump(mode="json")
            document.pop("project_id", None)
            digest = await app.store.work_read(lambda conn: conn.scalar(
                select(sessions.c.request_hash).where(sessions.c.id == first.id)
            ))
            assert digest == fingerprint(document)


async def test_no_project_stays_unbound_after_default_exists_and_reopen(tmp_path):
    path = tmp_path / "reopen.sqlite"
    token = await initialize(path)
    async with client_for(path, token) as (app, client):
        actor, workspace = await identity(app, client)
        request = SessionCreate(request_key="no-project")
        first = await app.sessions.create(actor, workspace, request, use_default_project=False)
        normal = await app.sessions.create(actor, workspace, SessionCreate(request_key="normal"))
        default = await binding(app, normal.id)
        assert default is not None
        assert await binding(app, first.id) is None
        assert await app.store.work_read(lambda conn: conn.scalar(
            select(project_defaults.c.project_id).where(
                project_defaults.c.principal_id == actor.principal_id,
                project_defaults.c.workspace_id == workspace,
            )
        )) == default
    async with client_for(path, token) as (app, client):
        actor, workspace = await identity(app, client)
        replay = await app.sessions.create(actor, workspace, request, use_default_project=False)
        assert replay.id == first.id
        assert await binding(app, replay.id) is None
        assert await binding(app, normal.id) == default


async def test_explicit_project_keeps_acl_and_replay_binding_checks(tmp_path):
    path = tmp_path / "explicit-project.sqlite"
    token = await initialize(path)
    async with client_for(path, token) as (app, client):
        actor, workspace = await identity(app, client)
        normal = await app.sessions.create(actor, workspace, SessionCreate(request_key="normal"))
        project = await binding(app, normal.id)
        assert project is not None
        request = SessionCreate(request_key="explicit", project_id=project)
        selected = await app.sessions.create(actor, workspace, request, use_default_project=False)
        assert await binding(app, selected.id) == project
        assert (await app.sessions.create(
            actor, workspace, request, use_default_project=False,
        )).id == selected.id

        async def revoke(conn):
            await conn.execute(update(project_memberships).where(
                project_memberships.c.project_id == project,
                project_memberships.c.principal_id == actor.principal_id,
            ).values(access="none"))
        await app.store._write(revoke)
        with pytest.raises(ServiceError) as error:
            await app.sessions.create(actor, workspace, request, use_default_project=False)
        assert error.value.code in {"not_found", "permission_denied"}
        with pytest.raises(ServiceError) as error:
            await app.sessions.create(actor, workspace, SessionCreate(
                request_key="denied-new", project_id=project,
            ), use_default_project=False)
        assert error.value.code in {"not_found", "permission_denied"}


async def test_no_project_create_replay_rejects_later_project_binding(tmp_path):
    path = tmp_path / "binding-drift.sqlite"
    token = await initialize(path)
    async with client_for(path, token) as (app, client):
        actor, workspace = await identity(app, client)
        request = SessionCreate(request_key="no-project")
        first = await app.sessions.create(actor, workspace, request, use_default_project=False)
        normal = await app.sessions.create(actor, workspace, SessionCreate(request_key="normal"))
        project = await binding(app, normal.id)
        assert project is not None
        from krim_agent.storage.project_sessions import bind_new_session

        await app.store._write(lambda conn: bind_new_session(
            conn, actor, workspace, first.id, project,
        ))
        with pytest.raises(ServiceError) as error:
            await app.sessions.create(actor, workspace, request, use_default_project=False)
        assert error.value.code == "permission_denied"
        assert await binding(app, first.id) == project


async def test_default_project_switch_is_not_an_http_create_field(tmp_path):
    path = tmp_path / "internal-only.sqlite"
    token = await initialize(path)
    async with client_for(path, token) as (_, client):
        me = (await client.get("/v2/me")).json()
        workspace = me["workspaces"][0]["workspace_id"]
        response = await client.post(f"/v2/workspaces/{workspace}/sessions", json={
            "request_key": "http-cannot-opt-out", "use_default_project": False,
        })
        assert response.status_code == 422, response.text
