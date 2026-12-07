from __future__ import annotations

import asyncio
import json

import pytest

from krim_agent.collaboration.agents import AgentConfiguration
from krim_agent.collaboration.configuration import CollaborationConfiguration
from krim_agent.collaboration.contracts import ParticipantRef
from krim_agent.composition import open_application
from krim_agent.contracts import ServiceError
from krim_agent.providers.types import ModelText, ModelToolCall
from krim_agent.security import LOCAL
from tests.agent_core.test_collaboration_execution import (
    deliveries,
    install,
    seed,
    send,
    wait_terminal,
)
from tests.support.fake_provider import FakeProvider


async def test_human_controls_peer_delivery_descended_from_own_request(tmp_path, monkeypatch):
    entered = asyncio.Event()
    release = asyncio.Event()

    class Peers:
        async def stream(self, messages, tools):
            if any(message.role == "system" and "Role beta" in message.content
                   for message in messages):
                entered.set()
                await release.wait()
                yield ModelText(text="beta completed")
                return
            called = {call.get("name") for message in messages for call in message.tool_calls or ()}
            if "collab_send" not in called:
                yield ModelToolCall(id="delegate", name="collab_send", arguments={
                    "request_key": "delegate-beta", "conversation_id": "room",
                    "text": "Complete the delegated work", "audience": {
                        "kind": "agents", "agent_ids": ["beta"],
                    },
                })
            else:
                yield ModelText(text="alpha delegated")

        async def close(self):
            pass

    app = await open_application(
        tmp_path / "control-peer.sqlite", provider=Peers(),
        collaboration_configuration=CollaborationConfiguration(enabled=True),
    )
    try:
        service = await install(app)
        grant = await seed(app, tools=("collab_send",))
        await send(app, grant, targets=("alpha",))
        await service.start()
        async with asyncio.timeout(20):
            await entered.wait()
        child = next(row for row in await deliveries(app) if row["target_agent_id"] == "beta")
        from krim_agent.collaboration.contracts import DeliveryIntent

        source = DeliveryIntent.model_validate(child["intent"]).grant
        assert source.requester == ParticipantRef(kind="agent", id="alpha")
        reader = await app.collaboration.resolve_human_grant(LOCAL, "local", "room", "control")
        with pytest.raises(ServiceError):
            await app.store.work_read(lambda conn: service._check_delivery_controller(
                conn, reader, source.model_copy(update={"grant_id": "forged-parent"}),
            ))
        async def changed_environment(*args, **kwargs):
            raise ServiceError("environment_binding_changed")

        with monkeypatch.context() as context:
            context.setattr(app.environments, "check_session", changed_environment)
            await app.collaboration.deliveries.cancel(reader, child["id"])
        assert next(row for row in await deliveries(app) if row["id"] == child["id"])[
            "status"
        ] == "cancelled"
        await service.reconcile_cancellations()
        turn = await app.sessions.turn(LOCAL, "local", child["launch"]["session_id"],
                                       child["launch"]["turn_id"])
        assert turn.status in {"cancelled", "failed"}
    finally:
        release.set()
        await app.close()


async def test_roster_lists_silent_group_peers_without_private_configuration(tmp_path):
    app = await open_application(
        tmp_path / "roster.sqlite", provider=FakeProvider(),
        collaboration_configuration=CollaborationConfiguration(enabled=True),
    )
    try:
        await install(app)
        grant = await seed(app, names=("alpha", "beta", "gamma"))
        await app.collaboration.agents.create(
            LOCAL, "local", AgentConfiguration(name="Outside", role_prompt="PRIVATE ROLE"),
            agent_id="outside",
        )
        members = app.collaboration.messages.members
        first = await members(grant, conversation_id="room", limit=2)
        assert [member["agent_id"] for member in first["members"]] == ["alpha", "beta"]
        assert first["next_after_agent_id"] == "beta"
        second = await members(
            grant, conversation_id="room", after_agent_id=first["next_after_agent_id"], limit=2,
        )
        assert [member["agent_id"] for member in second["members"]] == ["gamma"]
        assert second["next_after_agent_id"] is None
        assert first["membership_revision"] == 1
        assert first["conversation_kind"] == "group"
        assert all(set(member) == {
            "agent_id", "version", "name", "membership_status", "agent_status", "is_self",
        } for member in first["members"] + second["members"])
        assert "Role alpha" not in json.dumps(first)
        assert "outside" not in json.dumps(first)
        assert await app.collaboration.messages.messages(
            grant, conversation_id="room", after_seq=0, through_seq=100,
        ) == ()
    finally:
        await app.close()


