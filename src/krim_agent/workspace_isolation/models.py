"""Shared immutable domain models and deterministic fingerprint recipes for workspace isolation."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import Field

from krim_agent.contracts import ServiceError, StrictModel, fingerprint

WorkspaceMode = Literal["shared_read_only", "isolated_write"]
BaselineSource = Literal["git_head", "working_tree", "non_git", "parent_snapshot"]


@dataclass(frozen=True)
class WorkspaceLimits:
    """Bounded manifests, bounded patch text and bounded workspace copies;
    exceeding a bound marks the result truncated instead of silently
    pretending the snapshot is complete."""

    max_files: int = 2000
    max_depth: int = 12
    max_entries_per_directory: int = 400
    max_patch_file_bytes: int = 65536
    max_patch_bytes: int = 262_144
    max_read_page: int = 65536
    # 副本初始化（沙箱内 bootstrap 命令）的边界；超出即 truncated 并上报。
    max_copy_files: int = 400
    max_copy_file_bytes: int = 1_048_576

    def copy_bounds(self) -> dict[str, int]:
        return {
            "max_files": self.max_copy_files,
            "max_file_bytes": self.max_copy_file_bytes,
        }


DEFAULT_LIMITS = WorkspaceLimits()


class FileEntry(StrictModel):
    path: str = Field(min_length=1, max_length=512)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size: int = Field(ge=0)


class WorkspaceBaseline(StrictModel):
    """Source snapshot an isolated workspace was cut from.

    ``manifest`` covers tracked and uncommitted files alike; ``head`` is the
    git HEAD commit when readable and ``None`` otherwise (never a reason to
    skip the manifest). ``truncated`` marks bounds exceeded during capture.
    """

    mode: WorkspaceMode
    project_id: str = Field(min_length=1, max_length=36)
    input_version: int = Field(ge=1)
    manifest: tuple[FileEntry, ...]
    head: str | None = None
    truncated: bool = False
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    baseline_source: BaselineSource | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    source_view_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9_.:-]+$",
        exclude_if=lambda value: value is None,
    )


class WorkspaceAssignment(StrictModel):
    """What a spawn hands to its worker and what the root retains.

    ``shared_read_only`` carries no directory; ``isolated_write`` must carry
    the controlled directory and the baseline fingerprint it was cut from.
    """

    mode: WorkspaceMode
    agent_id: str = Field(min_length=1, max_length=64)
    source_project_id: str = Field(min_length=1, max_length=36)
    workspace_project_id: str = Field(min_length=1, max_length=36)
    directory: str | None = Field(default=None, max_length=512)
    baseline_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    input_version: int = Field(ge=1)
    baseline_source: BaselineSource | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    source_view_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9_.:-]+$",
        exclude_if=lambda value: value is None,
    )


class FileChange(StrictModel):
    """One delivered path. ``content`` carries the full new text for
    applicable changes; ``diff`` is best-effort review material only."""

    path: str = Field(min_length=1, max_length=512)
    kind: Literal["modified", "added", "removed"]
    base_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    result_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    size: int = Field(default=0, ge=0)
    binary: bool = False
    diff: str | None = None
    diff_truncated: bool = False
    content: str | None = None


class WorkspacePatch(StrictModel):
    """Delivered diff artifact plus the exact baseline it applies to."""

    mode: WorkspaceMode = "isolated_write"
    source_project_id: str = Field(min_length=1, max_length=36)
    workspace_project_id: str = Field(min_length=1, max_length=36)
    directory: str = Field(min_length=1, max_length=512)
    input_version: int = Field(ge=1)
    baseline_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    changes: tuple[FileChange, ...]
    truncated: bool = False
    created_at: float = Field(ge=0)
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class IntegrationOutcome(StrictModel):
    """Explicit integration result; failures never overwrite the patch."""

    state: Literal["integrated", "baseline_changed", "artifact_changed", "failed"]
    patch_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    applied: tuple[str, ...] = ()
    skipped: tuple[str, ...] = ()
    pending: tuple[str, ...] = ()
    conflicts: tuple[str, ...] = Field(default=(), exclude_if=lambda value: not value)
    code: str | None = None
    post_fingerprint: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


def manifest_fingerprint(
    *,
    mode: str,
    project_id: str,
    input_version: int,
    entries: Sequence[FileEntry],
    head: str | None,
    truncated: bool,
    baseline_source: str | None = None,
    source_view_id: str | None = None,
) -> str:
    payload: dict[str, Any] = {
        "mode": mode,
        "project_id": project_id,
        "input_version": input_version,
        "manifest": [entry.model_dump(mode="json") for entry in entries],
        "head": head,
        "truncated": truncated,
    }
    if baseline_source is not None:
        if baseline_source not in {"git_head", "working_tree", "non_git", "parent_snapshot"}:
            raise ServiceError("input_revision_conflict")
        payload.update(
            {
                "format": "workspace-baseline/2",
                "baseline_source": baseline_source,
                "source_view_id": source_view_id,
            }
        )
    elif source_view_id is not None:
        raise ServiceError("input_revision_conflict")
    return fingerprint(payload)


def baseline_fingerprint(baseline: WorkspaceBaseline) -> str:
    """One version-aware recipe; old frozen manifests retain their exact hash."""
    return manifest_fingerprint(
        mode=baseline.mode,
        project_id=baseline.project_id,
        input_version=baseline.input_version,
        entries=baseline.manifest,
        head=baseline.head,
        truncated=baseline.truncated,
        baseline_source=getattr(baseline, "baseline_source", None),
        source_view_id=getattr(baseline, "source_view_id", None),
    )


def patch_fingerprint(patch: WorkspacePatch) -> str:
    """Canonical content fingerprint for a ``WorkspacePatch``."""
    return fingerprint(
        {
            "baseline": patch.baseline_fingerprint,
            "changes": [change.model_dump(mode="json") for change in patch.changes],
            "truncated": patch.truncated,
        }
    )
