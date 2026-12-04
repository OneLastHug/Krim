"""Reuse schemas only inside one synchronous check; later calls revalidate."""
from __future__ import annotations

import pytest
from test_derived_tool_freeze import local_spec

from krim_agent.contracts import ServiceError
from krim_agent.runtime.run_tools import open_run_tools
from krim_agent.security import LOCAL
from krim_agent.tools.catalog_search import ToolCatalogService
from krim_agent.tools.core import ToolSpec
from krim_agent.tools.executor import ToolExecutor
from krim_agent.tools.registry import ToolRegistry
from krim_agent.tools.session import SessionToolScope


@pytest.mark.parametrize("operation", ["schemas", "checkpoint", "trusted_readonly_names"])
async def test_run_tools_generate_one_checked_catalog_per_synchronous_call(monkeypatch, operation):
    spec = local_spec()
    scope = SessionToolScope(LOCAL, "local", "session", "turn", "run")

    async def resolve(invocation):
        return scope

    tools = await open_run_tools(
        ToolExecutor(ToolRegistry((spec,)), None), scope=scope, resolve=resolve,
    )
    try:
        registry = tools.executor.registry
        original = registry._checked_schemas
        checked = []

        def observe():
            checked.append(True)
            return original()

        monkeypatch.setattr(registry, "_checked_schemas", observe)
        for _ in range(2):
            value = getattr(tools, operation)
            value() if callable(value) else value
        assert len(checked) == 2
        spec.output_schema["description"] = "changed after prior checks"
        with pytest.raises(ServiceError, match="tool_binding_changed"):
            value = getattr(tools, operation)
            value() if callable(value) else value
    finally:
        await tools.close()


def test_catalog_snapshot_rechecks_once_and_rejects_later_definition_drift(monkeypatch):
    spec = local_spec()
    catalog = ToolCatalogService((spec,))
    scope = SessionToolScope(LOCAL, "local", "session", "turn", "run")
    original = ToolSpec.descriptor
    built = []

    def observed(current):
        built.append(current.name)
        return original(current)

    monkeypatch.setattr(ToolSpec, "descriptor", observed)
    assert catalog.snapshot(scope)["active_handles"]
    assert built == [spec.name]
    built.clear()
    assert catalog.snapshot(scope)["active_handles"]
    assert built == [spec.name]
    spec.output_schema["description"] = "changed"
    with pytest.raises(ServiceError, match="tool_binding_changed"):
        catalog.snapshot(scope)
