"""Real producer, delivery epoch and inherited grant checks for peer execution."""

from __future__ import annotations

import asyncio
import time
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from krim_agent.collaboration.contracts import (
    AgentVersion,
    DeliveryClaim,
    GrantContext,
    MessageOrigin,
    MessageRecord,
    MessageRequest,
    ParticipantRef,
    WorkspaceBinding,
)
from krim_agent.contracts import ServiceError, fingerprint
from krim_agent.storage.collaboration_execution_models import (
    execution_deliveries as executions,
)
from krim_agent.storage.collaboration_execution_models import (
    execution_publications as publications,
)
from krim_agent.storage.collaboration_execution_models import (
    execution_segments as segments,
)
from krim_agent.storage.collaboration_models import (
    collab_deliveries,
    collab_grants,
    collab_messages,
)
from krim_agent.storage.models import runs, sessions, turns
from krim_agent.storage.sandbox_models import sandbox_session_bindings
from krim_agent.storage.sessions import child_run_owner
from krim_agent.tools.core import ToolSpec
from krim_agent.tools.pipeline import _PRODUCER
from krim_agent.tools.project_names import LEGACY_PROJECT_NAMES, PROJECT_CAPABILITIES
from krim_agent.tools.session import SessionToolScope

from .workspace_bridge import WorkspaceMixin


@dataclass
class CompletionPermit:
    service: object
    run_id: str
    delivery_id: str
    epoch: int
    task: asyncio.Task[Any]
    active: bool = True


_COMPLETION: ContextVar[CompletionPermit | None] = ContextVar("collab-completion", default=None)
_ISOLATED_PROJECT_TOOLS = frozenset({
    "shell", "read", "list", "find", "search", "write", "edit",
    "process_status", "read_output", "write_stdin", "stop_process",
})


def isolated_tool_supported(spec: ToolSpec) -> bool:
    """Only mapped native project tools can execute against a peer copy."""
    current: ToolSpec | None = spec
    seen: set[int] = set()
    while current is not None:
        if id(current) in seen:
            raise ServiceError("tool_binding_changed")
        seen.add(id(current))
        name = LEGACY_PROJECT_NAMES.get(current.name, current.name)
        if name in {"spawn_agent", "send_message"}:
            return False  # Parent workspace inheritance is a separate host contract.
        if name.startswith(("workspace_", "sandbox_", "git_", "browser_", "preview_")):
            return False
        if name in PROJECT_CAPABILITIES and (
            name not in _ISOLATED_PROJECT_TOOLS or current.name != spec.name
        ):
            return False
        current = current.binding_target
    return True


