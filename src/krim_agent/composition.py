"""唯一装配点；交互与有限Eval借用同一RunService、SQLite和资源所有权。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Any, cast

from pydantic import JsonValue

from krim_agent.account_mcp.secrets import AuthenticatedSecretVault, MasterKeyring
from krim_agent.account_mcp.service import AccountMCPService
from krim_agent.accounts.service import IdentityService
from krim_agent.collaboration.configuration import CollaborationConfiguration
from krim_agent.composition_builders import (
    attach_collaboration_resources,
    attach_observability,
    attach_product_evaluation,
    build_development_runtime,
    build_session_feature_services,
    evaluation_database_path,
    resolve_startup_config,
    settled_close,
)
from krim_agent.composition_policy import (
    build_execution_policy_recheck,
    build_identity_change_handler,
    build_run_tool_factory,
    build_turn_environment_check,
)
from krim_agent.config import SESSION_FIELDS, Settings
from krim_agent.configuration import ServiceConfiguration
from krim_agent.context.service import ContextService
from krim_agent.contracts import ServiceError
from krim_agent.development.configuration import DevelopmentConfiguration
from krim_agent.development.service import DevelopmentService
from krim_agent.evaluation.app import EvalApplication
from krim_agent.evaluation.automation import EvaluationAutomation
from krim_agent.evaluation.product import EvaluationProduct
from krim_agent.evaluation.service import EvaluationService
from krim_agent.execution_environments.resolver import ExecutionEnvironmentResolver
from krim_agent.extensions import ExtensionService
from krim_agent.goals import GoalService
from krim_agent.interaction import InteractionService
from krim_agent.observation_diagnostics import PricingTable
from krim_agent.otel_exporter import LangfuseOtlpExporter
from krim_agent.planning.service import PlanningService
from krim_agent.providers.openai_compatible import OpenAICompatibleConfig, OpenAICompatibleProvider
from krim_agent.providers.types import ModelProvider
from krim_agent.providers.unconfigured import UnconfiguredProvider
from krim_agent.runtime.collaboration_resource_host import CollaborationResourceHost
from krim_agent.runtime.contracts import settled
from krim_agent.runtime.engine import AgentLoop
from krim_agent.runtime.service import RunBinding, RunService
from krim_agent.runtime.session_media import SessionMediaHost
from krim_agent.sandbox.configuration import SandboxConfiguration
from krim_agent.sandbox.operations import SandboxOperations
from krim_agent.sandbox.service import SandboxService
from krim_agent.security import AccessPolicy
from krim_agent.sessions.service import SessionService
from krim_agent.storage.sqlite import SQLiteStore
from krim_agent.subagents.configuration import SubagentsConfiguration
from krim_agent.subagents.service import SubagentService
from krim_agent.tools.bundles import policy_spec
from krim_agent.tools.core import Invocation, Policy, PostHook, PreHook, ToolSpec
from krim_agent.tools.executor import ToolExecutor
from krim_agent.tools.memory import MemoryToolService
from krim_agent.tools.registry import ToolRegistry
from krim_agent.tools.runtime import ToolRuntime, ToolRuntimeConfig
from krim_agent.workspace.artifacts import ArtifactStore

if TYPE_CHECKING:
    from krim_agent.channels.service import ChannelService
    from krim_agent.collaboration.application import CollaborationApplication


@dataclass
class Application:
    store: SQLiteStore
    service: RunService
    provider: ModelProvider
    settings: Settings
    owns_provider: bool
    owned_providers: tuple[ModelProvider, ...] = ()
    evaluations: EvaluationService | None = None
    sessions: SessionService | None = None
    access_policy: AccessPolicy | None = field(default=None, repr=False)
    _close_task: asyncio.Task[None] | None = field(default=None, init=False)
    artifacts: ArtifactStore | None = None
    product_evaluations: EvalApplication | None = None
    evaluation_product: EvaluationProduct | None = None
    evaluation_automation: EvaluationAutomation | None = None
    tool_runtime: ToolRuntime | None = None
    identities: IdentityService | None = field(default=None, repr=False)
    sandbox: SandboxService | None = None
    extensions: ExtensionService | None = None
    account_mcp: AccountMCPService | None = None
    development: DevelopmentService | None = None
    planning: PlanningService | None = None
    interactions: InteractionService | None = None
    memory_tools: MemoryToolService | None = None
    context_service: ContextService | None = None
    goals: GoalService | None = None
    media: SessionMediaHost | None = None
    subagents: SubagentService | None = None
    configuration_snapshot: dict[str, JsonValue] = field(default_factory=dict, repr=False)
    model_gateways: Any | None = None
    collaboration: CollaborationApplication | None = None
    channels: ChannelService | None = None
    collaboration_resources: CollaborationResourceHost | None = None
    environments: ExecutionEnvironmentResolver | None = None
    pricing_table: PricingTable | None = None
    otlp_exporter: LangfuseOtlpExporter | None = None

    async def __aenter__(self) -> Application:
        return self

    async def __aexit__(
        self,
        kind: type[BaseException] | None,
        value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.close()

    async def close(self) -> None:
        self.service._external()
        if self.evaluations is not None:
            self.evaluations._external()
        if self.product_evaluations is not None:
            self.product_evaluations.kernel._external()
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close())
        await settled(self._close_task)

    async def _close(self) -> None:
        async def _close_admission() -> None:
            async with self.service._admission:
                self.service.closed = True

        async def _close_owned_providers() -> None:
            outcomes = await asyncio.gather(
                *(p.close() for p in self.owned_providers), return_exceptions=True
            )
            for outcome in outcomes:
                if isinstance(outcome, BaseException):
                    raise outcome

        # Execute shutdown steps in strict reverse-dependency order. Every step
        # runs even if an earlier step raises, matching nested try/finally
        # semantics without deep indentation.
        steps: list[Callable[[], Awaitable[Any]]] = []
        if self.collaboration is not None:
            steps.append(self.collaboration.close)
        if self.evaluation_automation is not None:
            steps.append(self.evaluation_automation.close)
        steps.append(_close_admission)
        if self.subagents is not None:
            steps.append(self.subagents.drain)
        if self.product_evaluations is not None:
            steps.append(self.product_evaluations.close)
        if self.sessions is not None:
            steps.append(self.sessions.close)
        if self.evaluations is not None:
            steps.append(self.evaluations.close)
        steps.append(self.service.close)
        if self.service.model_gateway is not None:
            steps.append(self.service.model_gateway.close)
        if self.artifacts is not None:
            steps.append(self.artifacts.close)
        if self.account_mcp is not None:
            steps.append(self.account_mcp.close)
        if self.tool_runtime is not None:
            steps.append(self.tool_runtime.close)
        steps.append(_close_owned_providers)
        if self.development is not None:
            steps.append(self.development.close)
        if self.collaboration_resources is not None:
            steps.append(self.collaboration_resources.close)
        if self.sandbox is not None:
            steps.append(self.sandbox.close)
        if self.otlp_exporter is not None:
            steps.append(self.otlp_exporter.close)
        if self.identities is not None:
            steps.append(self.identities.close)
        steps.append(self.store.close)

        last_error: BaseException | None = None
        for step in steps:
            try:
                await step()
            except BaseException as exc:
                last_error = exc
        if last_error is not None:
            raise last_error


_evaluation_database_path = evaluation_database_path


async def _close_owned_providers(owned: list[ModelProvider]) -> None:
    unique = tuple({id(p): p for p in owned}.values())
    if not unique:
        return
    outcomes = await settled(
        asyncio.gather(*(p.close() for p in unique), return_exceptions=True)
    )
    for outcome in outcomes:
        if isinstance(outcome, BaseException):
            raise outcome from None


def _resolve_policy_spec(registry: ToolRegistry, invocation: Invocation) -> ToolSpec:
    # Indirect through the module global so tests monkeypatching
    # ``composition.policy_spec`` after ``open_application`` still take effect.
    return policy_spec(registry, invocation)


async def open_application(
    path: Path,
    *,
    settings: Settings | None = None,
    provider: ModelProvider | None = None,
    registry: ToolRegistry | None = None,
    policy: Policy | None = None,
    http_config: OpenAICompatibleConfig | None = None,
    pre: PreHook | None = None,
    post: PostHook | None = None,
    access_policy: AccessPolicy | None = None,
    tool_config: ToolRuntimeConfig | None = None,
    development_configuration: DevelopmentConfiguration | None = None,
    sandbox_configuration: SandboxConfiguration | None = None,
    configuration: ServiceConfiguration | None = None,
    legacy_artifact_root: Path | None = None,
    personal_mcp_key_file: Path | None = None,
    subagent_configuration: SubagentsConfiguration | None = None,
    model_routes: Mapping[str, ModelProvider] | None = None,
    collaboration_configuration: CollaborationConfiguration | None = None,
) -> Application:
    startup = await resolve_startup_config(
        path,
        settings=settings,
        provider=provider,
        registry=registry,
        http_config=http_config,
        access_policy=access_policy,
        tool_config=tool_config,
        development_configuration=development_configuration,
        sandbox_configuration=sandbox_configuration,
        configuration=configuration,
        legacy_artifact_root=legacy_artifact_root,
        personal_mcp_key_file=personal_mcp_key_file,
        subagent_configuration=subagent_configuration,
        model_routes=model_routes,
        collaboration_configuration=collaboration_configuration,
    )
    config = startup.config
    primary_settings = startup.primary_settings
    http_config = startup.http_config
    active_access = startup.active_access
    tools = startup.tools
    external_config = startup.external_config
    development_configuration = startup.development_configuration
    sandbox_configuration = startup.sandbox_configuration
    legacy_artifact_root = startup.legacy_artifact_root
    personal_mcp_key_file = startup.personal_mcp_key_file
    subagent_configuration = startup.subagent_configuration
    collaboration_configuration = startup.collaboration_configuration
    evaluation_path = startup.evaluation_path

    async with AsyncExitStack() as stack:
        store = await SQLiteStore.open(path, max_events=config.max_events)
        stack.push_async_callback(settled_close, store.close)

        identities = await IdentityService.open(store)
        stack.push_async_callback(settled_close, identities.close)
        if personal_mcp_key_file is not None and not identities.managed:
            raise ServiceError("accounts_not_initialized", 422)
        personal_mcp_vault = (
            AuthenticatedSecretVault(MasterKeyring.load(personal_mcp_key_file))
            if personal_mcp_key_file is not None
            else None
        )
        if identities.managed and (
            config.identity_mode == "legacy"
            or active_access is not None
            or config.api_key.get_secret_value()
        ):
            raise ServiceError("identity_mode_conflict", 422)
        if config.identity_mode == "managed" and not identities.managed:
            raise ServiceError("accounts_not_initialized", 422)
        if sandbox_configuration is not None and not identities.managed:
            raise ServiceError("accounts_not_initialized", 422)

        tool_runtime: ToolRuntime | None = None
        if external_config is not None and (provider is not None or http_config is not None):
            # Management-only startup must not open remote tools for an Agent
            # that has no model and no executable binding.
            tool_runtime = await ToolRuntime.open(tools, external_config, policy)
            stack.push_async_callback(settled_close, tool_runtime.close)
            tools, policy = tool_runtime.registry, tool_runtime.policy

        # Retired workspace runs are recovered as interrupted, never replayed
        # against a different environment or newly configured model.
        await store.recover()
        from krim_agent.storage.sessions import retire_queued_targets

        await retire_queued_targets(store)

        artifacts: ArtifactStore | None = None
        if legacy_artifact_root is not None:
            artifacts = ArtifactStore(store, legacy_artifact_root, read_only=True)
            stack.push_async_callback(settled_close, artifacts.close)

        owned: list[ModelProvider] = []
        stack.push_async_callback(_close_owned_providers, owned)
        selected: ModelProvider = (
            provider
            if provider is not None
            else OpenAICompatibleProvider(http_config, max_connections=config.max_active_runs)
            if http_config is not None
            else UnconfiguredProvider()
        )
        if provider is None:
            owned.append(selected)

        executor = ToolExecutor(tools, policy, pre, post)
        loop = AgentLoop(store, selected, executor, primary_settings)
        target: dict[str, JsonValue] = {
            "version": config.target_version,
            "system_prompt": config.system_prompt,
            "tools": cast(JsonValue, tools.schemas()),
            "limits": config.model_dump(
                mode="json", exclude={"database", "api_key", "system_prompt", *SESSION_FIELDS}
            ),
        }
        bindings: dict[str, RunBinding] = {}
        delegates: dict[str, RunBinding] = {}
        gateway_templates: dict[str, RunBinding] = {}
        if not isinstance(selected, UnconfiguredProvider):
            bindings["target-http"] = RunBinding.freeze("target-http", loop, primary_settings)
        else:
            # model:null：宿主provider不可执行。模板binding不进公共bindings——
            # 管理-only契约（bindings为空、healthz unconfigured、profiles 404、
            # 共享loop不注册会话工具）保持不变；模板用独立AgentLoop装配，
            # 供每会话网关复制并替换provider后获得完整会话工具面。
            gateway_templates["target-http"] = RunBinding.freeze(
                "target-http",
                AgentLoop(store, selected, executor, primary_settings),
                primary_settings,
            )

        sandbox_service = (
            SandboxService(store, identities, sandbox_configuration)
            if sandbox_configuration is not None
            else None
        )
        if sandbox_service is not None:
            stack.push_async_callback(settled_close, sandbox_service.close)
        if (
            sandbox_service is not None
            and sandbox_service.configuration.command_image is not None
            and ("target-http" in bindings or "target-http" in gateway_templates)
        ):
            destinations = bindings if "target-http" in bindings else gateway_templates
            base_binding = destinations.get("target-http")
            if base_binding is None:
                raise ServiceError("provider_not_configured", 503)
            sandbox_operations = SandboxOperations(sandbox_service)
            sandbox_settings = base_binding.settings.model_copy(
                update={"target_version": "sandbox/1"}
            )
            sandbox_loop = AgentLoop(
                store,
                base_binding.loop.provider,
                ToolExecutor(sandbox_operations.registry(), sandbox_operations.policy, pre, post),
                sandbox_settings,
                sandbox=sandbox_operations,
            )
            destinations["target-http"] = RunBinding.freeze(
                "target-http", sandbox_loop, sandbox_settings
            )

        application: Application | None = None
        service_ref: RunService | None = None

        development: DevelopmentService | None = None
        if development_configuration is not None:
            development = await build_development_runtime(
                stack=stack,
                store=store,
                identities=identities,
                sandbox_service=sandbox_service,
                development_configuration=development_configuration,
                personal_mcp_vault=personal_mcp_vault,
                selected=selected,
                config=config,
                pre=pre,
                post=post,
                bindings=bindings,
                gateway_templates=gateway_templates,
                get_application=lambda: application,
            )

        features = build_session_feature_services(
            store=store,
            identities=identities,
            active_access=active_access,
            sandbox_service=sandbox_service,
            development=development,
            development_configuration=development_configuration,
            configuration=configuration,
            collaboration_configuration=collaboration_configuration,
            bindings=bindings,
            gateway_templates=gateway_templates,
            get_service=lambda: service_ref,
            get_application=lambda: application,
        )
        session_tools = features.session_tools
        planning = features.planning
        interactions = features.interactions

        from krim_agent.subagents.composition import prepare as prepare_subagents

        prepared_subagents = prepare_subagents(
            store,
            subagent_configuration or SubagentsConfiguration(),
            bindings,
            session_tools,
            main_provider=selected,
            main_model=http_config,
            models=configuration.models if configuration is not None else {},
            owned_providers=owned,
            model_routes=model_routes,
            sandbox_service=sandbox_service,
        )
        subagents = prepared_subagents.service if prepared_subagents is not None else None
        if subagents is not None:
            subagents.authorize_session = planning.authorize
            subagents.sandbox_service = sandbox_service
        if prepared_subagents is not None:
            delegates.update(prepared_subagents.delegates)
            await prepared_subagents.service.recover()
        for key in gateway_templates:
            moved = bindings.pop(key, None)
            # prepare重新冻结后的模板才是带组合executor/settings的装配形态。
            if moved is not None:
                gateway_templates[key] = moved

        target["tools"] = cast(JsonValue, loop.executor.registry.schemas())
        service = RunService(
            store,
            loop,
            config,
            target,
            bindings,
            delegates=delegates,
            subagents_store=subagents.repository if subagents is not None else None,
        )
        service_ref = service
        stack.push_async_callback(settled_close, service.close)
        if prepared_subagents is not None:
            prepared_subagents.attach(service, session_tools)
        session_tools.runtime = service
        service.interactions = interactions
        interactions.on_answer = service.input_answered
        service.session_tool_host = session_tools
        service.tool_runtime = tool_runtime

        account_mcp = AccountMCPService(
            store,
            identities if identities.managed else None,
            personal_mcp_vault,
            pool_idle_ttl=90.0 if identities.managed else 0.0,
        )
        stack.push_async_callback(settled_close, account_mcp.close)
        service.account_mcp = account_mcp if identities.managed else None

        resources: CollaborationResourceHost | None = None
        if collaboration_configuration is not None and collaboration_configuration.enabled:
            resources = await attach_collaboration_resources(
                stack=stack,
                store=store,
                service=service,
                identities=identities,
                active_access=active_access,
                sandbox_service=sandbox_service,
                development=development,
                get_application=lambda: application,
            )

        from krim_agent.project_access.auto_review import AutoReviewer

        automatic_review = AutoReviewer(store, service)
        service.run_tool_factory = build_run_tool_factory(
            store=store,
            service=service,
            session_tools=session_tools,
            interactions=interactions,
            automatic_review=automatic_review,
            media=features.media,
            tool_runtime=tool_runtime,
            resources=resources,
            subagents=subagents,
            delegates=delegates,
            get_application=lambda: application,
            policy_spec_lookup=_resolve_policy_spec,
        )
        service.execution_policy_recheck = build_execution_policy_recheck(
            store=store,
            session_tools=session_tools,
            interactions=interactions,
            automatic_review=automatic_review,
            get_application=lambda: application,
        )

        # 统一执行环境解析：Code 与协作成员都经它按项目与授权决定环境，
        # 不再由产品入口各自挑目标。绑定按需读取，装配后新增的目标同样可见。
        def environment_targets() -> dict[str, RunBinding]:
            gateway = getattr(service, "model_gateway", None)
            return {**getattr(gateway, "templates", {}), **service.bindings}

        environments = ExecutionEnvironmentResolver(store, environment_targets)
        session_tools.environment_check_in_transaction = environments.check_scope_in_transaction
        store.turn_environment_check = build_turn_environment_check(
            identities=identities,
            active_access=active_access,
            environments=environments,
        )

        dispatch_ready = asyncio.Event()
        application = Application(
            store,
            service,
            selected,
            config,
            provider is None,
            tuple({id(p): p for p in owned}.values()),
            EvaluationService(store, service),
            SessionService(
                store,
                service,
                config,
                identities=identities if identities.managed else None,
                account_mcp=account_mcp if identities.managed else None,
                goals=features.goals,
                dispatch_ready=dispatch_ready,
                environments=environments,
                development=development,
            ),
            active_access,
            artifacts=artifacts,
            tool_runtime=tool_runtime,
            identities=identities,
            sandbox=sandbox_service,
            extensions=features.extensions,
            planning=planning,
            interactions=interactions,
            memory_tools=features.memory_tools,
            context_service=features.context_service,
            goals=features.goals,
            media=features.media,
            subagents=subagents,
            collaboration_resources=resources,
            account_mcp=account_mcp if identities.managed else None,
            development=development,
            configuration_snapshot=configuration.snapshot if configuration is not None else {},
            environments=environments,
        )
        # Ownership of all resources now belongs to ``application.close()``.
        stack.pop_all()
        stack.push_async_callback(settled_close, application.close)

        if subagents is not None:
            subagents.application = application
        from krim_agent.model_gateway.runtime import GatewayRuntime
        from krim_agent.model_gateway.service import ModelGatewayService

        application.model_gateways = ModelGatewayService(store, personal_mcp_vault)
        service.model_gateway = GatewayRuntime(
            application.model_gateways,
            service,
            templates=gateway_templates or None,
        )
        if collaboration_configuration is not None and collaboration_configuration.enabled:
            from krim_agent.collaboration.application import CollaborationApplication

            application.collaboration = CollaborationApplication(
                application, collaboration_configuration,
            )
            application.collaboration.attach_channels()
            application.collaboration.attach_execution()
        attach_observability(
            application=application,
            store=store,
            service=service,
            configuration=configuration,
        )
        features.goals.queue = application.sessions
        await attach_product_evaluation(
            application=application,
            store=store,
            service=service,
            config=config,
            evaluation_path=evaluation_path,
            bindings=bindings,
            gateway_templates=gateway_templates,
            active_access=active_access,
            identities=identities,
        )
        identities.on_change = build_identity_change_handler(
            store=store, service=service, get_application=lambda: application,
        )
        if store.schema_version >= 19 and not store.readonly:
            await service.reconcile_execution_policies()
        if application.collaboration is not None:
            await application.collaboration.start()
        dispatch_ready.set()
        stack.pop_all()
        return application
