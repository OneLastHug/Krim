"""Channel-local management records and host integration ports.

The cross-module message/event/receipt types live in collaboration/*. A request
body cannot provide a GrantContext: the injected host resolver establishes it
from the durable endpoint and verified external identity.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Literal, Protocol, TypeVar

from pydantic import Field, field_validator, model_validator
from sqlalchemy.ext.asyncio import AsyncConnection

from krim_agent.collaboration.channel_contracts import (
    ChannelCapabilities,
    ChannelEndpoint,
    InstallationRef,
    OutboundAttempt,
    VerifiedChannelEvent,
)
from krim_agent.collaboration.contracts import (
    GrantContext,
    Key,
    MessageRecord,
    OpaqueId,
    ParticipantRef,
)
from krim_agent.contracts import StrictModel
from krim_agent.security import PrincipalContext

T = TypeVar("T")


class ChannelStore(Protocol):
    async def work_read(self, operation: Callable[[AsyncConnection], Awaitable[T]]) -> T: ...

    async def work_write(
        self,
        operation: Callable[[AsyncConnection], Awaitable[T]],
        confirm: Callable[[], Awaitable[T | None]],
    ) -> T: ...


class InstallationCreate(StrictModel):
    request_key: Key
    id: Key
    workspace_id: Key
    provider: Key
    tenant_id: OpaqueId
    account_id: OpaqueId
    credential_ref: Key | None = None
    credential_revision: int | None = Field(default=None, ge=1)
    capabilities: ChannelCapabilities

    @model_validator(mode="after")
    def bound_configuration(self) -> InstallationCreate:
        if self.capabilities.installation_id != self.id or self.capabilities.revision != 1:
            raise ValueError("capabilities must describe this new installation")
        if (self.credential_ref is None) != (self.credential_revision is None):
            raise ValueError("credential reference and revision are required together")
        return self


class InstallationRecord(StrictModel):
    installation: InstallationRef
    workspace_id: Key
    owner_id: Key
    active: bool
    credential_ref: Key | None = None
    credential_revision: int | None = None
    capabilities: ChannelCapabilities


class EndpointCreate(StrictModel):
    request_key: Key
    id: Key
    endpoint: ChannelEndpoint
    conversation_id: Key
    topic_id: Key | None = None
    # The resulting visibility revision, not the pre-bind CAS baseline.
    # Host management normally rotates from this value minus one atomically.
    visibility_revision: int = Field(ge=1)
    inbound: bool = True
    outbound: bool = True
    # Consent to publish this conversation to the platform endpoint. This is
    # not authority: the host must separately require conversation management.
    confirm_external_publication: bool = False


class EndpointBinding(StrictModel):
    id: Key
    endpoint: ChannelEndpoint
    conversation_id: Key
    topic_id: Key | None = None
    revision: int = Field(ge=1)
    visibility_revision: int = Field(ge=1)
    inbound: bool
    outbound: bool
    active: bool


class IdentityChallenge(StrictModel):
    id: Key
    token: str = Field(repr=False)
    expires_at: float


class ExternalIdentity(StrictModel):
    sender: ParticipantRef
    principal_id: Key
    revision: int = Field(ge=1)
    active: bool


class InboxReceipt(StrictModel):
    id: Key
    status: Literal["pending", "processing", "accepted", "ignored", "failed"]
    replayed: bool = False
    code: str | None = None
    message_id: Key | None = None


class InboxClaim(StrictModel):
    id: Key
    worker_id: Key
    epoch: int = Field(ge=1)
    expires_at: float
    installation_revision: int
    event: VerifiedChannelEvent


class OutboxClaim(StrictModel):
    attempt: OutboundAttempt
    worker_id: Key
    epoch: int = Field(ge=1)
    expires_at: float


class OutboxView(StrictModel):
    id: Key
    message_id: Key
    binding_id: Key
    part_index: int
    state: Literal["pending", "sending", "retry_wait", "sent", "unknown", "failed", "cancelled"]
    attempt_number: int
    code: str | None = None
    next_attempt_at: float
    external_message_ids: tuple[OpaqueId, ...] = ()

    @field_validator("external_message_ids", mode="before")
    @classmethod
    def tuple_ids(cls, value: object) -> object:
        return tuple(value) if isinstance(value, list) else value


class ChannelHost(Protocol):
    """C0 joins current Krim identity/project/conversation authority.

    All callbacks run with the existing store transaction's connection and must
    not call store.work_read/work_write, begin a nested transaction, or do I/O.
    No default implementation silently treats the installer as the requester.
    """

    async def principal(
        self,
        actor: PrincipalContext,
        *,
        connection: AsyncConnection,
    ) -> None:
        """Revalidate actor generation/current account state, including admins."""
        ...

    async def manage_endpoint(
        self,
        actor: PrincipalContext,
        installation: InstallationRecord,
        binding: EndpointCreate,
        *,
        connection: AsyncConnection,
        replay: bool = False,
    ) -> None:
        """Require conversation management, not just installation ownership.

        A new binding changes the conversation's external reader boundary. On
        replay=False, validate current reader policy and explicit publication
        consent, then rotate visibility via S1's in-transaction repository hook
        on this exact connection; require the resulting revision to equal the
        binding's target visibility_revision. All steps roll back if the binding
        or mutation receipt cannot be written.

        On replay=True, recheck current conversation management/consent but do
        not mutate or rotate visibility again. The channel service separately
        verifies the original binding is still active and unchanged.
        """
        ...

    async def unmanage_endpoint(
        self,
        actor: PrincipalContext,
        installation: InstallationRecord,
        binding: EndpointBinding,
        *,
        connection: AsyncConnection,
    ) -> None:
        """Revoke the endpoint's reader boundary in the unbind transaction.

        Require current conversation-management authority, then use the same
        connection to rotate the CURRENT conversation visibility, revoke or
        refresh affected grants and invalidate dependent context. The binding's
        stored visibility_revision may be older than that current revision; it
        is not an authorized CAS baseline. Do not commit, begin a transaction,
        or call Store methods here. S4 marks the binding inactive afterwards;
        either both changes commit or both roll back.
        """
        ...

    async def inbound_grant(
        self,
        installation: InstallationRecord,
        binding: EndpointBinding,
        event: VerifiedChannelEvent,
        identity: ExternalIdentity | None,
        *,
        connection: AsyncConnection,
    ) -> GrantContext:
        """Resolve real requester and a current explicitly shared/individual grant."""
        ...

    async def publish(
        self,
        installation: InstallationRecord,
        binding: EndpointBinding,
        message: MessageRecord,
        *,
        connection: AsyncConnection,
    ) -> None:
        """Recheck sender, visibility, current member/grant and endpoint audience."""
        ...

    async def identity_generation(
        self,
        principal_id: str,
        *,
        connection: AsyncConnection,
    ) -> int:
        """Current active account generation; missing/revoked principals fail closed."""
        ...
