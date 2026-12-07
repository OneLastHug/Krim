"""Peer-specific bridge between durable copy intent and C0's execution hooks."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from krim_agent.collaboration.contracts import (
    DeliveryClaim,
    GrantContext,
    ParticipantRef,
)
from krim_agent.collaboration.workspaces.service import WorkspaceLocation
from krim_agent.contracts import ServiceError, encoded
from krim_agent.storage.collaboration_execution_models import execution_segments as segments
from krim_agent.storage.models import run_events, turns
from krim_agent.subagents.workspace import (
    SandboxWorkspaceReader,
    WorkspaceAssignment,
    WorkspaceBaseline,
    WorkspaceIsolation,
)
from krim_agent.tools.core import Invocation, ToolSpec
from krim_agent.tools.pipeline import _PRODUCER
from krim_agent.tools.session import SessionToolScope

from .lifecycle_models import peer_workspace_actions as actions
from .state import ExecutionState
from .workspace import PeerWorkspaceArtifacts, PeerWorkspaceSnapshot
from .workspace_contracts import (
    PeerPreparationEvidence,
    PeerWorkspaceAction,
    PeerWorkspaceActionContext,
    PeerWorkspaceActionRequest,
    PeerWorkspaceArtifact,
    PeerWorkspaceIntent,
    PeerWorkspacePreparation,
    PeerWorkspaceSelection,
    PeerWorkspaceSelectionRequest,
)
from .workspace_lifecycle import PeerWorkspaceLifecycle

if TYPE_CHECKING:
    from krim_agent.runtime.service import RunService


class WorkspaceMixin(ExecutionState):
    def _workspace_producer(self: Any, run_id: str) -> None:
        """Host preparation runs before a tool call, within the registered Run."""
        producer = _PRODUCER.get()
        runtime: RunService = self.application.service
        if (producer is None or producer.service is not runtime or not producer.active
                or producer.run_id != run_id or producer.task.done()
                or runtime.tasks.get(run_id) is not producer.task
                or run_id in runtime._cancelled or runtime.closed):
            raise ServiceError("permission_denied", 403)

    def _workspace_lifecycle(self: Any) -> PeerWorkspaceLifecycle:
        async def check(
            conn: AsyncConnection, grant: GrantContext, conversation_id: str,
            agent_id: str, action: str,
        ) -> None:
            await self._check_grant_chain(conn, grant)
            if grant.output_audience.conversation_id != conversation_id:
                raise ServiceError("permission_denied", 403)
            actor = self.collaboration.resolve_principal(grant.principal.principal_id)
            if actor.principal_id != grant.owner_id:
                raise ServiceError("permission_denied", 403)
            await self.collaboration.conversations._authorized(
                conn, actor, grant.workspace_id, conversation_id,
                manage=action == "select",
            )
            await self.collaboration.repository.member_in_transaction(
                conn, conversation_id, ParticipantRef(kind="agent", id=agent_id),
            )
            if action in {"select", "collect", "integrate", "discard"}:
                if self.workspace_host is None:
                    raise ServiceError("workspace_contract_required")
                await self.workspace_host.check_quiescent(
                    conn, grant, conversation_id, agent_id, action,
                )
            await self._check_grant_chain(conn, grant)

        async def verify(
            conn: AsyncConnection, grant: GrantContext,
            intent: PeerWorkspaceIntent, evidence: PeerPreparationEvidence,
        ) -> None:
            if self.workspace_host is None:
                raise ServiceError("workspace_contract_required")
            await self.workspace_host.verify_preparation(conn, grant, intent, evidence)
            await self._check_grant_chain(conn, grant)

        return PeerWorkspaceLifecycle(check=check, verify_preparation=verify)

    async def workspace_selection(
        self: Any, grant: GrantContext, conversation_id: str, agent_id: str,
    ) -> PeerWorkspaceSelection | None:
        result = await self.store.work_read(lambda conn: self._workspace_lifecycle().selection(
            conn, grant, conversation_id, agent_id,
        ))
        return cast(PeerWorkspaceSelection | None, result)

    async def workspace_overview(
        self: Any, grant: GrantContext, conversation_id: str, agent_id: str,
    ) -> dict[str, Any]:
        """Return current owner policy and this reader's latest peer copy facts."""
        from krim_agent.storage.collaboration_execution_models import execution_threads

        from .lifecycle_models import peer_workspace_artifacts, peer_workspace_preparations

        async def read(conn: AsyncConnection) -> dict[str, Any]:
            selection = await self._workspace_lifecycle().selection(
                conn, grant, conversation_id, agent_id,
            )
            authority = [peer_workspace_preparations.c.authority_key == grant.context_key()]
            if grant.requester.kind == "human" and grant.requester.id == grant.owner_id:
                authority = [
                    peer_workspace_preparations.c.grant["owner_id"].as_string() == grant.owner_id,
                    peer_workspace_preparations.c.grant["project_id"].as_string()
                    == grant.project_id,
                    peer_workspace_preparations.c.grant["principal"]["principal_id"].as_string()
                    == grant.principal.principal_id,
                    peer_workspace_preparations.c.grant["principal"]["generation"].as_integer()
                    == grant.principal.generation,
                ]
            row = (await conn.execute(select(peer_workspace_preparations).join(
                segments, peer_workspace_preparations.c.segment_id == segments.c.id,
            ).join(execution_threads, segments.c.thread_id == execution_threads.c.id).where(
                execution_threads.c.conversation_id == conversation_id,
                execution_threads.c.agent_id == agent_id,
                *authority,
            ).order_by(peer_workspace_preparations.c.created_at.desc()).limit(1))).mappings().first()
            result: dict[str, Any] = {
                "selection": selection.model_dump(mode="json") if selection is not None else None,
                "preparation": None,
            }
            if row is None:
                return result
            source = GrantContext.model_validate(row["grant"])
            await self._check_workspace_reader(conn, grant, source)
            artifacts = (await conn.execute(select(
                peer_workspace_artifacts.c.id, peer_workspace_artifacts.c.source_run_id,
                peer_workspace_artifacts.c.write_revision,
                peer_workspace_artifacts.c.patch_fingerprint,
            ).where(peer_workspace_artifacts.c.preparation_id == row["id"])
                .order_by(peer_workspace_artifacts.c.created_at.desc()).limit(20))).mappings().all()
            result["preparation"] = {
                "id": row["id"], "segment_id": row["segment_id"], "phase": row["state"],
                "revision": row["revision"], "run_id": row["run_id"],
                "binding": row["workspace_binding"],
                "directory": row["intent"]["assignment"]["directory"],
                "write_revision": row["last_write_revision"],
                "dirty": row["clean_write_revision"] != row["last_write_revision"],
                "active_action_id": row["active_action_id"],
                "artifacts": [dict(artifact) for artifact in artifacts],
            }
            return result

        return cast(dict[str, Any], await self.store.work_read(read))

    async def set_workspace_selection(
        self: Any, grant: GrantContext, conversation_id: str, agent_id: str,
        request: PeerWorkspaceSelectionRequest,
    ) -> PeerWorkspaceSelection:
        async def write(conn: AsyncConnection) -> PeerWorkspaceSelection:
            result = await self._workspace_lifecycle().set_selection(
                conn, grant, conversation_id, agent_id, request,
            )
            return cast(PeerWorkspaceSelection, result)

        async def confirm() -> PeerWorkspaceSelection | None:
            result = await self.workspace_selection(grant, conversation_id, agent_id)
            return result if result is not None and result.request == request else None

        return cast(PeerWorkspaceSelection, await self.store.work_write(write, confirm))

    async def _workspace_record(
        self: Any, conn: AsyncConnection, segment: Any, source: GrantContext,
    ) -> PeerWorkspacePreparation | None:
        record = await self._workspace_lifecycle().for_segment(conn, segment["id"])
        if record is None:
            return None
        intent = record.intent
        if (intent.grant_context_key != source.context_key()
                or intent.agent_id != segment["agent"]["agent"]["agent_id"]
                or intent.assignment.source_project_id != source.project_id):
            raise ServiceError("permission_denied", 403)
        if intent.phase == "retired":
            # Existing recovery Runs may finish their final model response, but
            # their invocation-aware recovery gate permits no further effects.
            if getattr(self.collaboration, "workspace_recovery", None) is None:
                raise ServiceError("workspace_unavailable")
            return cast(PeerWorkspacePreparation, record)
        if intent.phase in {"failed", "unknown"}:
            # This is a fact lookup, not tool/model authority. The normal ready
            # gate remains closed; only a host-issued recovery scope may inspect.
            if segment["workspace"] is not None or record.binding is not None:
                raise ServiceError("facts_corrupt")
            return cast(PeerWorkspacePreparation, record)
        if intent.phase == "pending":
            if segment["workspace"] is not None or record.binding is not None:
                raise ServiceError("facts_corrupt")
        elif (record.binding is None
              or segment["workspace"] != record.binding.model_dump(mode="json")):
            raise ServiceError("target_binding_changed")
        return cast(PeerWorkspacePreparation, record)

    async def workspace_intent(self: Any, run_id: str) -> PeerWorkspaceIntent | None:
        async def read(conn: AsyncConnection) -> PeerWorkspaceIntent | None:
            execution = await self._execution_for_run(conn, run_id)
            if execution is None:
                return None
            root_run = await conn.scalar(select(turns.c.run_id).where(
                turns.c.id == execution["turn_id"],
            ))
            if root_run != run_id:
                return None
            self._workspace_producer(run_id)
            segment, _, claim = await self._authority(conn, execution)
            record = await self._workspace_record(conn, segment, claim.delivery.grant)
            if record is None:
                return None
            if record.intent.run_id is None:
                record = await self._workspace_lifecycle().bind_run(
                    conn, record.intent.preparation_id, run_id,
                )
            elif record.intent.run_id != run_id:
                # Later turns share the prepared copy but do not repeat bootstrap.
                if record.intent.phase == "pending":
                    from krim_agent.storage.models import runs

                    prior_status = await conn.scalar(select(runs.c.status).where(
                        runs.c.id == record.intent.run_id,
                    ))
                    if prior_status not in {"completed", "failed", "aborted", "interrupted"}:
                        raise ServiceError("execution_unknown")
                    record = await self._workspace_lifecycle().fail_preparation(
                        conn, record.intent.preparation_id, run_id=record.intent.run_id,
                        expected_revision=record.revision, unknown=True,
                    )
            return cast(PeerWorkspaceIntent, record.intent)

        return cast(PeerWorkspaceIntent | None,
                    await self.store.work_write(read, lambda: _none()))

    async def workspace_approval_intent(self: Any, run_id: str) -> PeerWorkspaceIntent | None:
        """Host-only projection read after the HTTP approval API checked its actor.

        Reading a pending request grants no producer/tool authority. In contrast
        to workspace_intent this never binds a Run or checks a live producer.
        """
        async def read(conn: AsyncConnection) -> PeerWorkspaceIntent | None:
            execution = await self._execution_for_run(conn, run_id)
            if execution is None:
                return None
            root_run = await conn.scalar(select(turns.c.run_id).where(
                turns.c.id == execution["turn_id"],
            ))
            if root_run != run_id:
                return None
            segment, _, claim = await self._authority(conn, execution)
            record = await self._workspace_record(conn, segment, claim.delivery.grant)
            if record is None:
                return None
            if record.intent.phase == "pending" and record.intent.run_id != run_id:
                raise ServiceError("permission_denied", 403)
            return cast(PeerWorkspaceIntent, record.intent)

        return cast(PeerWorkspaceIntent | None, await self.store.work_read(read))

    async def _workspace_snapshot(
        self: Any, conn: AsyncConnection, record: PeerWorkspacePreparation,
        grant: GrantContext,
    ) -> PeerWorkspaceSnapshot:
        if record.intent.phase != "ready" or record.binding is None:
            raise ServiceError("workspace_contract_required")
        row = await self.collaboration.workspaces._validated(conn, record.binding, grant)
        location = WorkspaceLocation(
            binding=record.binding, directory=row["directory"],
            assignment=WorkspaceAssignment.model_validate_json(encoded(row["assignment"])),
            baseline=WorkspaceBaseline.model_validate_json(encoded(row["baseline"])),
        )
        return PeerWorkspaceSnapshot.from_location(
            location, grant=grant, agent_id=record.intent.agent_id,
            workspace_agent_id=record.intent.workspace_agent_id,
            environment=record.intent.environment,
        )

    async def workspace_prepared(self: Any, run_id: str) -> PeerWorkspaceSnapshot | None:
        async def read(conn: AsyncConnection) -> PeerWorkspaceSnapshot | None:
            execution = await self._execution_for_run(conn, run_id)
            if execution is None:
                return None
            root_run = await conn.scalar(select(turns.c.run_id).where(
                turns.c.id == execution["turn_id"],
            ))
            if root_run != run_id:
                return None
            self._workspace_producer(run_id)
            segment, _, claim = await self._authority(conn, execution)
            record = await self._workspace_record(conn, segment, claim.delivery.grant)
            if record is None:
                return None
            return cast(PeerWorkspaceSnapshot, await self._workspace_snapshot(
                conn, record, claim.delivery.grant,
            ))

        return cast(PeerWorkspaceSnapshot | None, await self.store.work_read(read))

    async def complete_workspace_preparation(
        self: Any, run_id: str,
    ) -> PeerWorkspaceSnapshot:
        intent = await self.workspace_intent(run_id)
        if intent is None or self.workspace_host is None:
            raise ServiceError("workspace_contract_required")
        if intent.phase == "ready":
            ready = await self.workspace_prepared(run_id)
            if ready is None:
                raise ServiceError("facts_corrupt")
            return cast(PeerWorkspaceSnapshot, ready)

        async def source(conn: AsyncConnection) -> DeliveryClaim:
            execution = await self._execution_for_run(conn, run_id)
            self._workspace_producer(run_id)
            _, _, claim = await self._authority(conn, execution)
            return cast(DeliveryClaim, claim)

        claim = await self.store.work_read(source)
        binding, evidence = await self.workspace_host.complete_preparation(
            run_id, claim.delivery.grant, intent,
        )

        async def save(conn: AsyncConnection) -> PeerWorkspaceSnapshot:
            current_claim = await source(conn)
            record = await self._workspace_lifecycle().record_prepared(
                conn, current_claim.delivery.grant, current_claim.delivery.conversation_id,
                intent.preparation_id, evidence, binding,
            )
            await conn.execute(update(segments).where(
                segments.c.id == intent.segment_id,
            ).values(workspace=binding.model_dump(mode="json")))
            return cast(PeerWorkspaceSnapshot, await self._workspace_snapshot(
                conn, record, current_claim.delivery.grant,
            ))

        async def confirm() -> PeerWorkspaceSnapshot | None:
            return cast(PeerWorkspaceSnapshot | None, await self.workspace_prepared(run_id))

        return cast(PeerWorkspaceSnapshot, await self.store.work_write(save, confirm))

    async def authorize_preparation_tool_in_transaction(
        self: Any, conn: AsyncConnection, scope: SessionToolScope,
        invocation: Invocation, spec: ToolSpec,
    ) -> bool:
        """Check the fixed pending call without requiring a live _CALL record.

        Approval policy rechecks use a read-only awaiting scope. This check
        grants no producer authority; actual execution retains native fences.
        """
        authority = await self._scope_authority(conn, scope)
        if authority is None:
            return False
        child_host = getattr(self, "child_workspaces", None)
        if child_host is not None and await child_host.preparation_tool_allowed_in_transaction(
            conn, scope, invocation, spec,
        ):
            scope.check()
            return True
        execution = await self._execution_for_run(conn, scope.run_id)
        segment, _, claim = await self._run_authority(conn, scope.run_id, execution)
        record = await self._workspace_record(conn, segment, claim.delivery.grant)
        if record is None or record.intent.phase != "pending":
            return False
        root_run = await conn.scalar(select(turns.c.run_id).where(
            turns.c.id == execution["turn_id"],
        ))
        if (root_run != scope.run_id or record.intent.run_id != scope.run_id
                or invocation.run_id != scope.run_id or invocation.name != spec.name
                or invocation.tool_hash != spec.fingerprint or self.workspace_host is None):
            raise ServiceError("permission_denied", 403)
        if not await self.workspace_host.preparation_tool_allowed(
            conn, scope, record.intent, invocation, spec,
        ):
            raise ServiceError("permission_denied", 403)
        await self._scope_authority(conn, scope)
        scope.check()
        return True

    async def authorize_model_ready_in_transaction(
        self: Any, conn: AsyncConnection, scope: SessionToolScope,
    ) -> None:
        """Model-only ready gate, borrowing the caller's current transaction."""
        authority = await self._scope_authority(conn, scope)
        if authority is None:
            return
        child_host = getattr(self, "child_workspaces", None)
        if child_host is not None:
            child = await child_host.for_run_in_transaction(conn, scope)
            if child is not None:
                await child_host.require_prepared_in_transaction(conn, scope, child)
        execution = await self._execution_for_run(conn, scope.run_id)
        planning_gate = getattr(self, "work_mode_planning_model_in_transaction", None)
        if planning_gate is not None:
            await planning_gate(conn, scope)
        consumer_gate = getattr(self, "authorize_workspace_consumer_model_in_transaction", None)
        if consumer_gate is not None:
            await consumer_gate(conn, scope)
        segment, _, claim = await self._run_authority(conn, scope.run_id, execution)
        if claim.delivery.id.startswith("peer-notice-"):
            steps = await conn.scalar(select(func.count()).select_from(run_events).where(
                run_events.c.run_id == scope.run_id, run_events.c.kind == "model_start",
            ))
            if (steps or 0) >= 4:
                raise ServiceError("step_limit")
        record = await self._workspace_record(conn, segment, claim.delivery.grant)
        if record is not None and record.intent.phase != "ready":
            recovery = await self.collaboration.workspace_recovery.context_in_transaction(
                conn, scope.run_id,
            )
            if recovery is None:
                raise ServiceError("workspace_contract_required")
        scope.check()

    async def authorize_workspace_model_request(self: Any, run_id: str) -> None:
        # Model sampling never uses the pending-preparation scope exemption.
        async def check(conn: AsyncConnection) -> None:
            execution = await self._execution_for_run(conn, run_id)
            if execution is None:
                return
            segment, _, claim = await self._run_authority(conn, run_id, execution)
            record = await self._workspace_record(conn, segment, claim.delivery.grant)
            if record is not None and record.intent.phase != "ready":
                recovery = await self.collaboration.workspace_recovery.context_in_transaction(
                    conn, run_id,
                )
                if recovery is None:
                    raise ServiceError("workspace_contract_required")

        await self.store.work_read(check)

    async def settle_workspace_preparation(self: Any, run_id: str) -> None:
        """A terminal Run cannot leave a retryable pending copy behind."""
        from krim_agent.storage.models import runs

        async def settle(conn: AsyncConnection) -> None:
            row = (await conn.execute(select(runs.c.status, runs.c.code).where(
                runs.c.id == run_id,
            ))).mappings().first()
            if row is None or row["status"] not in {
                "completed", "failed", "aborted", "interrupted",
            }:
                return
            execution = await self._execution_for_run(conn, run_id)
            if execution is None:
                return
            record = await self._workspace_lifecycle().for_segment(conn, execution["segment_id"])
            if (record is None or record.intent.phase != "pending"
                    or record.intent.run_id != run_id):
                return
            # No restart/cancel path can prove an unfinished bootstrap made no
            # filesystem change. Keep it unknown and retain the copy for review.
            await self._workspace_lifecycle().fail_preparation(
                conn, record.intent.preparation_id, run_id=run_id,
                expected_revision=record.revision, unknown=True,
            )

        await self.store.work_write(settle, _none)

    async def before_workspace_effect_in_transaction(
        self: Any, conn: AsyncConnection, scope: Any, invocation: Any, spec: Any,
    ) -> None:
        execution = await self._execution_for_run(conn, scope.run_id)
        if execution is None:
            return
        if await self.collaboration.workspace_recovery.authorize_tool_in_transaction(
            conn, scope, invocation, spec,
        ):
            return
        child_host = getattr(self, "child_workspaces", None)
        if child_host is not None:
            child = await child_host.for_run_in_transaction(conn, scope)
            if child is not None:
                if await child_host.preparation_tool_allowed_in_transaction(
                    conn, scope, invocation, spec,
                ):
                    return
                await child_host.require_prepared_in_transaction(conn, scope, child)
                if (spec.capability in {"write", "command", "artifact"}
                        and child.target_view.access != "write"):
                    raise ServiceError("permission_denied", 403)
                # Child writes touch only its own target copy. The parent's
                # dirty/write revision advances only during explicit merge.
                return
        if spec.risk == "read" or spec.capability in {"session_read", "session_state"}:
            return
        segment, _, claim = await self._run_authority(conn, scope.run_id, execution)
        record = await self._workspace_record(conn, segment, claim.delivery.grant)
        if record is None:
            return
        if record.intent.phase == "pending":
            if (self.workspace_host is None
                    or not await self.workspace_host.preparation_tool_allowed(
                        conn, scope, record.intent, invocation, spec,
                    )):
                raise ServiceError("permission_denied", 403)
            return
        await self._workspace_lifecycle().mark_write(conn, record.intent.preparation_id)

    async def _artifact_context(
        self: Any, conn: AsyncConnection, grant: GrantContext, delivery_id: str,
        *, action: str, allow_retired: bool = False,
    ) -> tuple[PeerWorkspacePreparation, DeliveryClaim]:
        from . import phases

        execution = await phases.current(conn, delivery_id)
        if execution is None:
            raise ServiceError("not_found", 404)
        claim = DeliveryClaim.model_validate(execution["claim"])
        source = claim.delivery.grant
        await self._check_grant_chain(conn, source)
        segment = (await conn.execute(select(segments).where(
            segments.c.id == execution["segment_id"],
        ))).mappings().one()
        await self._project_identity(conn, segment["session_id"], source)
        if (grant.owner_id != source.owner_id or grant.workspace_id != source.workspace_id
                or grant.project_id != source.project_id):
            raise ServiceError("permission_denied", 403)
        await self._check_workspace_reader(conn, grant, source)
        if grant.requester.kind != "human":
            from krim_agent.tools.pipeline import _CALL

            call = _CALL.get()
            if call is None:
                raise ServiceError("permission_denied", 403)
            current = await self._execution_for_run(conn, call.invocation.run_id)
            if current is None or current["delivery_id"] != delivery_id:
                raise ServiceError("permission_denied", 403)
            self._producer_fence(call.invocation.run_id, delivery_id, completion=False)
        consumer_resolver = getattr(self, "resolve_workspace_consumer_source_in_transaction", None)
        if consumer_resolver is not None and execution.get("phase") == 2:
            consumer = await consumer_resolver(
                conn, execution, requested_delivery_id=delivery_id,
                operation=action, allow_retired=allow_retired,
            )
            if consumer is None:
                raise ServiceError("facts_corrupt")
            return consumer.preparation, consumer.claim
        await self._workspace_lifecycle().check(
            conn, grant, claim.delivery.conversation_id, claim.delivery.target.agent_id, action,
        )
        record = await self._workspace_lifecycle().for_segment(conn, segment["id"])
        if (record is None or record.intent.grant_context_key != source.context_key()
                or record.intent.agent_id != claim.delivery.target.agent_id):
            raise ServiceError("workspace_contract_required")
        allowed_phases = {"ready", "retired"} if allow_retired else {"ready"}
        if record.intent.phase not in allowed_phases:
            raise ServiceError("workspace_contract_required")
        return cast(PeerWorkspacePreparation, record), claim

    async def collect_workspace_artifact(
        self: Any, grant: GrantContext, delivery_id: str, *, request_key: str,
        expected_preparation_revision: int,
    ) -> PeerWorkspaceArtifact:
        async def initial(conn: AsyncConnection) -> tuple[Any, Any]:
            record, claim = await self._artifact_context(conn, grant, delivery_id, action="collect")
            if record.revision != expected_preparation_revision:
                raise ServiceError("revision_conflict")
            return record, claim

        original, claim = await self.store.work_read(initial)
        expected_write_revision = original.last_write_revision

        async def load() -> PeerWorkspaceSnapshot:
            async def read(conn: AsyncConnection) -> PeerWorkspaceSnapshot:
                record, current_claim = await self._artifact_context(
                    conn, grant, delivery_id, action="collect",
                )
                if (record.intent.identity != original.intent.identity
                        or record.last_write_revision != expected_write_revision):
                    raise ServiceError("revision_conflict")
                return cast(PeerWorkspaceSnapshot, await self._workspace_snapshot(
                    conn, record, current_claim.delivery.grant,
                ))
            return cast(PeerWorkspaceSnapshot, await self.store.work_read(read))

        async def authorize(
            action: str, snapshot: PeerWorkspaceSnapshot, digest: str | None,
        ) -> None:
            if action != "collect":
                raise ServiceError("permission_denied", 403)
            await self.authorizer.recheck(grant)

        sandbox = self.application.sandbox
        if sandbox is None:
            raise ServiceError("workspace_contract_required")
        actor = self.collaboration.resolve_principal(grant.principal.principal_id)
        port = SandboxWorkspaceReader(sandbox, actor)
        patch = await PeerWorkspaceArtifacts(port, load=load, authorize=authorize).collect()
        recovery_baseline = None
        recovery_from_action = None
        recovery_kind = None

        async def latest_partial(conn: AsyncConnection) -> Any:
            from .lifecycle_models import peer_workspace_artifacts

            row = (await conn.execute(select(actions.c.id).join(
                peer_workspace_artifacts,
                peer_workspace_artifacts.c.id == actions.c.artifact_id,
            ).where(
                actions.c.preparation_id == original.intent.preparation_id,
                actions.c.kind == "integrate", actions.c.state.in_(("failed", "unknown")),
                (peer_workspace_artifacts.c.patch["format"].as_string().is_(None)
                 | (peer_workspace_artifacts.c.patch["format"].as_string()
                    != "peer-child-artifact/1")),
            ).order_by(actions.c.created_at.desc()).limit(1))).scalar_one_or_none()
            if row is None:
                return None
            context = await self.workspace_action_context_in_transaction(conn, action_id=row)
            if context is not None and context.action.state == "unknown":
                from krim_agent.storage.peer_workspace_models import peer_workspace_preparations

                marker = await conn.scalar(select(peer_workspace_preparations.c.receipt).where(
                    peer_workspace_preparations.c.id == original.intent.preparation_id,
                ))
                if (not isinstance(marker, dict) or marker.get("closed_action_id") != row):
                    raise ServiceError("execution_unknown")
            return context

        previous = await self.store.work_read(latest_partial)
        if (previous is not None and (previous.action.state == "unknown"
                or previous.action.outcome is not None and previous.action.outcome.applied)):
            from krim_agent.collaboration.workspaces.remainder import verified_remainder
            from krim_agent.subagents.workspace import capture_current_baseline

            old_baseline = previous.artifact.recovery_baseline or original.intent.baseline
            if grant.project_id is None:
                raise ServiceError("workspace_contract_required")
            current = await capture_current_baseline(
                port, old_baseline, input_version=old_baseline.input_version + 1,
            )
            expected = None
            if previous.action.state == "failed" and previous.action.outcome is not None:
                try:
                    _, expected = verified_remainder(
                        old_baseline, previous.artifact.patch, previous.action.outcome, current,
                    )
                except ServiceError as error:
                    if error.code not in {"input_revision_conflict", "artifact_conflict"}:
                        raise
            recovery_baseline = current
            assignment = original.intent.assignment.model_copy(update={
                "baseline_fingerprint": recovery_baseline.fingerprint,
                "input_version": recovery_baseline.input_version,
            })
            fresh = await WorkspaceIsolation(port).collect(assignment, recovery_baseline)
            # A changed source/copy needs a new full review of today's diff,
            # not a retry of the old patch. It still receives a new artifact,
            # fresh CAS baseline and explicit action approval before mutation.
            recovery_kind = ("remaining" if expected is not None
                             and fresh.fingerprint == expected.fingerprint else "review_current")
            patch = fresh
            recovery_from_action = previous.action.id
            await load()

        # The durable launch can predate Run admission; use the actual Turn map.
        async def save_with_run(conn: AsyncConnection) -> PeerWorkspaceArtifact:
            record, current_claim = await self._artifact_context(
                conn, grant, delivery_id, action="collect",
            )
            if record.intent.identity != original.intent.identity:
                raise ServiceError("revision_conflict")
            from . import phases

            row = await phases.current(conn, delivery_id)
            if row is None:
                raise ServiceError("facts_corrupt")
            if row.get("phase") == 2:
                consumer = await self.resolve_workspace_consumer_source_in_transaction(
                    conn, row, requested_delivery_id=delivery_id, operation="collect",
                )
                if consumer is None:
                    raise ServiceError("facts_corrupt")
                row = consumer.phase
            run_id = row["run_id"]
            if run_id is None:
                raise ServiceError("workspace_busy")
            result = await self._workspace_lifecycle().save_artifact(
                conn, record.intent.preparation_id, request_key=request_key, source_run_id=run_id,
                expected_write_revision=expected_write_revision, patch=patch,
                recovery_baseline=recovery_baseline, recovery_from_action_id=recovery_from_action,
                recovery_kind=recovery_kind,
            )
            return cast(PeerWorkspaceArtifact, result)

        return cast(PeerWorkspaceArtifact, await self.store.work_write(save_with_run, _none))

    async def artifact_operation(
        self: Any, grant: GrantContext, delivery_id: str, request: PeerWorkspaceActionRequest,
    ) -> PeerWorkspaceAction:
        async def begin(conn: AsyncConnection) -> PeerWorkspaceAction:
            record, _ = await self._artifact_context(
                conn, grant, delivery_id, action="read", allow_retired=True,
            )
            from .workspace_lifecycle import _action

            prior = (await conn.execute(select(actions).where(
                actions.c.preparation_id == record.intent.preparation_id,
                actions.c.request_key == request.request_key,
            ))).mappings().first()
            if prior is not None:
                action = _action(prior)
                if (action.request != request
                        or GrantContext.model_validate(prior["grant"]).context_key()
                        != grant.context_key()):
                    raise ServiceError("key_conflict")
                return action
            await self._artifact_context(conn, grant, delivery_id, action=request.kind)
            action, _execute = await self._workspace_lifecycle().begin_action(
                conn, record.intent.preparation_id, request, grant=grant,
            )
            return cast(PeerWorkspaceAction, action)

        action = await self.store.work_write(begin, _none)
        if action.state != "accepted":
            return cast(PeerWorkspaceAction, action)
        if self.workspace_host is None:
            raise ServiceError("workspace_contract_required")
        # This host method only idempotently ensures the SAME grant-bound Run.
        # It may not dispatch a second write for an already accepted action.
        scheduled = await self.workspace_host.start_artifact_action(grant, action)
        if (scheduled.id != action.id or scheduled.request != request
                or scheduled.preparation_id != action.preparation_id):
            raise ServiceError("facts_corrupt")
        await self.authorizer.recheck(grant)
        return cast(PeerWorkspaceAction, scheduled)

    async def workspace_action_context_in_transaction(
        self: Any, conn: AsyncConnection, *, action_id: str | None = None,
        run_id: str | None = None, turn_id: str | None = None,
    ) -> PeerWorkspaceActionContext | None:
        context = await self._workspace_lifecycle().action_context(
            conn, action_id=action_id, run_id=run_id, turn_id=turn_id,
        )
        if context is None:
            return None
        await self._check_grant_chain(conn, context.source_grant)
        await self._workspace_lifecycle().check(
            conn, context.requesting_grant, context.conversation_id,
            context.preparation.intent.agent_id, "read",
        )
        if (context.source_grant.project_id != context.requesting_grant.project_id
                or context.source_grant.owner_id != context.requesting_grant.owner_id
                or context.preparation.intent.grant_context_key
                != context.source_grant.context_key()):
            raise ServiceError("permission_denied", 403)
        segment = (await conn.execute(select(segments).where(
            segments.c.id == context.preparation.intent.segment_id,
        ))).mappings().one()
        await self._project_identity(conn, segment["session_id"], context.source_grant)
        if context.preparation.intent.phase == "ready":
            await self._workspace_snapshot(conn, context.preparation, context.source_grant)
        elif context.action.state == "accepted":
            raise ServiceError("workspace_unavailable")
        child = getattr(context.artifact, "child_workspace", None)
        if child is not None:
            host = getattr(self, "child_workspaces", None)
            if host is None:
                raise ServiceError("workspace_contract_required")
            await host.check_artifact_in_transaction(conn, context)
        await self._check_grant_chain(conn, context.requesting_grant)
        return cast(PeerWorkspaceActionContext, context)

    async def _workspace_action_facts_in_transaction(
        self: Any, conn: AsyncConnection, run_id: str,
    ) -> dict[str, Any]:
        execution = await self._execution_for_run(conn, run_id)
        if execution is None:
            return {}
        segment, _, claim = await self._run_authority(conn, run_id, execution)
        record = await self._workspace_lifecycle().for_segment(conn, segment["id"])
        if record is None:
            return {}
        rows = (await conn.execute(select(actions).where(
            actions.c.preparation_id == record.intent.preparation_id,
        ).order_by(actions.c.created_at.desc()).limit(20))).mappings().all()
        facts = []
        for row in rows:
            context = await self.workspace_action_context_in_transaction(
                conn, action_id=row["id"],
            )
            if context is None:
                continue
            if context.source_grant.context_key() != claim.delivery.grant.context_key():
                raise ServiceError("permission_denied", 403)
            facts.append(context.action.model_dump(mode="json"))
        return {"host_operation": "workspace_action_history",
                "preparation_id": record.intent.preparation_id,
                "preparation_revision": record.revision, "actions": facts,
                "replay_forbidden": True}

    async def workspace_action_facts(self: Any, run_id: str) -> dict[str, Any]:
        return cast(dict[str, Any], await self.store.work_read(
            lambda conn: self._workspace_action_facts_in_transaction(conn, run_id),
        ))

    async def workspace_action(
        self: Any, grant: GrantContext, action_id: str,
    ) -> PeerWorkspaceAction:
        async def read(conn: AsyncConnection) -> PeerWorkspaceAction:
            from .workspace_lifecycle import _action

            row = (await conn.execute(select(actions).where(
                actions.c.id == action_id,
            ))).mappings().first()
            if row is None:
                raise ServiceError("not_found", 404)
            record = await self._workspace_lifecycle().get_preparation(
                conn, row["preparation_id"],
            )
            segment = (await conn.execute(select(segments).where(
                segments.c.id == record.intent.segment_id,
            ))).mappings().one()
            from krim_agent.storage.collaboration_execution_models import execution_threads

            conversation_id = await conn.scalar(select(execution_threads.c.conversation_id).where(
                execution_threads.c.id == segment["thread_id"],
            ))
            if grant.project_id != record.intent.assignment.source_project_id:
                raise ServiceError("permission_denied", 403)
            await self._workspace_lifecycle().check(
                conn, grant, conversation_id, record.intent.agent_id, "read",
            )
            return _action(row)

        return cast(PeerWorkspaceAction, await self.store.work_read(read))


async def _none() -> None:
    return None
