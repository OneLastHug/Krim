"""Transaction-only peer copy facts; host hooks retain all execution authority.

Every method borrows the caller's current transaction. No method starts a run,
executes a command, performs filesystem I/O, or treats a DTO as stop evidence.
"""
from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from typing import Any, Literal

from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from krim_agent.collaboration.contracts import GrantContext, WorkspaceBinding
from krim_agent.contracts import ServiceError, encoded, fingerprint
from krim_agent.storage.collaboration_execution_models import execution_segments as segments
from krim_agent.storage.collaboration_execution_models import execution_threads as threads
from krim_agent.storage.models import sessions, turns
from krim_agent.subagents.workspace import IntegrationOutcome, WorkspaceBaseline, WorkspacePatch

from .lifecycle_models import peer_workspace_actions as actions
from .lifecycle_models import peer_workspace_artifacts as artifacts
from .lifecycle_models import peer_workspace_preparations as preparations
from .lifecycle_models import peer_workspace_selections as selections
from .workspace import validate_peer_assignment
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
    workspace_copy_id,
    workspace_selection_key,
)

# The host checks live grant/member/project/epoch, and writer/job quiescence for
# modifying choices or artifacts. Hooks use this connection, never nested work_*.
CheckWorkspace = Callable[[AsyncConnection, GrantContext, str, str, str], Awaitable[None]]
VerifyPreparation = Callable[
    [AsyncConnection, GrantContext, PeerWorkspaceIntent, PeerPreparationEvidence], Awaitable[None],
]


def _selection(row: Any) -> PeerWorkspaceSelection:
    return PeerWorkspaceSelection(
        id=row["id"], authority_key=row["authority_key"],
        conversation_id=row["conversation_id"], agent_id=row["agent_id"],
        revision=row["revision"],
        request=PeerWorkspaceSelectionRequest.model_validate(row["request"]),
    )


def _preparation(row: Any) -> PeerWorkspacePreparation:
    intent = PeerWorkspaceIntent.model_validate_json(encoded(row["intent"])).model_copy(update={
        "phase": row["state"], "run_id": row["run_id"],
    })
    return PeerWorkspacePreparation(
        intent=intent, revision=row["revision"],
        last_write_revision=row["last_write_revision"],
        clean_write_revision=row["clean_write_revision"],
        binding=WorkspaceBinding.model_validate(row["workspace_binding"])
        if row["workspace_binding"] is not None else None,
    )


def _artifact(row: Any) -> PeerWorkspaceArtifact:
    raw = row["patch"]
    recovery = (raw if isinstance(raw, dict)
                and raw.get("format") == "peer-remainder-artifact/1" else None)
    child = (raw if isinstance(raw, dict) and raw.get("format") == "peer-child-artifact/1"
             else None)
    patch = (child["patch"] if child is not None
             else recovery["patch"] if recovery is not None else raw)
    child_values: dict[str, Any] = {}
    if child is not None:
        from .source_views import ChildWorkspaceFacts

        child_values = {
            "child_workspace": ChildWorkspaceFacts.model_validate_json(encoded(child["workspace"])),
            "child_task_id": child["task_id"],
        }
    return PeerWorkspaceArtifact(
        id=row["id"], preparation_id=row["preparation_id"], segment_id=row["segment_id"],
        source_run_id=row["source_run_id"], write_revision=row["write_revision"],
        patch=WorkspacePatch.model_validate_json(encoded(patch)),
        recovery_baseline=(WorkspaceBaseline.model_validate_json(encoded(recovery["baseline"]))
                           if recovery is not None else None),
        recovery_from_action_id=recovery["from_action_id"] if recovery is not None else None,
        recovery_kind=recovery.get("recovery_kind", "remaining") if recovery is not None else None,
        **child_values,
    )


def _action(row: Any) -> PeerWorkspaceAction:
    return PeerWorkspaceAction(
        id=row["id"], preparation_id=row["preparation_id"],
        request=PeerWorkspaceActionRequest.model_validate(row["request"]),
        state=row["state"], operation_session_id=row["operation_session_id"],
        operation_turn_id=row["operation_turn_id"], operation_run_id=row["operation_run_id"],
        outcome=IntegrationOutcome.model_validate_json(encoded(row["outcome"]))
        if row["outcome"] is not None else None, removed_files=row["removed_files"],
    )


