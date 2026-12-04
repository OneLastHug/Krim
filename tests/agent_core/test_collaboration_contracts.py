"""Shared seam checks before independent collaboration modules start writing."""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from krim_agent.collaboration.channel_contracts import (
    ChannelCapabilities,
    SendReceipt,
    VerifiedChannelEvent,
)
from krim_agent.collaboration.contracts import (
    AcceptedMessage,
    AgentRef,
    AgentVersion,
    AudienceRequest,
    AudienceSnapshot,
    DeliveryIntent,
    GrantContext,
    MentionBlock,
    MessageOrigin,
    MessageRecord,
    MessageRequest,
    OutputAudience,
    ParticipantRef,
    PrincipalRef,
    QuoteBlock,
    ResourceClaim,
    ResourceKey,
    ResourceLock,
    TextBlock,
    WorkspaceBinding,
    WorkspaceRequest,
)
from krim_agent.model_gateway.contracts import GatewaySelection


def grant(**changes: object) -> GrantContext:
    fields = {
        "grant_id": "grant-one",
        "revision": 1,
        "workspace_id": "local",
        "owner_id": "local",
        "principal": PrincipalRef(principal_id="local", generation=1),
        "requester": ParticipantRef(kind="human", id="local"),
        "output_audience": OutputAudience(conversation_id="room-one", visibility_revision=1),
    }
    fields.update(changes)
    return GrantContext.model_validate(fields)


def record(targets: tuple[str, ...] = ()) -> MessageRecord:
    return MessageRecord(
        id="message-one", workspace_id="local", conversation_id="room-one", seq=1,
        request_key="message-request", sender=ParticipantRef(kind="human", id="local"),
        origin=MessageOrigin(source="krim"), content=(TextBlock(text="Please inspect."),),
        audience=AudienceSnapshot(
            kind="agents" if targets else "none", membership_revision=1, agent_ids=targets,
        ),
        output_audience=grant().output_audience, created_at=1.0,
    )


def delivery(agent_id: str, *, message_id: str = "message-one") -> DeliveryIntent:
    return DeliveryIntent(
        id="delivery-" + agent_id, message_id=message_id, conversation_id="room-one",
        target=AgentRef(agent_id=agent_id, version=1), grant=grant(), created_at=1.0,
    )


def test_user_message_cannot_self_assign_sender_origin_or_grant() -> None:
    body = {
        "request_key": "one", "conversation_id": "room-one",
        "content": [{"kind": "text", "text": "hello"}],
    }
    for field, value in (
        ("sender", {"kind": "human", "id": "admin"}),
        ("origin", {"source": "krim"}),
        ("grant", grant().model_dump(mode="json")),
        ("owner_id", "admin"),
    ):
        with pytest.raises(ValidationError):
            MessageRequest.model_validate({**body, field: value})


def test_mentions_and_quotes_do_not_implicitly_request_execution() -> None:
    request = MessageRequest(
        request_key="one", conversation_id="room-one",
        content=(
            TextBlock(text="@all_agents in this example is text"),
            QuoteBlock(message_id="previous", text="@reviewer do the work"),
            MentionBlock(target="all_agents"),
        ),
    )
    assert request.audience.kind == "none"
    assert request.audience.agent_ids == ()


def test_decoded_json_and_wire_json_have_the_same_typed_content() -> None:
    body = {
        "request_key": "one", "conversation_id": "room-one",
        "content": [
            {"kind": "text", "text": "Review this"},
            {"kind": "mention", "target": {"kind": "agent", "id": "reviewer"}},
        ],
        "audience": {"kind": "agents", "agent_ids": ["reviewer"]},
    }
    decoded = MessageRequest.model_validate(body)
    assert decoded == MessageRequest.model_validate_json(json.dumps(body))
    assert isinstance(decoded.content[0], TextBlock)
    assert isinstance(decoded.content[1], MentionBlock)
    assert decoded.audience.agent_ids == ("reviewer",)


