"""Environment checks avoid schema work; execution fences still reject drift."""
from __future__ import annotations

from dataclasses import replace
from typing import ClassVar

import pytest

from krim_agent.config import Settings
from krim_agent.contracts import ServiceError, StrictModel, encoded, fingerprint, parse_json
from krim_agent.execution_environments.contracts import runtime_target_fingerprint
from krim_agent.execution_environments.resolver import ExecutionEnvironmentResolver
from krim_agent.providers.types import ModelText
from krim_agent.runtime.engine import AgentLoop
from krim_agent.runtime.service import RunBinding
from krim_agent.tools.core import ToolSpec
from krim_agent.tools.executor import ToolExecutor
from krim_agent.tools.registry import ToolRegistry


class Arguments(StrictModel):
    value: str
    schema_calls: ClassVar[int] = 0

    @classmethod
    def model_json_schema(cls, *args, **kwargs):
        cls.schema_calls += 1
        return super().model_json_schema(*args, **kwargs)


class Provider:
    async def stream(self, messages, tools):
        yield ModelText(text="done")

    async def close(self):
        pass


async def execute(arguments):
    return {"value": arguments.value}


async def allow(invocation):
    return "allow"


def binding():
    spec = ToolSpec(
        "inspect", Arguments, execute,
        {"type": "object", "properties": {"value": {"type": "string"}}},
        "1", "a" * 64,
    )
    settings = Settings()
    loop = AgentLoop(object(), Provider(), ToolExecutor(ToolRegistry((spec,)), allow), settings)
    return RunBinding.freeze("target-http", loop, settings), spec


def test_environment_rechecks_do_not_rebuild_schemas_but_full_boundaries_do():
    frozen, _ = binding()
    descriptor = parse_json(frozen.descriptor_json)
    Arguments.schema_calls = 0
    for _ in range(4):
        identity = ExecutionEnvironmentResolver.runtime_identity(frozen)
        assert identity["tools_fingerprint"] == fingerprint(descriptor["tools"])
        assert identity["binding_fingerprint"] == runtime_target_fingerprint(descriptor)
        assert identity["prompt_fingerprint"] == descriptor["prompt_fingerprint"]
        assert identity["settings_fingerprint"] == fingerprint(descriptor["limits"])
    assert Arguments.schema_calls == 0
    frozen.assert_current()
    assert Arguments.schema_calls > 0


@pytest.mark.parametrize("changed", ["provider", "settings", "executor"])
def test_each_environment_recheck_checks_live_runtime_even_after_projection_is_cached(changed):
    frozen, spec = binding()
    ExecutionEnvironmentResolver.runtime_identity(frozen)
    if changed == "provider":
        frozen.loop.provider = Provider()
    elif changed == "settings":
        frozen.loop.settings = Settings(system_prompt="changed")
    else:
        async def replacement(arguments):
            return None
        object.__setattr__(spec, "executor", replacement)
    with pytest.raises(ServiceError, match="(target|tool)_binding_changed"):
        ExecutionEnvironmentResolver.runtime_identity(frozen)


def test_cached_projection_cannot_hide_in_place_schema_drift_from_full_boundary():
    frozen, spec = binding()
    ExecutionEnvironmentResolver.runtime_identity(frozen)
    spec.output_schema["properties"]["value"]["type"] = "integer"
    # Content mutation is checked at the existing full model/tool fences, not
    # certified by the frozen environment projection.
    ExecutionEnvironmentResolver.runtime_identity(frozen)
    with pytest.raises(ServiceError, match="tool_binding_changed"):
        frozen.assert_current()


def test_descriptor_projection_is_keyed_by_content_and_returns_independent_values():
    frozen, _ = binding()
    original = ExecutionEnvironmentResolver.runtime_identity(frozen)
    descriptor = parse_json(frozen.descriptor_json)
    descriptor["sandbox"] = {"image": "one", "nested": {"generation": 1}}
    first = replace(frozen, descriptor_json=encoded(descriptor))
    identity = ExecutionEnvironmentResolver.runtime_identity(first)
    identity["sandbox"]["nested"]["generation"] = 99
    assert ExecutionEnvironmentResolver.runtime_identity(first)["sandbox"]["nested"] == {
        "generation": 1,
    }
    descriptor["sandbox"]["image"] = "two"
    second = replace(frozen, descriptor_json=encoded(descriptor))
    changed = ExecutionEnvironmentResolver.runtime_identity(second)
    assert changed["sandbox"]["image"] == "two"
    assert changed["binding_fingerprint"] != identity["binding_fingerprint"]
    assert ExecutionEnvironmentResolver.runtime_identity(frozen) == original
