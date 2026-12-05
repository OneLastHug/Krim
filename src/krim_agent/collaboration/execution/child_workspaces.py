"""Live, DB-derived child views of a ready isolated peer workspace.

Descriptors are persisted with existing task inputs. No independent ledger,
permission cache or model-selected root is introduced. Public models and SDK
composition are owned by C0; this host supplies their transactional resolver.
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Literal, cast

from sqlalchemy import select

from krim_agent.collaboration.execution.source_views import (
    ChildWorkspaceFacts,
    ExecutionSourceView,
)
from krim_agent.contracts import ServiceError, encoded, fingerprint, parse_json
from krim_agent.storage.development_models import development_operations, development_processes
from krim_agent.storage.models import run_events, runs, turns
from krim_agent.storage.subagent_models import (
    subagent_activations,
    subagent_child_runs,
    subagent_members,
    subagent_tasks,
    subagent_trees,
)
from krim_agent.subagents.parent_snapshot import capture_parent_baseline, parent_snapshot_identity
from krim_agent.subagents.workspace import WorkspaceAssignment, WorkspaceMode, workspace_directory
from krim_agent.subagents.workspace_view import WorkspaceViewBinding, WorkspaceViewPort


async def _none() -> None:
    return None


class ChildWorkspaceHost:
    def __init__(self, execution: Any, *, contract_ready: bool = False) -> None:
        self.execution = execution
        self.store = execution.store
        # Composition sets this only after spawn, follow-up and SDK projection
        # all use this same host. It is a capability-registration fence, never
        # a replacement for per-call live authorization below.
        self.contract_ready = contract_ready

    def _available(self) -> None:
        if not self.contract_ready:
            raise ServiceError("workspace_contract_required")

    async def _quiet_root_effects(self, conn: Any, run_id: str) -> None:
        from krim_agent.storage.collaboration_resource_models import collaboration_resource_requests

        if await conn.scalar(select(development_processes.c.process_id).where(
            development_processes.c.run_id == run_id,
            development_processes.c.state.in_(("accepted", "running", "unknown")),
        )) is not None or await conn.scalar(select(collaboration_resource_requests.c.id).where(
            collaboration_resource_requests.c.owner_run_id == run_id,
            collaboration_resource_requests.c.status.in_(("waiting", "held", "job", "quarantined")),
        )) is not None:
            raise ServiceError("workspace_busy")

    async def _parent(
        self, conn: Any, scope: Any, *, active: bool = True,
    ) -> tuple[Any, Any, Any, ExecutionSourceView] | None:
        execution = self.execution
        record = await execution._execution_for_run(conn, scope.run_id)
        if record is None:
            return None
        segment, _, claim = await execution._authority(conn, record, active=active)
        preparation = await execution._workspace_record(conn, segment, claim.delivery.grant)
        if preparation is None:
            return None
        if preparation.intent.phase != "ready" or preparation.binding is None:
            raise ServiceError("workspace_contract_required")
        snapshot = await execution._workspace_snapshot(conn, preparation, claim.delivery.grant)
        if (scope.session_id != segment["session_id"]
                or scope.turn_id != record["turn_id"]
                or scope.actor.principal_id != claim.delivery.grant.principal.principal_id
                or scope.actor.generation != claim.delivery.grant.principal.generation
                or scope.project_id != claim.delivery.grant.project_id):
            raise ServiceError("permission_denied", 403)
        environment = preparation.intent.environment
        identity = environment.identity
        generation = identity.get("generation")
        environment_id = identity.get("environment_id")
        if (environment.kind != "development" or type(generation) is not int
                or generation < 1 or not isinstance(environment_id, str)):
            raise ServiceError("workspace_contract_required")
        source_id = "view-" + fingerprint({
            "format": "peer-source-view/1", "preparation": preparation.intent.identity,
            "binding": snapshot.binding.model_dump(mode="json"),
            "environment": snapshot.environment_revision,
        })[:56]
        source = ExecutionSourceView(
            id=source_id, revision=snapshot.binding.revision,
            principal_id=scope.actor.principal_id,
            principal_generation=scope.actor.generation,
            owner_id=claim.delivery.grant.owner_id,
            workspace_id=scope.workspace_id, project_id=scope.project_id,
            environment_kind="development", environment_revision=snapshot.environment_revision,
            environment_generation=generation,
            segment_id=segment["id"], preparation_id=preparation.intent.preparation_id,
            directory=snapshot.assignment.directory, access=snapshot.binding.access,
            baseline_source=getattr(snapshot.baseline, "baseline_source", None) or "non_git",
            head=snapshot.baseline.head,
        )
        return record, preparation, snapshot, source

    async def _spawn_context(
        self, conn: Any, caller: Any, *, child_agent_id: str, activation_id: str,
    ) -> tuple[Any, Any, Any, ExecutionSourceView] | None:
        root = await conn.scalar(select(turns.c.id).where(turns.c.run_id == caller.scope.run_id))
        if root is None or caller.member.get("role") != "root":
            # One peer->child layer only. No root substitution for nested peers.
            existing = await self.execution._execution_for_run(conn, caller.scope.run_id)
            if existing is not None:
                raise ServiceError("subagent_depth_exceeded")
            return None
        parent = await self._parent(conn, caller.scope)
        if parent is None:
            return None
        from krim_agent.storage.peer_workspace_models import peer_workspace_preparations

        active_action = await conn.scalar(select(
            peer_workspace_preparations.c.active_action_id,
        ).where(peer_workspace_preparations.c.id == parent[1].intent.preparation_id))
        if active_action is not None:
            raise ServiceError("workspace_busy")
        member = (await conn.execute(select(subagent_members).where(
            subagent_members.c.id == child_agent_id,
        ))).mappings().first()
        activation = (await conn.execute(select(subagent_activations).where(
            subagent_activations.c.id == activation_id,
        ))).mappings().first()
        tree = (await conn.execute(select(subagent_trees).where(
            subagent_trees.c.id == caller.tree["tree_id"],
        ))).mappings().first()
        if (member is None or activation is None or tree is None
                or member["parent_id"] != caller.member["agent_id"]
                or member["tree_id"] != tree["id"] or member["role"] != "agent"
                or member["status"] != "active" or activation["agent_id"] != child_agent_id
                or activation["tree_id"] != tree["id"] or activation["status"] != "starting"
                or tree["status"] != "open" or tree["session_id"] != caller.scope.session_id
                or tree["root_turn_id"] != caller.scope.turn_id
                or tree["root_run_id"] != caller.scope.run_id
                or tree["owner_id"] != caller.scope.actor.principal_id
                or tree["workspace_id"] != caller.scope.workspace_id
                or tree["project_id"] != caller.scope.project_id):
            raise ServiceError("permission_denied", 403)
        caller.scope.check()
        return parent

    async def authorize_parent_tool_in_transaction(
        self, conn: Any, scope: Any, spec: Any,
    ) -> None:
        self._available()
        if spec.name not in {"spawn_agent", "send_message", "workspace_diff",
                             "workspace_integrate"}:
            raise ServiceError("workspace_contract_required")
        root = await conn.scalar(select(turns.c.id).where(turns.c.run_id == scope.run_id))
        if root is None or await self._parent(conn, scope) is None:
            raise ServiceError("workspace_contract_required")
        # The exact child reservation/facts are checked by for_spawn or by
        # the persisted child descriptor during send/new-task handling.
        scope.check()

    async def for_spawn(
        self, caller: Any, *, child_agent_id: str, activation_id: str,
        profile_workspace: str, provider_kind: str,
    ) -> ChildWorkspaceFacts | None:
        parent = await self.store.work_read(lambda conn: self._spawn_context(
            conn, caller, child_agent_id=child_agent_id, activation_id=activation_id,
        ))
        if parent is None:
            return None
        self._available()
        _, preparation, _, source = parent
        if provider_kind != "sdk_session":
            raise ServiceError("workspace_contract_required")
        if profile_workspace not in {"shared_read_only", "isolated_write"}:
            raise ServiceError("workspace_contract_required")
        if profile_workspace == "isolated_write" and source.access != "write":
            raise ServiceError("permission_denied", 403)
        target_id = "view-" + fingerprint({
            "source": source.identity, "tree": caller.tree["tree_id"],
            "child": child_agent_id, "mode": profile_workspace,
        })[:56]
        target = ExecutionSourceView.model_validate({
            **source.model_dump(mode="python"),
            "id": target_id, "parent_view_id": source.id,
            "parent_write_revision": preparation.last_write_revision,
            "directory": (source.directory if profile_workspace == "shared_read_only"
                          else workspace_directory(child_agent_id)),
            "access": "read" if profile_workspace == "shared_read_only" else "write",
            "baseline_source": "parent_snapshot", "tree_id": caller.tree["tree_id"],
            "agent_id": child_agent_id, "activation_id": activation_id,
            "head": None,
        })
        reader = await self.execution.workspace_host.source_reader(caller.scope)

        async def reload() -> WorkspaceViewBinding:
            current = await self.store.work_read(lambda conn: self._spawn_context(
                conn, caller, child_agent_id=child_agent_id, activation_id=activation_id,
            ))
            if (current is None or current[3].identity != source.identity
                    or current[1].last_write_revision != target.parent_write_revision):
                raise ServiceError("target_binding_changed")
            return WorkspaceViewBinding(
                source.project_id, source.directory, source.identity, False,
            )

        view = WorkspaceViewPort(
            reader, WorkspaceViewBinding(
                source.project_id, source.directory, source.identity, False,
            ), reload,
        )
        baseline = await capture_parent_baseline(
            view, project_id=source.project_id, input_version=caller.tree["input_version"],
            source_view_id=source.id, mode=profile_workspace,
        )
        assignment = WorkspaceAssignment(
            mode=cast(WorkspaceMode, profile_workspace), agent_id=child_agent_id,
            source_project_id=source.project_id, workspace_project_id=source.project_id,
            directory=target.directory if profile_workspace == "isolated_write" else None,
            baseline_fingerprint=baseline.fingerprint, input_version=baseline.input_version,
            baseline_source="parent_snapshot", source_view_id=source.id,
        )
        facts = ChildWorkspaceFacts(
            source_view=source, target_view=target, assignment=assignment, baseline=baseline,
        )
        await self.recheck_spawn(caller, facts)
        return facts

    async def check_spawn_in_transaction(self, conn: Any, caller: Any, facts: Any) -> None:
        facts = ChildWorkspaceFacts.model_validate(facts)
        parent = await self._spawn_context(
            conn, caller, child_agent_id=facts.target_view.agent_id,
            activation_id=facts.target_view.activation_id,
        )
        if (parent is None or parent[3] != facts.source_view
                or parent[1].last_write_revision != facts.target_view.parent_write_revision):
            raise ServiceError("target_binding_changed")
        caller.scope.check()

    async def recheck_spawn(self, caller: Any, facts: Any) -> None:
        await self.store.work_read(
            lambda conn: self.check_spawn_in_transaction(conn, caller, facts),
        )
        caller.scope.check()

    async def prepare_followup_in_transaction(
        self, conn: Any, *, caller: Any, target: Any, profile: Any,
        body: dict[str, Any], actor: Any = None,
    ) -> Any | None:
        """Bind the current activation before accept_message, on its transaction.

        C0 calls this after _restore chose an activation, before persisting the
        new task body. The original snapshot/copy remains unchanged; no model
        message can choose descriptors or manufacture a working-tree opt-in.
        """
        old = (await conn.execute(select(subagent_tasks).where(
            subagent_tasks.c.agent_id == target["agent_id"],
        ).order_by(subagent_tasks.c.ordinal.desc()).limit(1))).mappings().first()
        if old is None or old["input"].get("child_workspace") is None:
            if caller.scope is not None and await self._parent(conn, caller.scope) is not None:
                raise ServiceError("workspace_contract_required")
            return None
        self._available()
        facts = ChildWorkspaceFacts.model_validate_json(encoded(old["input"]["child_workspace"]))
        current_actor = actor if actor is not None else caller.scope.actor
        if (profile.provider != "sdk_session" or profile.workspace != facts.assignment.mode
                or facts.source_view.principal_id != current_actor.principal_id
                or facts.source_view.principal_generation != current_actor.generation
                or target["agent_id"] != facts.target_view.agent_id
                or target["tree_id"] != facts.target_view.tree_id
                or caller.tree["tree_id"] != facts.target_view.tree_id):
            raise ServiceError("permission_denied", 403)
        owner = (await conn.execute(select(subagent_child_runs).where(
            subagent_child_runs.c.run_id == old["run_id"],
        ))).mappings().first()
        if owner is None:
            raise ServiceError("facts_corrupt")
        scope = SimpleNamespace(
            run_id=caller.tree["root_run_id"], session_id=owner["owner_session_id"],
            turn_id=owner["owner_turn_id"], actor=current_actor,
            workspace_id=facts.source_view.workspace_id, project_id=facts.source_view.project_id,
            check=caller.scope.check if caller.scope is not None else lambda: None,
        )
        parent = await self._parent(conn, scope, active=False)
        if parent is None or parent[3] != facts.source_view:
            raise ServiceError("target_binding_changed")
        activation = target.get("activation")
        if (not isinstance(activation, dict)
                or activation.get("status") not in {"starting", "resident"}):
            raise ServiceError("subagent_activation_closed")
        raw_activation = (await conn.execute(select(subagent_activations).where(
            subagent_activations.c.id == activation["activation_id"],
        ))).mappings().first()
        if (raw_activation is None or raw_activation["agent_id"] != facts.target_view.agent_id
                or raw_activation["tree_id"] != facts.target_view.tree_id
                or raw_activation["status"] not in {"starting", "resident"}):
            raise ServiceError("subagent_activation_closed")
        target_view = ExecutionSourceView.model_validate({
            **facts.target_view.model_dump(mode="python"),
            "activation_id": activation["activation_id"], "task_id": None,
        })
        facts = ChildWorkspaceFacts.model_validate({
            **facts.model_dump(mode="python"), "target_view": target_view,
        })
        body["child_workspace"] = facts.model_dump(mode="json")
        if facts.assignment is not None:
            body["workspace"] = facts.assignment.model_dump(mode="json")
            body["baseline"] = facts.baseline.model_dump(mode="json")
        scope.check()
        return facts

    async def check_followup_in_transaction(
        self, conn: Any, *, caller: Any, target: Any, facts: ChildWorkspaceFacts,
        actor: Any = None, replay: bool = False, task_id: str | None = None,
    ) -> None:
        from .child_followup_guard import check_followup_in_transaction

        await check_followup_in_transaction(
            self, conn, caller=caller, target=target, facts=facts,
            actor=actor, replay=replay, task_id=task_id,
        )

    async def for_run_in_transaction(self, conn: Any, scope: Any) -> ChildWorkspaceFacts | None:
        child = (await conn.execute(select(subagent_child_runs).where(
            subagent_child_runs.c.run_id == scope.run_id,
        ))).mappings().first()
        if child is None:
            return None
        task = (await conn.execute(select(subagent_tasks).where(
            subagent_tasks.c.id == child["task_id"],
        ))).mappings().first()
        if task is None:
            raise ServiceError("facts_corrupt")
        raw = task["input"].get("child_workspace")
        if raw is None:
            return None
        profile = task["input"].get("profile_snapshot")
        if (not isinstance(raw, dict) or not isinstance(profile, dict)
                or profile.get("provider") != "sdk_session"
                or profile.get("workspace") != raw.get("assignment", {}).get("mode")):
            raise ServiceError("facts_corrupt")
        self._available()
        facts = ChildWorkspaceFacts.model_validate_json(encoded(raw))
        parent = await self._parent(conn, scope)
        member = (await conn.execute(select(subagent_members).where(
            subagent_members.c.id == child["agent_id"],
        ))).mappings().first()
        activation = (await conn.execute(select(subagent_activations).where(
            subagent_activations.c.id == child["activation_id"],
        ))).mappings().first()
        tree = (await conn.execute(select(subagent_trees).where(
            subagent_trees.c.id == child["tree_id"],
        ))).mappings().first()
        if (parent is None or parent[3] != facts.source_view
                or member is None or activation is None or tree is None
                or child["agent_id"] != facts.target_view.agent_id
                or child["activation_id"] != facts.target_view.activation_id
                or child["tree_id"] != facts.target_view.tree_id
                or task["agent_id"] != facts.target_view.agent_id
                or task["tree_id"] != facts.target_view.tree_id
                or task["run_id"] != scope.run_id or member["current_task_id"] != task["id"]
                or member["status"] != "active"
                or member["tree_id"] != facts.target_view.tree_id or member["role"] != "agent"
                or activation["agent_id"] != facts.target_view.agent_id
                or activation["tree_id"] != facts.target_view.tree_id
                or activation["status"] not in {"starting", "resident"}
                or tree["status"] != "open" or tree["session_id"] != scope.session_id
                or tree["root_run_id"] != task["parent_run_id"]
                or tree["root_turn_id"] != scope.turn_id
                or tree["owner_id"] != facts.target_view.owner_id
                or tree["workspace_id"] != facts.target_view.workspace_id
                or tree["project_id"] != facts.target_view.project_id
                or child["owner_session_id"] != scope.session_id
                or child["owner_turn_id"] != scope.turn_id):
            raise ServiceError("permission_denied", 403)
        parent_member = (await conn.execute(select(subagent_members).where(
            subagent_members.c.id == member["parent_id"],
        ))).mappings().first()
        latest_activation = await conn.scalar(select(subagent_activations.c.id).where(
            subagent_activations.c.agent_id == facts.target_view.agent_id,
        ).order_by(subagent_activations.c.instance.desc()).limit(1))
        if (parent_member is None or parent_member["tree_id"] != facts.target_view.tree_id
                or parent_member["role"] != "root" or parent_member["status"] != "active"
                or facts.target_view.task_id not in {None, task["id"]}
                or latest_activation != facts.target_view.activation_id):
            raise ServiceError("permission_denied", 403)
        scope.check()
        return facts

    async def collect_patch_for_run(self, scope: Any) -> Any:
        from krim_agent.subagents.child_action_port import ChildActionPort
        from krim_agent.subagents.workspace import WorkspaceIsolation

        facts = await self.prepared_for_run(scope)
        if facts is None or facts.assignment.mode != "isolated_write":
            raise ServiceError("workspace_contract_required")
        reader = await self.execution.workspace_host.source_reader(scope)
        host = self

        class CheckedReader:
            async def read(self, *args: Any, **kwargs: Any) -> Any:
                if await host.prepared_for_run(scope) != facts:
                    raise ServiceError("target_binding_changed")
                value = await reader.read(*args, **kwargs)
                if await host.prepared_for_run(scope) != facts:
                    raise ServiceError("target_binding_changed")
                return value

            async def entries(self, *args: Any, **kwargs: Any) -> Any:
                if await host.prepared_for_run(scope) != facts:
                    raise ServiceError("target_binding_changed")
                value = await reader.entries(*args, **kwargs)
                if await host.prepared_for_run(scope) != facts:
                    raise ServiceError("target_binding_changed")
                return value

            async def git_head(self, project_id: str) -> str | None:
                raise ServiceError("permission_denied", 403)

            async def write(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
                raise ServiceError("permission_denied", 403)

            async def remove(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
                raise ServiceError("permission_denied", 403)

            async def make_directory(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
                raise ServiceError("permission_denied", 403)

        patch = await WorkspaceIsolation(ChildActionPort(CheckedReader(), facts)).collect(
            facts.assignment, facts.baseline,
        )
        if await self.prepared_for_run(scope) != facts:
            raise ServiceError("target_binding_changed")
        return patch

    async def collect_for_parent(
        self, caller: Any, *, task_id: str, request_key: str,
    ) -> Any:
        from krim_agent.collaboration.execution.workspace_lifecycle import _artifact
        from krim_agent.storage.peer_workspace_models import peer_workspace_artifacts
        from krim_agent.subagents.integration import _patch_from_event

        async def write(conn: Any) -> Any:
            task = (await conn.execute(select(subagent_tasks).where(
                subagent_tasks.c.id == task_id,
            ))).mappings().first()
            if task is None or task["tree_id"] != caller.tree["tree_id"]:
                raise ServiceError("not_found", 404)
            raw = task["input"].get("child_workspace")
            if raw is None:
                raise ServiceError("workspace_contract_required")
            facts = ChildWorkspaceFacts.model_validate_json(encoded(raw))
            parent = await self._parent(conn, caller.scope)
            if (parent is None or parent[3] != facts.source_view
                    or caller.member.get("role") != "root"):
                raise ServiceError("permission_denied", 403)
            _, preparation, _, _ = parent
            existing = (await conn.execute(select(peer_workspace_artifacts).where(
                peer_workspace_artifacts.c.preparation_id == preparation.intent.preparation_id,
                peer_workspace_artifacts.c.request_key == request_key,
            ))).mappings().first()
            if existing is not None:
                artifact = _artifact(existing)
                if artifact.child_task_id != task_id or artifact.child_workspace != facts:
                    raise ServiceError("key_conflict")
                return artifact
            events = (await conn.execute(select(run_events.c.data).where(
                run_events.c.run_id == task["run_id"], run_events.c.kind == "workspace_patch",
            ).order_by(run_events.c.seq.desc()))).scalars().all()
            if not events:
                raise ServiceError("not_found", 404)
            patch = _patch_from_event(events[0])
            pseudo = SimpleNamespace(
                artifact=SimpleNamespace(child_workspace=facts, child_task_id=task_id,
                                         source_run_id=task["run_id"], patch=patch),
                source_grant=parent[0]["claim"]["delivery"]["grant"],
            )
            from krim_agent.collaboration.contracts import GrantContext

            pseudo.source_grant = GrantContext.model_validate(pseudo.source_grant)
            await self.check_artifact_in_transaction(conn, pseudo)
            return await self.execution._workspace_lifecycle().save_child_artifact(
                conn, preparation.intent.preparation_id, request_key=request_key,
                child_task_id=task_id, source_run_id=task["run_id"], child_workspace=facts,
                expected_write_revision=preparation.last_write_revision, patch=patch,
            )
        result = await self.store.work_write(write, _none)
        caller.scope.check()
        return result

    async def request_integration(
        self, caller: Any, *, task_id: str, request_key: str, expected_patch_fingerprint: str,
    ) -> Any:
        return await self._request_action(
            caller, task_id=task_id, request_key=request_key,
            expected_patch_fingerprint=expected_patch_fingerprint, kind="integrate",
        )

    async def request_discard(
        self, caller: Any, *, task_id: str, request_key: str, expected_patch_fingerprint: str,
    ) -> Any:
        return await self._request_action(
            caller, task_id=task_id, request_key=request_key,
            expected_patch_fingerprint=expected_patch_fingerprint, kind="discard",
        )

    async def _request_action(
        self, caller: Any, *, task_id: str, request_key: str, expected_patch_fingerprint: str,
        kind: Literal["integrate", "discard"],
    ) -> Any:
        from krim_agent.collaboration.contracts import DeliveryClaim
        from krim_agent.collaboration.execution.workspace_contracts import (
            PeerWorkspaceActionRequest,
        )

        artifact = await self.collect_for_parent(
            caller, task_id=task_id, request_key="collect-" + fingerprint(request_key)[:48],
        )
        if artifact.patch.fingerprint != expected_patch_fingerprint:
            raise ServiceError("artifact_conflict")
        if kind not in {"integrate", "discard"}:
            raise ServiceError("invalid_input", 422)
        request = PeerWorkspaceActionRequest(
            request_key=request_key, artifact_id=artifact.id, kind=kind,
            expected_patch_fingerprint=expected_patch_fingerprint,
            expected_write_revision=artifact.write_revision,
        )
        async def begin(conn: Any) -> Any:
            parent = await self._parent(conn, caller.scope)
            if parent is None or parent[3] != artifact.child_workspace.source_view:
                raise ServiceError("target_binding_changed")
            claim = DeliveryClaim.model_validate(parent[0]["claim"])
            await self._quiet_root_effects(conn, caller.scope.run_id)
            action, _ = await self.execution._workspace_lifecycle().begin_action(
                conn, parent[1].intent.preparation_id, request, grant=claim.delivery.grant,
            )
            return action, claim.delivery.grant
        action, grant = await self.store.work_write(begin, _none)
        caller.scope.check()
        if action.state != "accepted":
            return action
        return await self.execution.workspace_host.start_artifact_action(grant, action)

    async def check_artifact_in_transaction(self, conn: Any, context: Any) -> None:
        facts = context.artifact.child_workspace
        task = (await conn.execute(select(subagent_tasks).where(
            subagent_tasks.c.id == context.artifact.child_task_id,
        ))).mappings().first()
        if (task is None or task["run_id"] != context.artifact.source_run_id
                or task["agent_id"] != facts.target_view.agent_id
                or task["tree_id"] != facts.target_view.tree_id
                or task["status"] not in {"completed", "aborted", "error", "max_tokens", "refusal",
                                          "interrupted"}
                or task["input"].get("child_workspace") != facts.model_dump(mode="json")):
            raise ServiceError("permission_denied", 403)
        child = (await conn.execute(select(subagent_child_runs).where(
            subagent_child_runs.c.run_id == task["run_id"],
        ))).mappings().first()
        if (child is None or child["activation_id"] != facts.target_view.activation_id
                or child["agent_id"] != facts.target_view.agent_id
                or child["tree_id"] != facts.target_view.tree_id):
            raise ServiceError("permission_denied", 403)
        grant = context.source_grant
        actor = self.execution.collaboration.resolve_principal(grant.principal.principal_id)
        scope = SimpleNamespace(
            run_id=task["parent_run_id"], session_id=child["owner_session_id"],
            turn_id=child["owner_turn_id"], actor=actor, project_id=grant.project_id,
            workspace_id=grant.workspace_id, check=lambda: None,
        )
        parent = await self._parent(conn, scope, active=False)
        if parent is None or parent[3] != facts.source_view:
            raise ServiceError("target_binding_changed")
        await self._quiet_root_effects(conn, task["parent_run_id"])
        await self.execution.workspace_host._require_runs_quiet(conn, {task["run_id"]})
        run = (await conn.execute(select(runs).where(runs.c.id == task["run_id"]))).mappings().one()
        from krim_agent.subagents.integration import _patch_from_event

        events = (await conn.execute(select(run_events.c.data).where(
            run_events.c.run_id == task["run_id"], run_events.c.kind == "workspace_patch",
        ).order_by(run_events.c.seq.desc()))).scalars().all()
        if (run["status"] not in {"completed", "failed", "aborted", "interrupted"}
                or not events
                or _patch_from_event(events[0]).fingerprint != context.artifact.patch.fingerprint):
            raise ServiceError("artifact_conflict")

    def _bootstrap_arguments(self, facts: Any) -> dict[str, Any]:
        from krim_agent.subagents.isolated_bootstrap import bootstrap_command
        from krim_agent.subagents.providers.process import workspace_prepare_options

        return {"command": bootstrap_command(
            facts.assignment.directory, workspace_prepare_options(
                facts.assignment, facts.baseline, child_workspace=facts,
            ),
        ), "wait_seconds": 20}

    async def preparation_tool_allowed_in_transaction(
        self, conn: Any, scope: Any, invocation: Any, spec: Any,
    ) -> bool:
        facts = await self.for_run_in_transaction(conn, scope)
        if facts is None or facts.assignment.mode != "isolated_write":
            return False
        if invocation.run_id != scope.run_id or invocation.name != spec.name:
            raise ServiceError("permission_denied", 403)
        run = (await conn.execute(select(runs).where(runs.c.id == scope.run_id))).mappings().one()
        from krim_agent.collaboration.workspaces.host import _shell_fingerprint

        if invocation.name == "shell":
            if (invocation.call_id != "bootstrap-" + scope.run_id
                    or invocation.tool_hash != _shell_fingerprint(run["target"])
                    or spec.fingerprint != invocation.tool_hash
                    or parse_json(invocation.arguments_json) != self._bootstrap_arguments(facts)):
                raise ServiceError("permission_denied", 403)
            scope.check()
            return True
        if invocation.name in {"process_status", "read_output"}:
            arguments = parse_json(invocation.arguments_json)
            if not isinstance(arguments, dict):
                raise ServiceError("permission_denied", 403)
            operation = await conn.scalar(select(development_processes.c.operation_id).where(
                development_processes.c.process_id == arguments.get("process_id"),
                development_processes.c.run_id == scope.run_id,
            ))
            if operation != "op-bootstrap-" + scope.run_id:
                raise ServiceError("permission_denied", 403)
            scope.check()
            return True
        return False

    async def require_prepared_in_transaction(self, conn: Any, scope: Any, facts: Any) -> None:
        live = await self.for_run_in_transaction(conn, scope)
        if live is None or live != facts:
            raise ServiceError("target_binding_changed")
        if facts.assignment.mode == "shared_read_only":
            return
        from krim_agent.collaboration.workspaces.host import _shell_fingerprint, _verified_manifest
        from krim_agent.development.contracts import OperationReceipt

        operation_id = "op-bootstrap-" + scope.run_id
        receipt_raw = await conn.scalar(select(development_operations.c.receipt).where(
            development_operations.c.operation_id == operation_id,
        ))
        if receipt_raw is None:
            raise ServiceError("workspace_contract_required")
        receipt = OperationReceipt.model_validate(receipt_raw)
        run = (await conn.execute(select(runs).where(runs.c.id == scope.run_id))).mappings().one()
        expected = fingerprint({
            "name": "shell", "args": self._bootstrap_arguments(facts),
            "tool_hash": _shell_fingerprint(run["target"]),
        })
        identity = receipt.identity
        environment = identity.environment
        if (receipt.state != "completed" or identity.operation_id != operation_id
                or identity.call_id != "bootstrap-" + scope.run_id
                or identity.request_digest != expected
                or identity.ownership.run_id != scope.run_id
                or identity.ownership.session_id != scope.session_id
                or identity.ownership.owner_id != facts.target_view.owner_id
                or environment.owner_id != facts.target_view.owner_id
                or environment.project_id != facts.target_view.project_id
                or environment.generation != facts.target_view.environment_generation):
            raise ServiceError("facts_corrupt")
        events = (await conn.execute(select(run_events).where(
            run_events.c.run_id == scope.run_id,
        ).order_by(run_events.c.seq))).mappings().all()
        manifest = _verified_manifest(events, receipt_raw)
        if (manifest.get("version") != 2
                or manifest.get("baseline_source") != "parent_snapshot"
                or manifest.get("source_view_id") != facts.source_view.id
                or manifest.get("source_directory") != facts.source_view.directory
                or manifest.get("directory") != facts.target_view.directory
                or manifest.get("baseline_fingerprint") != facts.baseline.fingerprint
                or manifest.get("child_workspace_identity") != parent_snapshot_identity(facts)):
            raise ServiceError("facts_corrupt")
        prepared = [row["data"] for row in events if row["kind"] == "workspace_prepared"
                    and row["data"].get("operation_id") == operation_id]
        child_task = await conn.scalar(select(subagent_child_runs.c.task_id).where(
            subagent_child_runs.c.run_id == scope.run_id,
        ))
        if not prepared or any(prepared[-1].get(key) != value for key, value in {
            "agent_id": facts.target_view.agent_id, "task_id": child_task,
            "directory": facts.target_view.directory,
            "baseline_fingerprint": facts.baseline.fingerprint,
            "call_id": identity.call_id, "exit_code": 0,
        }.items()):
            raise ServiceError("facts_corrupt")
        scope.check()

    async def prepared_for_run(self, scope: Any) -> ChildWorkspaceFacts | None:
        async def read(conn: Any) -> Any:
            facts = await self.for_run_in_transaction(conn, scope)
            if facts is not None:
                await self.require_prepared_in_transaction(conn, scope, facts)
            return facts
        result = await self.store.work_read(read)
        scope.check()
        return cast(ChildWorkspaceFacts | None, result)

    async def for_run(self, scope: Any) -> ChildWorkspaceFacts | None:
        facts = await self.store.work_read(lambda conn: self.for_run_in_transaction(conn, scope))
        scope.check()
        return cast(ChildWorkspaceFacts | None, facts)
