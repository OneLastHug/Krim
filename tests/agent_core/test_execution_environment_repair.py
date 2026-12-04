"""Repair regressions: logical defaults do not weaken execution readiness."""
from __future__ import annotations

import pytest
from sqlalchemy import select
from test_collaboration_e2e_authority import boot_admin, managed_admin
from test_execution_environment_resolution import Script, create_session, environment_application

from krim_agent.composition import open_application
from krim_agent.contracts import ServiceError
from krim_agent.execution_environments.views import session_capabilities
from krim_agent.sessions.types import SessionCreate, TurnRequest
from krim_agent.storage import sessions as session_sql
from krim_agent.storage.sandbox_models import sandbox_session_bindings


async def test_logical_default_is_fenced_until_prepared_then_uses_the_same_session(
    tmp_path, monkeypatch,
):
    provider = Script()
    async with environment_application(tmp_path, monkeypatch, provider, sandbox=True) as w:
        request = SessionCreate(request_key="logical-default")
        session = await w.app.sessions.create(w.actor, w.workspace, request)
        project = await w.app.store.work_read(lambda conn: conn.scalar(select(
            sandbox_session_bindings.c.project_id,
        ).where(sandbox_session_bindings.c.session_id == session.id)))
        assert project is not None and project != w.project
        before = await session_capabilities(w.app, w.actor, w.workspace, session.id)
        assert before["environment"]["kind"] == "sandbox"
        assert before["binding_error"] == "environment_project_not_ready"
        assert before["policy_eligible_tools"] == []
        refused = await w.app.sessions.submit(w.actor, w.workspace, session.id, TurnRequest(
            request_key="before-ready", text="do not execute", expected_revision=0,
        ))
        refused = await w.app.sessions.wait(w.actor, w.workspace, session.id, refused.id)
        assert refused.status == "failed" and refused.code == "environment_project_not_ready"
        assert provider.calls == []
        await w.app.sandbox.provision(w.actor, project_id=project, request_key="prepare-default")
        replay = await w.app.sessions.create(w.actor, w.workspace, request)
        assert replay.id == session.id and replay.target_key == session.target_key
        ready = await session_capabilities(w.app, w.actor, w.workspace, session.id)
        assert ready["binding_error"] is None
        assert len(ready["environment_tools"]) == 17
        current = await session_sql.get_session(w.app.store, session.id)
        admitted = await w.app.sessions.submit(w.actor, w.workspace, session.id, TurnRequest(
            request_key="after-ready", text="now discuss", expected_revision=current.revision,
        ))
        finished = await w.app.sessions.wait(w.actor, w.workspace, session.id, admitted.id)
        assert finished.status == "completed"
        assert len(provider.calls) == 1


@pytest.mark.parametrize("environment", ["auto", "sandbox"])
async def test_explicit_development_rejects_conflicting_environment(
    tmp_path, monkeypatch, environment,
):
    async with environment_application(tmp_path, monkeypatch, Script(), sandbox=True) as w:
        with pytest.raises(ServiceError, match="invalid_input"):
            await w.app.sessions.create(w.actor, w.workspace, SessionCreate(
                request_key="conflict", project_id=w.project,
                target_key="target-development", environment=environment,
            ))


async def test_legacy_generic_target_accepts_an_explicit_development_mode(tmp_path, monkeypatch):
    async with environment_application(tmp_path, monkeypatch, Script(), sandbox=True) as w:
        await w.app.development.prepare_project(w.actor, w.project, request_key="prepare")
        session = await create_session(
            w.app, w.actor, w.workspace, w.project,
            target_key="target-http", environment="development",
        )
        assert session.target_key == "target-development"


async def test_missing_executor_is_distinct_from_missing_project_and_keeps_shared_tools(tmp_path):
    path = tmp_path / "model-only.sqlite"
    token = await boot_admin(path)
    app = await open_application(path, provider=Script())
    try:
        actor, workspace = await managed_admin(app, token)
        session = await app.sessions.create(actor, workspace, SessionCreate(request_key="plain"))
        view = await session_capabilities(app, actor, workspace, session.id)
        assert view["project_id"] is not None
        assert view["environment_label"] == "项目未配置执行环境"
        assert view["environment_unavailable_reason"] == "environment_not_configured"
        assert view["binding_error"] is None
        assert view["environment_tools"] == []
        assert {"plan_read", "tool_search"} <= set(view["policy_eligible_tools"])
    finally:
        await app.close()
