"""One run's authorized tools, model-visible selection, and durable checkpoints.

The helper owns only account connections it opens. Host MCP/Web connections are
borrowed from ToolRuntime and stay alive when a run is parked or closed. Callers
persist checkpoint() alongside SDK state before closing a parked run; restore()
never replays any resource read or external action.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Protocol, cast

from pydantic import JsonValue

from krim_agent.context.serialization import fingerprint
from krim_agent.contracts import ServiceError
from krim_agent.mcp import MCPConnection
from krim_agent.runtime.contracts import settled
from krim_agent.tools.bundles import ModeGuard, compose_executor
from krim_agent.tools.catalog_search import ToolCatalogService, scope_key
from krim_agent.tools.core import Decision, Invocation, ToolSpec
from krim_agent.tools.executor import EffectScope, ToolExecutor
from krim_agent.tools.mcp_resources import (
    MCPResourceBinding,
    MCPResourceService,
    ResourceMediaSink,
)
from krim_agent.tools.registry import ToolRegistry
from krim_agent.tools.session import SessionScopeResolver, SessionToolScope, ToolBundle

if TYPE_CHECKING:
    from krim_agent.account_mcp.service import AccountMCPBundle, AccountMCPService
    from krim_agent.tools.runtime import ToolRuntime


def trusted_readonly_names(
    specs: Iterable[ToolSpec], connections: Iterable[MCPConnection],
) -> frozenset[str]:
    """Derive planning trust from selected host/owner configuration, not hints.

    A source must match an actual connection's server and configuration digest,
    and its remote name must be both selected and explicitly readonly. Requiring
    read risk additionally honors an explicit remote readOnlyHint=false. Aliases
    are trusted only when their complete binding chain passes the same checks.
    Resource tools have no such configured source and stay outside this set.
    """
    configured = {}
    unavailable = set()
    for connection in connections:
        config = connection.config
        key = (config.name, config.configuration_digest)
        if connection.closed:
            unavailable.add(key)
        else:
            configured[key] = config
    for key in unavailable:
        configured.pop(key, None)
    result: set[str] = set()
    for spec in specs:
        chain: list[ToolSpec] = []
        seen: set[int] = set()
        current: ToolSpec | None = spec
        while current is not None:
            if id(current) in seen:
                raise ServiceError("tool_binding_changed")
            seen.add(id(current))
            source = current.source
            if source is None or source.kind != "mcp" or current.risk != "read":
                break
            matched = configured.get((source.server, source.configuration_digest))
            if (matched is None or source.remote_name not in matched.selected_tools
                    or source.remote_name not in matched.readonly_tools):
                break
            chain.append(current)
            current = current.binding_target
        else:
            result.update(item.name for item in chain)
    return frozenset(result)


class WebResultState(Protocol):
    def snapshot(self, scope: str) -> dict[str, Any]: ...
    def restore(self, scope: str, state: dict[str, Any]) -> None: ...


class RunTools:
    def __init__(
        self, executor: ToolExecutor, scope: SessionToolScope,
        catalog: ToolCatalogService, resources: MCPResourceService,
        *, account: AccountMCPBundle | None = None, web: WebResultState | None = None,
        connections: Iterable[MCPConnection] = (),
        visible: frozenset[str] | None = None,
    ) -> None:
        self.executor = executor
        self.scope = scope
        self.catalog = catalog
        self.resources = resources
        self.account = account
        self.web = web
        # 子代理profile工具收窄：None保持完整模型可见集合（旧行为）；执行
        # 权限不被缩减——schemas只是选择，executor权威仍走完整pipeline。
        self.visible = visible
        self._connections = tuple(connections)
        self._scope_key = scope_key(scope)
        self._registry_hash = fingerprint(executor.registry.schemas())
        self._close_task: asyncio.Task[None] | None = None

    def _check(self) -> list[dict[str, JsonValue]]:
        if self._close_task is not None:
            raise ServiceError("closed", 409)
        if scope_key(self.scope) != self._scope_key:
            raise ServiceError("permission_denied", 403)
        # schemas() already checks every source registry and live definition.
        # Reuse this result only in the current synchronous call, never across
        # an await or a later model/tool boundary.
        schemas = self.executor.registry.schemas()
        if fingerprint(schemas) != self._registry_hash:
            raise ServiceError("tool_binding_changed")
        return schemas

    @property
    def trusted_readonly_names(self) -> frozenset[str]:
        self._check()
        return trusted_readonly_names(
            (spec for spec, _ in self.executor.registry._frozen), self._connections,
        )

    def schemas(self) -> list[dict[str, JsonValue]]:
        """Current model input; complete executor authority is not reduced."""
        active = {spec.name for spec in self.catalog.active_specs(self.scope)}
        active.add("tool_search")
        if self.visible is not None:
            active &= self.visible
        return [descriptor for descriptor in self._check() if descriptor["name"] in active]

    def checkpoint(self) -> dict[str, Any]:
        self._check()
        state: dict[str, Any] = {
            "version": "run-tools/1",
            "scope_fingerprint": fingerprint(list(self._scope_key)),
            "registry_fingerprint": self._registry_hash,
            "catalog": self.catalog.snapshot(self.scope),
            "resources": self.resources.snapshot(self.scope),
        }
        if self.web is not None:
            state["web"] = self.web.snapshot(self.scope.run_id)
        return state

    def restore(self, state: dict[str, Any]) -> None:
        """Restore only the identical authorized run, catalog, and connections."""
        self._check()
        if (
            state.get("version") != "run-tools/1"
            or state.get("scope_fingerprint") != fingerprint(list(self._scope_key))
            or state.get("registry_fingerprint") != self._registry_hash
            or not isinstance(state.get("catalog"), dict)
            or not isinstance(state.get("resources"), dict)
            or self.web is not None and not isinstance(state.get("web"), dict)
            or self.web is None and "web" in state
        ):
            raise ServiceError("tool_binding_changed")
        # Roll back local selection if resource/Web restoration fails. Web may
        # validate local immutable content files, never refetch an external URL.
        previous_catalog = self.catalog.snapshot(self.scope)
        previous_resources = self.resources.snapshot(self.scope)
        previous_web = self.web.snapshot(self.scope.run_id) if self.web is not None else None
        try:
            self.catalog.restore(self.scope, state["catalog"])
            self.resources.release(self.scope)
            self.resources.restore(self.scope, state["resources"])
            if self.web is not None:
                self.web.restore(self.scope.run_id, state["web"])
        except BaseException:
            self.catalog.restore(self.scope, previous_catalog)
            self.resources.release(self.scope)
            self.resources.restore(self.scope, previous_resources)
            if self.web is not None and previous_web is not None:
                self.web.restore(self.scope.run_id, previous_web)
            raise

    async def close(self) -> None:
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close())
        await settled(self._close_task)

    async def _close(self) -> None:
        try:
            if self.account is not None:
                await self.account.close()
        finally:
            # Cancellation/revocation must not prevent disposal of our own
            # cached state. No read or external action occurs during release.
            cleanup_scope = replace(self.scope, check=lambda: None)
            self.catalog.release(cleanup_scope)
            self.resources.release(cleanup_scope)


def assemble_run_catalog(
    base: ToolExecutor,
    *,
    resolve: SessionScopeResolver,
    host: ToolRuntime | None = None,
    bundles: Iterable[ToolBundle] = (),
    account_bundle: ToolBundle | None = None,
    resource_bindings: Iterable[MCPResourceBinding] = (),
    owner_scope: SessionToolScope | None = None,
    guard: ModeGuard | None = None,
    media_sink: ResourceMediaSink | None = None,
    effect_scope: EffectScope | None = None,
    initial_filter: Callable[[ToolSpec], bool] | None = None,
) -> tuple[ToolExecutor, ToolCatalogService, MCPResourceService]:
    """The shared, side-effect-free catalog assembly for execution and views.

    This only composes already-owned bindings. It never opens a connection,
    resolves a producer, invokes a tool or grants execution authority. Views use
    no owner scope; actual per-Run fingerprints remain in model_start snapshots.
    """
    base.registry.assert_current()
    selected = list(bundles)
    bindings: list[MCPResourceBinding] = []
    if host is not None:
        host_bundle = host.bundle(resolve)
        host_specs = {spec.name: spec for spec in host_bundle.specs}
        retained = []
        for spec, frozen_hash in base.registry._frozen:
            replacement = host_specs.get(spec.name)
            if replacement is None:
                retained.append(spec)
            elif frozen_hash != replacement.fingerprint:
                raise ServiceError("tool_binding_changed")
        if len(retained) != len(base.registry._frozen):
            # Rebind only identical host tools; retain the native policy/hooks.
            base = ToolExecutor(
                ToolRegistry(tuple(retained), dependencies=(base.registry,)),
                base.policy, base.pre, base.post,
                middleware=base.middleware, wrap=base.wrap,
                effect_scope=base.effect_scope,
            )
        selected.append(host_bundle)
        bindings.extend(MCPResourceBinding(
            "host:" + connection.config.name, connection, owner_scope,
        ) for connection in host.connections)
    if account_bundle is not None:
        selected.append(account_bundle)
    bindings.extend(resource_bindings)
    resources = MCPResourceService(bindings, media_sink=media_sink)
    selected.append(resources.bundle(resolve))
    ordinary = compose_executor(base, selected)
    ordinary_specs = tuple(spec for spec, _ in ordinary.registry._frozen)
    initial = (
        tuple(spec.name for spec in ordinary_specs if spec.source is None and initial_filter(spec))
        if initial_filter is not None
        else None
    )
    catalog = ToolCatalogService(
        ordinary_specs, initial_names=initial, owner_scope=owner_scope,
    )
    executor = compose_executor(
        ordinary, (catalog.bundle(resolve),), guard=guard,
        guard_confirms=(guard is not None and owner_scope is not None
                        and owner_scope.project_id is not None),
        effect_scope=effect_scope,
    )
    return executor, catalog, resources


async def open_run_tools(
    base: ToolExecutor,
    *,
    scope: SessionToolScope,
    resolve: SessionScopeResolver,
    host: ToolRuntime | None = None,
    account_mcp: AccountMCPService | None = None,
    bundles: Iterable[ToolBundle] = (),
    guard: ModeGuard | None = None,
    media_sink: ResourceMediaSink | None = None,
    visible: frozenset[str] | None = None,
    deny: Iterable[str] = (),
    effect_scope: EffectScope | None = None,
    initial_filter: Callable[[ToolSpec], bool] | None = None,
) -> RunTools:
    """Open account connections, then compose the same catalog used by views.

    scope comes from SessionToolHost.by_run(run_id). Every real invocation still
    resolves its live scope through the original policy and effect pipeline.
    """
    scope_key(scope)
    denied = frozenset(deny)
    if denied:
        inner = guard

        async def deny_guard(invocation: Invocation) -> Decision:
            if invocation.name in denied:
                return "deny"
            return await inner(invocation) if inner is not None else "allow"

        guard = deny_guard
    account: AccountMCPBundle | None = None
    try:
        bindings: list[MCPResourceBinding] = []
        if account_mcp is not None:
            configs = await account_mcp.configurations_for_turn(scope.turn_id)
            scope.check()
            account = await account_mcp.open_bundle(configs, resolve, scope=scope)
            bindings.extend(MCPResourceBinding(
                "account:" + connection.config.name, connection, scope,
            ) for connection in account.connections)
        executor, catalog, resources = assemble_run_catalog(
            base, resolve=resolve, host=host, bundles=bundles,
            account_bundle=account.bundle if account is not None else None,
            resource_bindings=bindings, owner_scope=scope, guard=guard,
            media_sink=media_sink, effect_scope=effect_scope,
            initial_filter=initial_filter,
        )
        return RunTools(
            executor, scope, catalog, resources, account=account,
            connections=resources._bindings.values(),
            web=(cast(WebResultState, host.web)
                 if host is not None and host.web is not None else None),
            visible=visible,
        )
    except BaseException:
        if account is not None:
            await settled(account.close())
        raise
