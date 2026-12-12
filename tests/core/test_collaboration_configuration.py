"""Peer feature configuration extends the one existing host config path."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from krim_agent.collaboration.configuration import CollaborationConfiguration
from krim_agent.configuration import ConfigurationError, load_configuration


def config_file(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    path.chmod(0o600)
    return path


def test_default_config_enables_local_collaboration_but_not_channels(tmp_path: Path) -> None:
    path = config_file(tmp_path / "config.yaml", "schema_version: 1\n")
    loaded = load_configuration(path, environment={})
    assert loaded.collaboration == CollaborationConfiguration()
    assert loaded.collaboration.enabled is True
    assert loaded.collaboration.channels_enabled is False
    assert loaded.collaboration.default_work_mode == "adaptive"
    assert loaded.snapshot["collaboration"] == loaded.collaboration.model_dump(mode="json")
    assert loaded.subagents.enabled is True
    assert set(loaded.subagents.profiles) == {"explorer", "worker"}


def test_peer_switches_do_not_change_subagent_profiles_or_model_config(tmp_path: Path) -> None:
    path = config_file(tmp_path / "config.yaml", """schema_version: 1
collaboration:
  enabled: true
  channels_enabled: true
  default_work_mode: shared
  max_active_deliveries: 3
  delivery_lease_seconds: 45.0
""")
    baseline = load_configuration(
        config_file(tmp_path / "base.yaml", "schema_version: 1\n"), environment={},
    )
    loaded = load_configuration(path, environment={})
    assert loaded.collaboration.enabled
    assert loaded.collaboration.channels_enabled
    assert loaded.collaboration.max_active_deliveries == 3
    assert loaded.collaboration.delivery_lease_seconds == 45.0
    assert loaded.model is None
    assert loaded.subagents == baseline.subagents
    assert "api_key" not in json.dumps(loaded.snapshot["collaboration"])


@pytest.mark.parametrize("values", [
    {"enabled": False, "channels_enabled": True},
    {"max_active_deliveries": 0},
    {"delivery_lease_seconds": 0.0},
    {"delivery_lease_seconds": 301.0},
    {"max_message_bytes": 255},
    {"default_work_mode": "shared_read_only"},
    {"model": "another-provider"},
    {"api_key": "untrusted"},
    {"project_id": "not-a-config-authority"},
])
def test_feature_config_cannot_widen_identity_or_model_authority(values: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        CollaborationConfiguration.model_validate(values)


def test_channels_require_collaboration_when_explicitly_disabled(tmp_path: Path) -> None:
    path = config_file(tmp_path / "config.yaml", """schema_version: 1
collaboration:
  enabled: false
  channels_enabled: true
""")
    with pytest.raises(ConfigurationError):
        load_configuration(path, environment={})


def test_local_collaboration_can_be_explicitly_disabled(tmp_path: Path) -> None:
    path = config_file(tmp_path / "config.yaml", """schema_version: 1
collaboration:
  enabled: false
""")
    loaded = load_configuration(path, environment={})
    assert loaded.collaboration.enabled is False
    assert loaded.collaboration.channels_enabled is False
