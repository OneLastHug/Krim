"""每会话模型网关运行时：配置域解析、冻结描述符与自定义 provider 生命周期。

GatewayRuntime 把配置域（ModelGatewayService）的解析结果接入 RunService 的
binding 体系：会话创建时按用户选择（或账号默认选择）冻结一份带模型网关
标记的目标描述符；准入与停靠恢复按冻结 revision 重建同一配置的绑定，
工具/宿主配置漂移仍按完整 descriptor 比较拒绝。全局 bindings、已有
provider 与子代理 delegates 不受影响。
"""

from __future__ import annotations

import asyncio
import copy
from collections import OrderedDict
from collections.abc import Mapping
from typing import Any, cast

from pydantic import JsonValue

from krim_agent.contracts import ServiceError, encoded, fingerprint, parse_json
from krim_agent.providers.openai_compatible import (
    OpenAICompatibleConfig,
    OpenAICompatibleProvider,
)
from krim_agent.providers.unconfigured import UnconfiguredProvider
from krim_agent.runtime.service import RunBinding, RunService

from .contracts import GatewaySelection
from .service import ModelGatewayService

_MARKER_KEY = "model_gateway"
DEFAULT_MAX_CACHED_BINDINGS = 64
ALLOWED_REASONING_EFFORTS = frozenset({"low", "medium", "high", "xhigh"})

# 自定义模型不得绕过宿主对 base provider 的传输/安全上限：这些字段按
# "更严者生效"继承 base 配置（None 表示该维不设应用层硬限，不放大）。
# 模型语义字段（model/base_url/wire_api/api_key/reasoning/thinking/
# max_output_tokens/allow_images）保持按网关声明，不继承。
_INHERITED_BOUNDS = (
    "max_tool_calls",
    "max_request_bytes",
    "max_response_bytes",
    "max_event_bytes",
    "max_events",
    "max_arguments_bytes",
    "connect_timeout_seconds",
    "read_timeout_seconds",
    "write_timeout_seconds",
    "pool_timeout_seconds",
)


def _bounded_config(
    config: OpenAICompatibleConfig, base_config: OpenAICompatibleConfig
) -> OpenAICompatibleConfig:
    values = config.model_dump()
    for name in _INHERITED_BOUNDS:
        bound = getattr(base_config, name)
        value = values[name]
        values[name] = (
            bound if value is None
            else value if bound is None
            else min(value, bound)
        )
    return OpenAICompatibleConfig.model_validate(values)


class GatewayProvider(OpenAICompatibleProvider):
    """在 provider 身份中携带冻结的模型网关标记；不改原 provider 配置类。"""

    def __init__(
        self,
        config: OpenAICompatibleConfig,
        marker: dict[str, JsonValue],
        *,
        max_connections: int | None = None,
    ) -> None:
        super().__init__(config, max_connections=max_connections)
        self._gateway_marker = marker

    def identity(self) -> dict[str, JsonValue]:
        identity = super().identity()
        identity[_MARKER_KEY] = cast(JsonValue, self._gateway_marker)
        return identity


def frozen_gateway_marker(
    target: Mapping[str, JsonValue],
) -> dict[str, JsonValue] | None:
    """读取冻结目标里持久化的每会话模型标记；不存在时返回 None。"""
    provider = target.get("provider")
    if not isinstance(provider, Mapping):
        return None
    config = provider.get("config")
    if not isinstance(config, Mapping):
        return None
    marker = config.get(_MARKER_KEY)
    return dict(marker) if isinstance(marker, Mapping) else None


