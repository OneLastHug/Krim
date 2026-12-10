"""Run-owned execution authority for explicit peer artifact actions.

Control sessions are mapped before submission. Their input cannot sample a
model or acquire the ordinary Code tool surface: each call is checked against
the persisted action, artifact, project binding and affirmative outer approval.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from pydantic import JsonValue
from sqlalchemy import select, update

from krim_agent.contracts import ServiceError, fingerprint, parse_json
from krim_agent.development.contracts import OperationIdentity
from krim_agent.development.file_tools import RemoveInput, WriteInput
from krim_agent.storage.models import runs, turns
from krim_agent.storage.peer_workspace_models import peer_workspace_actions as actions
from krim_agent.storage.peer_workspace_models import peer_workspace_preparations as preparations
from krim_agent.subagents.workspace import WorkspacePort
from krim_agent.tools.core import Invocation
from krim_agent.tools.pipeline import _PRODUCER

from .action_port import DevelopmentActionPort, operation_request_digest
from .action_runner import PeerActionContext, PeerWorkspaceActionRunner


class PeerWorkspaceActionExecution:
    def __init__(self, collaboration: Any) -> None:
        self.collaboration = collaboration
        self.application = collaboration.application
        self.store = collaboration.store

    async def context_in_transaction(self, conn: Any, run_id: str) -> Any | None:
        turn = (await conn.execute(select(turns).where(
            turns.c.run_id == run_id,
        ))).mappings().first()
        if turn is None:
            return None
        row = (await conn.execute(select(actions).where(
            actions.c.operation_session_id == turn["session_id"],
        ))).mappings().first()
        if row is None:
            return None
        if (turn["request_key"] != "peer-action-turn-" + row["id"]
                or row["operation_turn_id"] not in {None, turn["id"]}
                or row["operation_run_id"] not in {None, run_id}):
            raise ServiceError("permission_denied", 403)
        execution = self.collaboration.execution
        if execution is None:
            raise ServiceError("workspace_contract_required")
        value = await execution.workspace_action_context_in_transaction(conn, action_id=row["id"])
        if value is None:
            raise ServiceError("facts_corrupt")
        await execution._project_identity(conn, turn["session_id"], value.requesting_grant)
        run = (await conn.execute(select(runs).where(runs.c.id == run_id))).mappings().one()
        if run["stop_requested"] or run["status"] not in {"running", "awaiting"}:
            raise ServiceError("run_closed")
        if value.action.state == "unknown":
            raise ServiceError("execution_unknown")
        return value

    @staticmethod
    def action_context(value: Any) -> PeerActionContext:
        intent = value.preparation.intent
        child = getattr(value.artifact, "child_workspace", None)
        baseline = (child.baseline if child is not None
                    else value.artifact.recovery_baseline or intent.baseline)
        assignment = child.assignment if child is not None else intent.assignment
        assignment = assignment.model_copy(update={
            "baseline_fingerprint": baseline.fingerprint, "input_version": baseline.input_version,
        })
        return PeerActionContext(
            action_id=value.action.id, kind=value.action.request.kind,
            preparation_id=intent.preparation_id, segment_id=intent.segment_id,
            agent_id=intent.agent_id,
            workspace_agent_id=(child.target_view.agent_id if child is not None
                                else intent.workspace_agent_id),
            project_id=intent.assignment.source_project_id,
            grant_context_key=value.requesting_grant.context_key(),
            environment_revision=intent.environment.environment_revision,
            assignment=assignment, baseline=baseline,
            patch=value.artifact.patch,
            patch_fingerprint=value.action.request.expected_patch_fingerprint,
            expected_write_revision=value.action.request.expected_write_revision,
        )

    async def authorize_scope_in_transaction(self, conn: Any, scope: Any) -> bool:
        value = await self.context_in_transaction(conn, scope.run_id)
        if value is None:
            return False
        grant = value.requesting_grant
        if (scope.actor.principal_id != grant.principal.principal_id
                or scope.actor.generation != grant.principal.generation
                or scope.project_id != grant.project_id or scope.workspace_id != grant.workspace_id
                or value.action.operation_session_id != scope.session_id
                or value.action.operation_turn_id not in {None, scope.turn_id}):
            raise ServiceError("permission_denied", 403)
        scope.check()
        return True

    async def authorize_model_ready_in_transaction(self, conn: Any, scope: Any) -> bool:
        if await self.authorize_scope_in_transaction(conn, scope):
            # A control Run executes a fixed host step and never samples a model.
            raise ServiceError("permission_denied", 403)
        return False

    def _producer(self, run_id: str) -> None:
        producer = _PRODUCER.get()
        runtime: Any = self.application.service
        if (producer is None or producer.service is not self.application.service
                or not producer.active
                or producer.run_id != run_id or producer.task.done()
                or runtime.tasks.get(run_id) is not producer.task
                or run_id in runtime._cancelled or runtime.closed):
            raise ServiceError("permission_denied", 403)

    async def _current(self, run_id: str, expected: PeerActionContext) -> Any:
        self._producer(run_id)
        value = await self.store.work_read(lambda conn: self.context_in_transaction(conn, run_id))
        if value is None or self.action_context(value) != expected:
            raise ServiceError("target_binding_changed")
        if (value.action.state == "accepted"
                and value.preparation.last_write_revision != expected.expected_write_revision):
            raise ServiceError("revision_conflict")
        if value.action.state == "accepted":
            active = await self.store.work_read(lambda conn: conn.scalar(select(
                preparations.c.active_action_id,
            ).where(preparations.c.id == expected.preparation_id)))
            if active != expected.action_id:
                raise ServiceError("revision_conflict")
        self._producer(run_id)
        return value

    @staticmethod
    def _arguments_allowed(
        action: PeerActionContext, invocation: Invocation, *, child_workspace: Any = None,
    ) -> bool:
        arguments = parse_json(invocation.arguments_json)
        if not isinstance(arguments, dict):
            return False
        if child_workspace is not None:
            from krim_agent.workspace_isolation.paths import normalize_relative_path as _relative

            path = arguments.get("path")
            if not isinstance(path, str):
                return False
            parent = child_workspace.source_view.directory
            target = child_workspace.target_view.directory
            if invocation.name in {"read", "list"}:
                if not invocation.call_id.startswith("op-wsfile-" + action.action_id + "-"):
                    return False
                for directory in (parent, target):
                    if path == directory:
                        return True
                    if path.startswith(directory + "/"):
                        relative = path[len(directory) + 1:]
                        try:
                            _relative(relative, allow_root=False)
                        except ServiceError:
                            return False
                        return not any(part in {".git", ".krim", "node_modules", ".venv"}
                                       for part in relative.split("/"))
                return False
            if action.kind == "discard" and invocation.name == "remove":
                if not path.startswith(target + "/"):
                    return False
                relative = path[len(target) + 1:]
            else:
                if not path.startswith(parent + "/"):
                    return False
                relative = path[len(parent) + 1:]
            try:
                _relative(relative, allow_root=False)
            except ServiceError:
                return False
            if any(part in {".git", ".krim"} for part in relative.split("/")):
                return False
            if action.kind != "discard":
                arguments = {**arguments, "path": relative}
        if not invocation.call_id.startswith("op-wsfile-" + action.action_id + "-"):
            return False
        if invocation.name in {"read", "list"}:
            # WorkspaceIsolation needs both source and managed-copy manifests.
            # The native path validator still rejects escapes and sensitive paths.
            return isinstance(arguments.get("path"), str)
        if invocation.name == "write" and action.kind == "integrate":
            parsed = WriteInput.model_validate(arguments)
            return any(
                change.kind in {"added", "modified"} and change.path == parsed.path
                and change.content is not None and change.content == parsed.content
                and change.base_sha256 == parsed.expected_sha256
                for change in action.patch.changes
            )
        if invocation.name == "remove":
            removal = RemoveInput.model_validate(arguments)
            if action.kind == "integrate":
                return any(change.kind == "removed" and change.path == removal.path
                           and change.base_sha256 == removal.expected_sha256
                           for change in action.patch.changes)
            directory = action.assignment.directory
            if directory is None:
                return False
            prefix = directory + "/"
            if not removal.path.startswith(prefix):
                return False
            relative = removal.path[len(prefix):]
            changed = {change.path: change for change in action.patch.changes}
            if relative in changed:
                change = changed[relative]
                return (change.kind != "removed"
                        and change.result_sha256 == removal.expected_sha256)
            return any(entry.path == relative and entry.sha256 == removal.expected_sha256
                       for entry in action.baseline.manifest)
        return False

    async def _approved(self, run_id: str, action: PeerActionContext) -> bool:
        snapshot = await self.store.snapshot(run_id)
        requests = {event.data.get("request_id"): event.data for event in snapshot.events
                    if event.kind == "approval_request"}
        for event in snapshot.events:
            if event.kind != "approval_reply":
                continue
            reply = event.data.get("reply")
            request = requests.get(event.data.get("request_id"))
            if not isinstance(reply, dict) or reply.get("allow") is not True or request is None:
                continue
            arguments = request.get("arguments")
            if (request.get("name") == "workspace_action"
                    and request.get("call_id") == "wsaction-" + action.action_id
                    and isinstance(arguments, dict)
                    and arguments.get("action_id") == action.action_id
                    and arguments.get("kind") == action.kind
                    and arguments.get("patch_fingerprint") == action.patch_fingerprint
                    and arguments.get("expected_write_revision") == action.expected_write_revision
                    and request.get("arguments_hash") == fingerprint(arguments)
                    and all(reply.get(key) == request.get(key)
                            for key in ("call_id", "tool_hash", "arguments_hash"))):
                return True
        return False

    async def authorize_tool_in_transaction(
        self, conn: Any, scope: Any, invocation: Invocation, spec: Any,
    ) -> bool:
        value = await self.context_in_transaction(conn, scope.run_id)
        if value is None:
            return False
        await self.authorize_scope_in_transaction(conn, scope)
        action = self.action_context(value)
        if (value.action.state != "accepted" or invocation.run_id != scope.run_id
                or invocation.name != spec.name or spec.fingerprint != invocation.tool_hash
                or not self._arguments_allowed(
                    action, invocation,
                    child_workspace=getattr(value.artifact, "child_workspace", None),
                )):
            raise ServiceError("permission_denied", 403)
        target = await conn.scalar(select(runs.c.target).where(runs.c.id == scope.run_id))
        frozen = next((item for item in target.get("tools", [])
                       if isinstance(item, dict) and item.get("name") == spec.name), None)
        if frozen is None or fingerprint(frozen) != spec.fingerprint:
            raise ServiceError("tool_binding_changed")
        if value.preparation.last_write_revision != action.expected_write_revision:
            raise ServiceError("revision_conflict")
        active = await conn.scalar(select(preparations.c.active_action_id).where(
            preparations.c.id == action.preparation_id,
        ))
        if active != action.action_id:
            raise ServiceError("revision_conflict")
        return True

    async def approval_projection(
        self, invocation: Invocation, data: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        value = await self.store.work_read(
            lambda conn: self.context_in_transaction(conn, invocation.run_id),
        )
        if value is None or invocation.name != "workspace_action":
            raise ServiceError("permission_denied", 403)
        action = self.action_context(value)
        from krim_agent.development.contracts import EnvironmentHandle, RunOwnership
        from krim_agent.storage.development_models import development_environments

        raw = await self.store.work_read(lambda conn: conn.scalar(select(
            development_environments.c.record,
        ).where(development_environments.c.project_id == action.project_id)))
        if raw is None:
            raise ServiceError("environment_not_ready")
        environment = EnvironmentHandle.model_validate(raw["environment"])
        ownership = RunOwnership(
            owner_id=value.requesting_grant.owner_id,
            session_id=value.action.operation_session_id, run_id=invocation.run_id,
        )
        identity = PeerWorkspaceActionRunner._identity(action, environment, ownership)
        expected = PeerWorkspaceActionRunner._display_invocation(
            action, identity, invocation.run_id,
        )
        if (invocation.call_id != expected.call_id or invocation.tool_hash != expected.tool_hash
                or invocation.arguments_json != expected.arguments_json):
            raise ServiceError("permission_denied", 403)
        return {**data, "workspace": {
            "mode": "isolated_write", "phase": "artifact_action",
            "action_id": action.action_id, "kind": action.kind,
            "directory": action.assignment.directory,
            "patch_fingerprint": action.patch_fingerprint,
            "change_count": len(action.patch.changes),
            **({"recovery_kind": value.artifact.recovery_kind,
                "from_action_id": value.artifact.recovery_from_action_id,
                "baseline_fingerprint": action.baseline.fingerprint}
               if value.artifact.recovery_kind is not None else {}),
        }}

    async def execute(
        self, *, run_id: str, executor: Any, context: Any, environment: Any,
        ownership: Any, emit: Any, approval_request: Any, resume: Any,
        budget: Any, check: Callable[[], None], operations: Any,
    ) -> bool:
        value = await self.store.work_read(lambda conn: self.context_in_transaction(conn, run_id))
        if value is None:
            return False
        action = self.action_context(value)
        await self._current(run_id, action)

        async def bind_action(conn: Any) -> None:
            current = await self.context_in_transaction(conn, run_id)
            if current is None or current.action.id != action.action_id:
                raise ServiceError("permission_denied", 403)
            actual_turn = await conn.scalar(select(turns.c.id).where(turns.c.run_id == run_id))
            await conn.execute(update(actions).where(actions.c.id == action.action_id).values(
                operation_turn_id=actual_turn, operation_run_id=run_id,
            ))

        async def confirm_binding() -> None:
            return None

        await self.store.work_write(bind_action, confirm_binding)
        if (ownership.session_id != value.action.operation_session_id
                or ownership.run_id != run_id or environment.project_id != action.project_id
                or ownership.owner_id != value.requesting_grant.owner_id):
            raise ServiceError("permission_denied", 403)
        service = self

        async def scope_approval(identity: OperationIdentity, invocation: Invocation) -> bool:
            await service._current(run_id, action)
            arguments = parse_json(invocation.arguments_json)
            if not isinstance(arguments, dict):
                return False
            if (identity.environment != environment or identity.ownership != ownership
                    or identity.call_id != invocation.call_id
                    or identity.operation_id != invocation.call_id
                    or identity.request_digest != operation_request_digest(
                        invocation.name, arguments, invocation.tool_hash,
                    ) or not service._arguments_allowed(
                        action, invocation,
                        child_workspace=getattr(value.artifact, "child_workspace", None),
                    )):
                return False
            return await service._approved(run_id, action)

        native_port = DevelopmentActionPort(
            executor=executor, context=context, operations=operations,
            environment=environment, ownership=ownership, run_id=run_id,
            operation_prefix="op-wsfile-" + action.action_id, approval_scope=scope_approval,
            report_conflicts=getattr(action.baseline, "baseline_source", None) is not None,
        )
        child = getattr(value.artifact, "child_workspace", None)
        if child is not None:
            from krim_agent.subagents.child_action_port import ChildActionPort

            action_port: WorkspacePort = ChildActionPort(native_port, child, kind=action.kind)
        else:
            action_port = native_port

        class Host:
            port: WorkspacePort = action_port

            async def authorize(self, expected: PeerActionContext) -> None:
                await service._current(run_id, expected)

            async def finish(
                self, *, action_id: str, state: str, outcome: Any = None,
                removed_files: int | None = None,
            ) -> Any:
                async def write(conn: Any) -> Any:
                    current = await service.context_in_transaction(conn, run_id)
                    if current is None or current.action.id != action_id:
                        raise ServiceError("permission_denied", 403)
                    lifecycle = service.collaboration.execution._workspace_lifecycle()
                    return await lifecycle.finish_action(
                        conn, action_id, state=state, outcome=outcome, removed_files=removed_files,
                    )

                async def confirm() -> None:
                    return None

                return await service.store.work_write(write, confirm)

        await PeerWorkspaceActionRunner(Host()).execute_workspace_action(
            action_context=action, run_id=run_id, store=self.store, operations=operations,
            executor=executor, context=context, environment=environment, ownership=ownership,
            emit=emit, approval_request=approval_request, resume=resume,
            budget=budget, check=check,
        )
        return True
