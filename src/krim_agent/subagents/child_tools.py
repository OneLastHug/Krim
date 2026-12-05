"""Exact file-only projection for a host-frozen child workspace view.

Shell, Git, processes, previews and browsers intentionally remain unavailable.
This projection does not claim cwd or string filtering can isolate a shell.
"""
from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from krim_agent.contracts import ServiceError, encoded, parse_json
from krim_agent.subagents.isolated_tools import _run_projected
from krim_agent.tools.core import Invocation, ToolSpec
from krim_agent.tools.executor import ToolExecutor
from krim_agent.tools.pipeline import CURRENT, _calling
from krim_agent.tools.project_names import PROJECT_CAPABILITIES
from krim_agent.tools.registry import ToolRegistry

CHILD_READ_TOOLS = frozenset({"read", "list", "find", "search"})
CHILD_WRITE_TOOLS = frozenset({"write", "edit"})
_CHILD_VERSION = "child-source-view/1"


def child_tool_supported(spec: ToolSpec, *, writable: bool) -> bool:
    allowed = CHILD_READ_TOOLS | (CHILD_WRITE_TOOLS if writable else frozenset())
    current: ToolSpec | None = spec
    seen: set[int] = set()
    while current is not None:
        if id(current) in seen:
            raise ServiceError("tool_binding_changed")
        seen.add(id(current))
        if current.name in allowed:
            if current.name != spec.name:
                return False
        elif (current.capability in {"read", "search", "write", "command", "artifact"}
              or current.name in PROJECT_CAPABILITIES
              or current.name.startswith(("workspace_", "sandbox_", "git_", "preview_", "browser_"))
              or current.name in {"spawn_agent", "send_message"}):
            return False
        current = current.binding_target
    return True


def _path(value: Any, directory: str) -> str:
    if not isinstance(value, str):
        raise ServiceError("invalid_input", 422)
    if value in {"", "."}:
        return directory
    if (value.startswith("/") or "\\" in value or ":" in value
            or any(ord(char) < 32 for char in value)
            or any(part in {"", ".", "..", ".git", ".krim"} for part in value.split("/"))):
        raise ServiceError("invalid_input", 422)
    return directory + "/" + value


def child_view_executor(
    base: ToolExecutor, facts: Any, recheck: Callable[[], Awaitable[None]],
) -> ToolExecutor:
    """Freeze schemas/digests to one descriptor and recheck it at every I/O."""
    directory = facts.target_view.directory
    writable = facts.assignment.mode == "isolated_write" and facts.target_view.access == "write"
    allowed = CHILD_READ_TOOLS | (CHILD_WRITE_TOOLS if writable else frozenset())
    identity = facts.identity
    source = Path(__file__).read_bytes()
    base.registry.assert_current()
    after_effect_error: list[ServiceError] = []

    async def before() -> None:
        if after_effect_error:
            raise after_effect_error[0]
        await recheck()

    def project(invocation: Invocation, original_hash: str | None = None) -> Invocation:
        if invocation.name not in allowed:
            return replace(invocation, tool_hash=original_hash) if original_hash else invocation
        raw = parse_json(invocation.arguments_json)
        if not isinstance(raw, dict):
            raise ServiceError("invalid_input", 422)
        raw["path"] = _path(raw.get("path", "."), directory)
        return replace(invocation, arguments_json=encoded(raw),
                       tool_hash=original_hash or invocation.tool_hash)

    specs: list[ToolSpec] = []
    for spec, _ in base.registry._frozen:
        if not child_tool_supported(spec, writable=writable):
            continue
        if spec.name not in allowed:
            specs.append(spec)
            continue
        if spec.scoped_executor is None:
            raise ServiceError("workspace_contract_required")

        def derive(original: ToolSpec) -> ToolSpec:
            handler = original.scoped_executor
            assert handler is not None

            async def execute(invocation: Invocation, parsed: BaseModel, context: Any) -> Any:
                await before()
                projected = project(invocation)
                raw = parsed.model_dump(mode="python")
                raw["path"] = _path(raw.get("path", "."), directory)
                values = type(parsed).model_validate(raw)
                result = await _run_projected(
                    projected, lambda call: handler(call, values, context),
                )
                if invocation.name in CHILD_WRITE_TOOLS:
                    try:
                        await recheck()
                    except ServiceError as error:
                        # Preserve an already-confirmed native write. The next
                        # call remains fenced and the resource host keeps its
                        # own durable effect/stop-proof reconciliation.
                        after_effect_error.append(error)
                else:
                    await recheck()
                return result

            digest = hashlib.sha256(source + original.fingerprint.encode() + identity.encode())
            return replace(original, scoped_executor=execute, version=_CHILD_VERSION,
                           implementation_digest=digest.hexdigest())

        specs.append(derive(spec))
    registry = ToolRegistry(tuple(specs), dependencies=(base.registry,))

    async def policy(invocation: Invocation) -> Any:
        await before()
        if base.policy is None:
            return "deny"
        original = base.registry.get(invocation.name)
        projected = project(invocation, original.fingerprint)
        result = await _run_projected(projected, base.policy)
        await recheck()
        return result

    @asynccontextmanager
    async def effects(
        invocation: Invocation, spec: ToolSpec, parsed: BaseModel, context: Any,
    ) -> AsyncIterator[None]:
        await before()
        if base.effect_scope is None:
            yield
            return
        original = base.registry.get(invocation.name)
        projected = project(invocation, original.fingerprint)
        raw = parsed.model_dump(mode="python")
        if invocation.name in allowed:
            raw["path"] = _path(raw.get("path", "."), directory)
        values = type(parsed).model_validate(raw)
        with _calling(projected):
            current = CURRENT.get()
            token = CURRENT.set(replace(current, invocation=projected)
                                if current is not None else None)
            try:
                async with base.effect_scope(projected, original, values, context):
                    yield
            finally:
                CURRENT.reset(token)

    return ToolExecutor(registry, policy, base.pre, base.post, middleware=base.middleware,
                        wrap=base.wrap, effect_scope=effects)
