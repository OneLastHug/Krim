"""End-to-end tests for Agent/User/External avatars, participant profiles, room summaries, channel bindings, and subagent profiles."""

from __future__ import annotations

import httpx

from krim_agent.api.server import create_app
from krim_agent.collaboration.channel_contracts import (
    ChannelEndpoint,
    VerifiedChannelEvent,
)
from krim_agent.collaboration.configuration import CollaborationConfiguration
from krim_agent.collaboration.contracts import TextBlock
from krim_agent.composition import open_application
from krim_agent.config import Settings
from krim_agent.subagents.configuration import (
    SubagentProfileConfiguration,
    SubagentsConfiguration,
)
from tests.support.fake_provider import FakeProvider


async def test_agent_avatar_profiles_summaries_bindings_and_subagent_profiles(tmp_path):
    subagent_cfg = SubagentsConfiguration(
        enabled=True,
        default_profile="research",
        profiles={
            "research": SubagentProfileConfiguration(
                model="default",
                workspace="shared_read_only",
                max_depth=1,
                tools=("web_search",),
            ),
            "coder": SubagentProfileConfiguration(
                model="default",
                workspace="isolated_write",
                max_depth=0,
            ),
        },
    )
    app = await open_application(
        tmp_path / "collab_ui.sqlite",
        provider=FakeProvider(),
        subagent_configuration=subagent_cfg,
        collaboration_configuration=CollaborationConfiguration(
            enabled=True,
            channels_enabled=True,
        ),
    )
    try:
        web = create_app(application=app)
        async with web.router.lifespan_context(web):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=web),
                base_url="http://127.0.0.1",
            ) as client:
                base = "/v2/workspaces/local/collaboration"

                # 1. Agent role creation with preset avatar & unsafe URL rejection
                bad_avatar = await client.post(
                    base + "/agents",
                    json={
                        "agent_id": "bad-agent",
                        "configuration": {
                            "name": "Bad",
                            "role_prompt": "Test",
                            "avatar_url": "javascript:alert(1)",
                        },
                    },
                )
                assert bad_avatar.status_code == 422, bad_avatar.text

                svg_avatar = await client.post(
                    base + "/agents",
                    json={
                        "agent_id": "bad-svg",
                        "configuration": {
                            "name": "BadSVG",
                            "role_prompt": "Test",
                            "avatar_url": "data:image/svg+xml,<svg onload=alert(1)>",
                        },
                    },
                )
                assert svg_avatar.status_code == 422, svg_avatar.text

                created_agent = await client.post(
                    base + "/agents",
                    json={
                        "agent_id": "agent-arch",
                        "configuration": {
                            "name": "架构师 Aria",
                            "role_prompt": "负责架构审阅",
                            "avatar_url": "preset:architect",
                            "may_delegate": True,
                        },
                    },
                )
                assert created_agent.status_code == 200, created_agent.text
                assert created_agent.json()["configuration"]["avatar_url"] == "preset:architect"

                # Update avatar to https URL, then clear back to None
                updated_agent = await client.put(
                    base + "/agents/agent-arch",
                    json={
                        "expected_version": 1,
                        "configuration": {
                            "name": "架构师 Aria",
                            "role_prompt": "负责架构审阅",
                            "avatar_url": "https://cdn.example.com/aria.png",
                            "may_delegate": True,
                        },
                    },
                )
                assert updated_agent.status_code == 200, updated_agent.text
                assert (
                    updated_agent.json()["configuration"]["avatar_url"]
                    == "https://cdn.example.com/aria.png"
                )

                # 2. Subagent profiles read-only discovery
                sub_res = await client.get(base + "/subagent-profiles")
                assert sub_res.status_code == 200, sub_res.text
                sub_data = sub_res.json()
                assert sub_data["enabled"] is True
                assert sub_data["default_profile"] == "research"
                assert {item["name"] for item in sub_data["items"]} == {"research", "coder"}

                # 3. Create conversation & channel installation + binding
                conv_res = await client.post(
                    base + "/conversations",
                    json={
                        "conversation_id": "room-tg",
                        "conversation": {
                            "title": "Telegram 群聊",
                            "participants": [{"kind": "agent", "id": "agent-arch"}],
                        },
                    },
                )
                assert conv_res.status_code == 200, conv_res.text

                inst_res = await client.post(
                    "/v3/channels/installations",
                    json={
                        "request_key": "rk-inst-1",
                        "id": "inst-tg",
                        "workspace_id": "local",
                        "provider": "telegram",
                        "tenant_id": "tg-team",
                        "account_id": "@krim_bot",
                        "capabilities": {
                            "installation_id": "inst-tg",
                            "revision": 1,
                            "features": {"group": "supported", "send": "supported"},
                        },
                    },
                )
                assert inst_res.status_code == 201, inst_res.text

                bind_res = await client.post(
                    "/v3/channels/bindings",
                    json={
                        "request_key": "rk-bind-1",
                        "id": "bind-tg-1",
                        "endpoint": {
                            "installation_id": "inst-tg",
                            "room_id": "-100998877",
                            "kind": "group",
                        },
                        "conversation_id": "room-tg",
                        "visibility_revision": 2,
                        "inbound": True,
                        "outbound": True,
                        "confirm_external_publication": True,
                    },
                )
                assert bind_res.status_code == 201, bind_res.text

                # List bindings via GET /v3/channels/bindings
                list_bindings = await client.get(
                    "/v3/channels/bindings",
                    params={"workspace_id": "local", "conversation_id": "room-tg"},
                )
                assert list_bindings.status_code == 200, list_bindings.text
                binding_items = list_bindings.json()["items"]
                assert len(binding_items) == 1
                assert binding_items[0]["id"] == "bind-tg-1"
                assert binding_items[0]["endpoint"]["room_id"] == "-100998877"

                # 4. External passerby VerifiedChannelEvent with original avatar & display_name
                event = VerifiedChannelEvent(
                    installation_id="inst-tg",
                    event_id="ev-passerby-1",
                    kind="message",
                    endpoint=ChannelEndpoint(
                        installation_id="inst-tg",
                        room_id="-100998877",
                        kind="group",
                    ),
                    author_id="tg_passerby_42",
                    author_kind="human",
                    author_display_name="Alex Rivera",
                    author_avatar_url="https://t.me/i/userpic/320/alex.jpg",
                    external_message_id="tg-msg-100",
                    content=(TextBlock(text="Hello from Telegram!"),),
                )
                receipt = await app.channels.inbox.receive_verified(event)
                assert receipt.status == "pending"

                # Add the external passerby to conversation members so profiles resolves them
                latest_conv = (await client.get(base + "/conversations/room-tg")).json()
                add_ext = await client.put(
                    base + "/conversations/room-tg/members",
                    json={
                        "participant": {
                            "kind": "external",
                            "id": "tg_passerby_42",
                            "installation_id": "inst-tg",
                        },
                        "expected_revision": latest_conv["revision"],
                        "status": "active",
                    },
                )
                assert add_ext.status_code == 200, add_ext.text

                # Send a human message so conversation summary has a preview
                msg_res = await client.post(
                    base + "/conversations/room-tg/messages",
                    json={
                        "request_key": "rk-msg-1",
                        "content": [{"kind": "text", "text": "同步一下最新进度"}],
                    },
                )
                assert msg_res.status_code == 200, msg_res.text

                # 5. Verify participant profiles endpoint resolves all 3 participant types
                prof_res = await client.get(base + "/conversations/room-tg/profiles")
                assert prof_res.status_code == 200, prof_res.text
                prof_items = prof_res.json()["items"]
                by_key = {
                    (
                        item["participant"]["kind"],
                        item["participant"]["id"],
                        item["participant"].get("installation_id"),
                    ): item
                    for item in prof_items
                }
                assert ("agent", "agent-arch", None) in by_key
                assert by_key[("agent", "agent-arch", None)]["display_name"] == "架构师 Aria"
                assert (
                    by_key[("agent", "agent-arch", None)]["avatar_url"]
                    == "https://cdn.example.com/aria.png"
                )
                assert ("external", "tg_passerby_42", "inst-tg") in by_key
                ext_profile = by_key[("external", "tg_passerby_42", "inst-tg")]
                assert ext_profile["display_name"] == "Alex Rivera"
                assert ext_profile["avatar_url"] == "https://t.me/i/userpic/320/alex.jpg"
                assert ext_profile["platform"] == "telegram"
                assert ("human", "local", None) in by_key

                # 6. Verify conversation summaries endpoint
                sum_res = await client.get(base + "/conversations/summaries")
                assert sum_res.status_code == 200, sum_res.text
                summaries = sum_res.json()["items"]
                assert len(summaries) == 1
                summary = summaries[0]
                assert summary["conversation_id"] == "room-tg"
                assert summary["member_count"] == 3
                assert summary["last_message_preview"] == "同步一下最新进度"
                assert summary["last_sender_kind"] == "human"
                assert summary["channel_provider"] == "telegram"

                # 7. Unbind channel endpoint & verify list becomes empty
                del_res = await client.delete(
                    "/v3/channels/bindings/bind-tg-1",
                    params={"expected_revision": 1},
                )
                assert del_res.status_code == 204, del_res.text
                after_del = await client.get(
                    "/v3/channels/bindings",
                    params={"workspace_id": "local"},
                )
                assert after_del.status_code == 200
                assert after_del.json()["items"] == []
    finally:
        await app.close()


