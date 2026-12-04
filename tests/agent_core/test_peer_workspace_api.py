"""Peer workspace HTTP contract on the production assembly (offline model).

Real FastAPI app and grants drive the new workspace routes. Selection policy is
exercised directly; artifact actions are covered end to end by
test_peer_workspace_full_run.py, so here only input validation and
missing/cross-conversation rejections are proven. No model is ever sampled.
"""
from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx

from krim_agent.api.server import create_app
from krim_agent.collaboration.configuration import CollaborationConfiguration
from krim_agent.composition import open_application
from tests.support.fake_provider import FakeProvider

BASE = "/v2/workspaces/local/collaboration"


@asynccontextmanager
async def _http(tmp_path: Any) -> AsyncIterator[tuple[Any, httpx.AsyncClient]]:
    app = await open_application(
        tmp_path / "peer-api.sqlite", provider=FakeProvider(),
        collaboration_configuration=CollaborationConfiguration(enabled=True),
    )
    try:
        web = create_app(application=app)
        async with web.router.lifespan_context(web):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=web), base_url="http://127.0.0.1",
            ) as client:
                yield app, client
    finally:
        await app.close()


async def _seed(client: httpx.AsyncClient) -> None:
    for role in ("alpha", "beta", "gamma"):
        response = await client.post(BASE + "/agents", json={
            "agent_id": role,
            "configuration": {"name": role, "role_prompt": "role " + role},
        })
        assert response.status_code == 200, response.text
    for conversation_id, members in (("room", ("alpha", "beta")), ("east", ("gamma",))):
        response = await client.post(BASE + "/conversations", json={
            "conversation_id": conversation_id,
            "conversation": {"title": "contract " + conversation_id, "participants": [
                {"kind": "agent", "id": name} for name in members
            ]},
        })
        assert response.status_code == 200, response.text


async def test_selection_put_is_idempotent_with_cas_and_strict_body(tmp_path):
    async with _http(tmp_path) as (app, client):
        await _seed(client)
        path = BASE + "/conversations/room/agents/alpha/workspace"

        empty = await client.get(path)
        assert empty.status_code == 200, empty.text
        assert empty.json() == {"selection": None, "preparation": None}

        body = {"request_key": "choose-shared", "expected_revision": 0,
                "mode": "shared", "reason": "keep one source of truth"}
        chosen = await client.put(path, json=body)
        assert chosen.status_code == 200, chosen.text
        selection = chosen.json()
        assert selection["revision"] == 1 and selection["request"]["mode"] == "shared"
        assert (selection["conversation_id"], selection["agent_id"]) == ("room", "alpha")

        replay = await client.put(path, json=body)
        assert replay.status_code == 200 and replay.json() == selection

        view = await client.get(path)
        assert view.status_code == 200, view.text
        assert view.json() == {"selection": selection, "preparation": None}

        mutated = await client.put(path, json={**body, "reason": "changed intent"})
        assert mutated.status_code == 409, mutated.text
        assert mutated.json()["error"]["code"] == "key_conflict"

        stale = await client.put(path, json={
            **body, "request_key": "choose-shared-2", "expected_revision": 0,
        })
        assert stale.status_code == 409, stale.text
        assert stale.json()["error"]["code"] == "revision_conflict"

        updated = await client.put(path, json={
            **body, "request_key": "choose-shared-2", "expected_revision": 1,
        })
        assert updated.status_code == 200 and updated.json()["revision"] == 2
        original = await client.put(path, json=body)
        assert original.status_code == 200 and original.json() == selection

        for invalid in (
            {**body, "mode": "bogus"},
            {**body, "unexpected": True},
            {"request_key": "missing-reason", "expected_revision": 2, "mode": "shared"},
            {**body, "expected_revision": -1},
        ):
            bad = await client.put(path, json=invalid)
            assert bad.status_code == 422, bad.text
        view = await client.get(path)
        assert view.json()["selection"]["revision"] == 2


async def test_workspace_routes_reject_missing_or_non_member_targets(tmp_path):
    async with _http(tmp_path) as (app, client):
        await _seed(client)
        body = {"request_key": "east-shared", "expected_revision": 0,
                "mode": "shared", "reason": "east policy"}

        missing = await client.get(BASE + "/conversations/missing/agents/alpha/workspace")
        assert missing.status_code == 404, missing.text
        put_missing = await client.put(
            BASE + "/conversations/missing/agents/alpha/workspace", json=body,
        )
        assert put_missing.status_code == 404, put_missing.text

        stranger = await client.get(BASE + "/conversations/room/agents/gamma/workspace")
        assert stranger.status_code == 403, stranger.text
        assert stranger.json()["error"]["code"] == "permission_denied"
        put_stranger = await client.put(
            BASE + "/conversations/room/agents/gamma/workspace", json=body,
        )
        assert put_stranger.status_code == 403, put_stranger.text
        ghost = await client.get(BASE + "/conversations/room/agents/ghost/workspace")
        assert ghost.status_code == 403, ghost.text

        foreign = await client.get(BASE + "/conversations/east/agents/alpha/workspace")
        assert foreign.status_code == 403, foreign.text
        put_foreign = await client.put(
            BASE + "/conversations/east/agents/alpha/workspace", json=body,
        )
        assert put_foreign.status_code == 403, put_foreign.text

        other_workspace = await client.get(
            "/v2/workspaces/elsewhere/collaboration"
            "/conversations/room/agents/alpha/workspace",
        )
        assert other_workspace.status_code == 404, other_workspace.text


async def test_artifact_routes_validate_input_and_reject_unknown_ids(tmp_path):
    async with _http(tmp_path) as (app, client):
        await _seed(client)
        room = BASE + "/conversations/room"
        east = BASE + "/conversations/east"

        collect = await client.post(
            room + "/executions/missing-delivery/workspace/collect",
            json={"request_key": "collect-unknown", "expected_preparation_revision": 1},
        )
        assert collect.status_code == 404, collect.text
        action_body = {
            "request_key": "integrate-unknown", "artifact_id": "missing-artifact",
            "expected_patch_fingerprint": "f" * 64, "expected_write_revision": 0,
        }
        for kind in ("integrate", "discard"):
            submitted = await client.post(
                room + "/executions/missing-delivery/workspace/" + kind, json=action_body,
            )
            assert submitted.status_code == 404, submitted.text
        foreign = await client.post(
            east + "/executions/missing-delivery/workspace/collect",
            json={"request_key": "collect-foreign", "expected_preparation_revision": 1},
        )
        assert foreign.status_code == 404, foreign.text

        missing_revision = await client.post(
            room + "/executions/missing-delivery/workspace/collect",
            json={"request_key": "collect-bad"},
        )
        assert missing_revision.status_code == 422, missing_revision.text
        short_digest = await client.post(
            room + "/executions/missing-delivery/workspace/integrate",
            json={**action_body, "expected_patch_fingerprint": "short"},
        )
        assert short_digest.status_code == 422, short_digest.text
        extra_field = await client.post(
            room + "/executions/missing-delivery/workspace/discard",
            json={**action_body, "unexpected": 1},
        )
        assert extra_field.status_code == 422, extra_field.text

        unknown_action = await client.get(room + "/workspace-actions/missing-action")
        assert unknown_action.status_code == 404, unknown_action.text
        foreign_action = await client.get(east + "/workspace-actions/missing-action")
        assert foreign_action.status_code == 404, foreign_action.text
