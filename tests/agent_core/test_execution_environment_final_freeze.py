"""Final freeze invariants: explicit mode priority and host changes for projectless peers."""
from __future__ import annotations

import pytest
from test_collaboration_e2e_authority import boot_admin, managed_admin, send, wait_delivery
from test_execution_environment_resolution import (
    Script,
    create_session,
    environment_application,
    open_room,
    peer_session_id,
)

from krim_agent.collaboration.configuration import CollaborationConfiguration
from krim_agent.composition import open_application
from krim_agent.config import Settings
from krim_agent.execution_environments.views import session_capabilities
from krim_agent.storage import execution_environments as sql


async def test_explicit_mode_is_not_revoked_by_an_unrelated_project_default_revision(
    tmp_path, monkeypatch,
):
    async with environment_application(tmp_path, monkeypatch, Script(), sandbox=True) as w:
        await w.app.development.prepare_project(w.actor, w.project, request_key="prepare")
        selected = await create_session(
            w.app, w.actor, w.workspace, w.project, environment="development",
        )
        await sql.set_preference(w.app.store, principal=w.actor, project_id=w.project,
                                 mode="sandbox", expected_revision=0)
        await sql.set_preference(w.app.store, principal=w.actor, project_id=w.project,
                                 mode="development", expected_revision=1)
        view = await session_capabilities(w.app, w.actor, w.workspace, selected.id)
        assert view["environment"]["selection_source"] == "session"
        assert view["environment"]["kind"] == "development"
        assert view["binding_error"] is None


@pytest.mark.parametrize("changed", ["prompt", "model"])
async def test_projectless_peer_new_input_gets_new_segment_after_host_prompt_change(
    tmp_path, changed,
):
    path = tmp_path / "host-change.sqlite"
    token = await boot_admin(path)
    class HostModel(Script):
        def __init__(self, label):
            super().__init__()
            self.label = label

        def identity(self):
            return {"model": self.label}

    first_provider = HostModel("one")
    app = await open_application(
        path, provider=first_provider, settings=Settings(database=path, system_prompt="host one"),
        collaboration_configuration=CollaborationConfiguration(enabled=True),
    )
    try:
        actor, workspace = await managed_admin(app, token)
        grant = await open_room(app, actor, workspace, None)
        accepted = await send(app, grant, "one", "room", targets=("alpha",), text="one")
        await wait_delivery(accepted.deliveries[0].id, app)
        first_session = await peer_session_id(app, accepted.deliveries[0].id)
    finally:
        await app.close()
    second_provider = HostModel("two" if changed == "model" else "one")
    reopened = await open_application(
        path, provider=second_provider,
        settings=Settings(database=path, system_prompt=("host two"
                                                     if changed == "prompt" else "host one")),
        collaboration_configuration=CollaborationConfiguration(enabled=True),
    )
    try:
        actor, workspace = await managed_admin(reopened, token)
        grant = await reopened.collaboration.resolve_human_grant(
            actor, workspace, "room", "message",
        )
        next_input = await send(reopened, grant, "two", "room", targets=("alpha",), text="two")
        await wait_delivery(next_input.deliveries[0].id, reopened)
        second_session = await peer_session_id(reopened, next_input.deliveries[0].id)
        assert first_session != second_session
        assert len(first_provider.calls) == len(second_provider.calls) == 1
        replay = await send(reopened, grant, "one", "room", targets=("alpha",), text="one")
        assert replay.replayed and replay.message.id == accepted.message.id
        assert len(second_provider.calls) == 1
    finally:
        await reopened.close()
