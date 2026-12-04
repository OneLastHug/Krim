"""Text-only requests do not query image capabilities or read media events."""
from __future__ import annotations

from dataclasses import replace

import pytest

from krim_agent.contracts import Message, ServiceError
from krim_agent.runtime.session_media import SessionMediaHost
from krim_agent.security import LOCAL
from krim_agent.tools.session import SessionToolScope


@pytest.mark.parametrize("name", [None, "spawn_agent", "read_probe", "browser_screenshot"])
async def test_no_eligible_image_source_skips_capabilities_and_media_events(name):
    async def unexpected(*args):
        raise AssertionError("text-only context must not read media capabilities or events")

    scope = SessionToolScope(LOCAL, "local", "session", "turn", "run")
    media = SessionMediaHost(None, None, capabilities=unexpected)
    media._events = unexpected
    history = [Message(role="user", content="text")]
    if name is not None:
        history += [Message(role="assistant", content="", tool_calls=[
            {"id": "call", "name": name, "arguments": {}},
        ]), Message(role="tool", call_id="call", content='{"status":"ok"}')]
    assert await media.select(scope, history) == ()


async def test_empty_media_context_keeps_live_scope_fence():
    async def unexpected(*args):
        raise AssertionError("no capability lookup expected")

    def revoked():
        raise ServiceError("permission_denied", 403)

    scope = replace(SessionToolScope(LOCAL, "local", "session", "turn", "run"), check=revoked)
    media = SessionMediaHost(None, None, capabilities=unexpected)
    with pytest.raises(ServiceError, match="permission_denied"):
        await media.select(scope, [Message(role="user", content="text")])


async def test_real_image_source_still_rechecks_capabilities_before_event_reads():
    calls = []

    async def denied(scope):
        calls.append("capabilities")
        raise ServiceError("permission_denied", 403)

    async def unexpected(*args):
        raise AssertionError("denied image source must not read events")

    scope = SessionToolScope(LOCAL, "local", "session", "turn", "run")
    media = SessionMediaHost(None, None, capabilities=unexpected)
    media.capabilities = denied
    media._events = unexpected
    history = [Message(role="assistant", content="", tool_calls=[
        {"id": "image", "name": "view_image", "arguments": {}},
    ]), Message(role="tool", call_id="image", content='{"status":"ready"}')]
    with pytest.raises(ServiceError, match="permission_denied"):
        await media.select(scope, history)
    assert calls == ["capabilities"]
