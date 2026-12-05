"""Remainder patch reconstruction after a partially applied integrate.

A failed ``integrate_patch`` outcome reports which paths were confirmed
applied, which were skipped (binary), and which remain pending. The source
baseline has moved by exactly those confirmed applications, so the original
action and its patch can never be replayed against it. This module is a pure
fact check over already-durable objects: it rebuilds one remainder patch whose
base hashes are the *current* source values, or refuses with a ServiceError.
No I/O, no ledger writes, no execution. The caller (C0) re-collects the
managed copy afterwards and must verify the fresh remainder against that
collection before any new action is admitted; this module alone never marks
anything applied or ready.
"""
from __future__ import annotations

import time

from krim_agent.contracts import ServiceError, fingerprint
from krim_agent.subagents.workspace import (
    FileChange,
    FileEntry,
    IntegrationOutcome,
    WorkspaceBaseline,
    WorkspacePatch,
    baseline_fingerprint,
)


def verified_remainder(
    original_baseline: WorkspaceBaseline,
    original_patch: WorkspacePatch,
    outcome: IntegrationOutcome,
    current_baseline: WorkspaceBaseline,
) -> tuple[WorkspaceBaseline, WorkspacePatch]:
    """Verify a partial-integration outcome and rebuild its pending remainder.

    Returns ``(current_baseline, remainder_patch)`` unchanged-in-place. Raises
    ``input_revision_conflict`` when identity/binding or the source state does
    not match the confirmed application, ``artifact_conflict`` when the patch,
    outcome or their relationship is forged or cannot be reconstructed safely.
    """
    _verify_binding(original_baseline, original_patch, current_baseline)
    _verify_patch_shape(original_patch)
    _verify_change_kinds(original_patch, original_baseline)
    if outcome.patch_fingerprint != original_patch.fingerprint:
        raise ServiceError("artifact_conflict")
    if outcome.state != "failed" or not (isinstance(outcome.code, str) and outcome.code):
        # Only a partially applied failure leaves a reconstructable remainder.
        # integrated has nothing to redo; baseline_changed/artifact_changed
        # drifted before any verified application and must not be guessed.
        raise ServiceError("artifact_conflict")
    applied, remaining = _verify_outcome_sets(outcome, original_patch)
    original_map = _manifest_map(original_baseline)
    current_map = _manifest_map(current_baseline)
    versioned = getattr(original_baseline, "baseline_source", None) is not None
    if not versioned and current_baseline.head != original_baseline.head:
        raise ServiceError("input_revision_conflict")
    if versioned and (
        getattr(current_baseline, "baseline_source", None)
        != getattr(original_baseline, "baseline_source", None)
        or getattr(current_baseline, "source_view_id", None)
        != getattr(original_baseline, "source_view_id", None)
    ):
        raise ServiceError("input_revision_conflict")
    expected = dict(original_map)
    for change in original_patch.changes:
        if change.path not in applied:
            continue
        if change.kind == "removed":
            expected.pop(change.path, None)
        else:
            if change.result_sha256 is None:
                raise ServiceError("artifact_conflict")
            expected[change.path] = FileEntry(
                path=change.path, sha256=change.result_sha256, size=change.size,
            )
    if versioned:
        checked_paths = {change.path for change in original_patch.changes}
        changed = any(current_map.get(path) != expected.get(path) for path in checked_paths)
    else:
        changed = current_map != expected
    if changed:
        # Same-path edits need review_current. Unrelated changes do not prevent
        # a versioned remainder from retaining its per-path preconditions.
        raise ServiceError("input_revision_conflict")
    changes: list[FileChange] = []
    for change in original_patch.changes:
        if change.path not in remaining:
            continue
        if change.kind != "added":
            # Base is the now-current source value; the map equality above
            # proved it still matches the original capture for pending paths.
            change = change.model_copy(update={"base_sha256": current_map[change.path].sha256})
        changes.append(change)
    digest = fingerprint({
        "baseline": current_baseline.fingerprint,
        "changes": [change.model_dump(mode="json") for change in changes],
        "truncated": False,
    })
    remainder = WorkspacePatch(
        mode="isolated_write",
        source_project_id=original_patch.source_project_id,
        workspace_project_id=original_patch.workspace_project_id,
        directory=original_patch.directory,
        input_version=current_baseline.input_version,
        baseline_fingerprint=current_baseline.fingerprint,
        changes=tuple(changes),
        truncated=False,
        created_at=time.time(),
        fingerprint=digest,
    )
    return current_baseline, remainder


