"""Tests for user-initiated plan mode toggle, .krim/plans/*.md allowlist, and denial feedback."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, ValidationError

from krim_agent.composition_policy import _STANDALONE_DEFERRED_TOOLS
from krim_agent.contracts import ApprovalReply, ServiceError, encoded
from krim_agent.interaction.contracts import AnswerRequest, ModeChangeRequest
from krim_agent.interaction.service import InteractionService, plan_allows
from krim_agent.security import Membership, PrincipalContext
from krim_agent.storage.models import sessions
from krim_agent.storage.sqlite import SQLiteStore
from krim_agent.tools.core import Invocation, ToolSpec


class _DummyArgs(BaseModel):
    path: str = ""


async def _noop(_: BaseModel) -> Any:
    return {}


async def _scoped_noop(_inv: Invocation, _args: BaseModel, _ctx: object) -> Any:
    return {}


def _spec(name: str, *, capability: str = "write", risk: str = "write") -> ToolSpec:
    return ToolSpec(
        name=name,
        parameters=_DummyArgs,
        executor=_noop,
        output_schema={"type": "object"},
        version="test/1",
        implementation_digest="0" * 64,
        scoped_executor=_scoped_noop if risk != "read" else None,
        capability=capability if risk != "read" else None,
        risk=risk,  # type: ignore[arg-type]
    )


def _invocation(name: str, args: dict[str, Any]) -> Invocation:
    return Invocation(
        run_id="run-1",
        call_id="call-1",
        span_id="span-1",
        step_index=1,
        name=name,
        arguments_json=encoded(args),
        tool_hash="0" * 64,
        provider_call_id="pcall-1",
    )


def test_plan_allows_strict_plan_document_path_only() -> None:
    write_spec = _spec("write", capability="write", risk="write")
    edit_spec = _spec("edit", capability="write", risk="write")
    shell_spec = _spec("shell", capability="command", risk="exec")

    ok_write = _invocation("write", {"path": ".krim/plans/refactor.md"})
    ok_edit = _invocation("edit", {"path": ".krim/plans/v2.MD"})
    assert plan_allows(write_spec, invocation=ok_write)
    assert plan_allows(edit_spec, invocation=ok_edit)

    for bad_path in (
        "src/app.py",
        ".krim/plans/nested/a.md",
        ".krim/plans/notes.txt",
        ".krim/plans/.md",
        ".krim/plans/../escape.md",
        "/etc/passwd",
    ):
        assert not plan_allows(write_spec, invocation=_invocation("write", {"path": bad_path}))
    assert not plan_allows(shell_spec, invocation=_invocation("shell", {"command": "ls"}))


def test_planning_tools_are_directly_exposed_in_standalone_mode() -> None:
    for name in ("plan_read", "plan_update", "enter_plan_mode", "exit_plan_mode"):
        assert name not in _STANDALONE_DEFERRED_TOOLS


def test_approval_reply_feedback_validation() -> None:
    denied = ApprovalReply(
        request_key="rk-1",
        call_id="c-1",
        arguments_hash="a" * 64,
        tool_hash="b" * 64,
        allow=False,
        feedback="不要跑全量测试，改跑 pytest -q tests/core",
    )
    assert denied.feedback == "不要跑全量测试，改跑 pytest -q tests/core"

    with pytest.raises(ValidationError):
        ApprovalReply(
            request_key="rk-2",
            call_id="c-1",
            arguments_hash="a" * 64,
            tool_hash="b" * 64,
            allow=True,
            feedback="approved should reject feedback",
        )


def test_plan_confirmation_answers_feedback_rules() -> None:
    item = {"kind": "plan_confirmation", "payload": {"plan": "step 1"}}

    rejected = InteractionService._answers(
        item,
        AnswerRequest(
            request_key="rk-rej",
            expected_revision=1,
            confirmed=False,
            feedback="  先拆 audio.js 再动关卡  ",
        ),
    )
    assert rejected == {"confirmed": False, "feedback": "先拆 audio.js 再动关卡"}

    approved = InteractionService._answers(
        item,
        AnswerRequest(request_key="rk-ok", expected_revision=1, confirmed=True),
    )
    assert approved == {"confirmed": True}

    with pytest.raises(ServiceError) as exc_info:
        InteractionService._answers(
            item,
            AnswerRequest(
                request_key="rk-bad",
                expected_revision=1,
                confirmed=True,
                feedback="should fail",
            ),
        )
    assert exc_info.value.code == "invalid_input"


@pytest.mark.asyncio
async def test_interaction_set_mode_roundtrip_and_conflict(tmp_path: Path) -> None:
    store = await SQLiteStore.open(tmp_path / "agent.sqlite")
    try:
        async with store.engine.begin() as conn:
            await conn.execute(
                sessions.insert().values(
                    id="sess-1",
                    workspace_id="ws-1",
                    owner_id="user-1",
                    create_key="create-1",
                    request_hash="0" * 64,
                    title="Plan toggle test",
                    target_key="target-development",
                    target={"version": "test/1"},
                    context_policy={"version": "context/1"},
                    revision=1,
                    status="open",
                    dispatch_paused=False,
                    created_at=1.0,
                    closed_at=None,
                )
            )
        actor = PrincipalContext(
            principal_id="user-1",
            generation=1,
            memberships=(Membership(workspace_id="ws-1", role="member", approve=True),),
        )
        service = InteractionService(store)

        state0 = await service.state(actor, "ws-1", "sess-1")
        assert state0["mode"] == "execute"
        assert state0["revision"] == 0

        enter_body = ModeChangeRequest(request_key="mode-enter-1", mode="plan", expected_revision=0)
        state1 = await service.set_mode(actor, "ws-1", "sess-1", enter_body)
        assert state1["mode"] == "plan"
        assert state1["revision"] == 1

        # Idempotent replay returns same state
        replay = await service.set_mode(actor, "ws-1", "sess-1", enter_body)
        assert replay["mode"] == "plan"
        assert replay["revision"] == 1

        # Stale revision fails with 409 input_revision_conflict
        with pytest.raises(ServiceError) as conflict:
            await service.set_mode(
                actor,
                "ws-1",
                "sess-1",
                ModeChangeRequest(request_key="mode-stale", mode="execute", expected_revision=0),
            )
        assert conflict.value.code == "input_revision_conflict"

        # Clean exit back to execute
        state2 = await service.set_mode(
            actor,
            "ws-1",
            "sess-1",
            ModeChangeRequest(request_key="mode-exit-1", mode="execute", expected_revision=1),
        )
        assert state2["mode"] == "execute"
        assert state2["revision"] == 2
    finally:
        await store.close()