class AuthorityMixin(WorkspaceMixin):
    async def _project_identity(
        self, conn: AsyncConnection, session_id: str, grant: GrantContext,
    ) -> None:
        """An account default is never an implicit peer project grant.

        Explicit peer project bindings are created at revision one. A later
        rebind, including away and back, requires a new context rather than
        replaying the old segment's tools or publishing its results.
        """
        bound = sandbox_session_bindings
        session = (await conn.execute(select(
            sessions.c.owner_id, sessions.c.workspace_id,
            bound.c.session_id.label("bound_session_id"),
            bound.c.principal_id, bound.c.project_id, bound.c.revision,
        ).select_from(sessions.outerjoin(bound, bound.c.session_id == sessions.c.id))
            .where(sessions.c.id == session_id))).mappings().first()
        if (session is None or session["owner_id"] != grant.owner_id
                or session["workspace_id"] != grant.workspace_id
                or grant.principal.principal_id != grant.owner_id):
            raise ServiceError("permission_denied", 403)
        if grant.project_id is None:
            if session["bound_session_id"] is not None:
                raise ServiceError("permission_denied", 403)
        elif (session["bound_session_id"] is None
              or session["principal_id"] != grant.principal.principal_id
              or session["project_id"] != grant.project_id or session["revision"] != 1):
            raise ServiceError("permission_denied", 403)
        resolver = self.application.environments
        if resolver is not None:
            actor = self.collaboration.resolve_principal(grant.principal.principal_id)
            await resolver.check_session(conn, actor, session_id)

    async def _execution_for_run(self, conn: AsyncConnection, run_id: str) -> Any:
        turn_id = await conn.scalar(select(turns.c.id).where(turns.c.run_id == run_id))
        if turn_id is None:
            child = await child_run_owner(conn, run_id)
            turn_id = child["owner_turn_id"] if child is not None else None
        if turn_id is None:
            return None
        return (await conn.execute(select(executions).where(
            executions.c.turn_id == turn_id,
        ))).mappings().first()

    async def _check_grant_chain(
        self, conn: AsyncConnection, grant: GrantContext, seen: frozenset[str] = frozenset(),
    ) -> None:
        if grant.grant_id in seen or len(seen) >= 32:
            raise ServiceError("permission_denied", 403)
        await self.authorizer.recheck(grant, connection=conn)
        await self._check_grant_ancestors(conn, grant, seen | {grant.grant_id})

    async def _check_grant_ancestors(
        self, conn: AsyncConnection, grant: GrantContext, seen: frozenset[str],
    ) -> None:
        if grant.requester.kind == "agent":
            # Durable grants omit execution lineage from their authority hash.
            # Recover that lineage by exact issued grant ID, never a DTO parent.
            candidates = (await conn.execute(select(executions).where(
                executions.c.agent_grant.is_not(None),
            ))).mappings().all()
            parent = next((row for row in candidates
                           if row["agent_grant"]["grant_id"] == grant.grant_id), None)
            if parent is None:
                raise ServiceError("permission_denied", 403)
            frozen = GrantContext.model_validate(parent["agent_grant"])
            if frozen.context_key() != grant.context_key():
                raise ServiceError("permission_denied", 403)
            source = DeliveryClaim.model_validate(parent["claim"]).delivery.grant
            segment = (await conn.execute(select(segments).where(
                segments.c.id == parent["segment_id"],
            ))).mappings().one()
            await self._project_identity(conn, segment["session_id"], source)
            await self._check_grant_chain(conn, source, seen)

    async def recheck_capability_source(
        self, conn: AsyncConnection, claim: DeliveryClaim,
    ) -> None:
        """Current source/target authority, without requiring a historical lease."""
        grant = claim.delivery.grant
        # target() already rechecks the current grant and principal. Check
        # ancestors first so the current principal is still verified last.
        await self._check_grant_ancestors(conn, grant, frozenset({grant.grant_id}))
        await self.authorizer.target(
            grant, claim.delivery.target, operation="wake", connection=conn,
        )

    async def _authority(
        self, conn: AsyncConnection, execution: Any, *, active: bool = True,
    ) -> tuple[Any, AgentVersion, DeliveryClaim]:
        claim = DeliveryClaim.model_validate(execution["claim"])
        source = claim.delivery.grant
        await self.recheck_capability_source(conn, claim)
        segment = (await conn.execute(select(segments).where(
            segments.c.id == execution["segment_id"],
        ))).mappings().one()
        await self._project_identity(conn, segment["session_id"], source)
        delivery = (await conn.execute(select(collab_deliveries).where(
            collab_deliveries.c.id == execution["delivery_id"],
        ))).mappings().one()
        record = await self._workspace_record(conn, segment, source)
        if record is not None and record.intent.phase == "ready":
            await self._workspace_snapshot(conn, record, source)
        elif segment["workspace"] is not None:
            await self.collaboration.workspaces._validated(
                conn, WorkspaceBinding.model_validate(segment["workspace"]), source,
            )
        if (delivery["status"] in {"cancelled", "failed"}
                or delivery["epoch"] != claim.epoch
                or delivery["worker_id"] != claim.worker_id
                or (active and (execution["status"] != "active"
                                or delivery["expires_at"] is None
                                or delivery["expires_at"] <= time.time()))):
            raise ServiceError("permission_denied", 403)
        return segment, AgentVersion.model_validate(segment["agent"]), claim

    async def _scope_authority(
        self, conn: AsyncConnection, scope: SessionToolScope,
    ) -> tuple[AgentVersion, DeliveryClaim] | None:
        scope.check()
        execution = await self._execution_for_run(conn, scope.run_id)
        if execution is None:
            peer_session = await conn.scalar(select(segments.c.id).where(
                segments.c.session_id == scope.session_id,
            ))
            if peer_session is not None:
                raise ServiceError("permission_denied", 403)
            return None
        segment, agent, claim = await self._authority(conn, execution)
        workspace = await self._workspace_record(conn, segment, claim.delivery.grant)
        if workspace is not None:
            root_run = await conn.scalar(select(turns.c.run_id).where(
                turns.c.id == execution["turn_id"],
            ))
            if root_run != scope.run_id:
                # Child source-view inheritance is not implemented yet. Never
                # let an old child silently use the shared project root instead.
                raise ServiceError("workspace_contract_required")
        if (scope.session_id != segment["session_id"]
                or scope.turn_id != execution["turn_id"]
                or scope.actor.principal_id != claim.delivery.grant.principal.principal_id
                or scope.actor.generation != claim.delivery.grant.principal.generation
                or scope.project_id != claim.delivery.grant.project_id):
            raise ServiceError("permission_denied", 403)
        scope.check()
        return agent, claim

    async def authorize_scope_in_transaction(
        self, conn: AsyncConnection, scope: SessionToolScope,
    ) -> bool:
        # _scope_authority verifies the matched peer session's environment
        # through _project_identity, on this same connection.
        resolver = self.application.environments
        authority = await self._scope_authority(conn, scope)
        return authority is not None and resolver is not None and (
            self.application.environments is resolver
        )

    async def authorize_scope(self, scope: SessionToolScope) -> None:
        await self.store.work_read(lambda conn: self.authorize_scope_in_transaction(conn, scope))
        scope.check()

    async def authorize_tool_in_transaction(
        self, conn: AsyncConnection, scope: SessionToolScope, spec: ToolSpec,
        *, trusted_readonly_names: frozenset[str] = frozenset(),
    ) -> None:
        authority = await self._scope_authority(conn, scope)
        if authority is None:
            return
        agent, claim = authority
        execution = await self._execution_for_run(conn, scope.run_id)
        segment = (await conn.execute(select(segments).where(
            segments.c.id == execution["segment_id"],
        ))).mappings().one()
        record = await self._workspace_record(conn, segment, claim.delivery.grant)
        if record is not None and record.intent.phase != "ready":
            # The dedicated invocation-aware preparation gate is the only
            # bootstrap exception, including awaiting-policy rechecks.
            raise ServiceError("permission_denied", 403)
        if claim.delivery.grant.project_id is None:
            current: ToolSpec | None = spec
            seen: set[int] = set()
            while current is not None:
                if id(current) in seen:
                    raise ServiceError("tool_binding_changed")
                seen.add(id(current))
                name = LEGACY_PROJECT_NAMES.get(current.name, current.name)
                if (current.capability in {"read", "write", "search", "command", "artifact"}
                        or name in PROJECT_CAPABILITIES
                        or name in {"workspace_diff", "workspace_integrate", "sandbox_project"}
                        or name.startswith("sandbox_") or name.startswith("workspace_")):
                    raise ServiceError("permission_denied", 403)
                current = current.binding_target
        if record is not None and not isolated_tool_supported(spec):
            raise ServiceError("workspace_contract_required")
        if record is not None and record.intent.access == "read" and spec.risk != "read":
            # Bootstrap is a separately verified host preparation; normal peer
            # writes cannot turn a read-only workspace choice into write access.
            if record.intent.phase != "pending":
                raise ServiceError("permission_denied", 403)
        await self.authorizer.tool(
            claim.delivery.grant, agent, spec,
            trusted_readonly_names=trusted_readonly_names, connection=conn,
        )
        scope.check()

    async def visible_tool_names(
        self, scope: SessionToolScope, specs: tuple[ToolSpec, ...],
    ) -> frozenset[str] | None:
        from krim_agent.execution_environments.views import ceiling_reason

        async def read(conn: AsyncConnection) -> frozenset[str] | None:
            execution = await self._execution_for_run(conn, scope.run_id)
            if execution is None:
                return None
            segment, agent, claim = await self._authority(conn, execution)
            record = await self._workspace_record(conn, segment, claim.delivery.grant)
            return frozenset(
                spec.name for spec in specs
                if ceiling_reason(spec, agent, claim.delivery.grant) is None
                and (record is None or isolated_tool_supported(spec))
            )

        return await self.store.work_read(read)

    async def authorize_tool(
        self, scope: SessionToolScope, spec: ToolSpec,
        *, trusted_readonly_names: frozenset[str] = frozenset(),
    ) -> None:
        await self.store.work_read(lambda conn: self.authorize_tool_in_transaction(
            conn, scope, spec, trusted_readonly_names=trusted_readonly_names,
        ))
        scope.check()

    async def role_prompt(self, run_id: str) -> str | None:
        async def read(conn: AsyncConnection) -> str | None:
            execution = await self._execution_for_run(conn, run_id)
            if execution is None:
                return None
            root_run = await conn.scalar(select(turns.c.run_id).where(
                turns.c.id == execution["turn_id"],
            ))
            if root_run != run_id:
                return None
            segment = (await conn.execute(select(segments).where(
                segments.c.id == execution["segment_id"],
            ))).mappings().one()
            return AgentVersion.model_validate(segment["agent"]).role_prompt
        return await self.store.work_read(read)

    async def role_prompt_in_transaction(self, conn: AsyncConnection, turn_id: str) -> str | None:
        execution = (await conn.execute(select(executions).where(
            executions.c.turn_id == turn_id,
        ))).mappings().first()
        if execution is None:
            return None
        _segment, agent, _claim = await self._authority(conn, execution)
        return agent.role_prompt

    def _producer_fence(self, run_id: str, delivery_id: str, *, completion: bool) -> None:
        permit = _COMPLETION.get()
        if (completion and permit is not None and permit.service is self
                and permit.run_id == run_id and permit.delivery_id == delivery_id
                and permit.active and not permit.task.done()):
            return
        producer = _PRODUCER.get()
        runtime = self.application.service
        if (producer is None or producer.service is not runtime or not producer.active
                or producer.run_id != run_id or producer.task.done()
                or runtime.tasks.get(run_id) is not producer.task
                or run_id in runtime._cancelled or runtime.closed
                or runtime.caller_run() != run_id):
            raise ServiceError("permission_denied", 403)

    async def peer_grant(self, run_id: str) -> GrantContext:
        """Host-only derive a narrower agent speaker, retaining its source chain."""
        async def issue(conn: AsyncConnection) -> GrantContext:
            execution = await self._execution_for_run(conn, run_id)
            if execution is None:
                raise ServiceError("permission_denied", 403)
            self._producer_fence(run_id, execution["delivery_id"], completion=True)
            _segment, agent, claim = await self._authority(conn, execution)
            root_run = await conn.scalar(select(turns.c.run_id).where(
                turns.c.id == execution["turn_id"],
            ))
            if root_run != run_id:
                # A subagent may use its own delegation tools; it cannot speak
                # publicly as its peer merely by inheriting a SessionToolScope.
                raise ServiceError("permission_denied", 403)
            if execution["agent_grant"] is not None:
                grant = GrantContext.model_validate(execution["agent_grant"])
                await self._check_grant_chain(conn, grant)
                return grant
            source = claim.delivery.grant
            tools = source.tools
            if agent.tools is not None:
                tools = (tuple(name for name in agent.tools if tools is None or name in tools))
            grant = source.model_copy(update={
                "grant_id": "agent-" + fingerprint({"delivery": execution["delivery_id"]})[:56],
                "revision": 1,
                "requester": ParticipantRef(kind="agent", id=agent.agent.agent_id),
                "tools": tools, "may_delegate": source.may_delegate and agent.may_delegate,
                "parent_run_id": run_id,
            })
            allowed = await conn.scalar(select(collab_grants.c.allowed_agent_ids).where(
                collab_grants.c.id == source.grant_id,
            ))
            await self.collaboration.repository.put_grant_in_transaction(
                conn, grant, allowed_agent_ids=tuple(allowed) if allowed is not None else None,
            )
            await conn.execute(update(executions).where(
                executions.c.delivery_id == execution["delivery_id"],
            ).values(agent_grant=grant.model_dump(mode="json")))
            self._producer_fence(run_id, execution["delivery_id"], completion=True)
            return grant

        async def confirm() -> GrantContext | None:
            async def read(conn: AsyncConnection) -> GrantContext | None:
                execution = await self._execution_for_run(conn, run_id)
                if execution is None or execution["agent_grant"] is None:
                    return None
                return GrantContext.model_validate(execution["agent_grant"])
            return await self.store.work_read(read)
        return await self.store.work_write(issue, confirm)

    async def agent_origin_admission(
        self, conn: AsyncConnection, request: MessageRequest, *, sender: ParticipantRef,
        origin: MessageOrigin, grant: GrantContext,
    ) -> None:
        run_id = origin.source_run_id
        if origin.source != "agent" or run_id is None:
            raise ServiceError("permission_denied", 403)
        execution = await self._execution_for_run(conn, run_id)
        if execution is None:
            raise ServiceError("permission_denied", 403)
        self._producer_fence(run_id, execution["delivery_id"], completion=True)
        _segment, agent, claim = await self._authority(conn, execution)
        saved = execution["agent_grant"]
        if (saved is None or GrantContext.model_validate(saved) != grant
                or sender != ParticipantRef(kind="agent", id=agent.agent.agent_id)
                or request.conversation_id != claim.delivery.conversation_id
                or request.topic_id != claim.delivery.topic_id):
            raise ServiceError("permission_denied", 403)
        run = (await conn.execute(select(runs).where(runs.c.id == run_id))).mappings().one()
        completion = _COMPLETION.get()
        if (run["stop_requested"] or (run["status"] != "running" and not (
            run["status"] == "completed" and completion is not None
            and completion.service is self and completion.active and not completion.task.done()
        ))):
            raise ServiceError("permission_denied", 403)
        if completion is not None and completion.epoch != claim.epoch:
            raise ServiceError("permission_denied", 403)
        await self._check_grant_chain(conn, grant)
        old = (await conn.execute(select(publications).where(
            publications.c.delivery_id == execution["delivery_id"],
            publications.c.request_key == request.request_key,
        ))).mappings().first()
        if old is not None:
            if old["request"] != request.model_dump(mode="json") or old["run_id"] != run_id:
                raise ServiceError("key_conflict")
        else:
            await conn.execute(insert(publications).values(
                delivery_id=execution["delivery_id"], request_key=request.request_key,
                request=request.model_dump(mode="json"), run_id=run_id,
                grant_id=grant.grant_id, epoch=claim.epoch,
            ))
        self._producer_fence(run_id, execution["delivery_id"], completion=True)

    async def publication_grant_in_transaction(
        self, conn: AsyncConnection, message: MessageRecord,
    ) -> GrantContext:
        proof = (await conn.execute(select(publications).where(
            publications.c.run_id == message.origin.source_run_id,
            publications.c.request_key == message.request_key,
        ))).mappings().first()
        if proof is None:
            raise ServiceError("permission_denied", 403)
        body = await conn.scalar(select(collab_grants.c.context).where(
            collab_grants.c.id == proof["grant_id"],
        ))
        if body is None:
            raise ServiceError("permission_denied", 403)
        grant = GrantContext.model_validate(body)
        await self.validate_publication_in_transaction(conn, message, grant)
        return grant

    async def validate_publication_in_transaction(
        self, conn: AsyncConnection, message: MessageRecord, grant: GrantContext,
    ) -> None:
        run_id = message.origin.source_run_id
        if run_id is None:
            raise ServiceError("permission_denied", 403)
        execution = await self._execution_for_run(conn, run_id)
        if execution is None:
            raise ServiceError("permission_denied", 403)
        _segment, agent, claim = await self._authority(conn, execution, active=False)
        proof = (await conn.execute(select(publications).where(
            publications.c.delivery_id == execution["delivery_id"],
            publications.c.request_key == message.request_key,
        ))).mappings().first()
        if (proof is None or proof["run_id"] != run_id or proof["epoch"] > claim.epoch
                or proof["grant_id"] != grant.grant_id or execution["agent_grant"] is None
                or GrantContext.model_validate(execution["agent_grant"]).context_key()
                != grant.context_key()
                or message.sender != ParticipantRef(kind="agent", id=agent.agent.agent_id)
                or message.output_audience != grant.output_audience):
            raise ServiceError("permission_denied", 403)
        request = MessageRequest.model_validate(proof["request"])
        if (request.conversation_id != message.conversation_id
                or request.topic_id != message.topic_id or request.content != message.content
                or request.reply_to != message.reply_to):
            raise ServiceError("permission_denied", 403)
        saved_message = await conn.scalar(select(collab_messages.c.body).where(
            collab_messages.c.id == message.id,
        ))
        if saved_message != message.model_dump(mode="json"):
            raise ServiceError("permission_denied", 403)
        await self._check_grant_chain(conn, grant)
