"""Planned workspace-review HTTP contract: empty state and a live isolated run.

Part one reuses _http/_seed to prove the planned routes' no-delivery shape,
input validation, and missing/non-member/cross-workspace rejections on the
offline assembly. Part two drives a real isolated peer write and checks the
review, collect, artifact, and file reads against that delivery, including
a source file edited after collection (no auto-integration). No mocked
authorization, no integrate/action. Drop into tests/agent_core/ to run.
"""
from __future__ import annotations

import base64

import httpx
from test_collaboration_e2e_authority import send, wait_delivery
from test_execution_environment_resolution import environment_application, open_room
from test_peer_workspace_api import BASE, _http, _seed
from test_peer_workspace_full_run import (
    RESULT,
    SOURCE,
    WriteOnce,
    _finish_approvals,
    _launch,
    _manual_before_submit,
    _preparation,
    _ready,
)

from krim_agent.api.server import create_app
from krim_agent.collaboration.execution.workspace_contracts import PeerWorkspaceSelectionRequest


def _decodes_to(payload, expected):
    """Check the exact file page, including its hash and byte length."""
    import hashlib

    data = expected.encode()
    page = payload["file"]
    assert page is not None and page["eof"] is True, payload
    assert base64.b64decode(page["data"], validate=True) == data
    assert page["size"] == len(data)
    assert page["sha256"] == hashlib.sha256(data).hexdigest()


async def test_review_without_delivery_reports_empty_state(tmp_path):
    async with _http(tmp_path) as (app, client):
        await _seed(client)
        path = BASE + "/conversations/room/agents/alpha/workspace-review"

        review = await client.get(path)
        assert review.status_code == 200, review.text
        body = review.json()
        assert body["selection"] is None
        assert body["preparation"] is None
        assert body["delivery_id"] is None and body["source_message_id"] is None
        assert body["execution"] == {
            "current_phase": None, "phases": [], "source_run_id": None,
        }
        assert body["artifacts"] == [] and body["actions"] == []
        capabilities = body["capabilities"]
        for name in (
            "can_approve", "can_select", "can_collect", "can_integrate", "can_discard",
        ):
            assert isinstance(capabilities[name], bool), capabilities
        assert capabilities["can_collect"] is False
        assert capabilities["can_integrate"] is False
        assert capabilities["can_discard"] is False
        assert body["user_preference"]["working_tree_allowed"] is False


async def test_review_rejects_missing_delivery_non_member_and_other_workspace(tmp_path):
    async with _http(tmp_path) as (app, client):
        await _seed(client)
        review = BASE + "/conversations/room/agents/alpha/workspace-review"

        missing = await client.get(review, params={"delivery_id": "missing"})
        assert missing.status_code == 404, missing.text

        stranger = await client.get(
            BASE + "/conversations/room/agents/gamma/workspace-review",
        )
        assert stranger.status_code == 403, stranger.text
        assert stranger.json()["error"]["code"] == "permission_denied"

        other = await client.get(
            "/v2/workspaces/elsewhere/collaboration"
            "/conversations/room/agents/alpha/workspace-review",
        )
        assert other.status_code == 404, other.text


async def test_artifact_read_routes_validate_input_and_reject_unknown_ids(tmp_path):
    async with _http(tmp_path) as (app, client):
        await _seed(client)
        missing_artifact = (
            BASE + "/conversations/room/executions/missing/workspace/artifacts/missing"
        )

        detail = await client.get(missing_artifact)
        assert detail.status_code == 404, detail.text

        traversal = await client.get(
            missing_artifact + "/file", params={"path": "../secret", "side": "source"},
        )
        assert traversal.status_code == 422, traversal.text

        for params in (
            {"path": "a.txt", "side": "bogus"},
            {"path": "a.txt", "side": "source", "offset": -1},
            {"path": "a.txt", "side": "source", "limit": 65537},
        ):
            invalid = await client.get(missing_artifact + "/file", params=params)
            assert invalid.status_code == 422, invalid.text


