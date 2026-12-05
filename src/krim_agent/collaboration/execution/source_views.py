"""Host-issued source views; these values never appear in model tool inputs."""

from __future__ import annotations

from typing import Literal

from pydantic import Field, model_validator

from krim_agent.contracts import StrictModel, fingerprint
from krim_agent.subagents.workspace import WorkspaceAssignment, WorkspaceBaseline

BaselineSource = Literal["git_head", "working_tree", "non_git", "parent_snapshot"]


class ExecutionSourceView(StrictModel):
    format: Literal["execution-source-view/1"] = "execution-source-view/1"
    id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")
    revision: int = Field(ge=1)
    principal_id: str = Field(min_length=1, max_length=64)
    principal_generation: int = Field(ge=1)
    owner_id: str = Field(min_length=1, max_length=64)
    workspace_id: str = Field(min_length=1, max_length=64)
    project_id: str = Field(min_length=1, max_length=36)
    environment_kind: Literal["development", "sandbox"]
    environment_revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    environment_generation: int = Field(ge=1)
    segment_id: str = Field(min_length=1, max_length=128)
    preparation_id: str = Field(min_length=1, max_length=128)
    parent_view_id: str | None = None
    parent_write_revision: int | None = Field(default=None, ge=0)
    directory: str = Field(min_length=1, max_length=512)
    access: Literal["read", "write"]
    baseline_source: BaselineSource
    head: str | None = Field(default=None, pattern=r"^[0-9a-f]{40,64}$")
    tree_id: str | None = None
    agent_id: str | None = None
    task_id: str | None = None
    activation_id: str | None = None

    @model_validator(mode="after")
    def coherent_view(self) -> ExecutionSourceView:
        parts = self.directory.split("/")
        if (len(parts) < 3 or parts[:2] != [".krim", "subagent-workspaces"]
                or any(part in {"", ".", ".."} for part in parts)
                or "\\" in self.directory or ":" in self.directory
                or any(ord(character) < 32 for character in self.directory)):
            raise ValueError("source view must identify a controlled relative directory")
        if self.owner_id != self.principal_id:
            raise ValueError("separate execution actors are not supported")
        if self.parent_view_id is None:
            if self.parent_write_revision is not None or self.baseline_source == "parent_snapshot":
                raise ValueError("parent snapshot requires an exact parent view")
        elif self.parent_write_revision is None:
            raise ValueError("child view must freeze its parent's write revision")
        child_identity = (self.tree_id, self.agent_id, self.activation_id)
        if any(value is not None for value in child_identity) and not all(child_identity):
            raise ValueError("partial child view identity")
        return self

    @property
    def identity(self) -> str:
        return fingerprint(self.model_dump(mode="json"))


class ChildWorkspaceFacts(StrictModel):
    format: Literal["child-workspace-facts/1"] = "child-workspace-facts/1"
    source_view: ExecutionSourceView
    target_view: ExecutionSourceView
    assignment: WorkspaceAssignment
    baseline: WorkspaceBaseline

    @model_validator(mode="after")
    def coherent_facts(self) -> ChildWorkspaceFacts:
        source, target = self.source_view, self.target_view
        assignment, baseline = self.assignment, self.baseline
        if (source.project_id != target.project_id
                or assignment.source_project_id != source.project_id
                or assignment.workspace_project_id != target.project_id
                or baseline.project_id != source.project_id
                or assignment.baseline_fingerprint != baseline.fingerprint
                or assignment.input_version != baseline.input_version
                or assignment.baseline_source != baseline.baseline_source
                or assignment.source_view_id != source.id
                or baseline.source_view_id != source.id):
            raise ValueError("child facts refer to different source snapshots")
        if (source.principal_id != target.principal_id
                or source.principal_generation != target.principal_generation
                or source.workspace_id != target.workspace_id
                or source.environment_revision != target.environment_revision
                or source.environment_generation != target.environment_generation):
            raise ValueError("child facts cross execution identities")
        if assignment.mode == "shared_read_only":
            if target.directory != source.directory or target.access != "read":
                raise ValueError("read-only child must read its parent's exact view")
        elif (target.parent_view_id != source.id or target.access != "write"
              or assignment.directory != target.directory
              or target.directory == source.directory
              or baseline.baseline_source != "parent_snapshot"):
            raise ValueError("writable child must use its own parent snapshot copy")
        return self

    @property
    def identity(self) -> str:
        return fingerprint(self.model_dump(mode="json"))