def _validate_reasoning_effort(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or value not in ALLOWED_REASONING_EFFORTS:
        raise ServiceError("invalid_input", 422)
    return value


def _marker_value(
    principal_id: str,
    revision: int,
    selection: GatewaySelection,
    *,
    reasoning_effort: str | None = None,
) -> dict[str, JsonValue]:
    """深冻结成纯 JSON 值，保证 descriptor 与 identity 逐字节稳定。"""
    payload: dict[str, Any] = {
        "principal_id": principal_id,
        "revision": revision,
        "selection": selection.model_dump(mode="json"),
    }
    if reasoning_effort is not None:
        payload["reasoning_effort"] = reasoning_effort
    return cast(dict[str, JsonValue], parse_json(encoded(payload)))


def _host_override_marker(
    principal_id: str, reasoning_effort: str,
) -> dict[str, JsonValue]:
    return cast(
        dict[str, JsonValue],
        parse_json(encoded({
            "kind": "host_override",
            "principal_id": principal_id,
            "reasoning_effort": reasoning_effort,
        })),
    )


def _subagent_follow_host_marker(
    principal_id: str,
    parent_family: str,
    reasoning_effort: str | None = None,
) -> dict[str, JsonValue]:
    payload: dict[str, Any] = {
        "kind": "subagent_follow_host",
        "principal_id": principal_id,
        "parent_family": parent_family,
    }
    if reasoning_effort is not None:
        payload["reasoning_effort"] = reasoning_effort
    return cast(dict[str, JsonValue], parse_json(encoded(payload)))


def _marker_parts(
    marker: Mapping[str, Any],
) -> tuple[str, int, GatewaySelection, str | None]:
    principal_id = marker.get("principal_id")
    revision = marker.get("revision")
    raw = marker.get("selection")
    effort = marker.get("reasoning_effort")
    if (
        not isinstance(principal_id, str)
        or not principal_id
        or len(principal_id) > 64
        or not principal_id.isascii()
        or type(revision) is not int
        or revision < 1
        or not isinstance(raw, Mapping)
        or (effort is not None and (
            not isinstance(effort, str) or effort not in ALLOWED_REASONING_EFFORTS
        ))
    ):
        raise ServiceError("facts_corrupt")
    try:
        selection = GatewaySelection.model_validate(dict(raw))
    except ValueError:
        raise ServiceError("facts_corrupt") from None
    return principal_id, revision, selection, effort


class GatewayRuntime:
    """配置域到 RunBinding 的桥；自定义 provider 由 close 统一释放。

    runs（RunService）保有执行与存储所有权；本类只做"选择 -> 冻结绑定"的
    解析与缓存，按 descriptor fingerprint 去重，不替换全局 bindings。
    templates 是组合层在model:null启动时准备的宿主模板binding（不进公共
    bindings，管理-only可见契约不变）：网关会话以它为底复制loop并替换
    provider；宿主模型可用时模板缺省，直接以现行bindings为底。
    """

    def __init__(
        self,
        gateways: ModelGatewayService,
        runs: RunService,
        *,
        templates: Mapping[str, RunBinding] | None = None,
        max_cached_bindings: int = DEFAULT_MAX_CACHED_BINDINGS,
    ) -> None:
        if max_cached_bindings < 1:
            raise ValueError("max_cached_bindings must be at least 1")
        self.gateways = gateways
        self.runs = runs
        self.templates: Mapping[str, RunBinding] = templates or {}
        self._max_cached_bindings = max_cached_bindings
        self.closed = False
        self._lock = asyncio.Lock()
        self._by_marker: OrderedDict[str, tuple[RunBinding, str, GatewayProvider]] = OrderedDict()
        self._by_descriptor: dict[str, tuple[str, RunBinding]] = {}
        self._retired_providers: list[GatewayProvider] = []

    @property
    def _providers(self) -> list[GatewayProvider]:
        return [entry[2] for entry in self._by_marker.values()]

    def _template(self, target_key: str) -> RunBinding | None:
        """装配底座：子代理键走 delegates，其余按 model:null 模板优先、其次公共 bindings。"""
        if target_key.startswith("subagent:"):
            return self.runs.delegates.get(target_key)
        return self.templates.get(target_key) or self.runs.bindings.get(target_key)

    def _has_active_runs(self) -> bool:
        tasks = getattr(self.runs, "tasks", None)
        return bool(tasks and any(not task.done() for task in tasks.values()))

    async def _reap_retired(self) -> None:
        if not self._retired_providers or self._has_active_runs():
            return
        async with self._lock:
            if not self._retired_providers or self._has_active_runs():
                return
            retired, self._retired_providers = self._retired_providers, []
        await asyncio.gather(*(provider.close() for provider in retired), return_exceptions=True)

    async def close(self) -> None:
        async with self._lock:
            if self.closed:
                return
            self.closed = True
            providers = [entry[2] for entry in self._by_marker.values()]
            providers.extend(self._retired_providers)
            self._retired_providers = []
            self.templates = {}
            self._by_marker.clear()
            self._by_descriptor.clear()
        outcomes = await asyncio.gather(
            *(provider.close() for provider in providers), return_exceptions=True
        )
        for outcome in outcomes:
            if isinstance(outcome, BaseException):
                raise outcome

    async def for_create(
        self,
        principal_id: str,
        target_key: str,
        selection: GatewaySelection | Mapping[str, Any] | None,
        *,
        reasoning_effort: str | None = None,
    ) -> RunBinding:
        """会话创建选 binding：显式选择或账号默认走网关；无默认保持宿主目标。

        model:null 启动时宿主 provider 不可执行，templates 里的宿主 binding
        只是模板：显式或默认网关选择照常按模板装配自定义绑定；两者皆无时
        维持 provider_not_configured（管理-only 旧行为）。
        """
        effort = _validate_reasoning_effort(reasoning_effort)
        base = self._template(target_key)
        explicit = selection is not None
        if base is None:
            if not self.runs.bindings or explicit:
                raise ServiceError("provider_not_configured", 503)
            raise ServiceError("invalid_input", 422)
        unconfigured_host = isinstance(base.loop.provider, UnconfiguredProvider)
        if not explicit:
            try:
                config, chosen, revision = await self.gateways.resolve(
                    principal_id, None, None
                )
            except ServiceError as error:
                if error.code == "provider_not_configured":
                    if unconfigured_host:
                        # model:null模板且无默认网关：维持宿主未配置语义。
                        raise
                    if effort is None:
                        return base  # 无默认选择：保留原有宿主绑定（不限provider类型）
                    if not isinstance(base.loop.provider, OpenAICompatibleProvider):
                        raise ServiceError("provider_not_configured", 503) from None
                    override_config = base.loop.provider.config.model_copy(
                        update={"reasoning_effort": effort}
                    )
                    return await self._binding_with_marker(
                        target_key,
                        base,
                        _host_override_marker(principal_id, effort),
                        override_config,
                    )
                raise  # provider_config 等配置错误原样上报，不吞掉
        else:
            config, chosen, revision = await self.gateways.resolve(
                principal_id, selection, None
            )
        # 自定义装配只接受OpenAI兼容宿主（继承传输上限）与model:null模板
        # （无宿主上限，自定义配置独立生效）；其余非OpenAI宿主保持原拒绝边界。
        if not isinstance(base.loop.provider, OpenAICompatibleProvider) and not unconfigured_host:
            raise ServiceError("provider_not_configured", 503)
        if effort is not None:
            config = config.model_copy(update={"reasoning_effort": effort})
        return await self._binding(
            target_key, base, principal_id, revision, chosen, config, reasoning_effort=effort,
        )

    async def for_host_override(
        self,
        principal_id: str,
        target_key: str,
        reasoning_effort: str | None,
    ) -> RunBinding:
        """为宿主主配置模型应用（或清除）会话级 reasoning_effort 覆盖。"""
        effort = _validate_reasoning_effort(reasoning_effort)
        base = self.runs.bindings.get(target_key)
        if base is None:
            raise ServiceError("provider_not_configured", 503)
        if effort is None:
            return base
        if not isinstance(base.loop.provider, OpenAICompatibleProvider):
            raise ServiceError("provider_not_configured", 503)
        override_config = base.loop.provider.config.model_copy(
            update={"reasoning_effort": effort}
        )
        return await self._binding_with_marker(
            target_key,
            base,
            _host_override_marker(principal_id, effort),
            override_config,
        )

    async def for_subagent(
        self,
        delegate_key: str,
        *,
        owner_id: str,
        parent_target: Mapping[str, JsonValue] | None = None,
    ) -> RunBinding | None:
        """按账号子代理策略解析动态绑定。

        host 返回 None 沿用静态配置；follow_parent 跟随主会话；custom 走指定网关模型。
        """
        if self.closed:
            raise ServiceError("closed", 503)
        base = self.runs.delegates.get(delegate_key)
        if base is None:
            return None
        if not isinstance(
            base.loop.provider, (OpenAICompatibleProvider, UnconfiguredProvider)
        ):
            return None
        mode, config, selection, revision = await self.gateways.resolve_subagent(owner_id)
        if mode == "host" and not isinstance(base.loop.provider, UnconfiguredProvider):
            return None
        if mode == "custom":
            if config is None or selection is None or revision is None:
                raise ServiceError("facts_corrupt")
            return await self._binding(
                delegate_key, base, owner_id, revision, selection, config,
            )
        if parent_target is None:
            if isinstance(base.loop.provider, UnconfiguredProvider):
                # Standalone `model: null` setups fall back to the account's
                # default gateway selection when no parent target was supplied.
                try:
                    default_cfg, default_sel, default_rev = await self.gateways.resolve(
                        owner_id, None
                    )
                except ServiceError:
                    return None
                return await self._binding(
                    delegate_key, base, owner_id, default_rev, default_sel, default_cfg,
                )
            return None
        marker = frozen_gateway_marker(parent_target)
        parent_family = parent_target.get("key")
        if marker is not None:
            if marker.get("kind") == "host_override":
                if not isinstance(parent_family, str):
                    return None
                parent_base = self.runs.bindings.get(parent_family)
                if parent_base is None or not isinstance(
                    parent_base.loop.provider, OpenAICompatibleProvider
                ):
                    return None
                effort = marker.get("reasoning_effort")
                validated_effort = _validate_reasoning_effort(
                    effort if isinstance(effort, str) else None
                )
                follow_cfg = (
                    parent_base.loop.provider.config.model_copy(
                        update={"reasoning_effort": validated_effort}
                    )
                    if validated_effort is not None
                    else parent_base.loop.provider.config
                )
                return await self._binding_with_marker(
                    delegate_key,
                    base,
                    _subagent_follow_host_marker(owner_id, parent_family, validated_effort),
                    follow_cfg,
                )
            p_owner, p_rev, p_sel, p_effort = _marker_parts(marker)
            p_cfg, p_chosen, resolved_rev = await self.gateways.resolve(
                p_owner, p_sel, p_rev
            )
            if resolved_rev != p_rev or p_chosen != p_sel:
                raise ServiceError("facts_corrupt")
            if p_effort is not None:
                p_cfg = p_cfg.model_copy(update={"reasoning_effort": p_effort})
            return await self._binding(
                delegate_key,
                base,
                p_owner,
                p_rev,
                p_chosen,
                p_cfg,
                reasoning_effort=p_effort,
            )
        if not isinstance(parent_family, str):
            return None
        parent_base = self.runs.bindings.get(parent_family)
        if parent_base is None or not isinstance(
            parent_base.loop.provider, OpenAICompatibleProvider
        ):
            return None
        return await self._binding_with_marker(
            delegate_key,
            base,
            _subagent_follow_host_marker(owner_id, parent_family, None),
            parent_base.loop.provider.config,
        )

    async def for_target(
        self,
        target_key: str,
        frozen_target: dict[str, JsonValue],
        *,
        owner_id: str | None = None,
        allow_base_upgrade: bool = False,
    ) -> RunBinding:
        """按冻结目标重建绑定：非自定义返回宿主绑定，自定义按 revision 解析。

        默认严格校验完整 descriptor 指纹（停靠恢复与运行准入不变）；仅新用户空闲
        turn 边界允许传入 ``allow_base_upgrade=True``，在保留同一模型网关标记的
        前提下以服务端现行 base（工具/提示词/镜像）重建绑定。
        """
        if self.closed:
            raise ServiceError("closed", 503)
        marker = frozen_gateway_marker(frozen_target)
        if marker is None:
            binding = self.runs.bindings.get(target_key)
            if binding is None:
                raise ServiceError("provider_not_configured", 503)
            return binding
        if marker.get("kind") == "host_override":
            principal_id = marker.get("principal_id")
            effort = marker.get("reasoning_effort")
            if (
                not isinstance(principal_id, str)
                or not principal_id
                or len(principal_id) > 64
                or not principal_id.isascii()
                or not isinstance(effort, str)
                or effort not in ALLOWED_REASONING_EFFORTS
            ):
                raise ServiceError("facts_corrupt")
            if owner_id is not None and owner_id != principal_id:
                raise ServiceError("permission_denied", 403)
            expected: str | None = None if allow_base_upgrade else fingerprint(frozen_target)
            if expected is not None:
                cached_entry = self._by_descriptor.get(expected)
                if cached_entry is not None:
                    marker_key, cached = cached_entry
                    if marker_key in self._by_marker:
                        self._by_marker.move_to_end(marker_key)
                    return cached
            base = self._template(target_key)
            if base is None or not isinstance(base.loop.provider, OpenAICompatibleProvider):
                raise ServiceError("provider_not_configured", 503)
            override_config = base.loop.provider.config.model_copy(
                update={"reasoning_effort": effort}
            )
            return await self._binding_with_marker(
                target_key,
                base,
                _host_override_marker(principal_id, effort),
                override_config,
                expected=expected,
            )
        if marker.get("kind") == "subagent_follow_host":
            principal_id = marker.get("principal_id")
            parent_family = marker.get("parent_family")
            effort = marker.get("reasoning_effort")
            if (
                not isinstance(principal_id, str)
                or not principal_id
                or len(principal_id) > 64
                or not principal_id.isascii()
                or not isinstance(parent_family, str)
                or not parent_family
                or (
                    effort is not None
                    and (not isinstance(effort, str) or effort not in ALLOWED_REASONING_EFFORTS)
                )
            ):
                raise ServiceError("facts_corrupt")
            if owner_id is not None and owner_id != principal_id:
                raise ServiceError("permission_denied", 403)
            expected = fingerprint(frozen_target)
            cached_entry = self._by_descriptor.get(expected)
            if cached_entry is not None:
                marker_key, cached = cached_entry
                if marker_key in self._by_marker:
                    self._by_marker.move_to_end(marker_key)
                return cached
            base = self._template(target_key)
            parent_base = self.runs.bindings.get(parent_family)
            if (
                base is None
                or parent_base is None
                or not isinstance(parent_base.loop.provider, OpenAICompatibleProvider)
            ):
                raise ServiceError("provider_not_configured", 503)
            follow_cfg = (
                parent_base.loop.provider.config.model_copy(
                    update={"reasoning_effort": effort}
                )
                if effort is not None
                else parent_base.loop.provider.config
            )
            return await self._binding_with_marker(
                target_key,
                base,
                _subagent_follow_host_marker(principal_id, parent_family, effort),
                follow_cfg,
                expected=expected,
            )
        principal_id, revision, selection, effort = _marker_parts(marker)
        if owner_id is not None and owner_id != principal_id:
            raise ServiceError("permission_denied", 403)
        expected = None if allow_base_upgrade else fingerprint(frozen_target)
        if expected is not None:
            cached_entry = self._by_descriptor.get(expected)
            if cached_entry is not None:
                marker_key, cached = cached_entry
                if marker_key in self._by_marker:
                    self._by_marker.move_to_end(marker_key)
                return cached
        base = self._template(target_key)
        if base is None:
            # 无宿主模板binding：非自定义目标无处可回，自定义目标无处可装配。
            raise ServiceError("provider_not_configured", 503)
        config, chosen, resolved_revision = await self.gateways.resolve(
            principal_id, selection, revision
        )
        if resolved_revision != revision or chosen != selection:
            raise ServiceError("facts_corrupt")
        if effort is not None:
            config = config.model_copy(update={"reasoning_effort": effort})
        return await self._binding(
            target_key,
            base,
            principal_id,
            revision,
            chosen,
            config,
            reasoning_effort=effort,
            expected=expected,
        )

    async def _binding(
        self,
        target_key: str,
        base: RunBinding,
        principal_id: str,
        revision: int,
        selection: GatewaySelection,
        config: OpenAICompatibleConfig,
        *,
        reasoning_effort: str | None = None,
        expected: str | None = None,
    ) -> RunBinding:
        """构造带标记的 provider 与 binding；按 marker/descriptor 指纹缓存。"""
        marker = _marker_value(
            principal_id, revision, selection, reasoning_effort=reasoning_effort,
        )
        return await self._binding_with_marker(
            target_key, base, marker, config, expected=expected,
        )

    async def _binding_with_marker(
        self,
        target_key: str,
        base: RunBinding,
        marker: dict[str, JsonValue],
        config: OpenAICompatibleConfig,
        *,
        expected: str | None = None,
    ) -> RunBinding:
        # model:null 模板的宿主 provider 无传输上限可继承：自定义配置独立生效。
        if isinstance(base.loop.provider, OpenAICompatibleProvider):
            config = _bounded_config(config, base.loop.provider.config)
        marker_key = fingerprint({"target_key": target_key, "marker": marker})
        cached_entry = self._by_marker.get(marker_key)
        if cached_entry is not None:
            cached = cached_entry[0]
            if expected is not None and fingerprint(
                parse_json(cached.descriptor_json)
            ) != expected:
                raise ServiceError("target_binding_changed")
            self._by_marker.move_to_end(marker_key)
            return cached
        provider = GatewayProvider(
            config,
            marker,
            max_connections=getattr(base.loop.provider, "_connections", None),
        )
        loop = copy.copy(base.loop)
        loop.provider = provider
        try:
            binding = RunBinding.freeze(target_key, loop, base.settings)
        except BaseException:
            await provider.close()
            raise
        actual = fingerprint(parse_json(binding.descriptor_json))
        evicted_providers: list[GatewayProvider] = []
        async with self._lock:
            if self.closed:
                await provider.close()
                raise ServiceError("closed", 503)
            existing_entry = self._by_marker.get(marker_key)
            if existing_entry is not None:
                await provider.close()
                existing = existing_entry[0]
                if expected is not None and fingerprint(
                    parse_json(existing.descriptor_json)
                ) != expected:
                    raise ServiceError("target_binding_changed")
                self._by_marker.move_to_end(marker_key)
                return existing
            if expected is not None and actual != expected:
                # 工具/宿主配置漂移：完整 descriptor 不再等于冻结行，宁可拒绝。
                await provider.close()
                raise ServiceError("target_binding_changed")
            while len(self._by_marker) >= self._max_cached_bindings:
                old_key, (_old_binding, old_fp, old_provider) = self._by_marker.popitem(last=False)
                current_desc = self._by_descriptor.get(old_fp)
                if current_desc is not None and current_desc[0] == old_key:
                    self._by_descriptor.pop(old_fp, None)
                if self._has_active_runs():
                    self._retired_providers.append(old_provider)
                else:
                    evicted_providers.append(old_provider)
            self._by_marker[marker_key] = (binding, actual, provider)
            self._by_descriptor[actual] = (marker_key, binding)
        if evicted_providers:
            await asyncio.gather(
                *(old.close() for old in evicted_providers), return_exceptions=True
            )
        await self._reap_retired()
        return binding
