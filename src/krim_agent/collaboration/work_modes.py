"""Work-mode requests and current-message preferences, never caller authority.

The host supplies the addressed MessageRecord and current selection. This module
never scans history or a model-generated description of a user's preferences.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Literal, cast

from pydantic import Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from krim_agent.collaboration.contracts import (
    AcceptedMessage,
    GrantContext,
    Key,
    MessageRecord,
    TextBlock,
)
from krim_agent.contracts import ServiceError, StrictModel
from krim_agent.project_access.policy import resolve_project_access
from krim_agent.storage.collaboration_execution_models import execution_segments, execution_threads
from krim_agent.storage.collaboration_models import collab_messages
from krim_agent.storage.models import turns
from krim_agent.tools.session import SessionToolScope

WorkMode = Literal["shared", "isolated"]
BaselineSource = Literal["git_head", "working_tree"]


class WorkModeProposal(StrictModel):
    request_key: Key
    source_message_id: Key
    expected_selection_revision: int = Field(ge=0)
    suggested_mode: WorkMode
    baseline_source: BaselineSource = "git_head"
    reason: str = Field(min_length=1, max_length=2048)


def selection_request_payload(
    payload: dict[str, Any], *, source_message: MessageRecord | None = None,
) -> dict[str, Any]:
    """Validate an explicit API selection without inventing message provenance."""
    if payload.get("baseline_source") != "working_tree":
        return payload
    if (source_message is None or payload.get("source_message_id") != source_message.id
            or current_user_preference(source_message).baseline_source != "working_tree"):
        raise ServiceError("permission_denied", 403)
    return payload


class WorkspaceCollect(StrictModel):
    request_key: Key
    delivery_id: Key
    expected_preparation_revision: int = Field(ge=1)


class WorkspaceOperation(StrictModel):
    request_key: Key
    delivery_id: Key
    artifact_id: Key
    expected_patch_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected_write_revision: int = Field(ge=0)


class WorkspaceActionStatus(StrictModel):
    action_id: Key


@dataclass(frozen=True)
class UserWorkPreference:
    mode: WorkMode | None = None
    baseline_source: BaselineSource | None = None


@dataclass(frozen=True)
class WorkModeResolution:
    mode: WorkMode
    baseline_source: BaselineSource
    selection_source: Literal["user", "stored", "agent", "default"]
    source_message_id: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode, "baseline_source": self.baseline_source,
            "selection_source": self.selection_source,
            "source_message_id": self.source_message_id,
        }


# Deliberately recognize complete imperative clauses, not keyword occurrences.
# Unrecognized prose grants nothing; callers can use the explicit mode API.
_MODE_CLAUSES = (
    re.compile(
        r"(?:please\s+)?(?:use|switch to|work in)\s+(?:an?\s+)?"
        r"(?P<mode>shared|isolated)(?:\s+(?:mode|workspace|copy|worktree))?"
        r"(?:\s+(?:for this task|for this change))?", re.IGNORECASE,
    ),
    re.compile(
        r"(?:请|请你)?(?:使用|用|切换到|改用|在)"
        r"(?P<mode>独立副本|隔离副本|共享模式|共享目录|共享工作区|isolated|shared)"
        r"(?:模式)?(?:中|里)?(?:执行|完成|处理|继续|工作|修改)?(?:本次任务|这个任务|本次修改|任务)?",
        re.IGNORECASE,
    ),
)
_DIRTY_CLAUSES = (
    re.compile(
        r"(?:please\s+)?(?:work|continue|base this task)\s+"
        r"(?:from|on|with)\s+(?:the\s+)?current uncommitted (?:code|changes)", re.IGNORECASE,
    ),
    re.compile(r"(?:请|请你)?(?:基于|使用|保留并基于)当前未提交(?:的)?(?:代码|改动|更改)(?:继续)?(?:修改|工作|执行|完成本次任务)?"),
)
_CLEAN_CLAUSES = (
    re.compile(r"(?:please\s+)?(?:use|start from)\s+(?:a\s+)?clean (?:git )?head", re.IGNORECASE),
    re.compile(
        r"(?:请|请你)?(?:使用|基于|从)干净(?:的)?HEAD(?:开始|继续)?(?:修改|工作)?", re.IGNORECASE,
    ),
)


def _clauses(text: str) -> tuple[str, ...]:
    """Keep direct prose only; quoted/fenced/HTML content cannot issue choices."""
    # Without a rich-text provenance boundary, multi-line quotes/markup and
    # introduced examples are ambiguous. Fail closed for the entire text span.
    if any(char in text for char in '\'"“”‘’<>:：'):
        return ()
    result: list[str] = []
    fence: str | None = None
    for line in text.splitlines():
        stripped = line.strip()
        if line.startswith(("    ", "\t")):
            continue
        if stripped.startswith(("```", "~~~")):
            marker = stripped[:3]
            if fence is None:
                fence = marker
            elif fence == marker:
                fence = None
            continue
        if fence is not None or stripped.startswith(">"):
            continue
        # Embedded quoting/markup and questions are data, including inline code.
        if any(char in stripped for char in '`"“”‘’<>?？'):
            continue
        for clause in re.split(r"[;；。！!\n]", stripped):
            clause = clause.strip().rstrip(".").strip()
            if clause:
                result.append(clause)
    return tuple(result)


def current_user_preference(message: MessageRecord) -> UserWorkPreference:
    """Read only this addressed, typed, first-party human message.

    QuoteBlock/ArtifactBlock/MentionBlock are never read. External identities
    need a future explicit, verified host provenance contract to supply choices.
    """
    if message.origin.source != "krim" or message.sender.kind != "human":
        return UserWorkPreference()
    modes: set[WorkMode] = set()
    sources: set[BaselineSource] = set()
    # Preserve fences across adjacent text blocks. Typed quotes stay excluded.
    text = "\n".join(block.text for block in message.content if isinstance(block, TextBlock))
    for clause in _clauses(text):
        for pattern in _MODE_CLAUSES:
            match = pattern.fullmatch(clause)
            if match:
                token = match["mode"].lower()
                modes.add("isolated" if token in {"isolated", "独立副本", "隔离副本"}
                          else "shared")
        if any(pattern.fullmatch(clause) for pattern in _DIRTY_CLAUSES):
            sources.add("working_tree")
        if any(pattern.fullmatch(clause) for pattern in _CLEAN_CLAUSES):
            sources.add("git_head")
    if len(modes) > 1 or len(sources) > 1:
        raise ServiceError("invalid_input", 409)
    return UserWorkPreference(next(iter(modes), None), next(iter(sources), None))


def resolve_work_mode(
    message: MessageRecord, proposal: WorkModeProposal, *,
    stored_mode: WorkMode | None = None,
    allowed_modes: frozenset[WorkMode] = frozenset({"shared", "isolated"}),
    user_preference: UserWorkPreference | None = None,
    preference_message_id: str | None = None,
) -> WorkModeResolution:
    """Select a preference within a host-derived ceiling; grants are unchanged."""
    if proposal.source_message_id != message.id:
        raise ServiceError("permission_denied", 403)
    preference = (user_preference if user_preference is not None
                  else current_user_preference(message))
    mode = preference.mode or stored_mode or proposal.suggested_mode
    source: Literal["user", "stored", "agent", "default"] = (
        "user" if preference.mode is not None or preference.baseline_source is not None
        else "stored" if stored_mode is not None else "agent"
    )
    if mode not in allowed_modes:
        # An explicit isolated request must never silently fall back to shared.
        raise ServiceError("workspace_contract_required", 409)
    baseline = preference.baseline_source or "git_head"
    if proposal.baseline_source == "working_tree" and baseline != "working_tree":
        # Even a stored working_tree selection cannot authorize today's dirty files.
        raise ServiceError("permission_denied", 403)
    source_id = preference_message_id if source == "user" and preference_message_id else message.id
    return WorkModeResolution(mode, baseline, source, source_id)


@dataclass(frozen=True)
class WorkModeContext:
    grant: GrantContext
    conversation_id: str
    agent_id: str
    delivery_id: str
    segment_id: str
    message: MessageRecord
    selection: Any
    planning: bool


class WorkModeService:
    """A narrow peer consumer over the existing host-owned workspace lifecycle.

    C0 supplies two execution hooks: work_mode_planning_in_transaction identifies
    a frozen read-only planning Turn, and commit_work_mode_proposal performs the
    quiet/CAS selection transition plus durable continuation intent. Neither hook
    may trust a model-supplied root, actor or permission.
    """

    def __init__(self, execution: Any) -> None:
        self.execution = execution
        self.store = execution.store

    async def _context(
        self, conn: AsyncConnection, scope: SessionToolScope,
    ) -> WorkModeContext:
        value = self.execution
        scope.check()
        row = await value._execution_for_run(conn, scope.run_id)
        if row is None:
            raise ServiceError("permission_denied", 403)
        value._producer_fence(scope.run_id, row["delivery_id"], completion=False)
        segment, agent, claim = await value._authority(conn, row)
        root_run = await conn.scalar(select(turns.c.run_id).where(turns.c.id == row["turn_id"]))
        grant = claim.delivery.grant
        if (root_run != scope.run_id or scope.session_id != segment["session_id"]
                or scope.turn_id != row["turn_id"]
                or scope.actor.principal_id != grant.principal.principal_id
                or scope.actor.generation != grant.principal.generation
                or scope.workspace_id != grant.workspace_id or scope.project_id != grant.project_id
                or grant.requester.kind not in {"human", "agent"}):
            raise ServiceError("permission_denied", 403)
        accepted = await conn.scalar(select(collab_messages.c.accepted).where(
            collab_messages.c.id == claim.delivery.message_id,
            collab_messages.c.conversation_id == claim.delivery.conversation_id,
        ))
        if accepted is None:
            raise ServiceError("facts_corrupt")
        message = AcceptedMessage.model_validate(accepted).message
        if message.id != claim.delivery.message_id:
            raise ServiceError("facts_corrupt")
        if grant.requester.kind == "agent":
            message = await value._work_mode_message(
                conn, grant, message.id, require_latest=False,
            )
        selection = await value._workspace_lifecycle().selection(
            conn, grant, claim.delivery.conversation_id, agent.agent.agent_id,
        )
        planning_hook = getattr(value, "work_mode_planning_in_transaction", None)
        planning = (bool(await planning_hook(conn, row)) if planning_hook is not None else False)
        await value._check_grant_chain(conn, grant)
        value._producer_fence(scope.run_id, row["delivery_id"], completion=False)
        scope.check()
        return WorkModeContext(
            grant, claim.delivery.conversation_id, agent.agent.agent_id,
            row["delivery_id"], segment["id"], message, selection, planning,
        )

    async def context(self, scope: SessionToolScope) -> WorkModeContext:
        return cast(WorkModeContext, await self.store.work_read(
            lambda conn: self._context(conn, scope),
        ))

    async def selection_message(
        self, grant: GrantContext, source_message_id: str,
    ) -> MessageRecord:
        """Resolve only the latest accepted first-party instruction for an API choice."""
        async def read(conn: AsyncConnection) -> MessageRecord:
            try:
                message = await self.execution._work_mode_message(
                    conn, grant, source_message_id, require_latest=True,
                )
            except ServiceError as error:
                if error.code == "source_changed":
                    raise ServiceError("permission_denied", 403) from None
                raise
            if (message.sender != grant.requester or message.sender.kind != "human"
                    or message.origin.source != "krim"):
                raise ServiceError("permission_denied", 403)
            await self.execution._check_grant_chain(conn, grant)
            return cast(MessageRecord, message)

        return cast(MessageRecord, await self.store.work_read(read))

    async def status(self, scope: SessionToolScope) -> dict[str, Any]:
        context = await self.context(scope)
        overview = await self.execution.workspace_overview(
            context.grant, context.conversation_id, context.agent_id,
        )
        await self.context(scope)
        return {
            **overview, "delivery_id": context.delivery_id,
            "source_message_id": context.message.id, "planning": context.planning,
            "baseline_source": (getattr(context.selection.request, "baseline_source", None)
                                if context.selection is not None else None),
            "default_baseline_source": "git_head",
            "configured_mode": ("auto" if context.selection is None
                                or context.selection.request.selection_source == "agent"
                                else context.selection.request.mode),
            "available_modes": sorted(await self.available_modes(scope)),
            **({"planning_guidance": {
                "required_next_tool": "collab_propose_work_mode",
                "source_message_id": context.message.id,
                "expected_selection_revision": context.selection.revision
                if context.selection is not None else 0,
                "task_not_started": True,
                "temporary_restrictions": "Write, shell and peer messaging are withheld "
                "until a legal workspace proposal; this is not a project permission denial.",
            }} if context.planning else {}),
        }

    async def available_modes(self, scope: SessionToolScope) -> frozenset[str]:
        project_id = scope.project_id
        if project_id is None:
            return frozenset({"shared"})

        async def read(conn: AsyncConnection) -> frozenset[str]:
            access = await resolve_project_access(conn, scope.actor, project_id)
            resolver = getattr(getattr(self.execution, "application", None), "environments", None)
            decision = (await resolver.check_session(conn, scope.actor, scope.session_id)
                        if resolver is not None else None)
            if (access.access == "write" and decision is not None
                    and decision.kind == "development"
                    and getattr(self.execution, "workspace_host", None) is not None):
                return frozenset({"shared", "isolated"})
            return frozenset({"shared"})

        return cast(frozenset[str], await self.store.work_read(read))

    async def propose(
        self, scope: SessionToolScope, request: WorkModeProposal,
    ) -> dict[str, Any]:
        context = await self.context(scope)
        if not context.planning:
            raise ServiceError("workspace_busy", 409)
        revision = context.selection.revision if context.selection is not None else 0
        if revision != request.expected_selection_revision:
            # Durable replay is handled by the commit hook using request_key;
            # checking here would incorrectly reject a successful retry.
            replay = getattr(self.execution, "replay_work_mode_proposal", None)
            if replay is None:
                raise ServiceError("revision_conflict")
            result = await replay(scope, request)
            await self.context(scope)
            if result is None:
                raise ServiceError("revision_conflict")
            return dict(result)
        stored = context.selection.request if context.selection is not None else None
        stored_mode = (stored.effective_mode if stored is not None and stored.mode != "auto"
                       and stored.selection_source != "agent"
                       else None)
        preference_hook = getattr(self.execution, "work_mode_preference_message", None)
        preference_message = (await self.store.work_read(lambda conn: preference_hook(
            conn, context.grant, context.message,
        )) if preference_hook is not None else context.message)
        resolution = resolve_work_mode(
            context.message, request, stored_mode=stored_mode,
            user_preference=current_user_preference(preference_message),
            preference_message_id=preference_message.id,
            allowed_modes=cast(frozenset[WorkMode], await self.available_modes(scope)),
        )
        commit = getattr(self.execution, "commit_work_mode_proposal", None)
        if commit is None:
            raise ServiceError("workspace_contract_required")
        result = await commit(scope, request, resolution)
        # The commit hook rechecks scope inside its write transaction. A fresh
        # read here prevents returning success after a concurrent revocation.
        await self.context(scope)
        return dict(result)

    async def collect(
        self, scope: SessionToolScope, request: WorkspaceCollect,
    ) -> dict[str, Any]:
        context = await self.context(scope)
        await self._require_delivery(scope, context, request.delivery_id)
        artifact = await self.execution.collect_workspace_artifact(
            context.grant, request.delivery_id, request_key=request.request_key,
            expected_preparation_revision=request.expected_preparation_revision,
        )
        await self.context(scope)
        return cast(dict[str, Any], artifact.model_dump(mode="json"))

    async def operation(
        self, scope: SessionToolScope, request: WorkspaceOperation,
        kind: Literal["integrate", "discard"],
    ) -> dict[str, Any]:
        from krim_agent.collaboration.execution.workspace_contracts import (
            PeerWorkspaceActionRequest,
        )

        context = await self.context(scope)
        await self._require_delivery(scope, context, request.delivery_id)
        action = await self.execution.artifact_operation(
            context.grant, request.delivery_id,
            PeerWorkspaceActionRequest(kind=kind, **request.model_dump(exclude={"delivery_id"})),
        )
        await self.context(scope)
        return cast(dict[str, Any], action.model_dump(mode="json"))

    async def action(
        self, scope: SessionToolScope, request: WorkspaceActionStatus,
    ) -> dict[str, Any]:
        context = await self.context(scope)

        async def check(conn: AsyncConnection) -> None:
            fresh = await self._context(conn, scope)
            action = await self.execution.workspace_action_context_in_transaction(
                conn, action_id=request.action_id,
            )
            if (action is None or action.conversation_id != fresh.conversation_id
                    or action.preparation.intent.agent_id != fresh.agent_id
                    or action.source_grant.context_key() != fresh.grant.context_key()):
                raise ServiceError("permission_denied", 403)

        await self.store.work_read(check)
        result = await self.execution.workspace_action(context.grant, request.action_id)
        await self.store.work_read(check)
        # Preserve conflict, partial, remaining/review_current and unknown facts
        # exactly as returned by the shared host action ledger.
        return cast(dict[str, Any], result.model_dump(mode="json"))

    async def _require_delivery(
        self, scope: SessionToolScope, context: WorkModeContext, delivery_id: str,
    ) -> None:
        from krim_agent.collaboration.contracts import DeliveryClaim
        from krim_agent.storage.collaboration_execution_models import execution_deliveries

        async def check(conn: AsyncConnection) -> None:
            fresh = await self._context(conn, scope)
            row = (await conn.execute(select(execution_deliveries).join(
                execution_segments,
                execution_deliveries.c.segment_id == execution_segments.c.id,
            ).join(execution_threads, execution_segments.c.thread_id == execution_threads.c.id)
                .where(execution_deliveries.c.delivery_id == delivery_id,
                       execution_threads.c.conversation_id == fresh.conversation_id,
                       execution_threads.c.agent_id == fresh.agent_id))).mappings().first()
            if row is None:
                raise ServiceError("permission_denied", 403)
            source = DeliveryClaim.model_validate(row["claim"]).delivery.grant
            if (fresh.grant.context_key() != context.grant.context_key()
                    or source.context_key() != fresh.grant.context_key()):
                raise ServiceError("permission_denied", 403)
            await self.execution._check_grant_chain(conn, source)
            scope.check()

        await self.store.work_read(check)