@pytest.mark.parametrize("body", [
    {"kind": "agents", "agent_ids": []},
    {"kind": "agents", "agent_ids": ["same", "same"]},
    {"kind": "all_agents", "agent_ids": ["one"]},
    {"kind": "none", "agent_ids": ["one"]},
])
def test_audience_must_be_an_unambiguous_selection(body: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        AudienceRequest.model_validate(body)


@pytest.mark.parametrize("changes", [
    {"agent_ids": ("one", "one")},
    {"agent_ids": ("one",), "rejected": [{"agent_id": "one", "code": "denied"}]},
    {"agent_ids": (), "rejected": [
        {"agent_id": "one", "code": "denied"}, {"agent_id": "one", "code": "closed"},
    ]},
])
def test_snapshot_recipient_outcomes_cannot_overlap(changes: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        AudienceSnapshot.model_validate({"kind": "agents", "membership_revision": 1, **changes})


def test_all_agents_snapshot_can_report_partial_rejection() -> None:
    snapshot = AudienceSnapshot.model_validate({
        "kind": "all_agents", "membership_revision": 7, "agent_ids": ["one"],
        "rejected": [{"agent_id": "two", "code": "permission_denied"}],
    })
    assert snapshot.membership_revision == 7
    assert snapshot.agent_ids == ("one",)
    assert snapshot.rejected[0].agent_id == "two"


@pytest.mark.parametrize("agent_ids", [(), ("one", "two")])
def test_direct_conversation_has_one_response_target(agent_ids: tuple[str, ...]) -> None:
    with pytest.raises(ValidationError):
        AudienceSnapshot(kind="direct", membership_revision=1, agent_ids=agent_ids)


def test_background_record_has_no_deliveries_and_roundtrips() -> None:
    accepted = AcceptedMessage(message=record())
    assert accepted.deliveries == ()
    assert AcceptedMessage.model_validate_json(accepted.model_dump_json()) == accepted


def test_each_accepted_target_has_exactly_one_matching_delivery() -> None:
    message = record(("one", "two"))
    accepted = AcceptedMessage(message=message, deliveries=(delivery("one"), delivery("two")))
    assert len(accepted.deliveries) == 2
    for invalid in (
        (), (delivery("one"),), (delivery("one"), delivery("one")),
        (delivery("one"), delivery("other")),
        (delivery("one", message_id="another"), delivery("two")),
    ):
        with pytest.raises(ValidationError):
            AcceptedMessage(message=message, deliveries=invalid)


def test_delivery_cannot_reference_a_grant_for_another_group() -> None:
    data = delivery("one").model_dump(mode="json")
    data["conversation_id"] = "other-room"
    with pytest.raises(ValidationError):
        DeliveryIntent.model_validate(data)


def test_external_identity_requires_an_installation_namespace() -> None:
    one = ParticipantRef(kind="external", id="same-platform-user", installation_id="first")
    two = ParticipantRef(kind="external", id="same-platform-user", installation_id="second")
    assert one != two
    with pytest.raises(ValidationError):
        ParticipantRef(kind="external", id="same-platform-user")
    with pytest.raises(ValidationError):
        ParticipantRef(kind="agent", id="one", installation_id="first")


@pytest.mark.parametrize("body", [
    {"source": "channel"},
    {"source": "channel", "installation_id": "one", "external_event_id": "event",
     "source_run_id": "run"},
    {"source": "agent"},
    {"source": "krim", "source_run_id": "run"},
    {"source": "krim", "installation_id": "one"},
])
def test_origin_cannot_mix_external_and_run_authority(body: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        MessageOrigin.model_validate(body)


def test_external_speaker_and_verified_origin_must_agree() -> None:
    data = record().model_dump(mode="json")
    data["sender"] = {"kind": "external", "id": "person", "installation_id": "first"}
    data["origin"] = {"source": "channel", "installation_id": "second",
                      "external_event_id": "event"}
    with pytest.raises(ValidationError):
        MessageRecord.model_validate(data)


def test_context_partition_changes_with_authority_and_readers() -> None:
    original = grant()
    changed = (
        grant(revision=2),
        grant(principal=PrincipalRef(principal_id="local", generation=2)),
        grant(requester=ParticipantRef(kind="human", id="another")),
        grant(tools=()),
        grant(output_audience=OutputAudience(conversation_id="room-one", visibility_revision=2)),
        grant(output_audience=OutputAudience(
            conversation_id="room-one", visibility_revision=1, endpoint_binding_ids=("external",),
        )),
    )
    assert all(item.context_key() != original.context_key() for item in changed)
    assert GrantContext.model_validate_json(original.model_dump_json()).context_key() == (
        original.context_key()
    )


def test_context_partition_ignores_lineage_and_semantic_set_order() -> None:
    first = grant(
        tools=("read_file", "search"), parent_run_id="first-run",
        output_audience=OutputAudience(
            conversation_id="room-one", visibility_revision=1,
            endpoint_binding_ids=("first", "second"),
        ),
    )
    second = grant(
        tools=("search", "read_file"), parent_run_id="next-run",
        output_audience=OutputAudience(
            conversation_id="room-one", visibility_revision=1,
            endpoint_binding_ids=("second", "first"),
        ),
    )
    assert first.context_key() == second.context_key()


def test_publication_rejects_agent_speaker_without_producer_and_empty_content() -> None:
    original = record().model_dump(mode="json")
    for changes in (
        {"sender": {"kind": "agent", "id": "one"}},
        {"content": []},
        {"output_audience": {"conversation_id": "other", "visibility_revision": 1}},
    ):
        with pytest.raises(ValidationError):
            MessageRecord.model_validate({**original, **changes})


def test_accepted_delivery_cannot_change_readers_or_wake_its_own_agent() -> None:
    original = AcceptedMessage(
        message=record(("one",)), deliveries=(delivery("one"),),
    ).model_dump(mode="json")
    different_readers = json.loads(json.dumps(original))
    different_readers["deliveries"][0]["grant"]["output_audience"]["visibility_revision"] = 2
    with pytest.raises(ValidationError):
        AcceptedMessage.model_validate(different_readers)
    self_wake = json.loads(json.dumps(original))
    self_wake["message"]["sender"] = {"kind": "agent", "id": "one"}
    self_wake["message"]["origin"] = {"source": "agent", "source_run_id": "producer"}
    with pytest.raises(ValidationError):
        AcceptedMessage.model_validate(self_wake)


def test_model_choice_reuses_existing_gateway_selection_and_has_no_credentials() -> None:
    agent = AgentVersion(
        agent=AgentRef(agent_id="reviewer", version=1), name="Reviewer", role_prompt="Review.",
        model_selection=GatewaySelection(gateway_id="configured", model_id="selected"),
    )
    assert isinstance(agent.model_selection, GatewaySelection)
    data = agent.model_dump(mode="json")
    data["model_selection"]["api_key"] = "untrusted"
    with pytest.raises(ValidationError):
        AgentVersion.model_validate(data)


def test_workspace_auto_does_not_choose_paths_or_grant_write_access() -> None:
    request = WorkspaceRequest(
        request_key="one", project_id="project", agent_id="reviewer", reason="Inspect files.",
    )
    assert request.requested_mode == "auto"
    assert request.suggested_mode == "shared"
    assert request.access == "read"
    with pytest.raises(ValidationError):
        WorkspaceRequest.model_validate({**request.model_dump(), "cwd": "C:/private"})
    with pytest.raises(ValidationError):
        WorkspaceBinding(
            binding_id="one", project_id="project", project_workspace_id="copy",
            mode="isolated", access="read", revision=1, temporary_namespace="worker-one",
        )


@pytest.mark.parametrize("path", ["../escape", "/absolute", "x/../y", "x//y", "x/", "C:/x",
                                 "x\\y", "x\x00y"])
def test_resource_paths_require_host_canonicalization(path: str) -> None:
    with pytest.raises(ValidationError):
        ResourceKey(namespace="project", resource_id="workspace", path=path)


def test_channel_capabilities_default_to_unknown_not_global_platform_promises() -> None:
    capabilities = ChannelCapabilities(installation_id="first", revision=1)
    assert capabilities.state("receive_unmentioned") == "unknown"
    assert capabilities.state("send") == "unknown"


def test_verified_message_requires_matching_installation_and_no_echo_wakeup() -> None:
    body = {
        "installation_id": "first", "event_id": "event-one", "kind": "message",
        "endpoint": {"installation_id": "first", "room_id": "same-room", "kind": "group"},
        "author_id": "same-user", "author_kind": "human", "external_message_id": "native-one",
        "content": [{"kind": "text", "text": "@reviewer"}],
    }
    event = VerifiedChannelEvent.model_validate(body)
    assert event.audience.kind == "none"
    assert event.sender().installation_id == "first"
    with pytest.raises(ValidationError):
        VerifiedChannelEvent.model_validate({**body, "installation_id": "second"})
    with pytest.raises(ValidationError):
        VerifiedChannelEvent.model_validate({
            **body, "author_kind": "self", "audience": {"kind": "all_agents"},
        })
    with pytest.raises(ValidationError):
        VerifiedChannelEvent.model_validate({
            **body, "kind": "edit", "audience": {"kind": "agents", "agent_ids": ["reviewer"]},
        })


@pytest.mark.parametrize("body", [
    {"state": "sent"},
    {"state": "unknown", "external_message_ids": ["unconfirmed"]},
    {"state": "failed", "retry_after": 5.0},
    {"state": "sent", "external_message_ids": ["same", "same"]},
])
def test_channel_receipt_cannot_invent_a_confirmed_send(body: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        SendReceipt.model_validate({"attempt_id": "attempt", "installation_id": "first", **body})


def test_platform_retry_and_unknown_are_distinct_from_success() -> None:
    retry = SendReceipt(
        attempt_id="attempt", installation_id="first", state="retry_wait", retry_after=1.0,
    )
    unknown = SendReceipt(attempt_id="attempt", installation_id="first", state="unknown")
    assert retry.external_message_ids == unknown.external_message_ids == ()
    assert retry.retry_after == 1.0
    assert unknown.retry_after is None


def test_resource_claim_cannot_duplicate_canonical_keys_with_different_modes() -> None:
    key = ResourceKey(namespace="project", resource_id="workspace", path="src/app.py")
    with pytest.raises(ValidationError):
        ResourceClaim(
            request_key="one", owner_run_id="run", producer_epoch=1,
            locks=(ResourceLock(resource=key, mode="shared"),
                   ResourceLock(resource=key, mode="exclusive")),
        )
    with pytest.raises(ValidationError):
        ResourceKey(namespace="terminal", resource_id="terminal", path="src")
