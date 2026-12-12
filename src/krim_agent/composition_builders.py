"""Domain builders extracted from ``composition.open_application``."""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from copy import deepcopy
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import JsonValue

from krim_agent.account_mcp.secrets import AuthenticatedSecretVault
from krim_agent.accounts.service import IdentityService
from krim_agent.collaboration.configuration import CollaborationConfiguration
from krim_agent.composition_policy import (
    authorize_collaboration_tool_in_tx,
    resolve_principal,
)
from krim_agent.config import Settings, minimum_limit
from krim_agent.configuration import ServiceConfiguration
from krim_agent.context.service import ContextService
from krim_agent.context.tools import compact_context_bundle
from krim_agent.contracts import ServiceError, fingerprint
from krim_agent.development.configuration import DevelopmentConfiguration
from krim_agent.development.service import DevelopmentService
from krim_agent.evaluation.adapters.krim import NeutralKrimAdapter
from krim_agent.evaluation.adapters.krim_workbench import KrimWorkbenchAdapter
from krim_agent.evaluation.app import open_eval
from krim_agent.evaluation.automation import EvaluationAutomation
from krim_agent.evaluation.ports import AdapterLease
from krim_agent.evaluation.product import EvaluationProduct
from krim_agent.extensions import ExtensionService
from krim_agent.goals import GoalService
from krim_agent.interaction import InteractionService
from krim_agent.media.artifacts import SQLiteMediaArtifacts
from krim_agent.media.ffmpeg import FFmpegImageTransform
from krim_agent.media.service import ImageCapabilities
from krim_agent.otel_exporter import LangfuseOtlpExporter, OtlpLifecycleObserver
from krim_agent.planning.service import PlanningService
from krim_agent.providers.openai_compatible import (
    OpenAICompatibleConfig,
    OpenAICompatibleProvider,
    ProviderError,
)
from krim_agent.providers.types import ModelProvider
from krim_agent.providers.unconfigured import UnconfiguredProvider
from krim_agent.runtime.collaboration_resource_host import CollaborationResourceHost
from krim_agent.runtime.contracts import settled
from krim_agent.runtime.lifecycle import attach_lifecycle
from krim_agent.runtime.sdk_loop import DevelopmentSDKLoop
from krim_agent.runtime.service import RunBinding, RunService
from krim_agent.runtime.session_media import SessionMediaHost
from krim_agent.runtime.session_snapshots import SessionSnapshotProvider
from krim_agent.runtime.session_tools import SessionToolHost
from krim_agent.sandbox.configuration import SandboxConfiguration
from krim_agent.sandbox.service import SandboxService
from krim_agent.security import LOCAL, AccessPolicy, PrincipalContext
from krim_agent.source_fingerprints import reset_source_fingerprints
from krim_agent.storage.sqlite import SQLiteStore
from krim_agent.subagents.configuration import SubagentsConfiguration
from krim_agent.tools.bundles import compose_executor
from krim_agent.tools.core import Invocation, PostHook, PreHook, ToolSpec
from krim_agent.tools.executor import ToolExecutor
from krim_agent.tools.memory import MemoryToolService
from krim_agent.tools.registry import ToolRegistry
from krim_agent.tools.runtime import ToolRuntimeConfig
from krim_agent.tools.session import SessionToolScope, ToolBundle

if TYPE_CHECKING:
    from krim_agent.composition import Application


DEVELOPMENT_SYSTEM_PROMPT = (
    "你是Krim开发Agent。在已授权项目中使用Shell和文件工具完成任务。"
    "自行计划、开发、运行测试并根据失败修复。"
    "读写与检索项目文件优先使用read/list/find/search/write/edit，无需先跑rg或mkdir。"
    "同一文件有多处修改时，优先在单次edit中传edits列表批量原子替换；"
    "若需为整文件补注释或大面积改写，直接用单次write(expected_sha256=...)整文件写入，避免拆成多次零碎edit。"
    "检查实际退出码、日志与测试；只有用户明确要求的服务使用project_service。"
    "需要安装依赖时先查询dependency_capabilities，再用prepare_dependencies准备，"
    "通过dependency_status核实后继续构建和测试。项目已批准的下载由宿主自动绑定，"
    "不需要用户输入download_policy；不得猜测或扩大授权。"
    "仅在安装或运行第三方Python依赖时使用项目.venv解释器；纯标准库脚本可直接用python3运行。"
    "启动用户要求持续使用的预览服务时，使用project_service，"
    "省略timeout_seconds或设为null；wait_seconds仅控制等待启动返回，"
    "timeout_seconds是到期终止整个服务的总寿命，不可混用。"
    "用户明确要求限时服务或使用secret_refs时保留所需的有限寿命，不能擅自移除。"
    "用户要求Git提交或推送时，只操作明确授权的仓库和ref。"
    "多步骤复杂任务使用plan_update维护简洁步骤清单，执行中及时更新in_progress与completed。"
    "处于Plan只读模式时仅做只读调研与方案设计，完整方案可写入.krim/plans/<名称>.md并在回复中给出该相对路径供用户点击预览，最后调用exit_plan_mode确认；切勿将.krim/plans/加入git提交。"
)