async def test_roster_obeys_recipient_ceiling_conversation_scope_and_revocation(tmp_path):
    app = await open_application(
        tmp_path / "roster-acl.sqlite", provider=FakeProvider(),
        collaboration_configuration=CollaborationConfiguration(enabled=True),
    )
    try:
        await install(app)
        grant = await seed(app, names=("alpha", "beta", "gamma"))
        limited = grant.model_copy(update={
            "grant_id": "limited-peer", "requester": ParticipantRef(kind="agent", id="alpha"),
        })
        repository = app.collaboration.repository

        async def issue(conn):
            await repository.put_grant_in_transaction(conn, limited, allowed_agent_ids=("beta",))

        await app.store.work_write(issue, lambda: asyncio.sleep(0))
        roster = await app.collaboration.messages.members(limited, conversation_id="room")
        assert [member["agent_id"] for member in roster["members"]] == ["alpha", "beta"]
        assert roster["members"][0]["is_self"] is True
        with pytest.raises(ServiceError, match="permission_denied"):
            await app.collaboration.messages.members(limited, conversation_id="another-room")

        async def revoke(conn):
            await repository.revoke_grant_in_transaction(
                conn, limited.grant_id, expected_revision=limited.revision,
            )

        await app.store.work_write(revoke, lambda: asyncio.sleep(0))
        with pytest.raises(ServiceError, match="permission_denied"):
            await app.collaboration.messages.members(limited, conversation_id="room")
    finally:
        await app.close()


async def test_paused_member_is_visible_and_left_member_is_not(tmp_path):
    app = await open_application(
        tmp_path / "roster-status.sqlite", provider=FakeProvider(),
        collaboration_configuration=CollaborationConfiguration(enabled=True),
    )
    try:
        await install(app)
        await seed(app, names=("alpha", "beta", "gamma"))
        room = await app.collaboration.conversations.set_member(
            LOCAL, "local", "room", ParticipantRef(kind="agent", id="beta"),
            expected_revision=1, status="paused",
        )
        await app.collaboration.conversations.set_member(
            LOCAL, "local", "room", ParticipantRef(kind="agent", id="gamma"),
            expected_revision=room.revision, status="left",
        )
        grant = await app.collaboration.resolve_human_grant(LOCAL, "local", "room", "read")
        roster = await app.collaboration.messages.members(grant, conversation_id="room")
        assert [member["agent_id"] for member in roster["members"]] == ["alpha", "beta"]
        assert roster["members"][1]["membership_status"] == "paused"
    finally:
        await app.close()


async def test_peer_discovers_and_addresses_existing_member_without_spawn_permission(tmp_path):
    captured = {"initial": None, "status": None, "schemas": set()}

    class Peers:
        async def stream(self, messages, tools):
            role = next(name for name in ("alpha", "beta") if any(
                message.role == "system" and "Role " + name in message.content
                for message in messages
            ))
            if role == "beta":
                yield ModelText(text="beta completed delegated work")
                return
            captured["schemas"].update(tool["name"] for tool in tools)
            called = {call.get("name") for message in messages
                      for call in message.tool_calls or ()}
            if "collab_status" not in called:
                captured["initial"] = next(
                    message.content for message in messages
                    if message.role == "user" and "conversation_members" in message.content
                )
                yield ModelToolCall(
                    id="discover", name="collab_status", arguments={"conversation_id": "room"},
                )
            elif "collab_send" not in called:
                captured["status"] = next(
                    message.content for message in reversed(messages) if message.role == "tool"
                )
                yield ModelToolCall(id="delegate-peer", name="collab_send", arguments={
                    "request_key": "direct-beta", "conversation_id": "room",
                    "text": "Review the implementation", "audience": {
                        "kind": "agents", "agent_ids": ["beta"],
                    },
                })
            else:
                yield ModelText(text="alpha dispatched existing peer")

        async def close(self):
            pass

    app = await open_application(
        tmp_path / "peer-discovery.sqlite", provider=Peers(),
        collaboration_configuration=CollaborationConfiguration(enabled=True),
    )
    try:
        service = await install(app)
        grant = await seed(
            app, tools=("collab_status", "collab_send"), may_delegate=False,
        )
        await send(app, grant, targets=("alpha",), text="Coordinate the existing team.")
        rows = await wait_terminal(app, service)
        assert all(row["status"] == "completed" for row in rows), rows
        assert {row["target_agent_id"] for row in rows} == {"alpha", "beta"}
        projection = json.loads(captured["initial"].split("\n", 1)[1])
        assert projection["self"]["agent_id"] == "alpha"
        assert [member["agent_id"] for member in
                projection["conversation_members"]["members"]] == ["alpha", "beta"]
        assert projection["conversation_members"]["members"][0]["is_self"] is True
        assert '"members"' in captured["status"] and '"beta"' in captured["status"]
        assert "spawn_agent" not in captured["schemas"]
        history = await app.collaboration.messages.messages(
            grant, conversation_id="room", after_seq=0, through_seq=100,
        )
        addressed = [message for message in history if message.audience.agent_ids == ("beta",)]
        assert len(addressed) == 1 and addressed[0].sender.id == "alpha"
        assert all(message.sender.kind == "agent" for message in history[1:])
        assert not any(member.may_delegate for member in [
            (await app.collaboration.agents.get(LOCAL, "local", name)).configuration
            for name in ("alpha", "beta")
        ])
    finally:
        await app.close()