async def test_managed_account_avatar_update_and_clear(tmp_path):
    from krim_agent.accounts.service import IdentityService
    from krim_agent.storage.sqlite import SQLiteStore

    db_path = tmp_path / "managed_avatars.sqlite"
    store = await SQLiteStore.open(db_path)
    try:
        identities = await IdentityService.open(store)
        boot = await identities.bootstrap("陈墨", request_key="boot-1")
        token = str(boot.token)
    finally:
        await store.close()

    app = await open_application(
        db_path,
        provider=FakeProvider(),
        settings=Settings(identity_mode="managed"),
        collaboration_configuration=CollaborationConfiguration(enabled=True),
    )
    try:
        web = create_app(application=app)
        async with web.router.lifespan_context(web):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=web),
                base_url="http://127.0.0.1",
                headers={"Authorization": f"Bearer {token}"},
            ) as client:
                me0 = (await client.get("/v2/me/profile")).json()
                assert "avatar_url" not in me0

                # Reject unsafe URL
                bad = await client.patch(
                    "/v2/me/profile",
                    json={
                        "avatar_url": "javascript:alert(1)",
                        "expected_revision": me0["revision"],
                        "request_key": "rk-av-bad",
                    },
                )
                assert bad.status_code == 422

                # Set valid avatar URL
                ok = await client.patch(
                    "/v2/me/profile",
                    json={
                        "avatar_url": "https://cdn.example.com/chenmo.png",
                        "expected_revision": me0["revision"],
                        "request_key": "rk-av-set",
                    },
                )
                assert ok.status_code == 200, ok.text
                assert ok.json()["account"]["avatar_url"] == "https://cdn.example.com/chenmo.png"

                me1 = (await client.get("/v2/me/profile")).json()
                assert me1["avatar_url"] == "https://cdn.example.com/chenmo.png"

                # Verify conversation /profiles reflects human display_name + avatar_url
                ws_id = me1["workspaces"][0]["workspace_id"]
                conv_res = await client.post(
                    f"/v2/workspaces/{ws_id}/collaboration/conversations",
                    json={"conversation_id": "room-acct", "conversation": {"title": "Account Room"}},
                )
                assert conv_res.status_code == 200, conv_res.text
                prof = (
                    await client.get(
                        f"/v2/workspaces/{ws_id}/collaboration/conversations/room-acct/profiles"
                    )
                ).json()["items"]
                assert prof[0]["display_name"] == "陈墨"
                assert prof[0]["avatar_url"] == "https://cdn.example.com/chenmo.png"

                # Clear avatar with empty string
                cleared = await client.patch(
                    "/v2/me/profile",
                    json={
                        "avatar_url": "",
                        "expected_revision": me1["revision"],
                        "request_key": "rk-av-clear",
                    },
                )
                assert cleared.status_code == 200, cleared.text
                assert "avatar_url" not in cleared.json()["account"]
    finally:
        await app.close()