def build_development_system_prompt(
    *,
    has_browser: bool,
    has_previews: bool,
    slim_core_tools: bool,
) -> str:
    """Assemble the development system prompt dynamically from real host capabilities."""
    parts = [DEVELOPMENT_SYSTEM_PROMPT]
    if has_previews:
        parts.append(
            "项目服务启动后注册预览并核实preview_status就绪；"
            "预览失败时检查原进程和日志，根据返回事实恢复，不能把结果未知当成可用。"
            "让用户通过产品的打开预览按钮访问；access_path是POST接口，不能当公开链接。"
        )
    if has_browser:
        parts.append(
            "可使用浏览器工具验证实际交互；"
            "截图工具返回的是产物引用，只有宿主附加图片后才能声称看到了图片。"
        )
    if slim_core_tools:
        parts.append(
            "需要子代理协作、计划/目标管理、记忆或Git等进阶工具时，"
            "可通过tool_search按需检索并激活。"
        )
    return "".join(parts)


async def settled_close(close_fn: Callable[[], Awaitable[Any]]) -> None:
    """Await a resource close callback without letting caller cancellation interrupt cleanup."""
    await settled(close_fn())


def evaluation_database_path(database: Path, configured: Path | None) -> Path:
    # 在写端准入前固定可信启动路径，不把相对路径解析留到运行中。
    selected = (configured or database.with_name(database.stem + ".eval.sqlite")).absolute()
    if selected == database.absolute():
        raise ServiceError("invalid_input", 422)
    return selected


@dataclass(frozen=True)
class ResolvedStartupConfig:
    config: Settings
    primary_settings: Settings
    http_config: OpenAICompatibleConfig | None
    active_access: AccessPolicy | None
    tools: ToolRegistry
    external_config: ToolRuntimeConfig | None
    development_configuration: DevelopmentConfiguration | None
    sandbox_configuration: SandboxConfiguration | None
    legacy_artifact_root: Path | None
    personal_mcp_key_file: Path | None
    subagent_configuration: SubagentsConfiguration | None
    collaboration_configuration: CollaborationConfiguration | None
    evaluation_path: Path | None


