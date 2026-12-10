"""Authorized HTTP review facts over the existing peer workspace lifecycle.

These reads never admit a Run, collect a patch, or repeat an action. Capability
flags describe this snapshot only; every mutating endpoint still reauthorizes.
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Literal, cast

from sqlalchemy import select

from krim_agent.collaboration.contracts import DeliveryClaim, GrantContext
from krim_agent.collaboration.work_modes import current_user_preference
from krim_agent.contracts import ServiceError, fingerprint
from krim_agent.project_access.policy import resolve_project_access
from krim_agent.storage.collaboration_execution_models import (
    execution_continuations,
    execution_segments,
)
from krim_agent.storage.collaboration_models import collab_deliveries, collab_messages
from krim_agent.storage.peer_workspace_models import (
    peer_workspace_actions,
    peer_workspace_artifacts,
    peer_workspace_preparations,
)
from krim_agent.subagents.workspace import SandboxWorkspaceReader
from krim_agent.workspace_isolation.paths import normalize_relative_path as _relative

from . import phases
from .workspace import _file_path
from .workspace_lifecycle import _action, _artifact


async def _delivery(
    execution: Any, conn: Any, grant: GrantContext, conversation_id: str,
    agent_id: str, delivery_id: str,
    *, check_environment: bool = True,
) -> Any:
    await execution._workspace_lifecycle().check(
        conn, grant, conversation_id, agent_id, "read",
    )
    row = (await conn.execute(select(collab_deliveries).where(
        collab_deliveries.c.id == delivery_id,
        collab_deliveries.c.conversation_id == conversation_id,
        collab_deliveries.c.target_agent_id == agent_id,
    ))).mappings().first()
    if row is None:
        raise ServiceError("not_found", 404)
    member = await execution.collaboration.repository.member_in_transaction(
        conn, conversation_id, grant.requester,
    )
    message = (await conn.execute(select(collab_messages).where(
        collab_messages.c.id == row["message_id"],
    ))).mappings().one()
    if message["body"]["output_audience"]["visibility_revision"] < max(
        member["joined_visibility_revision"], grant.output_audience.visibility_revision,
    ):
        raise ServiceError("not_found", 404)
    # A fresh page read cannot revive an old/revoked execution context.
    history = await phases.history(conn, delivery_id)
    for phase in history:
        claim = DeliveryClaim.model_validate(phase["claim"])
        source = claim.delivery.grant
        if (claim.delivery.conversation_id != conversation_id
                or claim.delivery.target.agent_id != agent_id):
            raise ServiceError("permission_denied", 403)
        await execution._check_workspace_reader(
            conn, grant, source, check_environment=check_environment,
        )
        segment = (await conn.execute(select(execution_segments).where(
            execution_segments.c.id == phase["segment_id"],
        ))).mappings().one()
        await execution._project_identity(
            conn, segment["session_id"], source, check_environment=check_environment,
        )
    await execution._check_grant_chain(conn, grant, check_environment=check_environment)
    return row


async def _frozen_preparation(
    execution: Any, conn: Any, history: Any,
) -> tuple[Any, DeliveryClaim] | None:
    for phase in reversed(history):
        if phase["phase"] == 2:
            continue
        claim = DeliveryClaim.model_validate(phase["claim"])
        segment = (await conn.execute(select(execution_segments).where(
            execution_segments.c.id == phase["segment_id"],
        ))).mappings().one()
        record = await execution._workspace_record(conn, segment, claim.delivery.grant)
        if record is not None:
            return record, claim
    return None


async def _artifact_context(
    execution: Any, conn: Any, grant: GrantContext, conversation_id: str,
    delivery_id: str, artifact_id: str,
    *, check_environment: bool = True,
) -> tuple[Any, Any]:
    delivery = (await conn.execute(select(collab_deliveries).where(
        collab_deliveries.c.id == delivery_id,
        collab_deliveries.c.conversation_id == conversation_id,
    ))).mappings().first()
    if delivery is None:
        raise ServiceError("not_found", 404)
    await _delivery(
        execution, conn, grant, conversation_id, delivery["target_agent_id"], delivery_id,
        check_environment=check_environment,
    )
    if check_environment:
        preparation, claim = await execution._artifact_context(
            conn, grant, delivery_id, action="read", allow_retired=True,
        )
    else:
        frozen = await _frozen_preparation(
            execution, conn, await phases.history(conn, delivery_id),
        )
        if frozen is None:
            raise ServiceError("not_found", 404)
        preparation, claim = frozen
    row = (await conn.execute(select(peer_workspace_artifacts).where(
        peer_workspace_artifacts.c.id == artifact_id,
        peer_workspace_artifacts.c.preparation_id == preparation.intent.preparation_id,
    ))).mappings().first()
    if row is None:
        raise ServiceError("not_found", 404)
    artifact = _artifact(row)
    if (claim.delivery.conversation_id != conversation_id
            or artifact.segment_id != preparation.intent.segment_id):
        raise ServiceError("permission_denied", 403)
    await execution._check_grant_chain(conn, grant, check_environment=check_environment)
    return preparation, artifact


def _preview_index(row: Any) -> dict[str, Any]:
    state = row["state"]
    if state in {"pending", "ready"} and row["process_state"] != "running":
        state = ("stopped" if row["process_state"] in {"exited", "cancelled", "failed"}
                 else "unknown")
    return {"preview_id": row["preview_id"], "port": row["port"], "state": state}


async def execution_previews(
    execution: Any, grant: GrantContext, conversation_id: str, agent_id: str,
    delivery_id: str, run_id: str,
) -> dict[str, Any]:
    from krim_agent.storage.development_models import development_processes
    from krim_agent.storage.preview_models import preview_records

    async def read(conn: Any) -> dict[str, Any]:
        await _delivery(execution, conn, grant, conversation_id, agent_id, delivery_id,
                        check_environment=False)
        history = await phases.history(conn, delivery_id)
        if not any(phase["run_id"] == run_id for phase in history):
            raise ServiceError("not_found", 404)
        entries: list[dict[str, Any]] = []
        if grant.project_id is not None:
            rows = (await conn.execute(select(
                preview_records.c.preview_id, preview_records.c.port, preview_records.c.state,
                development_processes.c.state.label("process_state"),
            ).join(development_processes,
                   development_processes.c.process_id == preview_records.c.process_id).where(
                preview_records.c.owner_id == grant.owner_id,
                preview_records.c.project_id == grant.project_id,
                development_processes.c.owner_id == grant.owner_id,
                development_processes.c.project_id == grant.project_id,
                development_processes.c.run_id == run_id,
            ).order_by(preview_records.c.created_at.desc()).limit(100))).mappings().all()
            entries = [_preview_index(row) for row in rows]
        await execution._check_grant_chain(conn, grant, check_environment=False)
        return {"run_id": run_id, "previews": entries}

    return cast(dict[str, Any], await execution.store.work_read(read))


async def artifact_detail(
    execution: Any, grant: GrantContext, conversation_id: str,
    delivery_id: str, artifact_id: str,
) -> Any:
    async def read(conn: Any) -> Any:
        _, artifact = await _artifact_context(
            execution, conn, grant, conversation_id, delivery_id, artifact_id,
            check_environment=False,
        )
        return artifact

    return await execution.store.work_read(read)


async def artifact_file(
    execution: Any, grant: GrantContext, conversation_id: str,
    delivery_id: str, artifact_id: str, *, path: str,
    side: Literal["source", "copy"], offset: int = 0, limit: int = 65536,
) -> dict[str, Any]:
    path = _relative(path, allow_root=False)
    _file_path(path)
    if side not in {"source", "copy"} or offset < 0 or not 1 <= limit <= 65536:
        raise ServiceError("invalid_input", 422)

    async def check(conn: Any) -> tuple[Any, Any, str]:
        preparation, artifact = await _artifact_context(
            execution, conn, grant, conversation_id, delivery_id, artifact_id,
        )
        if path not in {change.path for change in artifact.patch.changes}:
            raise ServiceError("not_found", 404)
        if preparation.intent.phase != "ready":
            raise ServiceError("workspace_unavailable")
        snapshot = await execution._workspace_snapshot(conn, preparation, grant)
        child = artifact.child_workspace
        if child is not None:
            await execution.child_workspaces.check_artifact_in_transaction(
                conn, SimpleNamespace(
                    artifact=artifact, source_grant=grant, preparation=preparation,
                ),
            )
            # The child snapshot must still belong to this exact ready parent.
            if (child.source_view.preparation_id != preparation.intent.preparation_id
                    or child.source_view.segment_id != preparation.intent.segment_id
                    or child.source_view.principal_id != grant.principal.principal_id
                    or child.source_view.principal_generation != grant.principal.generation
                    or child.source_view.environment_revision
                    != preparation.intent.environment.environment_revision):
                raise ServiceError("target_binding_changed")
            directory = (child.source_view.directory if side == "source"
                         else child.target_view.directory)
        else:
            directory = "" if side == "source" else artifact.patch.directory
            if artifact.patch.directory != preparation.intent.assignment.directory:
                raise ServiceError("target_binding_changed")
        target = (directory + "/" if directory else "") + path
        identity = fingerprint({
            "snapshot": snapshot.identity,
            "preparation_revision": preparation.revision,
            "active_action_id": await conn.scalar(select(
                peer_workspace_preparations.c.active_action_id,
            ).where(peer_workspace_preparations.c.id == preparation.intent.preparation_id)),
            "write_revision": preparation.last_write_revision,
            "artifact": artifact.model_dump(mode="json"),
            "target": target,
        })
        return preparation, artifact, identity

    original, artifact, expected = await execution.store.work_read(check)
    sandbox = execution.application.sandbox
    if sandbox is None:
        raise ServiceError("workspace_unavailable")
    actor = execution.collaboration.resolve_principal(grant.principal.principal_id)
    child = artifact.child_workspace
    directory = ((child.source_view.directory if side == "source" else child.target_view.directory)
                 if child is not None else "" if side == "source" else artifact.patch.directory)
    target = (directory + "/" if directory else "") + path
    try:
        page = await SandboxWorkspaceReader(sandbox, actor).read(
            original.intent.assignment.source_project_id, target, offset=offset, limit=limit,
        )
    except ServiceError as error:
        if error.code != "not_found":
            raise
        page = None
    _, _, current = await execution.store.work_read(check)
    if current != expected:
        raise ServiceError("revision_conflict")
    # Caller identity may change while the final database read is awaiting.
    if execution.collaboration.resolve_principal(grant.principal.principal_id) != actor:
        raise ServiceError("unauthorized", 401)
    return {
        "artifact_id": artifact.id, "path": path, "side": side,
        "write_revision": original.last_write_revision,
        "patch_fingerprint": artifact.patch.fingerprint, "file": page,
    }


async def workspace_review(
    execution: Any, grant: GrantContext, conversation_id: str,
    agent_id: str, delivery_id: str | None,
) -> dict[str, Any]:
    async def read(conn: Any) -> dict[str, Any]:
        selection = await execution._workspace_lifecycle().selection(
            conn, grant, conversation_id, agent_id,
        )
        actor = execution.collaboration.resolve_principal(grant.principal.principal_id)
        errors: dict[str, str] = {}
        capabilities = {"can_approve": False, "can_select": False,
                        "can_collect": False, "can_integrate": False, "can_discard": False}
        try:
            actor.member(grant.workspace_id, approve=True)
            capabilities["can_approve"] = True
        except ServiceError as error:
            errors["can_approve"] = error.code
        try:
            actor.member(grant.workspace_id, write=True)
            await execution._workspace_lifecycle().check(
                conn, grant, conversation_id, agent_id, "select",
            )
            capabilities["can_select"] = True
        except ServiceError as error:
            if error.status not in {403, 404, 409}:
                raise
            errors["can_select"] = error.code
        execution_view: dict[str, Any] = {"current_phase": None, "phases": [],
                                          "source_run_id": None}
        source_message_id = None
        preparation = None
        artifact_views = []
        action_views = []
        preference: dict[str, Any] = {"source_message_id": None, "mode": None,
                                      "baseline_source": None,
                      "working_tree_allowed": False}
        project_access = None
        read_only_reason = None
        if grant.project_id is not None:
            access = await resolve_project_access(conn, actor, grant.project_id)
            access.require()
            project_access = access.access
        if delivery_id is not None:
            delivery = await _delivery(
                execution, conn, grant, conversation_id, agent_id, delivery_id,
                check_environment=False,
            )
            try:
                await _delivery(
                    execution, conn, grant, conversation_id, agent_id, delivery_id,
                )
            except ServiceError as error:
                if error.code != "environment_binding_changed":
                    raise
                read_only_reason = error.code
            source_message_id = delivery["message_id"]
            source_grant = GrantContext.model_validate(delivery["intent"]["grant"])
            continuation = (await conn.execute(select(execution_continuations).where(
                execution_continuations.c.delivery_id == delivery_id,
            ))).mappings().first()
            history = await phases.history(conn, delivery_id)
            for phase in history:
                segment = (await conn.execute(select(execution_segments).where(
                    execution_segments.c.id == phase["segment_id"],
                ))).mappings().one()
                role = ("consumer" if phase["phase"] == 2 else "planning"
                        if phase["phase"] == 0 and continuation is not None
                        and continuation["planner"].get("format") == "peer-work-mode-planning/1"
                        else "writer")
                source = DeliveryClaim.model_validate(phase["claim"]).delivery.grant
                frozen_copy = await execution._workspace_record(conn, segment, source)
                binding = segment["workspace"]
                execution_view["phases"].append({
                    "phase": role, "phase_index": phase["phase"],
                    "session_id": segment["session_id"], "segment_id": phase["segment_id"],
                    "turn_id": phase["turn_id"], "run_id": phase["run_id"],
                    "status": phase["status"], "is_current": bool(phase["is_current"]),
                    "mode": binding["mode"] if binding is not None else None,
                    "access": binding["access"] if binding is not None else None,
                    "baseline_source": (frozen_copy.intent.assignment.baseline_source
                                        if frozen_copy is not None else None),
                })
                if phase["is_current"]:
                    execution_view["current_phase"] = role
                if role == "writer":
                    execution_view["source_run_id"] = phase["run_id"]
            try:
                message = await execution._work_mode_message(
                    conn, source_grant, source_message_id, require_latest=False,
                )
                message = await execution.work_mode_preference_message(
                    conn, source_grant, message,
                )
                latest = await conn.scalar(select(collab_messages.c.id).where(
                    collab_messages.c.conversation_id == conversation_id,
                    collab_messages.c.topic_id == message.topic_id,
                    collab_messages.c.body["sender"]["kind"].as_string() == "human",
                    collab_messages.c.body["sender"]["id"].as_string() == message.sender.id,
                    collab_messages.c.body["origin"]["source"].as_string() == "krim",
                ).order_by(collab_messages.c.seq.desc()).limit(1))
                parsed = current_user_preference(message)
                preference = {
                    "source_message_id": message.id, "mode": parsed.mode,
                    "baseline_source": parsed.baseline_source,
                    "working_tree_allowed": (read_only_reason is None and latest == message.id
                                             and parsed.baseline_source == "working_tree"),
                }
            except ServiceError as error:
                if (error.code not in {"permission_denied", "source_changed"}
                        and error.code != read_only_reason):
                    raise
            record = None
            current = next((phase for phase in history if phase["is_current"]), None)
            if current is not None and current["phase"] == 2:
                if read_only_reason is not None:
                    frozen = await _frozen_preparation(execution, conn, history)
                    record = frozen[0] if frozen is not None else None
                else:
                    record, _ = await execution._artifact_context(
                        conn, grant, delivery_id, action="read", allow_retired=True,
                    )
            elif current is not None:
                segment = (await conn.execute(select(execution_segments).where(
                    execution_segments.c.id == current["segment_id"],
                ))).mappings().one()
                source = DeliveryClaim.model_validate(current["claim"]).delivery.grant
                record = await execution._workspace_record(conn, segment, source)
            # Only this delivery's writer preparation belongs in the review.
            preparation = None
            if record is not None:
                intent = record.intent
                preparation = {
                    "id": intent.preparation_id, "segment_id": intent.segment_id,
                    "phase": intent.phase, "revision": record.revision,
                    "run_id": intent.run_id, "binding": record.binding.model_dump(mode="json")
                    if record.binding is not None else None,
                    "directory": intent.assignment.directory,
                    "write_revision": record.last_write_revision,
                    "dirty": record.clean_write_revision != record.last_write_revision,
                    "baseline_source": intent.assignment.baseline_source,
                    "access": intent.access,
                    "active_action_id": await conn.scalar(select(
                        peer_workspace_preparations.c.active_action_id,
                    ).where(peer_workspace_preparations.c.id == intent.preparation_id)),
                }
                rows = (await conn.execute(select(peer_workspace_artifacts).where(
                    peer_workspace_artifacts.c.preparation_id == intent.preparation_id,
                ).order_by(peer_workspace_artifacts.c.created_at.desc()).limit(20))).mappings().all()
                artifact_views = [{
                    "id": row["id"], "source_run_id": row["source_run_id"],
                    "write_revision": row["write_revision"],
                    "patch_fingerprint": row["patch_fingerprint"],
                    "recovery_kind": _artifact(row).recovery_kind,
                    "recovery_from_action_id": _artifact(row).recovery_from_action_id,
                } for row in rows]
                preparation["artifacts"] = artifact_views
                action_rows = (await conn.execute(select(peer_workspace_actions).where(
                    peer_workspace_actions.c.preparation_id == intent.preparation_id,
                ).order_by(peer_workspace_actions.c.created_at.desc()).limit(20))).mappings().all()
                action_views = [_action(row).model_dump(mode="json") for row in action_rows]
                for operation in ("collect", "integrate", "discard"):
                    key = "can_" + operation
                    try:
                        if read_only_reason is not None:
                            raise ServiceError(read_only_reason)
                        actor.member(grant.workspace_id, write=True)
                        if project_access != "write":
                            raise ServiceError("project_readonly", 403)
                        await execution._artifact_context(
                            conn, grant, delivery_id, action=operation,
                        )
                        if operation != "collect" and not any(
                            artifact["write_revision"] == record.last_write_revision
                            for artifact in artifact_views
                        ):
                            raise ServiceError("workspace_unavailable")
                        capabilities[key] = True
                    except ServiceError as error:
                        if error.status not in {403, 404, 409}:
                            raise
                        errors[key] = error.code
        if read_only_reason is not None:
            capabilities = {key: False for key in capabilities}
            errors.update({key: read_only_reason for key in capabilities})
        await execution._check_grant_chain(conn, grant, check_environment=False)
        fresh_selection = await execution._workspace_lifecycle().selection(
            conn, grant, conversation_id, agent_id,
        )
        if fresh_selection != selection:
            raise ServiceError("revision_conflict")
        if execution.collaboration.resolve_principal(grant.principal.principal_id) != actor:
            raise ServiceError("unauthorized", 401)
        return {
            "read_only_reason": read_only_reason,
            "selection": selection.model_dump(mode="json") if selection is not None else None,
            "preparation": preparation, "delivery_id": delivery_id,
            "source_message_id": source_message_id,
            "execution": execution_view,
            "capabilities": {**capabilities, "blocked_reasons": errors},
            "project_access": project_access,
            "user_preference": preference, "artifacts": artifact_views, "actions": action_views,
        }

    return cast(dict[str, Any], await execution.store.work_read(read))
