"""Host-owned seams for the first collaboration implementation batch.

All database mutations use the existing SQLiteStore work_write/work_read ports.
In-transaction hooks receive its AsyncConnection and must neither begin/commit
another transaction nor perform network/model I/O. Replaying the same identity
with different content is key_conflict, not a second accepted operation.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager
from typing import Literal, Protocol

from sqlalchemy.ext.asyncio import AsyncConnection

from krim_agent.collaboration.channel_contracts import (
    ChannelCapabilities,
    InstallationRef,
    OutboundAttempt,
    SendReceipt,
)
from krim_agent.collaboration.contracts import (
    AcceptedMessage,
    AgentRef,
    ConversationEvent,
    DeliveryClaim,
    DeliveryTerminal,
    GrantContext,
    MessageOrigin,
    MessageRecord,
    MessageRequest,
    OutputAudience,
    ParticipantRef,
    ResourceClaim,
    ResourceLease,
    TurnLaunch,
    WorkspaceBinding,
    WorkspaceDecision,
    WorkspaceRequest,
)


class MessagePublication(Protocol):
    """S4 persists outbound intents in S1's message acceptance transaction.

    It only queues bindings listed in output_audience after matching the
    durable endpoint/installation scope. No actual send occurs in this hook.
    The message/endpoint/version/part identity prevents duplicate intents.
    """

    async def enqueue_in_transaction(
        self, connection: AsyncConnection, message: MessageRecord,
    ) -> None: ...


class MessageAcceptor(Protocol):
    """S1's single trusted admission path for API, peer tools and channels.

    sender/origin/grant are host-resolved arguments, absent from MessageRequest.
    Admission rechecks membership, current grants and publication readers.
    Message, accepted audience, deliveries, event and publication intents commit
    together. A replay returns the original result, including recipient outcomes.
    """

    async def accept(
        self,
        request: MessageRequest,
        *,
        sender: ParticipantRef,
        origin: MessageOrigin,
        grant: GrantContext,
        causation_id: str | None = None,
        correlation_id: str | None = None,
    ) -> AcceptedMessage: ...


class CollaborationAuthorizer(Protocol):
    """C0 binds existing account/project checks plus durable collaboration ACL.

    A grant reference alone grants nothing. Recheck checks current account
    generation, grant revision, membership and output-reader revision. Each
    target and each tool/resource is then checked before its side effect.
    With connection supplied, all durable reads use that transaction without
    reacquiring SQLiteStore's non-reentrant global lock.
    """

    async def recheck(
        self, grant: GrantContext, *, connection: AsyncConnection | None = None,
    ) -> None: ...

    async def target(
        self,
        grant: GrantContext,
        agent: AgentRef,
        *,
        operation: Literal["wake", "message"],
        connection: AsyncConnection | None = None,
    ) -> None: ...

    async def publication(
        self,
        grant: GrantContext,
        audience: OutputAudience,
        *,
        connection: AsyncConnection | None = None,
    ) -> None: ...


class DeliveryQueue(Protocol):
    """S1 owns durable delivery claims; expired claims never imply tool replay.

    claim selects one runnable target; paused members are held. bind_launch and
    a new Turn insertion share the existing database transaction. Reclaim must
    find and return that launch instead of opening a second Turn/Run.
    Every finish/release mutation verifies worker_id and epoch.
    """

    async def claim(
        self, worker_id: str, *, now: float, lease_seconds: float,
    ) -> DeliveryClaim | None: ...

    async def bind_launch_in_transaction(
        self, connection: AsyncConnection, claim: DeliveryClaim, launch: TurnLaunch,
    ) -> TurnLaunch: ...

    async def launch(self, delivery_id: str) -> TurnLaunch | None: ...

    async def finish(
        self,
        claim: DeliveryClaim,
        status: DeliveryTerminal,
        *,
        code: str | None = None,
        reply_message_id: str | None = None,
    ) -> None: ...

    async def release(self, claim: DeliveryClaim, *, held: bool = False) -> None: ...


class ConversationReader(Protocol):
    """Stable, authorized message projection for S3; never raw tool history."""

    async def messages(
        self,
        grant: GrantContext,
        *,
        conversation_id: str,
        after_seq: int,
        through_seq: int,
        limit: int = 100,
        topic_id: str | None = None,
    ) -> tuple[MessageRecord, ...]: ...

    async def events(
        self,
        grant: GrantContext,
        *,
        conversation_id: str,
        after_seq: int,
        limit: int = 100,
    ) -> tuple[ConversationEvent, ...]: ...


class WorkspaceResolver(Protocol):
    """S2 resolves actual workspace state without widening current authority.

    Resolving an existing shared binding may be side-effect-free. Any isolated
    copy or integration still uses approved sandbox tools/receipts; selecting a
    mode is not permission to execute shell, copy secrets or commit Git refs.
    """

    async def select(
        self, request: WorkspaceRequest, *, grant: GrantContext, activate: bool = True,
    ) -> WorkspaceDecision: ...

    async def recheck(
        self, binding: WorkspaceBinding, *, grant: GrantContext,
    ) -> None: ...


class ResourceCoordinator(Protocol):
    """All peers/children and legacy host tools share the same resource domain.

    Cancellation of a waiter removes only its request. An expired holder is
    fenced/quarantined until its process state is known, never simply unlocked.
    transfer_to_job keeps the resource claim after the launching tool returns.
    """

    def acquire(
        self, claim: ResourceClaim, *, timeout: float | None = None,
    ) -> AbstractAsyncContextManager[ResourceLease]: ...

    async def transfer_to_job(
        self, lease: ResourceLease, *, job_id: str,
    ) -> ResourceLease: ...

    async def complete_job(self, lease: ResourceLease, *, stopped: bool) -> None: ...

    async def cancel_owner(self, owner_run_id: str) -> None: ...


class ChannelAdapter(Protocol):
    """S4/S5 outbound seam; webhook authentication remains provider-specific.

    send returns a receipt, including unknown when an outcome cannot be proven.
    A transport exception after starting I/O is not evidence that nothing sent.
    reconcile only queries; it must not turn an uncertain attempt into a new send.
    """

    async def capabilities(self, installation: InstallationRef) -> ChannelCapabilities: ...

    async def send(self, attempt: OutboundAttempt) -> SendReceipt: ...

    async def reconcile(self, attempt: OutboundAttempt) -> SendReceipt: ...


class ConversationFeed(Protocol):
    """Optional hint stream over durable events; readers always recover by seq."""

    def stream(
        self, grant: GrantContext, *, conversation_id: str, after_seq: int,
    ) -> AsyncIterator[ConversationEvent]: ...
