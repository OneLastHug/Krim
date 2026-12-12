"""Unified execution policy, principal resolution, and run-tool guards for composition."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from krim_agent.accounts.service import IdentityService
from krim_agent.contracts import ServiceError
from krim_agent.execution_environments.resolver import ExecutionEnvironmentResolver, project_tool
from krim_agent.interaction import InteractionService
from krim_agent.project_access.auto_review import AutoReviewer
from krim_agent.providers.openai_compatible import OpenAICompatibleProvider
from krim_agent.runtime.collaboration_resource_host import CollaborationResourceHost
from krim_agent.runtime.run_tools import RunTools, open_run_tools
from krim_agent.runtime.service import RunBinding, RunService
from krim_agent.runtime.session_media import SessionMediaHost
from krim_agent.runtime.session_tools import SessionToolHost
from krim_agent.security import LOCAL, AccessPolicy, PrincipalContext
from krim_agent.storage.sqlite import SQLiteStore
from krim_agent.subagents.service import SubagentService
from krim_agent.tools.core import Decision, Invocation, ToolSpec
from krim_agent.tools.executor import ToolExecutor
from krim_agent.tools.registry import ToolRegistry
from krim_agent.tools.runtime import ToolRuntime
from krim_agent.tools.session import SessionToolScope

if TYPE_CHECKING:
    from krim_agent.collaboration.application import CollaborationApplication
    from krim_agent.composition import Application


def resolve_principal(
    identities: IdentityService,
    active_access: AccessPolicy | None,
    principal_id: str,
    *,
    strict_local: bool = True,
) -> PrincipalContext:
    """Resolve a persisted principal_id to a PrincipalContext across managed/legacy/local modes."""
    if identities.managed:
        return identities.resolve(principal_id)
    if active_access is not None:
        credential = next(
            (item for item in active_access.credentials if item.principal_id == principal_id),
            None,
        )
        if credential is not None:
            return PrincipalContext(
                credential.principal_id,
                credential.generation,
                credential.memberships,
                credential.legacy,
            )
        raise ServiceError("unauthorized", 401)
    if not strict_local or principal_id == LOCAL.principal_id:
        return LOCAL
    raise ServiceError("unauthorized", 401)


async def authorize_collaboration_tool_in_tx(
    collaboration: CollaborationApplication | None,
    conn: Any,
    scope: SessionToolScope,
    invocation: Invocation,
    spec: ToolSpec,
    *,
    trusted_readonly_names: frozenset[str] = frozenset(),
) -> tuple[bool, bool]:
    """Authorize a tool call inside an existing read transaction.

    Shared single source of truth for ``resource_authority``, live ``guard``,
    and parked ``recheck_execution_policy``. Returns ``(action_call, preparing)``.
    """
    execution = getattr(collaboration, "execution", None)
    if collaboration is None or execution is None:
        return False, False
    action_call = bool(
        await collaboration.workspace_actions.authorize_tool_in_transaction(
            conn, scope, invocation, spec,
        )
    )
    if action_call:
        return True, False
    recovery_call = bool(
        await collaboration.workspace_recovery.authorize_tool_in_transaction(
            conn, scope, invocation, spec,
        )
    )
    if recovery_call:
        return False, False
    preparing = bool(
        await execution.authorize_preparation_tool_in_transaction(
            conn, scope, invocation, spec,
        )
    )
    if not preparing:
        await execution.authorize_tool_in_transaction(
            conn, scope, spec, trusted_readonly_names=trusted_readonly_names,
        )
    return False, preparing


async def evaluate_execution_policy(
    *,
    store: SQLiteStore,
    interactions: InteractionService,
    automatic_review: AutoReviewer,
    collaboration: CollaborationApplication | None,
    scope: SessionToolScope,
    spec: ToolSpec,
    invocation: Invocation,
    trusted_readonly_names: frozenset[str] = frozenset(),
    allow_projectless_decision: bool = True,
) -> Decision:
    """Unified execution-policy gate shared by live tool admission and parked approval rechecks."""
    from krim_agent.project_access.execution import session_decision

    action_call = False
    preparing = False
    if collaboration is not None and getattr(collaboration, "execution", None) is not None:
        action_call, preparing = await store.work_read(
            lambda conn: authorize_collaboration_tool_in_tx(
                collaboration,
                conn,
                scope,
                invocation,
                spec,
                trusted_readonly_names=trusted_readonly_names,
            )
        )
        scope.check()
    if spec.name == "remove" and not action_call:
        return "deny"
    if scope.project_id is None and not allow_projectless_decision:
        if project_tool(spec):
            return "deny"
        return "ask"  # Legacy confirmations are not silently policy-approved.
    if not await interactions.permits(
        scope, spec, trusted_readonly_names=trusted_readonly_names, invocation=invocation,
    ):
        return "deny"
    return await session_decision(
        store,
        scope,
        spec,
        invocation,
        trusted_readonly_names=trusted_readonly_names,
        trusted_preparation=preparing,
        reviewer=lambda policy: automatic_review.decide(scope, spec, invocation, policy),
        report=lambda source, decision, version: automatic_review.record_policy(
            invocation, source, decision, version,
        ),
    )


# Low-frequency tools deferred to on-demand ``tool_search`` activation when
# ``Settings.slim_core_tools`` is enabled for standalone code sessions.
_STANDALONE_DEFERRED_TOOLS = frozenset({
    "list_agents",
    "interrupt_agent",
    "close_agent",
    "workspace_diff",
    "workspace_integrate",
    "goal_status",
    "goal_update",
    "compact_context",
})
_STANDALONE_DEFERRED_PREFIXES = ("memory_", "git_", "team_", "mcp_", "collab_")


def _is_standalone_core_tool(spec: ToolSpec) -> bool:
    if spec.name == "remove" or spec.name in _STANDALONE_DEFERRED_TOOLS:
        return False
    return not spec.name.startswith(_STANDALONE_DEFERRED_PREFIXES)


def build_run_tool_factory(
    *,
    store: SQLiteStore,
    service: RunService,
    session_tools: SessionToolHost,
    interactions: InteractionService,
    automatic_review: AutoReviewer,
    media: SessionMediaHost,
    tool_runtime: ToolRuntime | None,
    resources: CollaborationResourceHost | None,
    subagents: SubagentService | None,
    delegates: dict[str, RunBinding],
    get_application: Callable[[], Application | None],
    policy_spec_lookup: Callable[[ToolRegistry, Invocation], ToolSpec],
) -> Callable[[SessionToolScope, ToolExecutor], Awaitable[RunTools]]:
    """Construct the per-run tool factory wired onto ``RunService.run_tool_factory``."""

    async def open_tools(scope: SessionToolScope, base: ToolExecutor) -> RunTools:
        state: dict[str, RunTools] = {}
        child_profile = None
        process_child = False
        excluded: frozenset[str] = frozenset()
        if subagents is not None:
            owner = await session_tools.child_run_owner(scope.run_id)
            if owner is not None:
                from krim_agent.subagents.configuration import SubagentProfileConfiguration

                task = await subagents.repository.task(owner["task_id"])
                child_profile = SubagentProfileConfiguration.model_validate(
                    task["input"].get("profile_snapshot", {}),
                )
                if child_profile.provider == "process":
                    from krim_agent.subagents.providers.process import ProcessAgentLoop

                    child_snapshot = await store.snapshot(scope.run_id)
                    child_key = child_snapshot.target.get("key")
                    child_binding = (
                        delegates.get(child_key) if isinstance(child_key, str) else None
                    )
                    process_child = child_binding is not None and isinstance(
                        child_binding.loop, ProcessAgentLoop,
                    )
                excluded = frozenset({
                    "plan_update",
                    "goal_update",
                    "compact_context",
                    "workspace_integrate",
                })

        def child_allows(spec: ToolSpec, readonly: frozenset[str]) -> bool:
            if child_profile is None:
                return True
            if spec.name in excluded or (
                child_profile.tools is not None and spec.name not in child_profile.tools
            ):
                return False
            if child_profile.workspace != "shared_read_only":
                return True
            if spec.name in {"ask_user", "enter_plan_mode", "exit_plan_mode"}:
                return spec.source is None and spec.capability == "session_state"
            return spec.name in readonly or (
                spec.risk == "read" and (spec.source is None or spec.source.kind == "http")
            )

        async def guard(invocation: Invocation) -> Decision:
            current_scope = await session_tools.resolve(invocation)
            spec = policy_spec_lookup(policy_registry, invocation)
            if current_scope.project_id is None and project_tool(spec):
                raise ServiceError("permission_denied", 403)
            from krim_agent.subagents.providers.process import is_internal_process_invocation

            internal_process = process_child and is_internal_process_invocation(invocation)
            if not internal_process and not child_allows(
                spec, state["runtime"].trusted_readonly_names,
            ):
                return "deny"
            application = get_application()
            return await evaluate_execution_policy(
                store=store,
                interactions=interactions,
                automatic_review=automatic_review,
                collaboration=application.collaboration if application is not None else None,
                scope=current_scope,
                spec=spec,
                invocation=invocation,
                trusted_readonly_names=state["runtime"].trusted_readonly_names,
                allow_projectless_decision=True,
            )

        application = get_application()
        slim_code_session = False
        if (
            application is not None
            and application.settings.slim_core_tools
            and child_profile is None
        ):
            from krim_agent.storage.models import sessions
            from krim_agent.storage.session_origins import code_sessions

            async def _is_code_session(conn: Any) -> bool:
                found = await conn.scalar(
                    select(sessions.c.id).where(
                        sessions.c.id == scope.session_id,
                        code_sessions(store.schema_version),
                    )
                )
                return found is not None

            slim_code_session = await store.work_read(_is_code_session)

        runtime = await open_run_tools(
            base,
            scope=scope,
            resolve=session_tools.resolve,
            host=tool_runtime,
            account_mcp=service.account_mcp,
            guard=guard,
            media_sink=media.media_sink,
            deny=excluded,
            effect_scope=resources.effect_scope if resources is not None else None,
            initial_filter=_is_standalone_core_tool if slim_code_session else None,
        )
        state["runtime"] = runtime
        runtime.visible = frozenset(
            spec.name for spec, _ in runtime.executor.registry._frozen if spec.name != "remove"
        )
        if scope.project_id is None:
            runtime.visible = frozenset(
                spec.name
                for spec, _ in runtime.executor.registry._frozen
                if spec.name != "remove" and not project_tool(spec)
            )
        if slim_code_session:
            runtime.visible = frozenset(
                name for name in runtime.visible if not name.startswith("collab_")
            )
        # Never advertise view_image when the active model/development config cannot accept images.
        snapshot = await store.snapshot(scope.run_id)
        active_binding = await service._binding_for_run(snapshot)
        active_provider = active_binding.loop.provider if active_binding is not None else None
        if (
            isinstance(active_provider, OpenAICompatibleProvider)
            and not active_provider.config.allow_images
        ) or (
            application is not None
            and application.development is not None
            and not application.development.configuration.model_images
            and not (
                isinstance(active_provider, OpenAICompatibleProvider)
                and active_provider.config.allow_images
            )
        ):
            runtime.visible = runtime.visible - {"view_image"}
        collaboration = application.collaboration if application is not None else None
        if collaboration is not None and collaboration.execution is not None:
            ceiling = await collaboration.execution.visible_tool_names(
                scope, tuple(spec for spec, _ in runtime.executor.registry._frozen),
            )
            if ceiling is not None:
                runtime.visible = (
                    ceiling if runtime.visible is None else ceiling & runtime.visible
                )
        # Isolated executors project calls back to their original policy identity.
        # Keep that registry even when the SDK derives the execution surface.
        policy_registry = runtime.executor.registry
        if child_profile is not None:
            readonly = runtime.trusted_readonly_names
            children_visible = frozenset(
                spec.name
                for spec, _ in runtime.executor.registry._frozen
                if child_allows(spec, readonly)
            )
            runtime.visible = (
                children_visible
                if runtime.visible is None
                else children_visible & runtime.visible
            )
        return runtime

    return open_tools


def build_execution_policy_recheck(
    *,
    store: SQLiteStore,
    session_tools: SessionToolHost,
    interactions: InteractionService,
    automatic_review: AutoReviewer,
    get_application: Callable[[], Application | None],
) -> Callable[[str, Invocation, ToolSpec], Awaitable[Decision]]:
    """Construct the parked-approval reevaluation callback for ``RunService``."""

    async def recheck_execution_policy(
        session_id: str, invocation: Invocation, spec: ToolSpec,
    ) -> Decision:
        scope = await session_tools.policy_scope(invocation.run_id)
        if scope.session_id != session_id:
            return "deny"
        application = get_application()
        # Pending requests are not active producers. Reconstruct only their
        # persisted identity, never a callable tool scope or user approval.
        return await evaluate_execution_policy(
            store=store,
            interactions=interactions,
            automatic_review=automatic_review,
            collaboration=application.collaboration if application is not None else None,
            scope=scope,
            spec=spec,
            invocation=invocation,
            trusted_readonly_names=frozenset(),
            allow_projectless_decision=False,
        )

    return recheck_execution_policy


def build_turn_environment_check(
    *,
    identities: IdentityService,
    active_access: AccessPolicy | None,
    environments: ExecutionEnvironmentResolver,
) -> Callable[[Any, str], Awaitable[None]]:
    """Construct the pre-turn environment verification hook wired onto ``SQLiteStore``."""

    async def check_turn_environment(conn: Any, session_id: str) -> None:
        from krim_agent.storage.models import sessions

        owner = await conn.scalar(select(sessions.c.owner_id).where(sessions.c.id == session_id))
        actor = resolve_principal(identities, active_access, str(owner), strict_local=False)
        await environments.check_session(conn, actor, session_id)

    return check_turn_environment


def build_identity_change_handler(
    *,
    store: SQLiteStore,
    service: RunService,
    get_application: Callable[[], Application | None],
) -> Callable[[str, bool, str], Awaitable[None]]:
    """Construct the identity revocation callback wired onto ``IdentityService.on_change``."""

    async def identity_changed(principal_id: str, invalidate: bool, action: str) -> None:
        if not invalidate or action == "enable":
            return
        application = get_application()
        assert application is not None and application.sessions is not None
        # 身份快照已提交，先阻断后续派发，再等待已有执行按原取消协议收束。
        await application.sessions.revoke_principal(principal_id)
        if application.account_mcp is not None:
            await application.account_mcp.evict_principal(principal_id)
        if application.development is not None:
            await application.development.revoke_owner(principal_id)
        if application.evaluation_automation is not None:
            await application.evaluation_automation.cancel_principal(principal_id)
        # 兼容数据只有一个显式legacy主体。无Session关联的v1运行与旧评测
        # 全部属于该兼容域，不把它们误归平台管理员或普通账号。
        from krim_agent.storage.account_models import accounts

        legacy = await store.read(
            lambda conn: conn.scalar(
                select(accounts.c.legacy).where(accounts.c.principal_id == principal_id)
            )
        )
        if legacy:
            if application.evaluations is not None:
                for eval_id, task in list(application.evaluations.tasks.items()):
                    if not task.done():
                        await application.evaluations.cancel(eval_id)
            for run_id, task in list(service.tasks.items()):
                if not task.done() and (await store.snapshot(run_id)).session_context is None:
                    await service.cancel(run_id)

    return identity_changed
