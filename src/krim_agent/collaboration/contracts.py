"""Shared collaboration boundaries; role names and envelopes grant no authority.

HTTP/tool callers supply message content and requested recipients. The host
resolves sender, origin, grant and workspace facts separately. Services must
revalidate those facts against durable authority before acting. In particular,
constructing GrantContext or ParticipantRef is never authentication.

The C0 integration owner maintains this file and ports.py. Module implementations
must import these contracts rather than copy their own cross-module models.
"""

from __future__ import annotations

import re
from typing import Annotated, Literal

from pydantic import Field, JsonValue, field_validator, model_validator

from krim_agent.contracts import StrictModel, fingerprint
from krim_agent.model_gateway.contracts import GatewaySelection

CONTRACT_REVISION = "collaboration/1"
Key = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")]
OpaqueId = Annotated[str, Field(min_length=1, max_length=512)]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]

_HTTP_AVATAR_RE = re.compile(r"^https?://[^\s\x00-\x1f\x7f]{1,2040}$")
_DATA_IMAGE_AVATAR_RE = re.compile(
    r"^data:image/(?:png|jpeg|jpg|webp|gif);base64,[A-Za-z0-9+/=]{1,131000}$"
)
_PRESET_AVATAR_RE = re.compile(r"^preset:[a-z0-9_-]{1,32}$")