async def test_review_reads_track_live_isolated_delivery(tmp_path, monkeypatch):
    model = WriteOnce()
    async with environment_application(tmp_path, monkeypatch, model, sandbox=True) as world:
        root = await _ready(world)
        _manual_before_submit(world, monkeypatch)
        grant = await open_room(world.app, world.actor, world.workspace, world.project)
        execution = world.app.collaboration.execution
        request = PeerWorkspaceSelectionRequest(
            request_key="choose-review", expected_revision=0, mode="isolated",
            access="write", reason="live review reads",
        )
        await execution.set_workspace_selection(grant, "room", "alpha", request)
        accepted = await send(
            world.app, grant, "review-input", "room", targets=("alpha",), text="edit value.txt",
        )
        delivery_id = accepted.deliveries[0].id
        turn = await _launch(world, delivery_id)
        approvals = await _finish_approvals(world, turn, prefix="approve-review-write")
        assert any(item["name"] == "write" for item in approvals)
        await wait_delivery(delivery_id, world.app)
        record = await _preparation(world, delivery_id)
        assert record["state"] == "ready" and record["run_id"] == turn.run_id
        directory = record["intent"]["assignment"]["directory"]
        assert (root / directory / "value.txt").read_text(encoding="utf-8") == RESULT
        assert (root / "value.txt").read_text(encoding="utf-8") == SOURCE

        base = f"/v2/workspaces/{world.workspace}/collaboration/conversations/room"
        web = create_app(application=world.app)
        async with web.router.lifespan_context(web):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=web), base_url="http://127.0.0.1",
                headers={"Authorization": "Bearer " + world.token},
            ) as client:
                review = await client.get(
                    base + "/agents/alpha/workspace-review",
                    params={"delivery_id": delivery_id},
                )
                assert review.status_code == 200, review.text
                body = review.json()
                assert body["delivery_id"] == delivery_id
                assert body["execution"]["source_run_id"] == turn.run_id
                assert {"writer", "consumer"} <= {
                    phase["phase"] for phase in body["execution"]["phases"]
                }
                assert body["preparation"]["directory"] == directory
                assert body["project_access"] == "write"

                collect = await client.post(
                    base + "/executions/" + delivery_id + "/workspace/collect",
                    json={"request_key": "review-collect",
                          "expected_preparation_revision": record["revision"]},
                )
                assert collect.status_code == 200, collect.text
                artifact = collect.json()
                artifact_id = artifact["id"]
                replay = await client.post(
                    base + "/executions/" + delivery_id + "/workspace/collect",
                    json={"request_key": "review-collect",
                          "expected_preparation_revision": record["revision"]},
                )
                assert replay.status_code == 200 and replay.json()["id"] == artifact_id
                recollect = await client.post(
                    base + "/executions/" + delivery_id + "/workspace/collect",
                    json={"request_key": "review-collect-new-key",
                          "expected_preparation_revision": record["revision"]},
                )
                assert recollect.status_code == 200, recollect.text
                assert recollect.json()["id"] != artifact_id
                assert recollect.json()["patch"]["fingerprint"] == artifact["patch"]["fingerprint"]
                assert (await client.get("/healthz")).json()["status"] == "healthy"
                assert [c["path"] for c in artifact["patch"]["changes"]] == ["value.txt"]
                artifacts = (
                    base + "/executions/" + delivery_id
                    + "/workspace/artifacts/" + artifact_id
                )
                detail = await client.get(artifacts)
                assert detail.status_code == 200, detail.text
                assert detail.json()["id"] == artifact_id
                assert [c["path"] for c in detail.json()["patch"]["changes"]] == ["value.txt"]
                file_url = artifacts + "/file"
                source = await client.get(
                    file_url, params={"path": "value.txt", "side": "source"},
                )
                assert source.status_code == 200, source.text
                _decodes_to(source.json(), SOURCE)
                copy = await client.get(
                    file_url, params={"path": "value.txt", "side": "copy"},
                )
                assert copy.status_code == 200, copy.text
                _decodes_to(copy.json(), RESULT)
                absent = await client.get(
                    file_url, params={"path": "other.txt", "side": "source"},
                )
                assert absent.status_code == 404, absent.text
                traversal = await client.get(
                    file_url, params={"path": "../secret", "side": "source"},
                )
                assert traversal.status_code == 422, traversal.text

                (root / "value.txt").write_text("concurrent\n", encoding="utf-8")
                fresh = await client.get(
                    file_url, params={"path": "value.txt", "side": "source"},
                )
                assert fresh.status_code == 200, fresh.text
                _decodes_to(fresh.json(), "concurrent\n")
                stale = await client.get(
                    file_url, params={"path": "value.txt", "side": "copy"},
                )
                assert stale.status_code == 200, stale.text
                _decodes_to(stale.json(), RESULT)
                assert (root / "value.txt").read_text(encoding="utf-8") == "concurrent\n"
                assert (root / directory / "value.txt").read_text(
                    encoding="utf-8") == RESULT
