"""Gateway-only hosts keep both environment adapters, independent of model choice.

No provider request is sent. The gateway URL is deliberately an unused loopback
port; these tests exercise assembly/frozen identities, not paid model inference.
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

from sqlalchemy import select
from test_execution_environment_resolution import (
    environment_application,
    frozen_session,
)

from krim_agent.sessions.types import SessionCreate
from krim_agent.storage import execution_environments as sql
from krim_agent.storage.execution_environment_models import session_execution_environments


async def configure_models(world, monkeypatch):
    monkeypatch.setenv("KRIM_ENV_LOCAL_FIXTURE_KEY", "local-test-key")
    await world.app.model_gateways.update(world.actor.principal_id, {
        "request_key": "model-configuration", "expected_revision": 0,
        "gateways": [{
            "gateway_id": "local-fixture", "name": "Local fixture", "wire_api": "chat_completions",
            "base_url": "http://127.0.0.1:1/v1", "api_key_env": "KRIM_ENV_LOCAL_FIXTURE_KEY",
            "models": [{"id": name, "display_name": name, "max_output_tokens": 512,
                        "reasoning_levels": {"high": {"effort": "high", "thinking": None},
                                             "low": {"effort": "low", "thinking": None}}}
                       for name in ("model-a", "model-b")],
        }],
        "default_selection": {"gateway_id": "local-fixture", "model_id": "model-a",
                              "reasoning_level": "low"},
    })


async def test_model_null_templates_retain_full_sandbox_and_development_adapters(
    tmp_path, monkeypatch,
):
    async with environment_application(tmp_path, monkeypatch, None, sandbox=True) as w:
        assert not w.app.service.bindings
        assert w.app.service.model_gateway.templates["target-http"].loop.sandbox is not None
        assert "target-development" in w.app.service.model_gateway.templates
        await configure_models(w, monkeypatch)
        sandbox = await w.app.sessions.create(w.actor, w.workspace, SessionCreate(
            request_key="sandbox-model", project_id=w.project,
        ))
        assert sandbox.target_key == "target-http"
        frozen = await frozen_session(w.app, sandbox.id)
        assert len([tool for tool in frozen["target"]["tools"]
                    if tool["name"].startswith("sandbox_")]) == 17
        await w.app.development.prepare_project(w.actor, w.project, request_key="prepare")
        await sql.set_preference(w.app.store, principal=w.actor, project_id=w.project,
                                 mode="development", expected_revision=0)
        ids = []
        snapshots = []
        for name, effort in (("model-a", "low"), ("model-b", "high")):
            session = await w.app.sessions.create(w.actor, w.workspace, SessionCreate(
                request_key=name, project_id=w.project,
                model_selection={"gateway_id": "local-fixture", "model_id": name,
                                 "reasoning_level": effort},
            ))
            assert session.target_key == "target-development"
            target = (await frozen_session(w.app, session.id))["target"]
            assert target["provider"]["config"]["model"] == name
            assert target["provider"]["config"]["reasoning_effort"] == effort
            assert {"shell", "read", "write", "process_status"} <= {
                spec["name"] for spec in target["tools"]
            }
            ids.append(session.id)
            saved = await w.app.store.work_read(lambda conn, sid=session.id: conn.scalar(
                select(session_execution_environments.c.snapshot).where(
                    session_execution_environments.c.session_id == sid,
                )
            ))
            snapshots.append(saved["decision"])
        assert snapshots[0] == snapshots[1]
        assert ids[0] != ids[1]
        if output := os.environ.get("KRIM_ENV_EVIDENCE_DIR"):
            from krim_agent.execution_environments.views import session_capabilities

            data = await session_capabilities(w.app, w.actor, w.workspace, ids[-1])
            assert data["model_source"] == "session"
            assert data["configured_model"]["model_id"] == "model-b"
            assert len(data["model_catalog"]["gateways"][0]["models"]) == 2
            def save():
                destination = Path(output)
                destination.mkdir(parents=True, exist_ok=True)
                with (destination / "gateway-capabilities.json").open("x") as stream:
                    json.dump(data, stream, ensure_ascii=False, indent=2)
            await asyncio.to_thread(save)
