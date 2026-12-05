"""User-facing execution environments; runtime adapters and quotas remain separate."""
from __future__ import annotations

from typing import Literal

from pydantic import Field, JsonValue

from krim_agent.contracts import StrictModel, fingerprint

EnvironmentMode = Literal["auto", "sandbox", "development"]
EnvironmentKind = Literal["none", "sandbox", "development"]
EnvironmentSource = Literal["session", "project", "host"]
EnvironmentTargetKey = Literal["target-http", "target-development"]
SANDBOX_TARGET: EnvironmentTargetKey = "target-http"
DEVELOPMENT_TARGET: EnvironmentTargetKey = "target-development"
KIND_TARGETS: dict[EnvironmentKind, EnvironmentTargetKey] = {
    "none": SANDBOX_TARGET, "sandbox": SANDBOX_TARGET, "development": DEVELOPMENT_TARGET,
}


class EnvironmentDecision(StrictModel):
    """Immutable environment identity, distinct from the selected model identity.

    Project file generation is deliberately NOT an environment revision: another
    authorized writer must not invalidate the environment after every file edit.
    The native CAS checks continue to guard individual file/command operations.
    """

    kind: EnvironmentKind
    target_key: EnvironmentTargetKey
    mode: EnvironmentMode
    selection_source: EnvironmentSource
    project_id: str | None = None
    requested: EnvironmentMode | None = None
    revision: int = Field(default=0, ge=0)
    identity: dict[str, JsonValue] = Field(default_factory=dict)
    unavailable: str | None = None
    reason: str = Field(min_length=1, max_length=1024)

    @property
    def environment_revision(self) -> str:
        return fingerprint(self.model_dump(mode="json"))


def runtime_target_fingerprint(target: dict[str, JsonValue]) -> str:
    """Environment identity excludes model settings; RunBinding freezes those.

    Idle Session model selection may change through the existing gateway API.
    It cannot change adapter/tools/policy, nor authorize restoring an old Run
    under the new provider: that is checked by the full persisted Run descriptor.
    """
    return fingerprint({key: target.get(key) for key in (
        "key", "version", "tools", "policy", "pre", "post", "agent_loop",
        "execution_kernel", "development", "sandbox", "host_boundary",
    )})