async def resolve_startup_config(
    path: Path,
    *,
    settings: Settings | None,
    provider: ModelProvider | None,
    registry: ToolRegistry | None,
    http_config: OpenAICompatibleConfig | None,
    access_policy: AccessPolicy | None,
    tool_config: ToolRuntimeConfig | None,
    development_configuration: DevelopmentConfiguration | None,
    sandbox_configuration: SandboxConfiguration | None,
    configuration: ServiceConfiguration | None,
    legacy_artifact_root: Path | None,
    personal_mcp_key_file: Path | None,
    subagent_configuration: SubagentsConfiguration | None,
    model_routes: Any,
    collaboration_configuration: CollaborationConfiguration | None,
) -> ResolvedStartupConfig:
    """Validate and normalize startup inputs before opening SQLite or side-effecting services."""
    if configuration is not None:
        if (
            any(
                item is not None
                for item in (
                    settings,
                    provider,
                    registry,
                    http_config,
                    access_policy,
                    tool_config,
                    development_configuration,
                    sandbox_configuration,
                    legacy_artifact_root,
                    personal_mcp_key_file,
                    subagent_configuration,
                    model_routes,
                    collaboration_configuration,
                )
            )
            or path != configuration.settings.database
        ):
            raise ServiceError("invalid_input", 422)
        settings = configuration.settings
        http_config = configuration.model
        sandbox_configuration = configuration.sandbox
        development_configuration = configuration.development
        tool_config = configuration.tools
        access_policy = configuration.access
        legacy_artifact_root = configuration.legacy_artifact_root
        personal_mcp_key_file = configuration.personal_mcp_key_file
        subagent_configuration = configuration.subagents
        collaboration_configuration = configuration.collaboration

    try:
        config = Settings.model_validate(
            settings.model_dump() if settings is not None else {"database": path}
        )
    except ValueError:
        raise ServiceError("invalid_input", 422) from None
    if config.evaluation_automation_enabled and not config.product_eval_enabled:
        raise ServiceError("invalid_input", 422)
    if development_configuration is not None:
        if "history_compaction" in development_configuration.model_fields_set or any(
            name in development_configuration.model_fields_set
            and getattr(development_configuration, name) is not None
            for name in ("max_steps", "max_tool_calls")
        ):
            # Do not silently discard an explicitly supplied legacy safeguard.
            # The same limits must be declared in the shared execution policy.
            raise ServiceError("invalid_input", 422)
        if sandbox_configuration is None:
            raise ServiceError("sandbox_config_invalid", 422)

    reset_source_fingerprints()
    if isinstance(provider, OpenAICompatibleProvider):
        if http_config is not None or provider.binding_token() != provider._sealed:
            raise ProviderError("provider_config", 422)
        http_config = provider.config
    if http_config is not None:
        try:
            http_config = OpenAICompatibleConfig.model_validate(http_config.model_dump())
            http_config = http_config.model_copy(
                update={
                    "max_tool_calls": minimum_limit(
                        config.max_tools_per_step, http_config.max_tool_calls
                    ),
                }
            )
        except ValueError:
            raise ProviderError("provider_config", 422) from None

    primary_settings = config.model_copy(
        update={
            "max_tools_per_step": minimum_limit(
                config.max_tools_per_step,
                http_config.max_tool_calls if http_config is not None else None,
            ),
            "max_request_bytes": minimum_limit(
                config.max_request_bytes,
                http_config.max_request_bytes if http_config is not None else None,
            ),
        }
    )
    try:
        active_access = (
            AccessPolicy.model_validate(deepcopy(access_policy.model_dump()))
            if access_policy is not None
            else None
        )
    except ValueError:
        raise ServiceError("access_policy_invalid", 422) from None
    if active_access is not None and config.api_key.get_secret_value():
        raise ServiceError("access_policy_invalid", 422)

    tools = registry if registry is not None else ToolRegistry(())
    external_config = tool_config
    if external_config is not None and external_config.web_result_root is None:
        database_path = await asyncio.to_thread(path.absolute)
        external_config = replace(
            external_config,
            web_result_root=database_path.with_name(database_path.name + ".web-results"),
        )
    evaluation_path = (
        evaluation_database_path(path, config.product_eval_database)
        if config.product_eval_enabled
        else None
    )
    return ResolvedStartupConfig(
        config=config,
        primary_settings=primary_settings,
        http_config=http_config,
        active_access=active_access,
        tools=tools,
        external_config=external_config,
        development_configuration=development_configuration,
        sandbox_configuration=sandbox_configuration,
        legacy_artifact_root=legacy_artifact_root,
        personal_mcp_key_file=personal_mcp_key_file,
        subagent_configuration=subagent_configuration,
        collaboration_configuration=collaboration_configuration,
        evaluation_path=evaluation_path,
    )


