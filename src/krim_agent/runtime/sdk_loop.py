"""One SDK-owned loop for the explicit development target.

The existing RunService claims/parks/finishes runs. This adapter supplies scope,
validated model steps and tools to ai.Agent; it does not dispatch a second loop.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Any, cast

from pydantic import JsonValue, ValidationError

from krim_agent.agent_sdk.context import CompactorHistory
from krim_agent.config import Settings
from krim_agent.context.compaction import Compactor
from krim_agent.context.compaction_source import RunGroupSource
from krim_agent.context.types import (
    ChildRunContext,
    ContextPolicy,
    DevelopmentSessionContext,
    SessionContext,
)
from krim_agent.contracts import (
    Message,
    RunEvent,
    ServiceError,
    ToolObservation,
    encoded,
    fingerprint,
    parse_json,
)
from krim_agent.development.contracts import EnvironmentHandle, OperationReceipt, RunOwnership
from krim_agent.providers.types import ModelProvider
from krim_agent.storage.development import DevelopmentStore
from krim_agent.storage.development_context import DevelopmentCompactionSource
from krim_agent.storage.sqlite import SQLiteStore
from krim_agent.subagents.isolated_bootstrap import prepare_isolated_workspace
from krim_agent.subagents.isolated_tools import isolate_invocation, isolated_executor
from krim_agent.subagents.workspace import WorkspaceAssignment
from krim_agent.tools.executor import Approve, ToolContext, ToolExecutor
from krim_agent.tools.pipeline import Scope
from krim_agent.tools.session import SessionToolScope

from .contracts import ExecutionBudget
from .engine import AgentLoop, ApprovalRequest, _no_inprocess_wait
from .event_throttle import TransientEventThrottle
from .recovery import BootstrapResume
from .recovery import SDKResume as SDKResume
from .sdk_execution import SDKExecutionPlan, SDKExecutionPolicy, SDKHistory, execute_sdk


@dataclass(frozen=True)
class DevelopmentRunScope:
    environment: EnvironmentHandle
    ownership: RunOwnership
    tools: Scope | None


class DevelopmentSDKLoop(AgentLoop):
    def __init__(
        self,
        store: SQLiteStore,
        provider: ModelProvider,
        executor: ToolExecutor,
        settings: Settings,
        *,
        resolve_scope: Callable[
            [str, Callable[[], None], ExecutionBudget], Awaitable[DevelopmentRunScope]
        ],
        repositories: DevelopmentStore,
        cleanup_run: Callable[[str], Awaitable[None]],
        descriptor: dict[str, JsonValue],
        approval_projection: Callable[
            [Any, dict[str, JsonValue]], Awaitable[dict[str, JsonValue]]
        ] | None = None,
        media_for_run: Callable[
            [str], Callable[[list[Message]], Awaitable[list[Message]]]
        ] | None = None,
        workspace_intent: Callable[[str], Awaitable[Any | None]] | None = None,
        workspace_prepared: Callable[[str], Awaitable[Any | None]] | None = None,
        complete_workspace_preparation: Callable[[str], Awaitable[Any]] | None = None,
        bootstrap_approval_projection: Callable[
            [Any, dict[str, JsonValue], Any], Awaitable[dict[str, JsonValue]]
        ] | None = None,
        workspace_action: Callable[..., Awaitable[bool]] | None = None,
        action_approval_projection: Callable[
            [Any, dict[str, JsonValue]], Awaitable[dict[str, JsonValue]]
        ] | None = None,
        workspace_recovery: Callable[..., Awaitable[Any | None]] | None = None,
        workspace_facts: Callable[[str], Awaitable[Any]] | None = None,
        dependency_task: Callable[..., Awaitable[bool]] | None = None,
    ) -> None:
        super().__init__(store, provider, executor, settings)
        self.development_scope = resolve_scope
        self.development_store = repositories
        self.development_cleanup = cleanup_run
        self.development_descriptor = descriptor
        self.peer_workspace_intent = workspace_intent
        self.peer_workspace_prepared = workspace_prepared
        self.peer_workspace_complete = complete_workspace_preparation
        self.bootstrap_approval_projection = bootstrap_approval_projection
        self.peer_workspace_action = workspace_action
        self.action_approval_projection = action_approval_projection
        self.peer_workspace_recovery = workspace_recovery
        self.peer_workspace_facts = workspace_facts
        self.dependency_task = dependency_task
        self.child_bootstrap_approval_projection: Any | None = None
        # Wrap once here: the binding descriptor fingerprints this callable by
        # identity, so it must not be replaced per run.
        self.development_approval_projection = (
            self._isolated_projection(approval_projection)
            if approval_projection is not None else None
        )
        self.development_media_for_run = media_for_run

    async def _isolated_assignment(
        self, context: ChildRunContext
    ) -> WorkspaceAssignment | None:
        """The isolated workspace assignment of a child task, if any.

        Read from the child task's frozen input; the model never supplies
        paths. Prepared state lives in the ``workspace_prepared`` run event
        (see ``subagents.isolated_bootstrap``), never in this input.
        """
        subagents = self.subagents
        if subagents is None:
            return None
        task = await subagents.repository.task(context.task_id)
        raw = task["input"].get("workspace")
        if raw is None:
            profile = task["input"].get("profile_snapshot")
            if isinstance(profile, dict) and profile.get("workspace") == "isolated_write":
                raise ServiceError("facts_corrupt")
            return None
        try:
            assignment = WorkspaceAssignment.model_validate(raw)
        except (ValidationError, ValueError):
            raise ServiceError("facts_corrupt") from None
        if assignment.mode != "isolated_write" or not assignment.directory:
            return None
        return assignment

    async def _invocation_directory(self, run_id: str) -> str | None:
        snapshot = await self.store.snapshot(run_id)
        if isinstance(snapshot.session_context, ChildRunContext):
            if self.subagents is not None:
                facts = await self.subagents.workspace_facts_for_run(run_id, for_approval=True)
                if facts is not None:
                    return cast(str, facts.target_view.directory)
            assignment = await self._isolated_assignment(snapshot.session_context)
            return assignment.directory if assignment is not None else None
        if self.peer_workspace_prepared is None:
            return None
        workspace = await self.peer_workspace_prepared(run_id)
        return workspace.assignment.directory if workspace is not None else None

    def _isolated_projection(
        self,
        projection: Callable[[Any, dict[str, JsonValue]], Awaitable[dict[str, JsonValue]]],
    ) -> Callable[[Any, dict[str, JsonValue]], Awaitable[dict[str, JsonValue]]]:
        """Approval display for isolated children: relocated view plus root.

        The stored tool input and the authorization digest of the real request
        are untouched; only the projection payload gains the relocated
        arguments and an explicit workspace field.
        """
        async def project(invocation: Any, data: dict[str, JsonValue]) -> dict[str, JsonValue]:
            if (self.subagents is not None and invocation.name == "shell"
                    and invocation.call_id == "bootstrap-" + invocation.run_id):
                child = await self.subagents.workspace_facts_for_run(
                    invocation.run_id, for_approval=True,
                )
                if child is not None:
                    if self.child_bootstrap_approval_projection is None:
                        raise ServiceError("workspace_contract_required")
                    child_projection = self.child_bootstrap_approval_projection
                    result = await child_projection(invocation, data, child)
                    return cast(dict[str, JsonValue], result)
            if invocation.name == "workspace_action":
                if self.action_approval_projection is None:
                    raise ServiceError("workspace_contract_required")
                return await self.action_approval_projection(invocation, data)
            if self.peer_workspace_intent is not None:
                intent = await self.peer_workspace_intent(invocation.run_id)
                if intent is not None:
                    if (invocation.name == "shell"
                            and invocation.call_id == "bootstrap-" + invocation.run_id):
                        if self.bootstrap_approval_projection is None:
                            raise ServiceError("workspace_contract_required")
                        return await self.bootstrap_approval_projection(invocation, data, intent)
                    if intent.phase != "ready":
                        recovery = (await self.peer_workspace_recovery(invocation.run_id)
                                    if self.peer_workspace_recovery is not None else None)
                        if recovery is None:
                            raise ServiceError("workspace_contract_required")
                        result = await projection(invocation, data)
                        return {**result, "workspace": {
                            "mode": "recovery", "directory": intent.assignment.directory,
                            "preparation_id": intent.preparation_id,
                        }}
                    directory = await self._invocation_directory(invocation.run_id)
                    if directory is None:
                        raise ServiceError("workspace_contract_required")
                    projected = isolate_invocation(invocation, directory)
                    result = await projection(projected, {
                        **data,
                        "display_arguments": parse_json(projected.arguments_json),
                        "workspace": {"mode": "isolated_write", "directory": directory},
                    })
                    return {**result, "arguments": data.get("arguments")}
            try:
                directory = await self._invocation_directory(invocation.run_id)
            except ServiceError:
                return await projection(invocation, data)
            if directory is None:
                return await projection(invocation, data)
            projected = isolate_invocation(invocation, directory)
            result = await projection(projected, {
                **data,
                "display_arguments": parse_json(projected.arguments_json),
                "workspace": {"mode": "isolated_write", "directory": directory},
            })
            return {**result, "arguments": data.get("arguments")}

        return project

    async def run(
        self,
        run_id: str,
        approval_request: ApprovalRequest | Approve,
        assert_target_current: Callable[[], None] = lambda: None,
        execution_budget: ExecutionBudget | None = None,
        resume: SDKResume | BootstrapResume | None = None,
        executor: ToolExecutor | None = None,
        run_tools: Any | None = None,
        session_scope: SessionToolScope | None = None,
        startup_gate: Callable[[], asyncio.Lock | None] | None = None,
        stream_check: Callable[[], None] | None = None,
    ) -> None:
        check_stream = stream_check if stream_check is not None else assert_target_current
        if execution_budget is None:
            raise ServiceError("execution_error")
        assert_target_current()
        snapshot = await self.store.snapshot(run_id)
        if snapshot.run.status != "running" or snapshot.run.stop_requested:
            raise ServiceError("cancelled" if snapshot.run.stop_requested else "run_closed")
        if not isinstance(
            snapshot.session_context, (SessionContext, DevelopmentSessionContext, ChildRunContext)
        ):
            raise ServiceError("workspace_contract_required")
        development_context = (
            snapshot.session_context
            if isinstance(snapshot.session_context, DevelopmentSessionContext)
            else None
        )
        child_context = (snapshot.session_context
                         if isinstance(snapshot.session_context, ChildRunContext) else None)
        if (child_context is None and self.settings.development_history_compaction
                != (development_context is not None)):
            raise ServiceError("facts_corrupt")
        scope = await self.development_scope(run_id, assert_target_current, execution_budget)
        if (
            scope.ownership.run_id != run_id
            or development_context is not None
            and (
                scope.ownership.owner_id != development_context.owner_id
                or scope.ownership.session_id != development_context.session_id
                or scope.environment.project_id != development_context.project_id
            )
        ):
            raise ServiceError("permission_denied")
        active = executor or self.executor
        bootstrap_resume = resume if isinstance(resume, BootstrapResume) else None
        # The bootstrap envelope never reaches the SDK restore path; a child
        # that has not sampled yet restarts execute_sdk from its own input.
        resume_for_sdk = None if bootstrap_resume is not None else resume
        assignment: WorkspaceAssignment | None = None
        child_facts = None
        child_task_id = ""
        if child_context is not None:
            if self.subagents is not None:
                child_facts = await self.subagents.workspace_facts_for_run(run_id)
            assignment = (child_facts.assignment if child_facts is not None
                          else await self._isolated_assignment(child_context))
            child_task_id = child_context.task_id
        source = (DevelopmentCompactionSource(development_context.frozen)
                  if development_context is not None else None)

        async def verify_source() -> None:
            if source is not None:
                await cast(SQLiteStore, self.store).work_read(
                    lambda conn: source.verify(conn, run_id)
                )
            assert_target_current()

        event_throttle = TransientEventThrottle()

        async def emit(kind: str, data: dict[str, JsonValue]) -> RunEvent:
            (check_stream if kind in {"text", "summary_text", "model_activity",
                                          "file_change_preview"}
             else assert_target_current)()
            if not event_throttle.should_persist(kind, data):
                return RunEvent(
                    run_id=run_id, seq=0, event_id="throttled", kind=kind, data=data,
                )
            if kind == "model_start":
                await verify_source()
            event = await self.store.append(run_id, kind, data)
            if kind == "model_start":
                await verify_source()
            return event

        policy = SDKExecutionPolicy.from_settings(self.settings)
        context = ToolContext(
            emit,
            _no_inprocess_wait,
            policy.tool_timeout,
            assert_target_current,
            scope.tools,
            policy.approval_timeout,
        )
        async def host_emit(kind: str, data: dict[str, JsonValue]) -> RunEvent:
            return await emit(kind, {**data, "host_operation": "workspace_prepare"})

        async def action_emit(kind: str, data: dict[str, JsonValue]) -> RunEvent:
            return await emit(kind, {**data, "host_operation": "workspace_action"})

        host_context = replace(context, emit=host_emit)
        async def dependency_emit(kind: str, data: dict[str, JsonValue]) -> RunEvent:
            return await emit(kind, {**data, "host_operation": "dependency_prepare"})

        if child_context is None and self.dependency_task is not None:
            handled = await self.dependency_task(
                run_id=run_id, executor=active, context=replace(context, emit=dependency_emit),
                environment=scope.environment, ownership=scope.ownership,
                emit=dependency_emit, approval_request=approval_request, resume=bootstrap_resume,
                budget=execution_budget, check=assert_target_current,
                operations=self.development_store.operations,
            )
            if handled:
                return
        if child_context is None and self.peer_workspace_action is not None:
            handled = await self.peer_workspace_action(
                run_id=run_id, executor=active, context=replace(context, emit=action_emit),
                environment=scope.environment, ownership=scope.ownership,
                emit=action_emit, approval_request=approval_request, resume=bootstrap_resume,
                budget=execution_budget, check=assert_target_current,
                operations=self.development_store.operations,
            )
            if handled:
                return
        # Intent lookup settles a terminal original Run's pending preparation
        # first. Build recovery only after that transition, including when its
        # ordinary settlement callback has not run yet.
        peer_intent = (
            await self.peer_workspace_intent(run_id)
            if child_context is None and self.peer_workspace_intent is not None else None
        )
        recovery = (await self.peer_workspace_recovery(run_id)
                    if child_context is None and self.peer_workspace_recovery is not None else None)
        if (recovery is None and peer_intent is not None
                and peer_intent.phase in {"failed", "unknown"}
                and self.peer_workspace_intent is not None):
            # A completed old bootstrap may have just been certified without
            # executing anything. Reload its now-ready registration.
            peer_intent = await self.peer_workspace_intent(run_id)
        if peer_intent is not None and recovery is None:
            if self.peer_workspace_prepared is None or self.peer_workspace_complete is None:
                raise ServiceError("workspace_contract_required")
            if peer_intent.phase == "pending":
                try:
                    await prepare_isolated_workspace(
                        run_id=run_id, store=self.store,
                        operations=self.development_store.operations,
                        executor=active, context=host_context,
                        environment=scope.environment, ownership=scope.ownership,
                        emit=host_emit, approval_request=approval_request,
                        resume=bootstrap_resume, budget=execution_budget,
                        assignment=peer_intent.assignment, baseline=peer_intent.baseline,
                        task_id=peer_intent.preparation_id, check=assert_target_current,
                    )
                    peer_workspace = await self.peer_workspace_complete(run_id)
                except ServiceError as error:
                    from krim_agent.tools.outcomes import HostToolError, disposition

                    if (isinstance(error, HostToolError)
                            or disposition(error.code, "tool") == "host_fatal"
                            or self.peer_workspace_recovery is None):
                        raise
                    recovery = await self.peer_workspace_recovery(run_id, code=error.code)
                    if recovery is None:
                        raise
                    peer_workspace = None
                    resume_for_sdk = None
            elif peer_intent.phase == "ready":
                peer_workspace = await self.peer_workspace_prepared(run_id)
            else:
                raise ServiceError("workspace_contract_required")
            if recovery is None:
                if (peer_workspace is None
                        or peer_workspace.assignment != peer_intent.assignment
                        or peer_workspace.baseline != peer_intent.baseline
                        or peer_workspace.authority_key != peer_intent.grant_context_key
                        or peer_workspace.environment_revision
                        != peer_intent.environment.environment_revision):
                    raise ServiceError("target_binding_changed")
                assert_target_current()
                active = isolated_executor(active, peer_workspace.assignment.directory)
                if run_tools is not None:
                    run_tools.executor = active
                    run_tools._registry_hash = fingerprint(active.registry.schemas())
        if recovery is not None:
            from krim_agent.collaboration.workspaces.recovery import (
                COPY_WRITE_TOOLS,
                PROCESS_TOOLS,
                RECOVERY_TOOLS,
                SOURCE_READ_TOOLS,
            )

            allowed = COPY_WRITE_TOOLS | PROCESS_TOOLS | RECOVERY_TOOLS | SOURCE_READ_TOOLS
            if run_tools is not None:
                run_tools.visible = (allowed if run_tools.visible is None
                                     else run_tools.visible & allowed)
        if assignment is not None and assignment.directory:
            # 先经真实准入/审批链准备副本（workspace_prepared 事件为凭），
            # 再派生重定位执行面；隔离子代理的第一个模型采样前目录已就绪。
            await prepare_isolated_workspace(
                run_id=run_id,
                store=self.store,
                operations=self.development_store.operations,
                executor=active,
                context=host_context,
                environment=scope.environment,
                ownership=scope.ownership,
                emit=host_emit,
                approval_request=approval_request,
                resume=bootstrap_resume,
                budget=execution_budget,
                assignment=assignment,
                task_id=child_task_id,
                check=assert_target_current,
                baseline=(child_facts.baseline if child_facts is not None
                          else await self.subagents.workspace_baseline(run_id)
                          if self.subagents is not None else None),
                child_workspace=child_facts,
            )
            active = (active if child_facts is not None
                      else isolated_executor(active, assignment.directory))
            if run_tools is not None:
                # HostModelProvider and SDKAdapter must agree on the same
                # derived schema/digests, including across approval restores.
                run_tools.executor = active
                run_tools._registry_hash = fingerprint(active.registry.schemas())
        if child_facts is not None:
            from krim_agent.subagents.child_tools import child_view_executor

            child_service = self.subagents
            if child_service is None:
                raise ServiceError("workspace_contract_required")

            async def check_child_view() -> None:
                current = await child_service.workspace_facts_for_run(run_id, prepared=True)
                if current != child_facts:
                    raise ServiceError("target_binding_changed")
                assert_target_current()

            await check_child_view()
            active = child_view_executor(active, child_facts, check_child_view)
            if run_tools is not None:
                run_tools.executor = active
                run_tools._registry_hash = fingerprint(active.registry.schemas())
        legacy_context = (snapshot.session_context
                          if isinstance(snapshot.session_context, SessionContext) else None)
        context_policy = (
            ContextPolicy(max_bytes=self.settings.context_max_bytes,
                          max_messages=self.settings.context_max_messages)
            if child_context is not None else
            development_context.frozen.policy if development_context is not None
            else cast(SessionContext, legacy_context).context.policy
        )

        async def build_history(stepper: Any, request_limit: int | None) -> SDKHistory:
            nonlocal session_scope
            history = None
            if development_context is not None:
                provider_identity = snapshot.target.get("provider")
                if not isinstance(provider_identity, dict):
                    raise ServiceError("facts_corrupt")
                assert source is not None
                compactor = Compactor.from_source(
                    cast(SQLiteStore, self.store),
                    source,
                    stepper,
                    assert_target_current,
                    development_context.frozen.system_prompt,
                    request_limit,
                    provider_identity,
                )
                boundary = None
                if self.context_service is not None:
                    if session_scope is None and self.session_tool_host is not None:
                        session_scope = await self.session_tool_host.by_run(
                            run_id, assert_target_current,
                        )
                    if session_scope is not None:
                        boundary = self.context_service.boundary(
                            session_scope.actor, session_scope.workspace_id,
                            session_scope.session_id, run_id, scope=session_scope,
                        )
                history = CompactorHistory(
                    compactor, run_id, boundary=boundary,
                    live_memory=(boundary is not None and self.context_service is not None
                                 and self.context_service.snapshots is not None),
                    run_source=RunGroupSource(
                        development_context.frozen.turn_id, source.verify,
                    ),
                )
            return SDKHistory(history, context_policy)

        async def read_receipt(receipt: OperationReceipt) -> JsonValue:
            if (
                receipt.identity.ownership != scope.ownership
                or receipt.identity.environment != scope.environment
                or receipt.state not in {"completed", "failed", "cancelled", "unknown"}
                or receipt.result_ref is None
            ):
                raise ServiceError("facts_corrupt")
            stored = await self.development_store.operations.lookup(receipt.identity)
            if stored != receipt:
                raise ServiceError("facts_corrupt")
            current = await self.store.snapshot(run_id)
            event = next(
                (
                    item
                    for item in reversed(current.events)
                    if item.kind == "tool_end" and item.data.get("call_id") == receipt.result_ref
                ),
                None,
            )
            if event is None:
                raise ServiceError("facts_corrupt")
            observed = ToolObservation.model_validate(event.data)
            if (
                observed.call_id != receipt.identity.call_id
                or observed.status == "ok" and observed.result_available is not True
            ):
                raise ServiceError("facts_corrupt")
            return cast(JsonValue, observed.model_dump(mode="json"))

        async def unused_result(_ref: str) -> JsonValue:
            raise ServiceError("facts_corrupt")

        initial_messages = (
            [Message(role="system", content=self.settings.system_prompt),
             *child_context.messages, Message(role="user", content=snapshot.request.text)]
            if child_context is not None else
            [development_context.frozen.current]
            if development_context is not None
            else list(cast(SessionContext, legacy_context).context.messages)
        )
        if child_context is None and self.peer_workspace_facts is not None:
            facts = await self.peer_workspace_facts(run_id)
            if facts and (recovery is not None or facts.get("actions")):
                initial_messages.append(Message(role="user", content=encoded({
                    "host_operation": "workspace_recovery" if recovery is not None
                    else "workspace_action_history", "facts": facts,
                    "instructions": "检查原操作与当前文件，保留已确认效果。"
                    "不得重派旧 bootstrap/action 或绕过拒绝；受管副本可获权修复或保留。",
                })))
        # SDK resume may replay a pending approved tool before another model call.
        # Recheck the frozen source's live authorization before entering that path.
        await verify_source()
        host_media = (
            self.session_media.for_run(run_id, assert_target_current)
            if self.session_media is not None else
            self.development_media_for_run(run_id)
            if self.development_media_for_run is not None
            else None
        )
        authorize_request = getattr(self.session_tool_host, "authorize_model_request", None)
        boundary_hook, resume_facts_hook = self.host_boundary, self.resume_host_facts
        await execute_sdk(SDKExecutionPlan(
            store=self.store,
            provider=self.provider,
            executor=active,
            settings=self.settings,
            run_id=run_id,
            model_id="krim-development",
            initial_history=initial_messages,
            policy=policy,
            execution_budget=execution_budget,
            tool_context=context,
            emit=emit,
            check=assert_target_current,
            stream_check=check_stream,
            authorize_request=(
                # ModelStep retains full checks around each authorization;
                # scope resolution only needs live runtime identity fences.
                (lambda: authorize_request(run_id, check_stream))
                if authorize_request is not None and snapshot.session_context is not None else None
            ),
            approval_request=approval_request,
            read_result=unused_result,
            read_receipt=read_receipt,
            build_history=build_history,
            operations=self.development_store.operations,
            environment=scope.environment,
            ownership=scope.ownership,
            run_tools=run_tools,
            host_media=host_media,
            startup_gate=startup_gate,
            resume=resume_for_sdk,
            workspace=development_context is not None,
            on_completed=verify_source,
            resume_host_facts=(
                (lambda: resume_facts_hook(run_id))
                if resume_facts_hook is not None else None
            ),
            subagents=self.subagents,
            wind_down_final_step=child_context is not None,
            host_boundary=(
                (lambda boundary, checkpoint: boundary_hook(run_id, boundary, checkpoint))
                if boundary_hook is not None else None
            ),
        ))
        if assignment is not None and assignment.directory and self.subagents is not None:
            from krim_agent.subagents.workspace import SandboxWorkspaceReader, WorkspaceIsolation

            tools_scope = scope.tools
            sandbox_service = getattr(getattr(tools_scope, "operations", None), "sandbox", None)
            actor = getattr(tools_scope, "actor", None)
            if sandbox_service is None or actor is None:
                raise ServiceError("workspace_contract_required")
            baseline = await self.subagents.workspace_baseline(run_id)
            if child_facts is not None:
                child_scope = await self.subagents.session_tools.by_run(run_id)
                patch = await self.subagents.child_workspace_host.collect_patch_for_run(child_scope)
                await emit("workspace_patch", {"patch": patch.model_dump(mode="json"),
                                               "fingerprint": patch.fingerprint})
                assert_target_current()
                return
            patch = await WorkspaceIsolation(SandboxWorkspaceReader(
                sandbox_service, actor,
            )).collect(assignment, baseline)
            assert_target_current()
            patch_dump = patch.model_dump(mode="json")
            payload: dict[str, Any] = {
                "fingerprint": patch.fingerprint,
                "patch_fingerprint": patch.fingerprint,
                "baseline_fingerprint": patch.baseline_fingerprint,
                "source_project_id": patch.source_project_id,
                "workspace_project_id": patch.workspace_project_id,
                "directory": patch.directory, "mode": patch.mode,
                "input_version": patch.input_version, "truncated": patch.truncated,
                "changes": [{"path": change.path, "kind": change.kind,
                    "base_sha256": change.base_sha256, "result_sha256": change.result_sha256,
                    "size": change.size, "binary": change.binary} for change in patch.changes],
            }
            if len(encoded(patch_dump).encode("utf-8")) <= 524_288:
                payload["patch"] = patch_dump
            await emit("workspace_patch", payload)
