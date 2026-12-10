"""Work-mode consumers use real peer Sessions, Runs, grants and SQLite."""
from __future__ import annotations

import json
from typing import Any

import pytest

from krim_agent.collaboration.configuration import CollaborationConfiguration
from krim_agent.collaboration.contracts import (
    AudienceRequest,
    MessageOrigin,
    MessageRequest,
    TextBlock,
)
from krim_agent.collaboration.messages import MessageEdit
from krim_agent.collaboration.tools import COLLABORATION_CAPABILITIES
from krim_agent.collaboration.work_modes import (
    WorkModeService,
    current_user_preference,
)
from krim_agent.composition import open_application
from krim_agent.contracts import ServiceError
from krim_agent.providers.types import ModelText, ModelToolCall
from krim_agent.tools.session import SESSION_CAPABILITIES
from tests.agent_core.test_collaboration_execution_application import seed, terminal_deliveries


async def accept(app: Any, grant: Any, text: str, key: str, targets: tuple[str, ...] = ()) -> Any:
    return await app.collaboration.messages.accept(
        MessageRequest(
            request_key=key, conversation_id="room", content=(TextBlock(text=text),),
            audience=AudienceRequest(kind="agents", agent_ids=targets)
            if targets else AudienceRequest(),
        ), sender=grant.requester, origin=MessageOrigin(source="krim"), grant=grant,
    )


async def test_api_selection_only_resolves_latest_original_human_message(tmp_path):
    class Offline:
        async def stream(self, messages, tools):
            yield ModelText(text="Unused")

        async def close(self):
            pass

    app = await open_application(
        tmp_path / "latest-message.sqlite", provider=Offline(),
        collaboration_configuration=CollaborationConfiguration(enabled=True),
    )
    try:
        grant = await seed(app, names=("alpha",))
        accepted = await accept(app, grant, "基于当前未提交代码继续修改", "dirty-instruction")
        service = WorkModeService(app.collaboration.execution)
        message = await service.selection_message(grant, accepted.message.id)
        assert current_user_preference(message).baseline_source == "working_tree"
        await app.collaboration.messages.edit(
            accepted.message.id,
            MessageEdit(request_key="edit-instruction", expected_revision=1,
                        content=(TextBlock(text="Do not include current changes."),)),
            sender=grant.requester, grant=grant,
        )
        with pytest.raises(ServiceError, match="permission_denied"):
            await service.selection_message(grant, accepted.message.id)
        await accept(app, grant, "A later instruction", "later")
        with pytest.raises(ServiceError, match="permission_denied"):
            await service.selection_message(grant, accepted.message.id)
    finally:
        await app.close()


async def test_current_peer_consumer_rejects_other_peer_delivery(
    tmp_path, monkeypatch,
):
    # Register the exact proposed public contract for this isolated integration
    # fixture; production registration remains C0-owned. Authorization is real.
    for name in ("collab_work_mode_status", "collab_workspace_collect"):
        monkeypatch.setitem(SESSION_CAPABILITIES, name, COLLABORATION_CAPABILITIES[name])
    histories: list[list] = []
    app: Any = None

    class Script:
        async def stream(self, messages, tools):
            role = next(name for name in ("alpha", "beta") if any(
                item.role == "system" and "Role " + name in item.content for item in messages
            ))
            called = {call["name"] for item in messages for call in item.tool_calls or ()}
            if role == "alpha":
                histories.append(list(messages))
                if "collab_work_mode_status" not in called:
                    yield ModelToolCall(id="mode-status", name="collab_work_mode_status",
                                        arguments={})
                    return
                if "collab_workspace_collect" not in called:
                    yield ModelToolCall(
                        id="foreign-collect", name="collab_workspace_collect", arguments={
                            "request_key": "foreign-collect", "delivery_id": foreign_delivery,
                            "expected_preparation_revision": 1,
                        },
                    )
                    return
            yield ModelText(text="Finished " + role)

        async def close(self):
            pass

    app = await open_application(
        tmp_path / "peer-scope.sqlite", provider=Script(),
        collaboration_configuration=CollaborationConfiguration(enabled=True),
    )
    try:
        grant = await seed(app)
        beta = await accept(app, grant, "Beta task", "beta-task", ("beta",))
        foreign_delivery = beta.deliveries[0].id
        await terminal_deliveries(app, 1)
        await accept(app, grant, "Alpha task", "alpha-task", ("alpha",))
        finished = await terminal_deliveries(app, 2)
        assert all(row["status"] == "completed" for row in finished), finished
        assert len(histories) == 3
        results = {item.call_id: json.loads(item.content) for item in histories[-1]
                   if item.role == "tool"}
        status = results["mode-status"]
        assert status["baseline_source"] is None
        assert status["default_baseline_source"] == "git_head"
        assert status["selection"] is None and not status["planning"]
        assert "permission_denied" in json.dumps(results["foreign-collect"])
    finally:
        await app.close()
