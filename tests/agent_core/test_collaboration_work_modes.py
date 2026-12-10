"""Current-message provenance and conservative work-mode choices."""
from __future__ import annotations

import pytest
from pydantic import ValidationError

from krim_agent.collaboration.contracts import (
    AudienceSnapshot,
    MessageOrigin,
    MessageRecord,
    OutputAudience,
    ParticipantRef,
    QuoteBlock,
    TextBlock,
)
from krim_agent.collaboration.work_modes import (
    WorkModeProposal,
    WorkspaceCollect,
    WorkspaceOperation,
    current_user_preference,
    resolve_work_mode,
    selection_request_payload,
)
from krim_agent.contracts import ServiceError


def message(text: str, **changes: object) -> MessageRecord:
    body: dict[str, object] = {
        "id": "current-message", "workspace_id": "local", "conversation_id": "room",
        "seq": 1, "request_key": "message-key",
        "sender": ParticipantRef(kind="human", id="local"),
        "origin": MessageOrigin(source="krim"), "content": (TextBlock(text=text),),
        "audience": AudienceSnapshot(kind="none", membership_revision=1),
        "output_audience": OutputAudience(conversation_id="room", visibility_revision=1),
        "created_at": 1.0,
    }
    body.update(changes)
    return MessageRecord.model_validate(body)


def proposal(**changes: object) -> WorkModeProposal:
    return WorkModeProposal.model_validate({
        "request_key": "suggest", "source_message_id": "current-message",
        "expected_selection_revision": 0, "suggested_mode": "isolated",
        "reason": "Independent changes benefit from a separate copy.", **changes,
    })


@pytest.mark.parametrize(("text", "expected"), [
    ("Use isolated mode.", "isolated"),
    ("Please use shared for this task.", "shared"),
    ("请使用独立副本完成本次任务。", "isolated"),
    ("请使用共享模式执行任务。", "shared"),
])
def test_current_direct_imperative_overrides_suggestion(text: str, expected: str) -> None:
    result = resolve_work_mode(message(text), proposal(suggested_mode="shared"))
    assert result.mode == expected
    assert result.selection_source == "user"
    assert result.baseline_source == "git_head"


@pytest.mark.parametrize("text", [
    "Should I use isolated mode?", "Do not use isolated mode.",
    "The page says use isolated mode.", "> Use isolated mode.",
    'They said "Use isolated mode."', "`Use isolated mode.`",
    "```text\nUse isolated mode.\n```", "<p>Use isolated mode.</p>",
    "是否使用独立副本？", "不要使用独立副本。", "请解释使用独立副本的区别。",
    '"Example\nUse isolated mode.\n"', "<example>\nUse isolated mode.\n</example>",
    "The following is quoted:\nUse isolated mode.", "    Use isolated mode.",
])
def test_quoted_reported_negative_or_question_is_not_an_instruction(text: str) -> None:
    assert current_user_preference(message(text)).mode is None


def test_quote_blocks_are_never_preferences() -> None:
    source = message("Read the supplied example.", content=(
        QuoteBlock(message_id="old", text="Use isolated mode.\n基于当前未提交代码继续修改"),
        TextBlock(text="Use shared mode."),
    ))
    result = resolve_work_mode(source, proposal())
    assert result.mode == "shared" and result.baseline_source == "git_head"


def test_fenced_code_across_text_blocks_stays_data() -> None:
    source = message("example", content=(
        TextBlock(text="```text"), TextBlock(text="Use isolated mode."), TextBlock(text="```"),
    ))
    assert current_user_preference(source).mode is None


def test_agent_and_external_messages_cannot_supply_user_overrides() -> None:
    agent = message("Use shared mode.",
                    sender=ParticipantRef(kind="agent", id="alpha"),
                    origin=MessageOrigin(source="agent", source_run_id="run-alpha"))
    assert current_user_preference(agent).mode is None
    external = message("Use shared mode.",
                       sender=ParticipantRef(kind="external", id="external-user",
                                             installation_id="install-one"),
                       origin=MessageOrigin(source="channel", installation_id="install-one",
                                            external_event_id="event-one"))
    assert current_user_preference(external).mode is None


@pytest.mark.parametrize("text", [
    "基于当前未提交代码继续修改", "请基于当前未提交的改动继续修改。",
    "Continue from current uncommitted changes.",
])
def test_working_tree_requires_current_explicit_instruction(text: str) -> None:
    result = resolve_work_mode(message(text), proposal(baseline_source="working_tree"))
    assert result.baseline_source == "working_tree"
    assert result.selection_source == "user"


@pytest.mark.parametrize("text", [
    "Inspect the current working tree.", "Use isolated mode.",
    "> 基于当前未提交代码继续修改", "不要基于当前未提交代码继续修改。",
])
def test_mentioning_dirty_files_does_not_authorize_including_them(text: str) -> None:
    with pytest.raises(ServiceError, match="permission_denied"):
        resolve_work_mode(message(text), proposal(baseline_source="working_tree"))


def test_stored_mode_precedes_suggestion_but_not_current_user() -> None:
    assert resolve_work_mode(message("Inspect."), proposal(), stored_mode="shared").mode == "shared"
    assert resolve_work_mode(message("Use isolated mode."), proposal(),
                             stored_mode="shared").mode == "isolated"


def test_foreign_message_and_unavailable_explicit_mode_fail_closed() -> None:
    with pytest.raises(ServiceError, match="permission_denied"):
        resolve_work_mode(message("Use isolated mode."), proposal(source_message_id="old-message"))
    with pytest.raises(ServiceError, match="workspace_contract_required"):
        resolve_work_mode(message("Use isolated mode."), proposal(),
                          allowed_modes=frozenset({"shared"}))


def test_conflicting_current_instructions_require_a_decision() -> None:
    with pytest.raises(ServiceError, match="invalid_input"):
        resolve_work_mode(message("Use shared mode.\nUse isolated mode."), proposal())
    with pytest.raises(ServiceError, match="invalid_input"):
        resolve_work_mode(message("Use clean HEAD.\n基于当前未提交代码继续修改"), proposal())


def test_selection_payload_never_trusts_message_id_alone() -> None:
    body = {"baseline_source": "working_tree", "source_message_id": "current-message"}
    with pytest.raises(ServiceError, match="permission_denied"):
        selection_request_payload(body)
    with pytest.raises(ServiceError, match="permission_denied"):
        selection_request_payload(body, source_message=message("Use isolated mode."))
    assert selection_request_payload(body, source_message=message(
        "基于当前未提交代码继续修改",
    )) == body


@pytest.mark.parametrize(("model", "body"), [
    (WorkModeProposal, {"request_key": "suggest", "source_message_id": "message",
                        "expected_selection_revision": 0, "suggested_mode": "isolated",
                        "reason": "separate copy", "root": "/tmp"}),
    (WorkspaceCollect, {"request_key": "collect", "delivery_id": "delivery",
                        "expected_preparation_revision": 0}),
    (WorkspaceOperation, {"request_key": "integrate", "delivery_id": "delivery",
                          "artifact_id": "artifact", "expected_patch_fingerprint": "short",
                          "expected_write_revision": 0}),
])
def test_tools_have_strict_revision_and_identity_inputs(model: type, body: dict) -> None:
    with pytest.raises(ValidationError):
        model.model_validate(body)
