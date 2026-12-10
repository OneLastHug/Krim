"""Shared low-level workspace isolation primitives beneath subagents and collaboration."""

from __future__ import annotations

from krim_agent.workspace_isolation.evidence import (
    BOOTSTRAP_RESULT_FORMAT,
    BOOTSTRAP_RESULT_KIND,
    bootstrap_result_value,
    manifest_from_output,
    patch_from_event,
    persisted_bootstrap_result,
    verified_bootstrap_result,
    verify_bootstrap_evidence,
)
from krim_agent.workspace_isolation.models import (
    DEFAULT_LIMITS,
    BaselineSource,
    FileChange,
    FileEntry,
    IntegrationOutcome,
    WorkspaceAssignment,
    WorkspaceBaseline,
    WorkspaceLimits,
    WorkspaceMode,
    WorkspacePatch,
    baseline_fingerprint,
    manifest_fingerprint,
    patch_fingerprint,
)
from krim_agent.workspace_isolation.paths import (
    AGENT_ID_PATTERN,
    MANAGEMENT_ROOT,
    SKIP_DIRECTORIES,
    is_valid_managed_path,
    normalize_relative_path,
    validate_managed_path,
    workspace_directory,
)

__all__ = [
    "AGENT_ID_PATTERN",
    "BOOTSTRAP_RESULT_FORMAT",
    "BOOTSTRAP_RESULT_KIND",
    "BaselineSource",
    "DEFAULT_LIMITS",
    "FileChange",
    "FileEntry",
    "IntegrationOutcome",
    "MANAGEMENT_ROOT",
    "SKIP_DIRECTORIES",
    "WorkspaceAssignment",
    "WorkspaceBaseline",
    "WorkspaceLimits",
    "WorkspaceMode",
    "WorkspacePatch",
    "baseline_fingerprint",
    "bootstrap_result_value",
    "is_valid_managed_path",
    "manifest_fingerprint",
    "manifest_from_output",
    "normalize_relative_path",
    "patch_fingerprint",
    "patch_from_event",
    "persisted_bootstrap_result",
    "validate_managed_path",
    "verified_bootstrap_result",
    "verify_bootstrap_evidence",
    "workspace_directory",
]
