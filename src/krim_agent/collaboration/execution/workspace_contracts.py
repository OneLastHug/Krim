"""Peer workspace lifecycle values; only host services may issue these facts."""
from __future__ import annotations

from typing import Literal

from pydantic import Field, model_validator

from krim_agent.collaboration.contracts import (
    GrantContext,
    Key,
    WorkspaceBinding,
)
from krim_agent.contracts import StrictModel, fingerprint
from krim_agent.execution_environments.contracts import EnvironmentDecision
from krim_agent.subagents.workspace import (
    IntegrationOutcome,
    WorkspaceAssignment,
    WorkspaceBaseline,
    WorkspacePatch,
    workspace_directory,
)

from .source_views import ChildWorkspaceFacts

PreparationPhase = Literal["pending", "ready", "failed", "unknown", "retired"]


class PeerWorkspaceSelectionRequest(StrictModel):
    request_key: Key
    expected_revision: int = Field(ge=0)
    mode: Literal["adaptive", "auto", "shared", "isolated"]
    suggested_mode: Literal["shared", "isolated"] = "shared"
    stable_input: bool = False
    access: Literal["read", "write"] = "write"
    reason: str = Field(min_length=1, max_length=2048)
    baseline_source: Literal["git_head", "working_tree"] | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    source_message_id: Key | None = Field(default=None, exclude_if=lambda value: value is None)
    selection_source: Literal["user", "stored", "agent", "default"] | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )

    @property
    def effective_mode(self) -> Literal["shared", "isolated"]:
        if self.mode in {"shared", "isolated"}:
            return self.mode
        return "isolated" if self.stable_input else self.suggested_mode


class PeerWorkspaceSelection(StrictModel):
    id: Key
    authority_key: str = Field(pattern=r"^[0-9a-f]{64}$")
    conversation_id: Key
    agent_id: Key
    revision: int = Field(ge=1)
    request: PeerWorkspaceSelectionRequest

    @property
    def identity(self) -> str:
        return fingerprint(self.model_dump(mode="json"))


class PeerWorkspaceIntent(StrictModel):
    preparation_id: Key
    segment_id: Key
    agent_id: Key
    workspace_agent_id: str = Field(min_length=1, max_length=64)
    selection_id: Key | None
    selection_revision: int = Field(ge=0)
    access: Literal["read", "write"] = "write"
    grant_context_key: str = Field(pattern=r"^[0-9a-f]{64}$")
    environment: EnvironmentDecision
    assignment: WorkspaceAssignment
    baseline: WorkspaceBaseline
    phase: PreparationPhase = "pending"
    run_id: Key | None = None

    @model_validator(mode="after")
    def coherent_assignment(self) -> PeerWorkspaceIntent:
        assignment, baseline = self.assignment, self.baseline
        if (self.environment.kind != "development"
                or self.environment.target_key != "target-development"
                or self.environment.unavailable is not None
                or assignment.mode != "isolated_write"
                or baseline.mode != "isolated_write" or baseline.truncated
                or assignment.agent_id != self.workspace_agent_id
                or assignment.directory != workspace_directory(self.workspace_agent_id)
                or assignment.source_project_id != assignment.workspace_project_id
                or assignment.source_project_id != baseline.project_id
                or self.environment.project_id != baseline.project_id
                or assignment.input_version != baseline.input_version
                or assignment.baseline_fingerprint != baseline.fingerprint):
            raise ValueError("incoherent peer workspace intent")
        return self

    @property
    def identity(self) -> str:
        return fingerprint(self.model_dump(mode="json", exclude={"phase", "run_id"}))


class PeerPreparationEvidence(StrictModel):
    """References to evidence the C0 verifier must reload from durable records."""

    run_id: Key
    operation_id: Key
    call_id: Key
    request_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    result_ref: Key
    workspace_prepared_seq: int = Field(ge=1)
    manifest_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class PeerWorkspaceArtifact(StrictModel):
    id: Key
    preparation_id: Key
    segment_id: Key
    source_run_id: Key
    write_revision: int = Field(ge=0)
    patch: WorkspacePatch
    recovery_baseline: WorkspaceBaseline | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    recovery_from_action_id: Key | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    recovery_kind: Literal["remaining", "review_current"] | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    child_workspace: ChildWorkspaceFacts | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    child_task_id: Key | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def coherent_child_artifact(self) -> PeerWorkspaceArtifact:
        if (self.child_workspace is None) != (self.child_task_id is None):
            raise ValueError("child artifact requires its exact workspace and task")
        if self.child_workspace is not None and (
            self.child_workspace.assignment.mode != "isolated_write"
            or self.recovery_kind is not None or self.recovery_baseline is not None
            or self.preparation_id != self.child_workspace.source_view.preparation_id
            or self.segment_id != self.child_workspace.source_view.segment_id
        ):
            raise ValueError("child artifact source does not match its parent preparation")
        return self


class PeerWorkspaceActionRequest(StrictModel):
    request_key: Key
    artifact_id: Key
    kind: Literal["integrate", "discard"]
    expected_patch_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected_write_revision: int = Field(ge=0)


class PeerWorkspaceAction(StrictModel):
    id: Key
    preparation_id: Key
    request: PeerWorkspaceActionRequest
    state: Literal["accepted", "completed", "failed", "unknown"]
    operation_session_id: Key | None = None
    operation_turn_id: Key | None = None
    operation_run_id: Key | None = None
    outcome: IntegrationOutcome | None = None
    removed_files: int | None = Field(default=None, ge=0)


def workspace_selection_key(grant: GrantContext, conversation_id: str) -> str:
    """Owner-managed conversation policy, independent of each sender grant.

    This key is only a partition; every caller still authenticates its current
    grant, membership, project ACL and requested management operation.
    """
    return fingerprint({
        "owner_id": grant.owner_id, "workspace_id": grant.workspace_id,
        "conversation_id": conversation_id, "project_id": grant.project_id,
    })


def workspace_copy_id(
    *, segment_id: str, grant: GrantContext, selection_revision: int,
    environment: EnvironmentDecision,
) -> str:
    return "peer-" + fingerprint({
        "segment_id": segment_id, "authority_key": grant.context_key(),
        "selection_revision": selection_revision,
        "environment_revision": environment.environment_revision,
    })[:48]


class PeerWorkspacePreparation(StrictModel):
    intent: PeerWorkspaceIntent
    revision: int = Field(ge=1)
    last_write_revision: int = Field(ge=0)
    clean_write_revision: int | None = Field(default=None, ge=0)
    binding: WorkspaceBinding | None = None


class PeerWorkspaceActionContext(StrictModel):
    """DB-derived action facts; the host still enforces the fixed operation."""

    action: PeerWorkspaceAction
    preparation: PeerWorkspacePreparation
    artifact: PeerWorkspaceArtifact
    source_grant: GrantContext
    requesting_grant: GrantContext
    conversation_id: Key
