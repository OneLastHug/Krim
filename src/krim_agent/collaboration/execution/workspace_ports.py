"""C0's host implementation of peer workspace execution and stop evidence."""
from __future__ import annotations

from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncConnection

from krim_agent.collaboration.contracts import GrantContext, WorkspaceBinding
from krim_agent.tools.core import Invocation, ToolSpec
from krim_agent.tools.session import SessionToolScope

from .workspace_contracts import (
    PeerPreparationEvidence,
    PeerWorkspaceAction,
    PeerWorkspaceIntent,
)


class PeerWorkspaceHost(Protocol):
    """Trusted host port injected by C0, never supplied by HTTP or the model.

    Transaction hooks do no external I/O and never reacquire store locks. The
    prepare/action methods run outside transactions using the real Run/approval
    machinery. Their references are revalidated again before storing results.
    """

    async def check_quiescent(
        self, connection: AsyncConnection, grant: GrantContext,
        conversation_id: str, agent_id: str, action: str,
    ) -> None:
        """Prove no active/awaiting/unknown jobs; require dirty-copy disposition."""
        ...

    async def verify_preparation(
        self, connection: AsyncConnection, grant: GrantContext,
        intent: PeerWorkspaceIntent, evidence: PeerPreparationEvidence,
    ) -> None:
        """Reload operation, process/output and prepared-event evidence in DB."""
        ...

    async def complete_preparation(
        self, run_id: str, grant: GrantContext, intent: PeerWorkspaceIntent,
    ) -> tuple[WorkspaceBinding, PeerPreparationEvidence]:
        """Read/verify real completed bootstrap plus files; register real binding.

        Does not execute a command: SDK already ran the fixed bootstrap through
        the original executor. Unknown/incomplete outcomes fail, never rerun.
        """
        ...

    async def preparation_tool_allowed(
        self, connection: AsyncConnection, scope: SessionToolScope,
        intent: PeerWorkspaceIntent, invocation: Invocation, spec: ToolSpec,
    ) -> bool:
        """Only the exact fixed bootstrap or its owned status/output reads."""
        ...

    async def start_artifact_action(
        self, grant: GrantContext, action: PeerWorkspaceAction,
    ) -> PeerWorkspaceAction:
        """Schedule one grant-bound approval Run; return durable scheduling fact.

        The action identity is the idempotency key. Existing accepted/unknown
        actions are read, never re-executed or scheduled with a new identity.
        """
        ...