def validate_avatar_url(value: object) -> str | None:
    """Allow only safe external image URLs, raster data URIs, or built-in preset tokens."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("avatar_url must be a string")
    cleaned = value.strip()
    if not cleaned:
        return None
    if (
        _HTTP_AVATAR_RE.fullmatch(cleaned)
        or _DATA_IMAGE_AVATAR_RE.fullmatch(cleaned)
        or _PRESET_AVATAR_RE.fullmatch(cleaned)
    ):
        return cleaned
    raise ValueError("avatar_url must be an http(s) URL, raster base64 image, or preset token")

RequestedWorkMode = Literal["adaptive", "auto", "shared", "isolated"]
EffectiveWorkMode = Literal["shared", "isolated"]
DeliveryStatus = Literal[
    "queued", "held", "running", "waiting_input", "waiting_child", "waiting_resource",
    "completed", "failed", "cancelled",
]
DeliveryTerminal = Literal["completed", "failed", "cancelled"]
TERMINAL_DELIVERIES: frozenset[str] = frozenset({"completed", "failed", "cancelled"})


def _tuple(value: object) -> object:
    """Tool input has already been decoded before strict model validation."""
    return tuple(value) if isinstance(value, list) else value


class PrincipalRef(StrictModel):
    principal_id: Key
    generation: int = Field(ge=1)


class ParticipantRef(StrictModel):
    """A typed speaker, not a PrincipalContext or a subagent member handle."""

    kind: Literal["human", "agent", "external"]
    id: OpaqueId
    installation_id: Key | None = None

    @model_validator(mode="after")
    def identity_scope(self) -> ParticipantRef:
        if (self.kind == "external") != (self.installation_id is not None):
            raise ValueError("external identity requires exactly one installation scope")
        if not self.id.strip():
            raise ValueError("empty participant identity")
        return self


class AgentRef(StrictModel):
    agent_id: Key
    version: int = Field(ge=1)


class AgentVersion(StrictModel):
    agent: AgentRef
    name: str = Field(min_length=1, max_length=128)
    role_prompt: str = Field(min_length=1, max_length=262144)
    model_selection: GatewaySelection | None = None
    # None means the host profile ceiling, never unrestricted tools.
    tools: tuple[Key, ...] | None = None
    may_delegate: bool = False
    avatar_url: str | None = Field(default=None, exclude_if=lambda value: value is None)

    @field_validator("tools", mode="before")
    @classmethod
    def tuple_tools(cls, value: object) -> object:
        return _tuple(value)

    @field_validator("avatar_url", mode="before")
    @classmethod
    def check_avatar_url(cls, value: object) -> str | None:
        return validate_avatar_url(value)

    @model_validator(mode="after")
    def meaningful_role(self) -> AgentVersion:
        if not self.name.strip() or not self.role_prompt.strip():
            raise ValueError("agent name and role must contain text")
        if self.tools is not None and len(set(self.tools)) != len(self.tools):
            raise ValueError("duplicate tool ceiling")
        return self


class MessageOrigin(StrictModel):
    source: Literal["krim", "agent", "channel"]
    installation_id: Key | None = None
    external_event_id: OpaqueId | None = None
    external_message_id: OpaqueId | None = None
    source_run_id: Key | None = None

    @model_validator(mode="after")
    def source_scope(self) -> MessageOrigin:
        external = (self.installation_id, self.external_event_id, self.external_message_id)
        if self.source == "channel":
            if self.installation_id is None or self.external_event_id is None:
                raise ValueError("channel origin requires verified installation and event")
            if self.source_run_id is not None:
                raise ValueError("external event cannot claim a producing run")
        elif any(value is not None for value in external):
            raise ValueError("external origin fields require a channel source")
        if self.source == "agent" and self.source_run_id is None:
            raise ValueError("agent publication requires a producing run")
        if self.source == "krim" and self.source_run_id is not None:
            raise ValueError("human input cannot claim an agent producer")
        return self


class OutputAudience(StrictModel):
    """Durable reader scope; a topic/endpoint does not widen its conversation."""

    conversation_id: Key
    visibility_revision: int = Field(ge=1)
    endpoint_binding_ids: tuple[Key, ...] = ()

    @field_validator("endpoint_binding_ids", mode="before")
    @classmethod
    def tuple_endpoints(cls, value: object) -> object:
        return _tuple(value)

    @model_validator(mode="after")
    def unique_endpoints(self) -> OutputAudience:
        if len(set(self.endpoint_binding_ids)) != len(self.endpoint_binding_ids):
            raise ValueError("duplicate publication endpoint")
        return self


class GrantContext(StrictModel):
    """Host-resolved provenance referencing durable grants; not model arguments.

    The principal is the account authority checked by existing Krim services.
    requester preserves who actually asked. A channel service may resolve a
    configured shared grant, but must not substitute its installer implicitly.
    grant_id/revision and principal.generation are rechecked at use time.
    """

    grant_id: Key
    revision: int = Field(ge=1)
    workspace_id: Key
    owner_id: Key
    principal: PrincipalRef
    requester: ParticipantRef
    output_audience: OutputAudience
    project_id: Key | None = None
    tools: tuple[Key, ...] | None = None
    may_delegate: bool = False
    parent_run_id: Key | None = None

    @field_validator("tools", mode="before")
    @classmethod
    def tuple_tools(cls, value: object) -> object:
        return _tuple(value)

    @model_validator(mode="after")
    def unique_tools(self) -> GrantContext:
        if self.tools is not None and len(set(self.tools)) != len(self.tools):
            raise ValueError("duplicate grant tool ceiling")
        return self

    def context_key(self) -> str:
        """Partition by authority/readers, not execution lineage or set ordering."""
        values = self.model_dump(mode="json", exclude={"parent_run_id"})
        if values["tools"] is not None:
            values["tools"] = sorted(values["tools"])
        values["output_audience"]["endpoint_binding_ids"] = sorted(
            values["output_audience"]["endpoint_binding_ids"],
        )
        return fingerprint(values)


class TextBlock(StrictModel):
    kind: Literal["text"] = "text"
    text: str = Field(min_length=1, max_length=262144)


class MentionBlock(StrictModel):
    """Display only. AudienceRequest, not this block, requests execution."""

    kind: Literal["mention"] = "mention"
    target: ParticipantRef | Literal["all_agents"]


class QuoteBlock(StrictModel):
    kind: Literal["quote"] = "quote"
    message_id: Key
    # Quoted text is data and must never be reparsed as an audience.
    text: str | None = Field(default=None, max_length=262144)


class ArtifactRef(StrictModel):
    artifact_id: Key
    name: str = Field(min_length=1, max_length=256)
    media_type: str = Field(min_length=1, max_length=128)
    sha256: Digest | None = None
    size_bytes: int | None = Field(default=None, ge=0)


class ArtifactBlock(StrictModel):
    kind: Literal["artifact_ref"] = "artifact_ref"
    artifact: ArtifactRef


ContentBlock = Annotated[
    TextBlock | MentionBlock | QuoteBlock | ArtifactBlock,
    Field(discriminator="kind"),
]


class AudienceRequest(StrictModel):
    kind: Literal["none", "agents", "all_agents"] = "none"
    agent_ids: tuple[Key, ...] = ()

    @field_validator("agent_ids", mode="before")
    @classmethod
    def tuple_agents(cls, value: object) -> object:
        return _tuple(value)

    @model_validator(mode="after")
    def explicit_targets(self) -> AudienceRequest:
        if self.kind == "agents":
            if not self.agent_ids or len(set(self.agent_ids)) != len(self.agent_ids):
                raise ValueError("explicit audience requires unique agent IDs")
        elif self.agent_ids:
            raise ValueError("only explicit audience can supply agent IDs")
        return self


class MessageRequest(StrictModel):
    """User/model-facing content. Sender, origin and authority are host arguments."""

    request_key: Key
    conversation_id: Key
    topic_id: Key | None = None
    content: tuple[ContentBlock, ...] = Field(min_length=1, max_length=128)
    audience: AudienceRequest = Field(default_factory=AudienceRequest)
    reply_to: Key | None = None

    @field_validator("content", mode="before")
    @classmethod
    def tuple_content(cls, value: object) -> object:
        return _tuple(value)

    @model_validator(mode="after")
    def meaningful_content(self) -> MessageRequest:
        if all(isinstance(block, TextBlock) and not block.text.strip() for block in self.content):
            raise ValueError("message content cannot be blank")
        return self


class RejectedRecipient(StrictModel):
    agent_id: Key
    code: str = Field(min_length=1, max_length=64)


class AudienceSnapshot(StrictModel):
    kind: Literal["none", "direct", "agents", "all_agents"]
    membership_revision: int = Field(ge=1)
    agent_ids: tuple[Key, ...] = ()
    rejected: tuple[RejectedRecipient, ...] = ()

    @field_validator("agent_ids", "rejected", mode="before")
    @classmethod
    def tuple_values(cls, value: object) -> object:
        return _tuple(value)

    @model_validator(mode="after")
    def disjoint_targets(self) -> AudienceSnapshot:
        rejected_ids = [item.agent_id for item in self.rejected]
        if len(set(self.agent_ids)) != len(self.agent_ids):
            raise ValueError("duplicate accepted target")
        if len(set(rejected_ids)) != len(rejected_ids) or set(self.agent_ids) & set(rejected_ids):
            raise ValueError("recipient outcomes must be unique and disjoint")
        if self.kind == "none" and (self.agent_ids or self.rejected):
            raise ValueError("background message cannot schedule recipients")
        if self.kind == "direct" and len(self.agent_ids) + len(self.rejected) != 1:
            raise ValueError("direct conversation has exactly one response target")
        return self


class MessageRecord(StrictModel):
    id: Key
    workspace_id: Key
    conversation_id: Key
    topic_id: Key | None = None
    seq: int = Field(ge=1)
    revision: int = Field(default=1, ge=1)
    request_key: Key
    sender: ParticipantRef
    origin: MessageOrigin
    content: tuple[ContentBlock, ...] = Field(min_length=1, max_length=128)
    audience: AudienceSnapshot
    output_audience: OutputAudience
    created_at: float = Field(ge=0)
    reply_to: Key | None = None
    causation_id: Key | None = None
    correlation_id: Key | None = None

    @field_validator("content", mode="before")
    @classmethod
    def tuple_content(cls, value: object) -> object:
        return _tuple(value)

    @model_validator(mode="after")
    def publication_scope(self) -> MessageRecord:
        if self.conversation_id != self.output_audience.conversation_id:
            raise ValueError("publication audience belongs to another conversation")
        if self.sender.kind == "external":
            if self.origin.source != "channel" or (
                self.sender.installation_id != self.origin.installation_id
            ):
                raise ValueError("external sender and origin installation disagree")
        if (self.sender.kind == "agent") != (self.origin.source == "agent"):
            raise ValueError("agent sender requires exactly one producing run origin")
        if self.origin.source == "krim" and self.sender.kind != "human":
            raise ValueError("Krim user input must use a human sender")
        return self


class DeliveryIntent(StrictModel):
    id: Key
    message_id: Key
    conversation_id: Key
    topic_id: Key | None = None
    target: AgentRef
    grant: GrantContext
    status: DeliveryStatus = "queued"
    created_at: float = Field(ge=0)

    @model_validator(mode="after")
    def matching_readers(self) -> DeliveryIntent:
        if self.conversation_id != self.grant.output_audience.conversation_id:
            raise ValueError("delivery grant belongs to another conversation")
        return self


class AcceptedMessage(StrictModel):
    message: MessageRecord
    deliveries: tuple[DeliveryIntent, ...] = ()
    replayed: bool = False

    @field_validator("deliveries", mode="before")
    @classmethod
    def tuple_deliveries(cls, value: object) -> object:
        return _tuple(value)

    @model_validator(mode="after")
    def one_delivery_per_target(self) -> AcceptedMessage:
        targets = [item.target.agent_id for item in self.deliveries]
        if (len(set(targets)) != len(targets)
                or set(targets) != set(self.message.audience.agent_ids)):
            raise ValueError("delivery targets must match accepted audience exactly")
        if len({item.id for item in self.deliveries}) != len(self.deliveries):
            raise ValueError("duplicate delivery identity")
        for item in self.deliveries:
            if (item.message_id != self.message.id
                    or item.conversation_id != self.message.conversation_id
                    or item.topic_id != self.message.topic_id):
                raise ValueError("delivery references another message scope")
            if (item.grant.workspace_id != self.message.workspace_id
                    or item.grant.output_audience != self.message.output_audience):
                raise ValueError("delivery authority and publication readers disagree")
            if self.message.sender.kind == "agent" and (
                item.target.agent_id == self.message.sender.id
            ):
                raise ValueError("agent messages cannot implicitly wake their own producer")
        return self


class DeliveryClaim(StrictModel):
    delivery: DeliveryIntent
    worker_id: Key
    epoch: int = Field(ge=1)
    expires_at: float = Field(gt=0)


class TurnLaunch(StrictModel):
    delivery_id: Key
    agent_thread_id: Key
    context_segment_id: Key
    session_id: Key
    turn_id: Key
    run_id: Key | None = None


class WorkspaceRequest(StrictModel):
    request_key: Key
    project_id: Key
    agent_id: Key
    requested_mode: RequestedWorkMode = "auto"
    suggested_mode: EffectiveWorkMode = "shared"
    selection_source: Literal["user", "team", "agent", "default"] = "default"
    access: Literal["read", "write"] = "read"
    reason: str = Field(min_length=1, max_length=2048)
    stable_input: bool = False


class WorkspaceBinding(StrictModel):
    binding_id: Key
    project_id: Key
    project_workspace_id: Key
    mode: EffectiveWorkMode
    access: Literal["read", "write"]
    revision: int = Field(ge=1)
    baseline_fingerprint: Digest | None = None
    # Host-managed identifier, never a caller-selected absolute path.
    temporary_namespace: Key

    @model_validator(mode="after")
    def isolated_baseline(self) -> WorkspaceBinding:
        if self.mode == "isolated" and self.baseline_fingerprint is None:
            raise ValueError("isolated workspace must identify its baseline")
        return self


class WorkspaceDecision(StrictModel):
    request_key: Key
    requested_mode: RequestedWorkMode
    binding: WorkspaceBinding
    selection_source: Literal["user", "team", "agent", "default"]
    reason: str = Field(min_length=1, max_length=2048)


class ResourceKey(StrictModel):
    """Already host-canonicalized identity. Ancestor paths share one lock domain."""

    namespace: Literal["project", "repository", "terminal", "browser", "mcp", "external"]
    resource_id: OpaqueId
    path: str = Field(default="", max_length=1024)

    @model_validator(mode="after")
    def scoped_path(self) -> ResourceKey:
        if self.namespace != "project" and self.path:
            raise ValueError("hierarchical path only applies to a project workspace")
        if self.path and (
            "\\" in self.path or ":" in self.path or "\x00" in self.path
            or any(part in {"", ".", ".."} for part in self.path.split("/"))
        ):
            raise ValueError("resource path must be canonical and project-relative")
        return self


class ResourceLock(StrictModel):
    resource: ResourceKey
    mode: Literal["shared", "exclusive"]
    expected_fingerprint: Digest | None = None


class ResourceClaim(StrictModel):
    request_key: Key
    owner_run_id: Key
    producer_epoch: int = Field(ge=1)
    locks: tuple[ResourceLock, ...] = Field(min_length=1, max_length=128)

    @field_validator("locks", mode="before")
    @classmethod
    def tuple_locks(cls, value: object) -> object:
        return _tuple(value)

    @model_validator(mode="after")
    def unique_resources(self) -> ResourceClaim:
        keys = [(x.resource.namespace, x.resource.resource_id, x.resource.path) for x in self.locks]
        if len(set(keys)) != len(keys):
            raise ValueError("one lock request per canonical resource")
        return self


class ResourceLease(StrictModel):
    id: Key
    claim: ResourceClaim
    epoch: int = Field(ge=1)
    expires_at: float = Field(gt=0)
    job_id: Key | None = None


class ConversationEvent(StrictModel):
    id: Key
    conversation_id: Key
    seq: int = Field(ge=1)
    kind: str = Field(min_length=1, max_length=64)
    data: dict[str, JsonValue]
    created_at: float = Field(ge=0)