async def build_development_runtime(
    *,
    stack: AsyncExitStack,
    store: SQLiteStore,
    identities: IdentityService,
    sandbox_service: SandboxService | None,
    development_configuration: DevelopmentConfiguration,
    personal_mcp_vault: AuthenticatedSecretVault | None,
    selected: ModelProvider,
    config: Settings,
    pre: PreHook | None,
    post: PostHook | None,
    bindings: dict[str, RunBinding],
    gateway_templates: dict[str, RunBinding],
    get_application: Callable[[], Application | None],
) -> DevelopmentService:
    """Open ``DevelopmentService``, start its supervisor, and register ``target-development``."""
    if sandbox_service is None or sandbox_service.broker is None:
        raise ServiceError("sandbox_config_invalid", 422)
    await asyncio.to_thread(DevelopmentService.prepare_private, development_configuration)
    development = DevelopmentService(
        store,
        identities,
        sandbox_service,
        development_configuration,
        vault=personal_mcp_vault,
        default_standard_dependencies=config.default_standard_dependencies,
    )
    stack.push_async_callback(settled_close, development.close)
    if (
        development_configuration.model_images
        and not isinstance(selected, UnconfiguredProvider)
    ) and not (
        isinstance(selected, OpenAICompatibleProvider) and selected.config.allow_images
    ):
        raise ServiceError("provider_config", 422)
    await development.start_supervisor()
    await development.recover_secret_executions()
    development_settings = config.model_copy(
        update={
            "target_version": "development/1",
            "run_timeout": config.run_timeout,
            "tool_timeout": config.tool_timeout,
            "system_prompt": build_development_system_prompt(
                has_browser=development.browsers is not None,
                has_previews=development.previews is not None,
                slim_core_tools=config.slim_core_tools,
            ),
        }
    )

    async def peer_workspace_intent(run_id: str) -> Any:
        application = get_application()
        collaboration = application.collaboration if application is not None else None
        execution = getattr(collaboration, "execution", None)
        return await execution.workspace_intent(run_id) if execution is not None else None

    async def peer_workspace_prepared(run_id: str) -> Any:
        application = get_application()
        collaboration = application.collaboration if application is not None else None
        execution = getattr(collaboration, "execution", None)
        return await execution.workspace_prepared(run_id) if execution is not None else None

    async def complete_peer_workspace(run_id: str) -> Any:
        application = get_application()
        collaboration = application.collaboration if application is not None else None
        execution = getattr(collaboration, "execution", None)
        if execution is None:
            raise ServiceError("workspace_contract_required")
        return await execution.complete_workspace_preparation(run_id)

    async def peer_recovery(run_id: str, *, code: str | None = None) -> Any:
        application = get_application()
        collaboration = application.collaboration if application is not None else None
        if collaboration is None:
            return None
        return await collaboration.workspace_recovery.start(run_id, code=code)

    async def peer_facts(run_id: str) -> Any:
        application = get_application()
        collaboration = application.collaboration if application is not None else None
        if collaboration is None:
            return {}
        recovery = await collaboration.workspace_recovery.start(run_id)
        if recovery is not None:
            return await collaboration.workspace_recovery.facts(run_id)
        execution = collaboration.execution
        return await execution.workspace_action_facts(run_id) if execution is not None else {}

    async def peer_action(**kwargs: Any) -> bool:
        application = get_application()
        collaboration = application.collaboration if application is not None else None
        if collaboration is None:
            return False
        return await collaboration.workspace_actions.execute(**kwargs)

    async def peer_action_projection(
        invocation: Invocation, data: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        application = get_application()
        collaboration = application.collaboration if application is not None else None
        if collaboration is None:
            raise ServiceError("workspace_contract_required")
        return await collaboration.workspace_actions.approval_projection(invocation, data)

    async def dependency_task(**kwargs: Any) -> bool:
        from krim_agent.development.dependency_execution import execute

        return await execute(development, **kwargs)

    development_loop = DevelopmentSDKLoop(
        store,
        selected,
        ToolExecutor(development.registry(), development.policy, pre, post),
        development_settings,
        resolve_scope=development.scope,
        repositories=development.repositories,
        cleanup_run=development.cleanup_run,
        descriptor={
            "version": "development/1",
            "image_id": development_configuration.image_id,
            "runtime": "docker-runsc",
            "contract": "c0-v1.1",
            "configuration": fingerprint(development_configuration.model_dump(mode="json")),
        },
        approval_projection=development.approval_projection,
        media_for_run=(
            development.media_for_run if development_configuration.model_images else None
        ),
        workspace_intent=peer_workspace_intent,
        workspace_prepared=peer_workspace_prepared,
        complete_workspace_preparation=complete_peer_workspace,
        bootstrap_approval_projection=development.bootstrap_approval_projection,
        workspace_action=peer_action,
        dependency_task=dependency_task,
        action_approval_projection=peer_action_projection,
        workspace_recovery=peer_recovery,
        workspace_facts=peer_facts,
    )
    development_loop.child_bootstrap_approval_projection = (
        development.child_bootstrap_approval_projection
    )
    development_destinations = (
        gateway_templates if isinstance(selected, UnconfiguredProvider) else bindings
    )
    development_destinations["target-development"] = RunBinding.freeze(
        "target-development", development_loop, development_settings,
    )
    return development


@dataclass(frozen=True)
class SessionFeatureServices:
    session_tools: SessionToolHost
    planning: PlanningService
    interactions: InteractionService
    extensions: ExtensionService
    memory_tools: MemoryToolService
    goals: GoalService
    context_service: ContextService
    media: SessionMediaHost


def build_session_feature_services(
    *,
    store: SQLiteStore,
    identities: IdentityService,
    active_access: AccessPolicy | None,
    sandbox_service: SandboxService | None,
    development: DevelopmentService | None,
    development_configuration: DevelopmentConfiguration | None,
    configuration: ServiceConfiguration | None,
    collaboration_configuration: CollaborationConfiguration | None,
    bindings: dict[str, RunBinding],
    gateway_templates: dict[str, RunBinding],
    get_service: Callable[[], RunService | None],
    get_application: Callable[[], Application | None],
) -> SessionFeatureServices:
    """Create shared session-level services and compose their tool bundles onto root bindings."""
    feature_identities = identities if identities.managed else None
    session_tools = SessionToolHost(store, feature_identities, active_access)
    planning = PlanningService(store, feature_identities)
    interactions = InteractionService(store, feature_identities)
    extensions = ExtensionService(store, feature_identities)
    memory_tools = MemoryToolService(store, feature_identities, extensions=extensions)
    goals = GoalService(
        store,
        feature_identities,
        snapshots=planning.snapshot,
        continuation_policy=(
            configuration.continuation_policy if configuration is not None else None
        ),
    )
    context_service = ContextService(
        store,
        feature_identities,
        snapshots=SessionSnapshotProvider(
            store, planning=planning, memory_tools=memory_tools, goals=goals,
        ),
    )

    async def image_capabilities(scope: SessionToolScope) -> ImageCapabilities:
        scope.check()
        service = get_service()
        assert service is not None
        snapshot = await store.snapshot(scope.run_id)
        active_binding = await service._binding_for_run(snapshot)
        active_provider = active_binding.loop.provider if active_binding is not None else None
        return ImageCapabilities(
            vision=(
                isinstance(active_provider, OpenAICompatibleProvider)
                and active_provider.config.allow_images
            )
        )

    image_converter = shutil.which("ffmpeg")
    include_screenshots = (
        development_configuration is not None and development_configuration.model_images
    )
    media = SessionMediaHost(
        store,
        session_tools,
        capabilities=image_capabilities,
        sandbox=sandbox_service,
        screenshots=development if include_screenshots else None,
        artifacts=SQLiteMediaArtifacts(store),
        include_screenshots=include_screenshots,
        transform=FFmpegImageTransform(image_converter) if image_converter is not None else None,
    )
    shared_bundles: tuple[ToolBundle, ...] = (
        planning.bundle(session_tools.resolve),
        interactions.bundle(session_tools.resolve),
        memory_tools.bundle(session_tools.resolve),
        compact_context_bundle(context_service, session_tools.resolve),
        goals.bundle(session_tools.resolve),
        media.bundle(),
    )
    collaboration_enabled = (
        collaboration_configuration is not None and collaboration_configuration.enabled
    )
    if collaboration_enabled:
        from krim_agent.collaboration.tools import bundle as collaboration_bundle

        def _collaboration_execution() -> Any:
            application = get_application()
            if application is not None and application.collaboration is not None:
                return application.collaboration.execution
            return None

        shared_bundles += (collaboration_bundle(_collaboration_execution, session_tools.resolve),)

    async def peer_host_boundary(run_id: str, boundary: Any, checkpoint: Any) -> Any:
        application = get_application()
        collaboration = application.collaboration if application is not None else None
        if collaboration is None or collaboration.execution is None:
            return None
        execution = collaboration.execution
        if not await execution.is_peer_run(run_id):
            return None
        stop = await execution.work_mode_input_boundary(run_id, boundary, checkpoint)
        if stop is not None:
            return stop
        return await execution.workspace_consumer_boundary(run_id, boundary, checkpoint)

    async def peer_resume_facts(run_id: str) -> Any:
        application = get_application()
        collaboration = application.collaboration if application is not None else None
        if collaboration is None or collaboration.execution is None:
            return None
        if not await collaboration.execution.is_peer_run(run_id):
            return None
        return await collaboration.execution.resolved_workspace_consumer_action_facts(run_id)

    assembled_loops: set[int] = set()
    if gateway_templates:
        # model:null模板随装配走线：会话工具组合与子代理准备按根family
        # 处理；RunService冻结前移出，公共bindings维持管理-only契约。
        bindings.update(gateway_templates)
    for key in ("target-http", "target-development"):
        binding = bindings.get(key)
        if binding is None:
            continue
        if id(binding.loop) in assembled_loops:
            bindings[key] = RunBinding.freeze(key, binding.loop, binding.settings)
            continue
        assembled_loops.add(id(binding.loop))
        binding.loop.context_service = context_service
        binding.loop.session_tool_host = session_tools
        binding.loop.session_media = media
        if collaboration_enabled:
            binding.loop.host_boundary = peer_host_boundary
            binding.loop.resume_host_facts = peer_resume_facts
        # Plan mode is checked once on the complete per-run registry, after
        # account/host tools and trusted read-only configuration are known.
        binding.loop.executor = compose_executor(binding.loop.executor, shared_bundles)
        bindings[key] = RunBinding.freeze(key, binding.loop, binding.settings)

    return SessionFeatureServices(
        session_tools=session_tools,
        planning=planning,
        interactions=interactions,
        extensions=extensions,
        memory_tools=memory_tools,
        goals=goals,
        context_service=context_service,
        media=media,
    )


async def attach_collaboration_resources(
    *,
    stack: AsyncExitStack,
    store: SQLiteStore,
    service: RunService,
    identities: IdentityService,
    active_access: AccessPolicy | None,
    sandbox_service: SandboxService | None,
    development: DevelopmentService | None,
    get_application: Callable[[], Application | None],
) -> CollaborationResourceHost:
    """Create ``CollaborationResourceHost``, wire sandbox/development hooks, and recover holders."""
    from krim_agent.dev_terminal.backend import TerminalBackend
    from krim_agent.development.ports import ProcessRecord, RuntimeStatus

    def resource_principal(principal_id: str) -> PrincipalContext:
        return resolve_principal(identities, active_access, principal_id, strict_local=True)

    async def resource_authority(
        connection: Any, scope: SessionToolScope, spec: ToolSpec,
    ) -> None:
        application = get_application()
        collaboration = application.collaboration if application is not None else None
        execution = getattr(collaboration, "execution", None)
        if collaboration is not None and execution is not None:
            from krim_agent.tools.pipeline import _CALL

            call = _CALL.get()
            if call is None or call.invocation.run_id != scope.run_id:
                raise ServiceError("permission_denied", 403)
            await authorize_collaboration_tool_in_tx(
                collaboration, connection, scope, call.invocation, spec,
            )

    async def before_peer_effect(
        connection: Any, scope: SessionToolScope, invocation: Invocation, spec: ToolSpec,
    ) -> None:
        application = get_application()
        collaboration = application.collaboration if application is not None else None
        execution = getattr(collaboration, "execution", None)
        if collaboration is not None and execution is not None:
            action_authorize = collaboration.workspace_actions.authorize_tool_in_transaction
            action_call = await action_authorize(connection, scope, invocation, spec)
            if not action_call:
                await execution.before_workspace_effect_in_transaction(
                    connection, scope, invocation, spec,
                )

    async def observe_development(record: ProcessRecord) -> RuntimeStatus | None:
        if development is None or record.execution_id is None:
            return None
        return await development.executions.inspect(TerminalBackend._execution(record))

    async def inspect_development_process(record: ProcessRecord) -> Any:
        if development is None:
            return None
        return await development.terminal.inspect(record.handle)

    resource_host = CollaborationResourceHost(
        store,
        service,
        resolve_principal=resource_principal,
        authority=resource_authority,
        before_effect=before_peer_effect,
        development_stop=observe_development,
        development_inspect=inspect_development_process,
    )
    stack.push_async_callback(settled_close, resource_host.close)

    async def sandbox_launch(operation_id: str) -> None:
        await resource_host.bind_job(kind="sandbox", operation_id=operation_id)

    async def sandbox_settled(operation_id: str) -> None:
        await resource_host.reconcile_sandbox(operation_id)

    async def development_launch(record: ProcessRecord) -> None:
        await resource_host.bind_job(
            kind="development", operation_id=record.request.operation_id,
        )

    async def development_input(record: ProcessRecord) -> None:
        await resource_host.check_job(
            kind="development", operation_id=record.request.operation_id, write=True,
        )

    async def development_saved(record: ProcessRecord) -> None:
        await resource_host.reconcile_development(record, probe=False)

    async def development_stopped(record: ProcessRecord, status: RuntimeStatus) -> None:
        await resource_host.reconcile_development(record, stopped=status, probe=False)

    if sandbox_service is not None:
        sandbox_service.resource_effect_scope = resource_host.effect_scope
        sandbox_service.resource_before_launch = sandbox_launch
        sandbox_service.resource_after_settle = sandbox_settled
    if development is not None:
        development.terminal.before_launch = development_launch
        development.terminal.before_stdin = development_input
        development.terminal.on_stopped = development_stopped
        development.environments.on_stopped = development_stopped
        development.repositories.processes.on_saved = development_saved
    attach_lifecycle(service, resource_host)
    # SessionService starts its dispatcher in __init__. Recover all
    # durable resource holders before constructing that dispatcher.
    await resource_host.recover()
    return resource_host


def attach_observability(
    *,
    application: Application,
    store: SQLiteStore,
    service: RunService,
    configuration: ServiceConfiguration | None,
) -> None:
    """Attach pricing table and optional Langfuse OTLP exporter onto ``Application``."""
    if configuration is None:
        return
    application.pricing_table = configuration.observability.pricing
    if (
        configuration.observability.langfuse is not None
        and configuration.observability.langfuse.enabled
    ):
        application.otlp_exporter = LangfuseOtlpExporter(configuration.observability.langfuse)
        application.otlp_exporter.start()
        attach_lifecycle(
            service,
            OtlpLifecycleObserver(
                store,
                application.otlp_exporter,
                pricing_table=application.pricing_table,
            ),
        )


async def attach_product_evaluation(
    *,
    application: Application,
    store: SQLiteStore,
    service: RunService,
    config: Settings,
    evaluation_path: Path | None,
    bindings: dict[str, RunBinding],
    gateway_templates: dict[str, RunBinding],
    active_access: AccessPolicy | None,
    identities: IdentityService,
) -> None:
    """Open neutral product evaluation app and optional scheduled evaluation automation."""
    if evaluation_path is None:
        return
    assert application.sessions is not None
    adapters: dict[str, AdapterLease] = (
        {
            "krim-session": AdapterLease(
                NeutralKrimAdapter(
                    store,
                    service,
                    application.sessions,
                    key="target-http",
                    neutral_key="krim-session",
                ),
                owned=True,
            )
        }
        if "target-http" in bindings
        else {}
    )
    if config.workbench_eval_enabled:
        if "target-http" in bindings or "target-http" in gateway_templates:
            adapters["krim-workbench-http"] = AdapterLease(
                KrimWorkbenchAdapter(
                    store,
                    service,
                    application.sessions,
                    key="target-http",
                    neutral_key="krim-workbench-http",
                ),
                owned=True,
            )
        if "target-development" in bindings or "target-development" in gateway_templates:
            adapters["krim-workbench-dev"] = AdapterLease(
                KrimWorkbenchAdapter(
                    store,
                    service,
                    application.sessions,
                    key="target-development",
                    neutral_key="krim-workbench-dev",
                ),
                owned=True,
            )
    neutral = await open_eval(evaluation_path, adapters=adapters)
    application.product_evaluations = neutral
    assert application.sessions is not None
    application.evaluation_product = EvaluationProduct(neutral, service, application.sessions)
    if config.evaluation_automation_enabled:
        principals = (
            tuple(
                PrincipalContext(
                    item.principal_id, item.generation, item.memberships, item.legacy
                )
                for item in active_access.credentials
            )
            if active_access is not None
            else (LOCAL,)
        )
        application.evaluation_automation = EvaluationAutomation(
            application.evaluation_product,
            principals,
            identities=identities if identities.managed else None,
        )
        await application.evaluation_automation.start()