def _verify_binding(
    original_baseline: WorkspaceBaseline,
    original_patch: WorkspacePatch,
    current_baseline: WorkspaceBaseline,
) -> None:
    if (original_baseline.mode != "isolated_write"
            or current_baseline.mode != "isolated_write"
            or original_patch.mode != "isolated_write"
            or original_patch.truncated
            or original_baseline.truncated or current_baseline.truncated):
        raise ServiceError("artifact_conflict")
    if (original_patch.source_project_id != original_baseline.project_id
            or current_baseline.project_id != original_baseline.project_id
            or original_patch.input_version != original_baseline.input_version
            or original_patch.baseline_fingerprint != original_baseline.fingerprint):
        raise ServiceError("input_revision_conflict")


def _verify_patch_shape(patch: WorkspacePatch) -> None:
    """Mirror PeerWorkspaceSnapshot.check_patch so a forged patch cannot pass."""
    paths = [change.path for change in patch.changes]
    if paths != sorted(set(paths)):
        raise ServiceError("input_revision_conflict")
    from krim_agent.collaboration.execution.workspace import _file_path

    for path in paths:
        _file_path(path)
    expected = fingerprint({
        "baseline": patch.baseline_fingerprint,
        "changes": [change.model_dump(mode="json") for change in patch.changes],
        "truncated": patch.truncated,
    })
    if patch.fingerprint != expected:
        raise ServiceError("artifact_conflict")


def _verify_change_kinds(patch: WorkspacePatch, baseline: WorkspaceBaseline) -> None:
    manifest = _manifest_map(baseline)
    for change in patch.changes:
        base = manifest.get(change.path)
        if change.kind == "added":
            if base is not None or change.base_sha256 is not None or change.result_sha256 is None:
                raise ServiceError("artifact_conflict")
        elif change.kind == "modified":
            if base is None or change.base_sha256 != base.sha256 or change.result_sha256 is None:
                raise ServiceError("artifact_conflict")
        elif base is None or change.base_sha256 != base.sha256 or change.result_sha256 is not None:
            raise ServiceError("artifact_conflict")


def _verify_outcome_sets(
    outcome: IntegrationOutcome, patch: WorkspacePatch,
) -> tuple[frozenset[str], frozenset[str]]:
    """Return ``(applied, remaining)``; the remaining set is skipped+pending."""
    paths = tuple(change.path for change in patch.changes)
    known = set(paths)
    applied, skipped, pending = (
        tuple(outcome.applied), tuple(outcome.skipped), tuple(outcome.pending),
    )
    for group in (applied, skipped, pending):
        if len(group) != len(set(group)) or any(path not in known for path in group):
            raise ServiceError("artifact_conflict")
    if (set(applied) & set(skipped) or set(applied) & set(pending)
            or set(skipped) & set(pending)):
        raise ServiceError("artifact_conflict")
    # integrate_patch reports pending as the contiguous change suffix that was
    # never confirmed, the failing item included; an empty pending with a
    # failed state is the post-effect error conversion (everything applied).
    split = len(paths) - len(pending)
    if pending != paths[split:] or set(applied) | set(skipped) != set(paths[:split]):
        raise ServiceError("artifact_conflict")
    return frozenset(applied), frozenset(skipped) | frozenset(pending)


def _manifest_map(baseline: WorkspaceBaseline) -> dict[str, FileEntry]:
    expected = baseline_fingerprint(baseline)
    if expected != baseline.fingerprint:
        raise ServiceError("artifact_conflict")
    paths = [entry.path for entry in baseline.manifest]
    if paths != sorted(set(paths)):
        raise ServiceError("artifact_conflict")
    manifest: dict[str, FileEntry] = {}
    for entry in baseline.manifest:
        if entry.path in manifest:
            raise ServiceError("artifact_conflict")
        manifest[entry.path] = entry
    return manifest
