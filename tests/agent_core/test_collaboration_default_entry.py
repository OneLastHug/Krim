"""The packaged Agent entry must work with the normal minimal host config."""

from pathlib import Path

import httpx
import pytest

from krim_agent.api.server import create_app
from krim_agent.configuration import load_configuration


@pytest.mark.asyncio
async def test_default_configuration_can_create_agent_and_conversation(tmp_path: Path) -> None:
    config = tmp_path / "krim.yaml"
    config.write_text("schema_version: 1\nstorage:\n  database: entry.sqlite\n", encoding="utf-8")
    config.chmod(0o600)
    api = create_app(configuration=load_configuration(config, environment={}))
    async with api.router.lifespan_context(api), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api), base_url="http://127.0.0.1",
    ) as client:
        base = "/v2/workspaces/local/collaboration"
        agents = await client.get(base + "/agents?limit=200")
        assert agents.status_code == 200, agents.text
        assert agents.json() == []
        projects = await client.get("/v2/me/sandbox/projects?offset=0&limit=100")
        assert projects.status_code == 409
        assert projects.json()["error"]["code"] == "sandbox_management_unavailable"
        role = await client.post(base + "/agents", json={
            "agent_id": "entry-role",
            "configuration": {"name": "Review", "role_prompt": "Review the request."},
        })
        assert role.status_code == 200, role.text
        room = await client.post(base + "/conversations", json={
            "conversation_id": "entry-room",
            "conversation": {
                "title": "Agent entry",
                "participants": [{"kind": "agent", "id": "entry-role"}],
            },
        })
        assert room.status_code == 200, room.text
        assert room.json()["id"] == "entry-room"
        listed = await client.get(base + "/conversations")
        assert listed.status_code == 200, listed.text
        assert [item["id"] for item in listed.json()] == ["entry-room"]
        assert api.state.application.collaboration is not None
        assert api.state.application.channels is None
        assert (await client.get("/healthz")).json()["run_ready"] is False


@pytest.mark.asyncio
async def test_explicitly_disabled_collaboration_still_denies_entry(tmp_path: Path) -> None:
    config = tmp_path / "krim.yaml"
    config.write_text(
        "schema_version: 1\nstorage:\n  database: disabled.sqlite\n"
        "collaboration:\n  enabled: false\n",
        encoding="utf-8",
    )
    config.chmod(0o600)
    api = create_app(configuration=load_configuration(config, environment={}))
    async with api.router.lifespan_context(api), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api), base_url="http://127.0.0.1",
    ) as client:
        response = await client.get("/v2/workspaces/local/collaboration/agents")
        assert response.status_code == 404
        assert api.state.application.collaboration is None
