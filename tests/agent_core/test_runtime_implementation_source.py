"""Source path lookup is reusable; live provider configuration stays checked."""
from __future__ import annotations

import inspect
from dataclasses import replace

import pytest
from test_execution_environment_identity import binding

from krim_agent.contracts import ServiceError
from krim_agent.runtime.service import RunBinding, _implementation_source, implementation


def test_implementation_source_lookup_reuses_only_the_selected_loaded_code(monkeypatch):
    _implementation_source.cache_clear()
    original = inspect.getsourcefile
    looked_up = []

    def observe(selected):
        looked_up.append(selected)
        return original(selected)

    monkeypatch.setattr(inspect, "getsourcefile", observe)

    def first():
        pass

    def second():
        pass

    assert implementation(first) == implementation(first)
    assert looked_up == [first]
    implementation(second)
    assert looked_up == [first, second]
    first.__code__ = second.__code__
    implementation(first)
    assert looked_up == [first, second, first]


def test_cached_source_path_does_not_cache_live_provider_configuration():
    frozen, _ = binding()
    provider = frozen.loop.provider
    provider.label = "one"
    provider.identity = lambda: {"model": provider.label}
    current = RunBinding.freeze("target-http", frozen.loop, frozen.settings)
    current.assert_current()
    provider.label = "two"
    with pytest.raises(ServiceError, match="target_binding_changed"):
        current.assert_current()


def test_cached_source_path_does_not_cache_loop_settings():
    frozen, _ = binding()
    frozen.assert_current()
    frozen.loop.settings = frozen.settings.model_copy(update={"system_prompt": "new prompt"})
    with pytest.raises(ServiceError, match="target_binding_changed"):
        frozen.assert_current()
    frozen.loop.settings = frozen.settings
    replaced = replace(frozen, loop=frozen.loop)
    replaced.assert_current()
