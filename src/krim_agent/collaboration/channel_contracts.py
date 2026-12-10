"""Provider-neutral event and receipt shapes; actual transport stays in adapters.

A VerifiedChannelEvent is constructed only after adapter authentication. Its
existence is not proof of authentication: S4 loads the matching installation and
endpoint, ignores self/unknown bot wakeups, and resolves identity/grants through
host services before admitting a message.
"""

from __future__ import annotations

from typing import Literal

from pydantic import Field, field_validator, model_validator

from krim_agent.collaboration.contracts import (
    AudienceRequest,
    ContentBlock,
    Key,
    OpaqueId,
    ParticipantRef,
    validate_avatar_url,
)
from krim_agent.contracts import StrictModel

CapabilityState = Literal["supported", "unsupported", "permission_required", "unknown"]
ChannelFeature = Literal[
    "group", "direct", "topics", "receive_unmentioned", "receive_bot_mentions",
    "receive_other_bots", "history", "edits", "deletions", "attachments",
    "send", "edit_sent", "delete_sent", "proactive_send", "query_send",
    "idempotent_send", "create_group", "invite",
]


class InstallationRef(StrictModel):
    id: Key
    provider: Key
    tenant_id: OpaqueId
    account_id: OpaqueId
    revision: int = Field(ge=1)


class ChannelCapabilities(StrictModel):
    """Declared and granted installation state, not a global platform promise."""

    installation_id: Key
    revision: int = Field(ge=1)
    features: dict[ChannelFeature, CapabilityState] = Field(default_factory=dict)

    def state(self, feature: ChannelFeature) -> CapabilityState:
        return self.features.get(feature, "unknown")


class ChannelEndpoint(StrictModel):
    installation_id: Key
    room_id: OpaqueId
    thread_id: OpaqueId | None = None
    kind: Literal["group", "direct"]


class VerifiedChannelEvent(StrictModel):
    installation_id: Key
    event_id: OpaqueId
    kind: Literal["message", "edit", "delete", "receipt", "membership"]
    endpoint: ChannelEndpoint
    author_id: OpaqueId | None = None
    author_kind: Literal["human", "bot", "self", "unknown"] = "unknown"
    author_display_name: str | None = Field(
        default=None, max_length=128, exclude_if=lambda value: value is None,
    )
    author_avatar_url: str | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    external_message_id: OpaqueId | None = None
    content: tuple[ContentBlock, ...] = ()
    # Parsed only from authenticated native mentions / explicit top-level commands.
    audience: AudienceRequest = Field(default_factory=AudienceRequest)
    source_timestamp: float | None = Field(default=None, ge=0)
    reply_to_external_id: OpaqueId | None = None
    # Some platforms only allow a bounded number of replies before this expiry.
    reply_expires_at: float | None = Field(default=None, gt=0)

    @field_validator("content", mode="before")
    @classmethod
    def tuple_content(cls, value: object) -> object:
        return tuple(value) if isinstance(value, list) else value

    @field_validator("author_display_name", mode="before")
    @classmethod
    def clean_author_display_name(cls, value: object) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("author_display_name must be a string")
        cleaned = value.strip()
        if not cleaned:
            return None
        if len(cleaned) > 128 or any(not ch.isprintable() for ch in cleaned):
            raise ValueError("invalid author_display_name")
        return cleaned

    @field_validator("author_avatar_url", mode="before")
    @classmethod
    def check_author_avatar_url(cls, value: object) -> str | None:
        return validate_avatar_url(value)

    @model_validator(mode="after")
    def event_scope(self) -> VerifiedChannelEvent:
        if self.installation_id != self.endpoint.installation_id:
            raise ValueError("event endpoint belongs to another installation")
        if self.kind == "message" and (
            self.author_id is None or self.external_message_id is None or not self.content
        ):
            raise ValueError("message requires an author, external identity and content")
        if self.kind != "message" and self.audience.kind != "none":
            raise ValueError("edits and control events cannot request a new response")
        if self.author_kind == "self" and self.audience.kind != "none":
            raise ValueError("self echo cannot request an agent response")
        return self

    def sender(self) -> ParticipantRef:
        if self.author_id is None:
            raise ValueError("event has no speaker")
        return ParticipantRef(
            kind="external", id=self.author_id, installation_id=self.installation_id,
        )


class OutboundAttempt(StrictModel):
    """Exactly one platform part, with a stable key across retry attempts."""

    id: Key
    outbox_id: Key
    installation: InstallationRef
    endpoint: ChannelEndpoint
    message_id: Key
    message_revision: int = Field(ge=1)
    part_index: int = Field(ge=0)
    attempt_number: int = Field(ge=1)
    idempotency_key: Key
    text: str = Field(min_length=1, max_length=262144)
    reply_to_external_id: OpaqueId | None = None
    reply_expires_at: float | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def endpoint_scope(self) -> OutboundAttempt:
        if self.installation.id != self.endpoint.installation_id:
            raise ValueError("send target belongs to another installation")
        return self


class SendReceipt(StrictModel):
    attempt_id: Key
    installation_id: Key
    state: Literal["sent", "retry_wait", "unknown", "failed"]
    external_message_ids: tuple[OpaqueId, ...] = ()
    retry_after: float | None = Field(default=None, ge=0)
    code: str | None = Field(default=None, min_length=1, max_length=64)

    @field_validator("external_message_ids", mode="before")
    @classmethod
    def tuple_ids(cls, value: object) -> object:
        return tuple(value) if isinstance(value, list) else value

    @model_validator(mode="after")
    def receipt_outcome(self) -> SendReceipt:
        if self.state == "sent" and not self.external_message_ids:
            raise ValueError("confirmed send requires a platform message reference")
        if self.state != "sent" and self.external_message_ids:
            raise ValueError("unconfirmed send cannot claim confirmed message references")
        if self.state != "retry_wait" and self.retry_after is not None:
            raise ValueError("retry delay only applies to an explicit retry response")
        if len(set(self.external_message_ids)) != len(self.external_message_ids):
            raise ValueError("duplicate external message references")
        return self