class PeerWorkspaceLifecycle:
    def __init__(
        self, *, check: CheckWorkspace, verify_preparation: VerifyPreparation,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.check, self.verify_preparation, self.clock = check, verify_preparation, clock

    async def selection(
        self, conn: AsyncConnection, grant: GrantContext, conversation_id: str, agent_id: str,
    ) -> PeerWorkspaceSelection | None:
        await self.check(conn, grant, conversation_id, agent_id, "read")
        row = (await conn.execute(select(selections).where(
            selections.c.authority_key == workspace_selection_key(grant, conversation_id),
            selections.c.conversation_id == conversation_id, selections.c.agent_id == agent_id,
        ).order_by(selections.c.revision.desc()).limit(1))).mappings().first()
        return _selection(row) if row is not None else None

    async def set_selection(
        self, conn: AsyncConnection, grant: GrantContext, conversation_id: str,
        agent_id: str, request: PeerWorkspaceSelectionRequest,
    ) -> PeerWorkspaceSelection:
        await self.check(conn, grant, conversation_id, agent_id, "read")
        authority = workspace_selection_key(grant, conversation_id)
        digest = fingerprint({
            "conversation_id": conversation_id, "agent_id": agent_id,
            "request": request.model_dump(mode="json"),
        })
        prior = (await conn.execute(select(selections).where(
            selections.c.authority_key == authority,
            selections.c.request_key == request.request_key,
        ))).mappings().first()
        if prior is not None:
            if prior["request_hash"] != digest:
                raise ServiceError("key_conflict")
            return _selection(prior)
        await self.check(conn, grant, conversation_id, agent_id, "select")
        current = await self.selection(conn, grant, conversation_id, agent_id)
        revision = current.revision if current is not None else 0
        if revision != request.expected_revision:
            raise ServiceError("revision_conflict")
        identity = "choice-" + fingerprint({"authority": authority, "request": digest})[:48]
        await conn.execute(insert(selections).values(
            id=identity, authority_key=authority, conversation_id=conversation_id,
            agent_id=agent_id, revision=revision + 1, request_key=request.request_key,
            request_hash=digest, request=request.model_dump(mode="json"), created_at=self.clock(),
        ))
        return PeerWorkspaceSelection(
            id=identity, authority_key=authority, conversation_id=conversation_id,
            agent_id=agent_id, revision=revision + 1, request=request,
        )

    async def create_preparation(
        self, conn: AsyncConnection, grant: GrantContext, conversation_id: str,
        intent: PeerWorkspaceIntent,
    ) -> PeerWorkspacePreparation:
        await self.check(conn, grant, conversation_id, intent.agent_id, "prepare")
        if (intent.phase != "pending" or intent.run_id is not None
                or intent.grant_context_key != grant.context_key()
                or intent.assignment.source_project_id != grant.project_id):
            raise ServiceError("permission_denied", 403)
        prior = (await conn.execute(select(preparations).where(
            preparations.c.segment_id == intent.segment_id,
        ))).mappings().first()
        if prior is not None:
            saved = _preparation(prior)
            if saved.intent.identity != intent.identity:
                raise ServiceError("input_revision_conflict")
            return saved
        segment = (await conn.execute(select(
            segments.c.grant, segments.c.agent, threads.c.conversation_id, threads.c.agent_id,
        ).select_from(segments.join(threads, segments.c.thread_id == threads.c.id)).where(
            segments.c.id == intent.segment_id,
        ))).mappings().first()
        if (segment is None or segment["conversation_id"] != conversation_id
                or segment["agent_id"] != intent.agent_id
                or GrantContext.model_validate(segment["grant"]).context_key()
                != grant.context_key()
                or intent.workspace_agent_id != workspace_copy_id(
                    segment_id=intent.segment_id, grant=grant,
                    selection_revision=intent.selection_revision, environment=intent.environment,
                )):
            raise ServiceError("permission_denied", 403)
        selection = await self.selection(conn, grant, conversation_id, intent.agent_id)
        if ((selection.id if selection is not None else None) != intent.selection_id
                or (selection.revision if selection is not None else 0)
                != intent.selection_revision):
            raise ServiceError("revision_conflict")
        validate_peer_assignment(
            intent.assignment, intent.baseline,
            project_id=intent.assignment.source_project_id,
            workspace_agent_id=intent.workspace_agent_id,
        )
        now = self.clock()
        await conn.execute(insert(preparations).values(
            id=intent.preparation_id, segment_id=intent.segment_id,
            selection_id=intent.selection_id, selection_revision=intent.selection_revision,
            agent_id=intent.agent_id, workspace_agent_id=intent.workspace_agent_id,
            authority_key=grant.context_key(), grant=grant.model_dump(mode="json"),
            intent=intent.model_dump(mode="json"), state="pending", revision=1,
            last_write_revision=0, clean_write_revision=None, created_at=now, updated_at=now,
        ))
        return PeerWorkspacePreparation(intent=intent, revision=1, last_write_revision=0)

    async def get_preparation(
        self, conn: AsyncConnection, preparation_id: str,
    ) -> PeerWorkspacePreparation:
        row = (await conn.execute(select(preparations).where(
            preparations.c.id == preparation_id,
        ))).mappings().first()
        if row is None:
            raise ServiceError("not_found", 404)
        return _preparation(row)

    async def for_segment(
        self, conn: AsyncConnection, segment_id: str,
    ) -> PeerWorkspacePreparation | None:
        row = (await conn.execute(select(preparations).where(
            preparations.c.segment_id == segment_id,
        ))).mappings().first()
        return _preparation(row) if row is not None else None

    async def bind_run(
        self, conn: AsyncConnection, preparation_id: str, run_id: str,
    ) -> PeerWorkspacePreparation:
        current = await self.get_preparation(conn, preparation_id)
        if current.intent.run_id not in {None, run_id} or current.intent.phase != "pending":
            if current.intent.run_id == run_id and current.intent.phase == "ready":
                return current
            raise ServiceError("revision_conflict")
        session_id = await conn.scalar(select(segments.c.session_id).where(
            segments.c.id == current.intent.segment_id,
        ))
        actual_session = await conn.scalar(select(turns.c.session_id).where(
            turns.c.run_id == run_id,
        ))
        if session_id is None or actual_session != session_id:
            raise ServiceError("permission_denied", 403)
        if current.intent.run_id is None:
            await conn.execute(update(preparations).where(
                preparations.c.id == preparation_id, preparations.c.revision == current.revision,
            ).values(run_id=run_id, revision=current.revision + 1, updated_at=self.clock()))
        return await self.get_preparation(conn, preparation_id)

    async def record_prepared(
        self, conn: AsyncConnection, grant: GrantContext, conversation_id: str,
        preparation_id: str, evidence: PeerPreparationEvidence, binding: WorkspaceBinding,
    ) -> PeerWorkspacePreparation:
        current = await self.get_preparation(conn, preparation_id)
        intent = current.intent
        await self.check(conn, grant, conversation_id, intent.agent_id, "prepare")
        if (intent.run_id != evidence.run_id or grant.context_key() != intent.grant_context_key
                or intent.phase not in {"pending", "ready"}):
            raise ServiceError("permission_denied", 403)
        await self.verify_preparation(conn, grant, intent, evidence)
        if (binding.mode != "isolated" or binding.project_id != grant.project_id
                or binding.project_workspace_id != grant.project_id
                or binding.baseline_fingerprint != intent.baseline.fingerprint
                or binding.access != intent.access):
            raise ServiceError("input_revision_conflict")
        if intent.phase == "ready":
            if current.binding != binding:
                raise ServiceError("target_binding_changed")
            return current
        await conn.execute(update(preparations).where(
            preparations.c.id == preparation_id, preparations.c.revision == current.revision,
        ).values(state="ready", workspace_binding=binding.model_dump(mode="json"),
                 receipt=evidence.model_dump(mode="json"), clean_write_revision=0,
                 revision=current.revision + 1, updated_at=self.clock()))
        return await self.get_preparation(conn, preparation_id)

    async def fail_preparation(
        self, conn: AsyncConnection, preparation_id: str, *,
        run_id: str, expected_revision: int, unknown: bool,
    ) -> PeerWorkspacePreparation:
        current = await self.get_preparation(conn, preparation_id)
        state = "unknown" if unknown else "failed"
        if current.intent.phase == state and current.intent.run_id == run_id:
            return current
        if (current.intent.phase != "pending" or current.intent.run_id != run_id
                or current.revision != expected_revision):
            raise ServiceError("revision_conflict")
        await conn.execute(update(preparations).where(
            preparations.c.id == preparation_id, preparations.c.revision == expected_revision,
        ).values(state=state, revision=expected_revision + 1, updated_at=self.clock()))
        return await self.get_preparation(conn, preparation_id)

    async def mark_write(
        self, conn: AsyncConnection, preparation_id: str,
    ) -> int:
        current = await self.get_preparation(conn, preparation_id)
        active = await conn.scalar(select(preparations.c.active_action_id).where(
            preparations.c.id == preparation_id,
        ))
        if current.intent.phase != "ready" or active is not None:
            raise ServiceError("workspace_busy")
        revision = current.last_write_revision + 1
        await conn.execute(update(preparations).where(
            preparations.c.id == preparation_id, preparations.c.revision == current.revision,
        ).values(last_write_revision=revision, clean_write_revision=None,
                 revision=current.revision + 1, updated_at=self.clock()))
        return revision

    async def save_artifact(
        self, conn: AsyncConnection, preparation_id: str, *, request_key: str,
        source_run_id: str, expected_write_revision: int, patch: WorkspacePatch,
        recovery_baseline: WorkspaceBaseline | None = None,
        recovery_from_action_id: str | None = None,
        recovery_kind: Literal["remaining", "review_current"] | None = None,
    ) -> PeerWorkspaceArtifact:
        current = await self.get_preparation(conn, preparation_id)
        intent = current.intent
        digest = fingerprint({
            "run": source_run_id, "write_revision": expected_write_revision,
            "patch_fingerprint": patch.fingerprint,
        })
        old = (await conn.execute(select(artifacts).where(
            artifacts.c.preparation_id == preparation_id, artifacts.c.request_key == request_key,
        ))).mappings().first()
        if old is not None:
            if old["request_hash"] != digest:
                raise ServiceError("key_conflict")
            return _artifact(old)
        if (current.intent.phase != "ready"
                or current.last_write_revision != expected_write_revision):
            raise ServiceError("revision_conflict")
        session_id = await conn.scalar(select(segments.c.session_id).where(
            segments.c.id == intent.segment_id,
        ))
        actual_session = await conn.scalar(select(turns.c.session_id).where(
            turns.c.run_id == source_run_id,
        ))
        if session_id is None or actual_session != session_id:
            raise ServiceError("permission_denied", 403)
        patch_digest = fingerprint({
            "baseline": patch.baseline_fingerprint,
            "changes": [change.model_dump(mode="json") for change in patch.changes],
            "truncated": patch.truncated,
        })
        if patch.fingerprint != patch_digest:
            raise ServiceError("artifact_conflict")
        expected_baseline = intent.baseline
        if recovery_baseline is not None:
            if recovery_from_action_id is None:
                raise ServiceError("facts_corrupt")
            prior_action = await self.action_context(conn, action_id=recovery_from_action_id)
            if (prior_action is None or prior_action.action.preparation_id != preparation_id
                    or prior_action.action.request.kind != "integrate"):
                raise ServiceError("revision_conflict")
            known_partial = (prior_action.action.state == "failed"
                             and prior_action.action.outcome is not None
                             and bool(prior_action.action.outcome.applied))
            marker = await conn.scalar(select(preparations.c.receipt).where(
                preparations.c.id == preparation_id,
            ))
            closed_unknown = (prior_action.action.state == "unknown"
                              and isinstance(marker, dict)
                              and marker.get("closed_action_id") == recovery_from_action_id)
            if not known_partial and not (closed_unknown and recovery_kind == "review_current"):
                raise ServiceError("revision_conflict")
            from krim_agent.collaboration.workspaces.remainder import verified_remainder

            old_baseline = prior_action.artifact.recovery_baseline or intent.baseline
            if recovery_kind == "remaining":
                if prior_action.action.outcome is None:
                    raise ServiceError("facts_corrupt")
                _, expected_patch = verified_remainder(
                    old_baseline, prior_action.artifact.patch,
                    prior_action.action.outcome, recovery_baseline,
                )
                if expected_patch.fingerprint != patch.fingerprint:
                    raise ServiceError("artifact_conflict")
            elif recovery_kind != "review_current":
                raise ServiceError("facts_corrupt")
            expected_baseline = recovery_baseline
        elif recovery_from_action_id is not None:
            raise ServiceError("facts_corrupt")
        if (patch.baseline_fingerprint != expected_baseline.fingerprint
                or patch.directory != intent.assignment.directory
                or patch.source_project_id != intent.assignment.source_project_id
                or patch.workspace_project_id != intent.assignment.workspace_project_id
                or patch.input_version != expected_baseline.input_version or patch.truncated):
            raise ServiceError("input_revision_conflict")
        identity = "artifact-" + fingerprint({
            "preparation": preparation_id, "digest": digest, "request_key": request_key,
        })[:48]
        payload = patch.model_dump(mode="json")
        if recovery_baseline is not None:
            payload = {"format": "peer-remainder-artifact/1", "patch": payload,
                       "baseline": recovery_baseline.model_dump(mode="json"),
                       "from_action_id": recovery_from_action_id,
                       "recovery_kind": recovery_kind}
        await conn.execute(insert(artifacts).values(
            id=identity, preparation_id=preparation_id, segment_id=intent.segment_id,
            source_run_id=source_run_id, write_revision=expected_write_revision,
            request_key=request_key, request_hash=digest, patch=payload,
            patch_fingerprint=patch.fingerprint, created_at=self.clock(),
        ))
        return PeerWorkspaceArtifact(
            id=identity, preparation_id=preparation_id, segment_id=intent.segment_id,
            source_run_id=source_run_id, write_revision=expected_write_revision, patch=patch,
            recovery_baseline=recovery_baseline, recovery_from_action_id=recovery_from_action_id,
            recovery_kind=recovery_kind,
        )

    async def save_child_artifact(
        self, conn: AsyncConnection, preparation_id: str, *, request_key: str,
        child_task_id: str, source_run_id: str, child_workspace: Any,
        expected_write_revision: int, patch: WorkspacePatch,
    ) -> PeerWorkspaceArtifact:
        current = await self.get_preparation(conn, preparation_id)
        facts = child_workspace
        if (current.intent.phase != "ready" or current.binding is None
                or current.last_write_revision != expected_write_revision
                or facts.source_view.preparation_id != preparation_id
                or facts.source_view.segment_id != current.intent.segment_id
                or facts.assignment.mode != "isolated_write" or facts.assignment is None
                or facts.baseline is None or patch.directory != facts.assignment.directory
                or patch.baseline_fingerprint != facts.baseline.fingerprint
                or patch.source_project_id != current.intent.assignment.source_project_id):
            raise ServiceError("input_revision_conflict")
        from .workspace import PeerWorkspaceSnapshot

        # Validate hash/path/change shape without pretending the child copy is
        # the top-level peer assignment.
        verifier = PeerWorkspaceSnapshot(
            agent_id=facts.target_view.agent_id, binding=current.binding,
            assignment=facts.assignment, baseline=facts.baseline,
            environment_revision=facts.source_view.environment_revision,
            authority_key=current.intent.grant_context_key,
        )
        verifier.check_patch(patch)
        digest = fingerprint({"request_key": request_key, "child_task_id": child_task_id,
                              "source_run_id": source_run_id, "facts": facts.identity,
                              "patch": patch.fingerprint,
                              "write_revision": expected_write_revision})
        prior = (await conn.execute(select(artifacts).where(
            artifacts.c.preparation_id == preparation_id, artifacts.c.request_key == request_key,
        ))).mappings().first()
        if prior is not None:
            if prior["request_hash"] != digest:
                raise ServiceError("key_conflict")
            return _artifact(prior)
        identity = "artifact-" + fingerprint({
            "preparation": preparation_id, "request": digest,
        })[:48]
        envelope = {"format": "peer-child-artifact/1", "patch": patch.model_dump(mode="json"),
                    "workspace": facts.model_dump(mode="json"), "task_id": child_task_id}
        await conn.execute(insert(artifacts).values(
            id=identity, preparation_id=preparation_id, segment_id=current.intent.segment_id,
            source_run_id=source_run_id, write_revision=expected_write_revision,
            request_key=request_key, request_hash=digest, patch=envelope,
            patch_fingerprint=patch.fingerprint, created_at=self.clock(),
        ))
        row = (await conn.execute(select(artifacts).where(
            artifacts.c.id == identity,
        ))).mappings().one()
        return _artifact(row)

    async def begin_action(
        self, conn: AsyncConnection, preparation_id: str, request: PeerWorkspaceActionRequest,
        *, grant: GrantContext,
    ) -> tuple[PeerWorkspaceAction, bool]:
        current = await self.get_preparation(conn, preparation_id)
        digest = fingerprint(request.model_dump(mode="json"))
        prior = (await conn.execute(select(actions).where(
            actions.c.preparation_id == preparation_id,
            actions.c.request_key == request.request_key,
        ))).mappings().first()
        if prior is not None:
            if (prior["request_hash"] != digest
                    or GrantContext.model_validate(prior["grant"]).context_key()
                    != grant.context_key()):
                raise ServiceError("key_conflict")
            return _action(prior), False
        artifact = (await conn.execute(select(artifacts).where(
            artifacts.c.id == request.artifact_id,
            artifacts.c.preparation_id == preparation_id,
        ))).mappings().first()
        active = await conn.scalar(select(preparations.c.active_action_id).where(
            preparations.c.id == preparation_id,
        ))
        if (current.intent.phase != "ready" or active is not None
                or current.last_write_revision != request.expected_write_revision):
            raise ServiceError("workspace_busy")
        if (artifact is None or artifact["write_revision"] != request.expected_write_revision
                or artifact["patch_fingerprint"] != request.expected_patch_fingerprint):
            raise ServiceError("artifact_conflict")
        identity = "action-" + fingerprint({"preparation": preparation_id, "request": digest})[:48]
        now = self.clock()
        await conn.execute(insert(actions).values(
            id=identity, preparation_id=preparation_id, artifact_id=request.artifact_id,
            kind=request.kind, request_key=request.request_key, request_hash=digest,
            request=request.model_dump(mode="json"), state="accepted",
            grant=grant.model_dump(mode="json"), created_at=now, updated_at=now,
        ))
        await conn.execute(update(preparations).where(
            preparations.c.id == preparation_id, preparations.c.revision == current.revision,
        ).values(active_action_id=identity, revision=current.revision + 1, updated_at=now))
        return PeerWorkspaceAction(
            id=identity, preparation_id=preparation_id, request=request, state="accepted",
        ), True

    async def bind_action_turn(
        self, conn: AsyncConnection, action_id: str, session_id: str, turn_id: str,
    ) -> PeerWorkspaceAction:
        row = (await conn.execute(select(actions).where(
            actions.c.id == action_id,
        ))).mappings().one()
        action = _action(row)
        if action.operation_turn_id is not None:
            if (action.operation_session_id, action.operation_turn_id) != (session_id, turn_id):
                raise ServiceError("revision_conflict")
            return action
        if action.state != "accepted":
            raise ServiceError("execution_unknown")
        grant = GrantContext.model_validate(row["grant"])
        actual = (await conn.execute(select(
            turns.c.session_id, sessions.c.owner_id, sessions.c.workspace_id,
        ).select_from(turns.join(sessions, turns.c.session_id == sessions.c.id)).where(
            turns.c.id == turn_id,
        ))).mappings().first()
        if (actual is None or actual["session_id"] != session_id
                or actual["owner_id"] != grant.owner_id
                or actual["workspace_id"] != grant.workspace_id):
            raise ServiceError("permission_denied", 403)
        await conn.execute(update(actions).where(
            actions.c.id == action_id, actions.c.operation_turn_id.is_(None),
        ).values(operation_session_id=session_id, operation_turn_id=turn_id,
                 updated_at=self.clock()))
        updated = (await conn.execute(select(actions).where(
            actions.c.id == action_id,
        ))).mappings().one()
        return _action(updated)

    async def bind_action_run(
        self, conn: AsyncConnection, action_id: str, run_id: str,
    ) -> PeerWorkspaceAction:
        row = (await conn.execute(select(actions).where(
            actions.c.id == action_id,
        ))).mappings().one()
        action = _action(row)
        if action.operation_run_id is not None:
            if action.operation_run_id != run_id:
                raise ServiceError("revision_conflict")
            return action
        if action.state != "accepted" or action.operation_turn_id is None:
            raise ServiceError("execution_unknown")
        actual = await conn.scalar(select(turns.c.run_id).where(
            turns.c.id == action.operation_turn_id,
        ))
        if actual != run_id:
            raise ServiceError("permission_denied", 403)
        await conn.execute(update(actions).where(
            actions.c.id == action_id, actions.c.operation_run_id.is_(None),
        ).values(operation_run_id=run_id, updated_at=self.clock()))
        updated = (await conn.execute(select(actions).where(
            actions.c.id == action_id,
        ))).mappings().one()
        return _action(updated)

    async def action_context(
        self, conn: AsyncConnection, *, action_id: str | None = None,
        run_id: str | None = None, turn_id: str | None = None,
    ) -> PeerWorkspaceActionContext | None:
        if sum(item is not None for item in (action_id, run_id, turn_id)) != 1:
            raise ServiceError("invalid_input", 422)
        condition = (actions.c.id == action_id if action_id is not None else
                     actions.c.operation_run_id == run_id if run_id is not None else
                     actions.c.operation_turn_id == turn_id)
        row = (await conn.execute(select(actions).where(condition))).mappings().first()
        if row is None:
            return None
        action = _action(row)
        record = await self.get_preparation(conn, action.preparation_id)
        artifact_row = (await conn.execute(select(artifacts).where(
            artifacts.c.id == action.request.artifact_id,
            artifacts.c.preparation_id == action.preparation_id,
        ))).mappings().one()
        segment = (await conn.execute(select(segments).where(
            segments.c.id == record.intent.segment_id,
        ))).mappings().one()
        conversation_id = await conn.scalar(select(threads.c.conversation_id).where(
            threads.c.id == segment["thread_id"],
        ))
        if conversation_id is None:
            raise ServiceError("facts_corrupt")
        source_row = await conn.scalar(select(preparations.c.grant).where(
            preparations.c.id == action.preparation_id,
        ))
        return PeerWorkspaceActionContext(
            action=action, preparation=record, artifact=_artifact(artifact_row),
            source_grant=GrantContext.model_validate(source_row),
            requesting_grant=GrantContext.model_validate(row["grant"]),
            conversation_id=conversation_id,
        )

    async def finish_action(
        self, conn: AsyncConnection, action_id: str, *,
        state: str, outcome: IntegrationOutcome | None = None, removed_files: int | None = None,
    ) -> PeerWorkspaceAction:
        row = (await conn.execute(select(actions).where(
            actions.c.id == action_id,
        ))).mappings().one()
        action = _action(row)
        if state not in {"completed", "failed", "unknown"}:
            raise ServiceError("invalid_input", 422)
        if action.state != "accepted":
            if (action.state != state or action.outcome != outcome
                    or action.removed_files != removed_files):
                raise ServiceError("execution_unknown")
            return action
        current = await self.get_preparation(conn, action.preparation_id)
        active = await conn.scalar(select(preparations.c.active_action_id).where(
            preparations.c.id == action.preparation_id,
        ))
        if (active != action_id
                or current.last_write_revision != action.request.expected_write_revision):
            raise ServiceError("revision_conflict")
        artifact_row = (await conn.execute(select(artifacts).where(
            artifacts.c.id == action.request.artifact_id,
        ))).mappings().one()
        child_artifact = (isinstance(artifact_row["patch"], dict)
                          and artifact_row["patch"].get("format") == "peer-child-artifact/1")
        clean = not child_artifact and state == "completed" and (
            action.request.kind == "discard" and removed_files is not None
            or action.request.kind == "integrate" and outcome is not None
            and outcome.state == "integrated" and not outcome.skipped and not outcome.pending
        )
        if state == "completed" and not (
            action.request.kind == "integrate" and outcome is not None
            and outcome.state == "integrated"
            and outcome.patch_fingerprint == action.request.expected_patch_fingerprint
            or action.request.kind == "discard" and removed_files is not None
            and removed_files >= 0 and outcome is None
        ):
            raise ServiceError("input_revision_conflict")
        await conn.execute(update(actions).where(actions.c.id == action_id).values(
            state=state, outcome=outcome.model_dump(mode="json") if outcome is not None else None,
            removed_files=removed_files, updated_at=self.clock(),
        ))
        await conn.execute(update(preparations).where(
            preparations.c.id == action.preparation_id,
        ).values(
            active_action_id=action_id if state == "unknown" else None,
            last_write_revision=current.last_write_revision + int(
                child_artifact and outcome is not None and bool(outcome.applied)
            ),
            clean_write_revision=current.last_write_revision if clean else None,
            state="retired" if clean else current.intent.phase,
            revision=current.revision + 1, updated_at=self.clock(),
        ))
        updated = (await conn.execute(select(actions).where(
            actions.c.id == action_id,
        ))).mappings().one()
        return _action(updated)
