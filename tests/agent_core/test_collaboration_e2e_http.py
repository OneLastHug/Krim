"""S6 public HTTP read-model and trace navigation using production assembly."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import httpx

from krim_agent.api.server import create_app
from krim_agent.collaboration.configuration import CollaborationConfiguration
from krim_agent.composition import open_application
from tests.support.fake_provider import FakeProvider


async def test_public_http_messages_link_to_real_turn_trace_and_reject_sender_forgery(tmp_path):
    app = await open_application(
        tmp_path / "http.sqlite", provider=FakeProvider(),
        collaboration_configuration=CollaborationConfiguration(enabled=True),
    )
    samples = {}
    try:
        web = create_app(application=app)
        async with web.router.lifespan_context(web):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=web), base_url="http://127.0.0.1",
            ) as client:
                base = "/v2/workspaces/local/collaboration"
                for role in ("alpha", "beta"):
                    response = await client.post(base + "/agents", json={
                        "agent_id": role,
                        "configuration": {"name": role, "role_prompt": "S6 role " + role},
                    })
                    assert response.status_code == 200, response.text
                    samples["agent_" + role] = response.json()
                response = await client.post(base + "/conversations", json={
                    "conversation_id": "s6-room",
                    "conversation": {"title": "S6 HTTP", "participants": [
                        {"kind": "agent", "id": "alpha"},
                        {"kind": "agent", "id": "beta"},
                    ]},
                })
                assert response.status_code == 200, response.text
                samples["conversation"] = response.json()
                room = base + "/conversations/s6-room"
                body = {"request_key": "background", "content": [
                    {"kind": "text", "text": "Keep context without waking peers"},
                ]}
                background = await client.post(room + "/messages", json=body)
                assert background.status_code == 200 and background.json()["deliveries"] == []
                samples["background"] = background.json()
                body = {"request_key": "directed", "content": [
                    {"kind": "text", "text": "Inspect independently"},
                ], "audience": {"kind": "agents", "agent_ids": ["alpha", "beta"]}}
                response = await client.post(room + "/messages", json=body)
                assert response.status_code == 200, response.text
                samples["accepted"] = response.json()
                assert len(samples["accepted"]["deliveries"]) == 2
                replay = await client.post(room + "/messages", json=body)
                assert replay.status_code == 200 and replay.json()["replayed"]
                assert replay.json()["message"]["id"] == response.json()["message"]["id"]
                samples["replayed"] = replay.json()
                conflict = await client.post(room + "/messages", json={
                    **body, "content": [{"kind": "text", "text": "changed intent"}],
                })
                assert conflict.status_code == 409, conflict.text
                samples["key_conflict"] = {"status": conflict.status_code, "body": conflict.json()}
                forged = await client.post(room + "/messages", json={
                    **body, "request_key": "forged", "sender": {"kind": "agent", "id": "alpha"},
                })
                assert forged.status_code == 422, forged.text
                samples["forged_sender"] = {"status": forged.status_code, "body": forged.json()}
                async with asyncio.timeout(60):
                    while True:
                        response = await client.get(room + "/deliveries")
                        assert response.status_code == 200, response.text
                        rows = response.json()
                        if len(rows) == 2 and all(row["status"] in {
                            "completed", "failed", "cancelled",
                        } for row in rows):
                            break
                        assert app.collaboration.execution.failure is None
                        await asyncio.sleep(0.05)
                assert all(row["status"] == "completed" for row in rows), rows
                samples["deliveries"] = rows
                for row in rows:
                    assert not {"grant", "worker_id", "epoch", "expires_at"} & row.keys()
                messages = await client.get(room + "/messages")
                events = await client.get(room + "/events")
                assert messages.status_code == events.status_code == 200
                samples["messages"], samples["conversation_events"] = messages.json(), events.json()
                replies = [message for message in messages.json()
                           if message["sender"]["kind"] == "agent"]
                assert len(messages.json()) == 4 and len(replies) == 2
                samples["trace_navigation"] = []
                for row in rows:
                    launch = row["launch"]
                    turn_path = (
                        "/v2/workspaces/local/sessions/" + launch["session_id"]
                        + "/turns/" + launch["turn_id"]
                    )
                    turn = await client.get(turn_path)
                    trace = await client.get(turn_path + "/trace")
                    result = await client.get(turn_path + "/result")
                    run_events = await client.get(turn_path + "/events?limit=64")
                    assert turn.status_code == trace.status_code == result.status_code == 200
                    assert run_events.status_code == 200, run_events.text
                    reply = next(message for message in replies
                                 if message["id"] == row["reply_message_id"])
                    assert reply["origin"]["source_run_id"] == turn.json()["run_id"]
                    kinds = [event["kind"] for event in run_events.json()]
                    assert {"model_start", "model_end", "terminal"} <= set(kinds), kinds
                    samples["trace_navigation"].append({
                        "delivery_id": row["id"], "reply_message_id": reply["id"],
                        "turn_path": turn_path, "turn": turn.json(),
                        "trace": trace.json(), "result": result.json(),
                        "run_event_kinds": kinds,
                    })
                missing = await client.get(base + "/conversations/missing")
                assert missing.status_code == 404, missing.text
                samples["not_found"] = {"status": missing.status_code, "body": missing.json()}
        output = Path(os.environ.get("KRIM_S6_SAMPLE_DIR", str(tmp_path)))
        await asyncio.to_thread(output.mkdir, parents=True, exist_ok=True)
        with (output / "s7-http-samples.json").open("x", encoding="utf-8") as stream:
            stream.write(json.dumps(samples, ensure_ascii=False, indent=2) + "\n")
    finally:
        await app.close()
