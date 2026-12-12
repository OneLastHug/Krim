"""Workspace snapshots and explicit patch integration over authorized file ports.

Legacy snapshots retain working-tree capture and whole-tree integration gates.
Versioned snapshots freeze git_head, explicit working_tree, or bounded non_git
provenance. The host captures Git blobs through its source-view adapter and
materializes them with a fixed worker command; file permissions, approvals,
resource locks and generation checks remain the actual execution boundary.

Patch collection never changes its source. Versioned integration verifies the
frozen artifact, checks affected paths and applies native per-file CAS. A
conflict preserves both sides and reports paths; partial effects retain the
applied/skipped/pending suffix consumed by remainder/review_current recovery.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import difflib
import hashlib
import re
import time
from dataclasses import replace
from typing import Any, Literal, Protocol, cast

from krim_agent.contracts import ServiceError, fingerprint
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
    is_skipped_baseline_entry,
    is_valid_managed_path,
    workspace_directory,
)

__all__ = [
    "AGENT_ID_PATTERN",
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
    "WorkspacePort",
    "baseline_fingerprint",
    "patch_fingerprint",
    "workspace_directory",
]


class WorkspacePort(Protocol):
    """Sandbox file surface the isolation domain is expressed against.

    Implementations are the host's authorized surface (see
    ``subagents.providers.process.ExecutorSandboxPort``): reads are
    side-effect free sandbox calls, mutations go through the run's own
    approval pipeline. No implementation may expose host paths or run host
    commands. Method failures surface as ``ServiceError``.
    """

    async def read(
        self, project_id: str, path: str, *, offset: int = 0, limit: int = 65536
    ) -> dict[str, Any]: ...

    async def entries(self, project_id: str, path: str, *, offset: int = 0) -> dict[str, Any]: ...

    async def make_directory(self, project_id: str, path: str) -> dict[str, Any]: ...

    async def write(
        self, project_id: str, path: str, content: str, *, expected_sha256: str | None = None
    ) -> dict[str, Any]: ...

    async def remove(
        self, project_id: str, path: str, *, expected_sha256: str
    ) -> dict[str, Any]: ...

    async def git_head(self, project_id: str) -> str | None: ...


class SandboxWorkspaceReader:
    """Read-only ``WorkspacePort`` over ``SandboxService`` for spawn-time baselines.

    ``WorkspaceIsolation.assign`` runs before any run exists, so it must not
    mutate: this adapter maps the side-effect free service reads and refuses
    every mutation. Delivery, integration and cleanup run inside the root's
    own run through ``subagents.providers.process.ExecutorSandboxPort``, whose
    writes go through the approval pipeline.
    """

    def __init__(self, service: Any, actor: Any) -> None:
        self._service = service
        self._actor = actor

    async def read(
        self, project_id: str, path: str, *, offset: int = 0, limit: int = 65536
    ) -> dict[str, Any]:
        return cast(dict[str, Any], await self._service.read_file(
            self._actor, project_id, path=path, offset=offset, limit=limit,
        ))

    async def entries(self, project_id: str, path: str, *, offset: int = 0) -> dict[str, Any]:
        return cast(dict[str, Any], await self._service.directory(
            self._actor, project_id, path=path, limit=100, offset=offset,
        ))

    async def make_directory(self, project_id: str, path: str) -> dict[str, Any]:
        raise ServiceError("workspace_contract_required")

    async def write(
        self, project_id: str, path: str, content: str, *, expected_sha256: str | None = None
    ) -> dict[str, Any]:
        raise ServiceError("workspace_contract_required")

    async def remove(
        self, project_id: str, path: str, *, expected_sha256: str
    ) -> dict[str, Any]:
        raise ServiceError("workspace_contract_required")

    async def git_head(self, project_id: str) -> str | None:
        # The sandbox file surface blocks ``.git``; the effective baseline is
        # the working-tree manifest, and the in-sandbox bootstrap reports the
        # realized HEAD of the copy it prepares.
        try:
            head = await self.read(project_id, ".git/HEAD", limit=256)
        except ServiceError:
            return None
        try:
            raw = base64.b64decode(str(head.get("data", "")), validate=True).decode("utf-8")
        except (binascii.Error, ValueError, UnicodeDecodeError):
            return None
        reference = raw.strip()
        if reference.startswith("ref:"):
            reference = reference[4:].strip()
        if (
            len(reference) == 40
            and all(character in "0123456789abcdef" for character in reference)
        ):
            return reference
        return None


def validate_assignment(
    assignment: WorkspaceAssignment | None, *, expected_mode: WorkspaceMode
) -> WorkspaceAssignment | None:
    """Check a task document's workspace claim against the configured mode."""
    if expected_mode == "shared_read_only":
        if assignment is not None and assignment.mode != "shared_read_only":
            raise ServiceError("invalid_input", 422)
        return assignment
    if (
        assignment is None
        or assignment.mode != "isolated_write"
        or not assignment.directory
        or not assignment.baseline_fingerprint
    ):
        raise ServiceError("invalid_input", 422)
    return assignment


_manifest_fingerprint = manifest_fingerprint


def _versioned_baseline(baseline: WorkspaceBaseline) -> bool:
    return getattr(baseline, "baseline_source", None) is not None


def _snapshot_scan_limits(
    baseline: WorkspaceBaseline, limits: WorkspaceLimits,
) -> WorkspaceLimits:
    if getattr(baseline, "baseline_source", None) not in {
        "git_head", "working_tree", "parent_snapshot",
    }:
        return limits
    # A verified Git baseline can be larger/deeper than the bounded-copy
    # fallback. Reserve a bounded delta for new paths without silently hiding
    # any of the frozen tracked files during collect/discard.
    entries = len(baseline.manifest)
    return replace(
        limits, max_files=min(100000, max(limits.max_files, entries + limits.max_files)),
        max_entries_per_directory=min(100000, max(limits.max_entries_per_directory,
                                                 entries + limits.max_files)),
        max_depth=max(limits.max_depth, 256),
    )


async def _walk(
    port: WorkspacePort,
    project_id: str,
    *,
    root: str = "",
    limits: WorkspaceLimits = DEFAULT_LIMITS,
) -> tuple[dict[str, FileEntry], bool]:
    """Bounded recursive manifest; the sandbox filters sensitive names itself.

    Managed/sensitive namespaces (``SKIP_DIRECTORIES``) are excluded by
    definition and do not count as incompleteness; bounds that would hide
    real files set ``truncated`` so an incomplete manifest never looks
    complete.
    """
    manifest: dict[str, FileEntry] = {}
    truncated = False
    pending = [root]
    file_paths: list[str] = []
    while pending and not truncated:
        prefix = pending.pop(0)
        offset = 0
        seen = 0
        while True:
            page = await port.entries(project_id, prefix or ".", offset=offset)
            child_prefix = f"{prefix}/" if prefix else ""
            for entry in page.get("entries", []):
                seen += 1
                if seen > limits.max_entries_per_directory or entry.get("type") == "blocked":
                    truncated = True
                    continue
                name = str(entry.get("name", ""))
                path = f"{child_prefix}{name}"
                if is_skipped_baseline_entry(name):
                    # A linked worktree's .git is a file, not a directory;
                    # skip managed namespaces and Python bytecode caches too.
                    continue
                if entry.get("type") == "directory":
                    if path.count("/") >= limits.max_depth:
                        truncated = True
                    else:
                        pending.append(path)
                    continue
                if entry.get("type") != "file":
                    continue
                if len(file_paths) >= limits.max_files:
                    truncated = True
                    continue
                file_paths.append(path)
            next_offset = page.get("next_offset")
            if truncated or next_offset is None:
                break
            offset = int(next_offset)
    if file_paths:
        gate = asyncio.Semaphore(16)

        async def _stat_file(path: str) -> tuple[str, FileEntry]:
            async with gate:
                page_info = await port.read(project_id, path, offset=0, limit=1)
            return path, FileEntry(
                path=path, sha256=str(page_info["sha256"]), size=int(page_info["size"]),
            )

        for path, entry in await asyncio.gather(*(_stat_file(item) for item in file_paths)):
            manifest[path] = entry
    return manifest, truncated


async def capture_baseline(
    port: WorkspacePort,
    project_id: str,
    *,
    mode: WorkspaceMode,
    input_version: int,
    limits: WorkspaceLimits = DEFAULT_LIMITS,
    baseline_source: Literal["git_head", "working_tree", "non_git"] | None = None,
    source_view_id: str | None = None,
) -> WorkspaceBaseline:
    if type(input_version) is not int or input_version < 1:
        raise ValueError("input version must be a positive integer")
    if baseline_source == "git_head" or baseline_source == "working_tree":
        reader = getattr(port, "git_snapshot", None)
        if reader is None:
            raise ServiceError("workspace_contract_required")
        raw = await reader(project_id, baseline_source=baseline_source)
        return baseline_from_git_snapshot(
            raw, mode=mode, project_id=project_id, input_version=input_version,
            baseline_source=baseline_source, source_view_id=source_view_id,
        )
    if baseline_source is None and source_view_id is not None:
        raise ServiceError("input_revision_conflict")
    manifest, truncated = await _walk(port, project_id, limits=limits)
    head = await port.git_head(project_id)
    entries = [manifest[path] for path in sorted(manifest)]
    if baseline_source == "non_git" and head is not None:
        raise ServiceError("input_revision_conflict")
    payload: dict[str, Any] = {
        "mode": mode, "project_id": project_id, "input_version": input_version,
        "manifest": tuple(entries), "head": head, "truncated": truncated,
        "fingerprint": _manifest_fingerprint(
            mode=mode, project_id=project_id, input_version=input_version,
            entries=entries, head=head, truncated=truncated,
            baseline_source=baseline_source, source_view_id=source_view_id,
        ),
    }
    if baseline_source is not None:
        payload.update({"baseline_source": baseline_source, "source_view_id": source_view_id})
    return WorkspaceBaseline.model_validate(payload)


async def capture_current_baseline(
    port: WorkspacePort, baseline: WorkspaceBaseline, *, input_version: int,
    limits: WorkspaceLimits = DEFAULT_LIMITS,
) -> WorkspaceBaseline:
    """Capture today's CAS values for a reviewed recovery artifact.

    This does not prepare a new git_head/working_tree workspace or authorize
    copying dirty files. The recovery artifact retains the original source
    provenance while explicitly carrying a new manifest/input version.
    """
    if type(input_version) is not int or input_version < 1:
        raise ServiceError("input_revision_conflict")
    manifest, truncated = await _walk(
        port, baseline.project_id, limits=_snapshot_scan_limits(baseline, limits),
    )
    head = await port.git_head(baseline.project_id)
    entries = [manifest[path] for path in sorted(manifest)]
    source = getattr(baseline, "baseline_source", None)
    view = getattr(baseline, "source_view_id", None)
    payload: dict[str, Any] = {
        "mode": baseline.mode, "project_id": baseline.project_id,
        "input_version": input_version, "manifest": tuple(entries), "head": head,
        "truncated": truncated, "fingerprint": _manifest_fingerprint(
            mode=baseline.mode, project_id=baseline.project_id, input_version=input_version,
            entries=entries, head=head, truncated=truncated, baseline_source=source,
            source_view_id=view,
        ),
    }
    if source is not None:
        payload.update({"baseline_source": source, "source_view_id": view})
    return WorkspaceBaseline.model_validate(payload)


def baseline_from_git_snapshot(
    raw: Any, *, mode: WorkspaceMode, project_id: str, input_version: int,
    baseline_source: Literal["git_head", "working_tree"], source_view_id: str | None = None,
) -> WorkspaceBaseline:
    """Validate a fixed worker's snapshot, never a model-provided descriptor."""
    if (not isinstance(raw, dict) or raw.get("truncated") is not False
            or raw.get("baseline_source") != baseline_source
            or not isinstance(raw.get("manifest"), list)
            or len(raw["manifest"]) > 100000
            or not isinstance(raw.get("head"), str)
            or re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", raw["head"]) is None):
        raise ServiceError("input_revision_conflict")
    try:
        entries = [FileEntry.model_validate(entry) for entry in raw["manifest"]]
    except ValueError:
        raise ServiceError("input_revision_conflict") from None
    paths = [entry.path for entry in entries]
    if paths != sorted(set(paths)):
        raise ServiceError("input_revision_conflict")
    for path in paths:
        if not is_valid_managed_path(path):
            raise ServiceError("input_revision_conflict")
    return WorkspaceBaseline.model_validate({
        "mode": mode, "project_id": project_id, "input_version": input_version,
        "manifest": tuple(entries), "head": raw["head"], "truncated": False,
        "baseline_source": baseline_source, "source_view_id": source_view_id,
        "fingerprint": _manifest_fingerprint(
            mode=mode, project_id=project_id, input_version=input_version, entries=entries,
            head=raw["head"], truncated=False, baseline_source=baseline_source,
            source_view_id=source_view_id,
        ),
    })


def baseline_matches(current: WorkspaceBaseline, expected_fingerprint: str) -> bool:
    """Baseline compatibility check for explicit integration."""
    return current.fingerprint == expected_fingerprint


async def _read_bytes(
    port: WorkspacePort, project_id: str, path: str, *, max_bytes: int, limits: WorkspaceLimits
) -> bytes | None:
    """Whole-file read with per-page consistency checks; None when missing."""
    chunks = bytearray()
    expected: str | None = None
    offset = 0
    while True:
        try:
            page = await port.read(
                project_id,
                path,
                offset=offset,
                limit=min(limits.max_read_page, max(1, max_bytes - len(chunks) + 1)),
            )
        except ServiceError as error:
            if error.code == "not_found" and offset == 0:
                return None
            raise
        if expected is None:
            expected = str(page["sha256"])
        elif str(page["sha256"]) != expected:
            raise ServiceError("artifact_conflict")
        try:
            data = base64.b64decode(page["data"], validate=True)
        except (binascii.Error, ValueError):
            raise ServiceError("artifact_conflict") from None
        chunks.extend(data)
        offset += len(data)
        if page.get("eof"):
            if len(chunks) != int(page["size"]) or hashlib.sha256(chunks).hexdigest() != expected:
                raise ServiceError("artifact_conflict")
            return bytes(chunks)
        if not data or len(chunks) > max_bytes:
            raise ServiceError("artifact_limit")


def _unified_diff(path: str, base: bytes | None, result: bytes | None, budget: int) -> str | None:
    if base is None or result is None or budget <= 0:
        return None
    try:
        base_text = base.decode("utf-8")
        result_text = result.decode("utf-8")
    except UnicodeDecodeError:
        return None
    diff = "".join(difflib.unified_diff(
        base_text.splitlines(keepends=True),
        result_text.splitlines(keepends=True),
        fromfile=f"a/{path}",
        tofile=f"b/{path}",
    ))
    if len(diff.encode("utf-8")) > budget:
        return None
    return diff


async def collect_patch(
    port: WorkspacePort,
    assignment: WorkspaceAssignment,
    baseline: WorkspaceBaseline,
    *,
    limits: WorkspaceLimits = DEFAULT_LIMITS,
    now: float | None = None,
    read_source_for_diff: bool = True,
) -> WorkspacePatch:
    """Produce the delivered patch artifact; the source project is untouched."""
    if assignment.mode != "isolated_write" or not assignment.directory:
        raise ValueError("patches only come from isolated write workspaces")
    if assignment.baseline_fingerprint != baseline.fingerprint:
        raise ServiceError("input_revision_conflict")
    directory: str = assignment.directory
    source = assignment.source_project_id
    workspace_project = assignment.workspace_project_id
    isolated, truncated = await _walk(
        port, workspace_project, root=directory, limits=_snapshot_scan_limits(baseline, limits),
    )
    base_map = {entry.path: entry for entry in baseline.manifest}
    prefix = f"{directory}/"
    changes: list[FileChange] = []
    diff_budget = limits.max_patch_bytes
    for path in sorted(set(base_map) | {
        relative[len(prefix):] for relative in isolated if relative.startswith(prefix)
    }):
        base = base_map.get(path)
        live = isolated.get(prefix + path)
        if base is not None and live is not None and base.sha256 == live.sha256:
            continue
        kind: Literal["modified", "added", "removed"] = (
            "removed" if live is None else "modified" if base is not None else "added"
        )
        result_sha = live.sha256 if live is not None else None
        size = live.size if live is not None else 0
        binary = False
        diff_truncated = False
        content: str | None = None
        raw: bytes | None = None
        if kind != "removed":
            raw = await _read_bytes(
                port,
                workspace_project,
                prefix + path,
                max_bytes=limits.max_patch_file_bytes,
                limits=limits,
            )
            if raw is None:
                raise ServiceError("facts_corrupt")
            if b"\x00" in raw:
                # NUL 字节按 git 的二进制判定处理：不做文本 diff/应用，
                # 结果显式跳过而不是近似改写。
                binary = True
            else:
                try:
                    content = raw.decode("utf-8")
                except UnicodeDecodeError:
                    binary = True
        base_bytes: bytes | None = None
        if base is not None and read_source_for_diff:
            source_matches = True
            if _versioned_baseline(baseline):
                try:
                    page = await port.read(source, path, offset=0, limit=1)
                except ServiceError as error:
                    if error.code != "not_found":
                        raise
                    source_matches = False
                else:
                    source_matches = page.get("sha256") == base.sha256
            if source_matches:
                base_bytes = await _read_bytes(
                    port, source, path, max_bytes=limits.max_patch_file_bytes, limits=limits,
                )
            if base_bytes is not None and hashlib.sha256(base_bytes).hexdigest() != base.sha256:
                # Source drift never supplies a different text as the frozen
                # original. Review remains explicitly incomplete in that case.
                base_bytes = None
        diff = _unified_diff(path, base_bytes, b"" if kind == "removed" else raw, diff_budget)
        if diff is None and (kind != "added" or base_bytes is not None) and not binary:
            # No review diff exists although both sides were readable text:
            # the only reasons are base drift or the diff budget.
            diff_truncated = True
        diff_budget -= len((diff or "").encode("utf-8"))
        changes.append(FileChange(
            path=path,
            kind=kind,
            base_sha256=base.sha256 if base is not None else None,
            result_sha256=result_sha,
            size=size,
            binary=binary,
            diff=diff,
            diff_truncated=diff_truncated,
            content=content,
        ))
    created = time.time() if now is None else now
    # 工件身份只覆盖内容与基线：created_at 是展示信息，不参与指纹，
    # 否则整合时的重新收集永远不等于交付时的补丁。
    digest = fingerprint({
        "baseline": baseline.fingerprint,
        "changes": [change.model_dump(mode="json") for change in changes],
        "truncated": truncated,
    })
    return cast(WorkspacePatch, WorkspacePatch(
        mode="isolated_write",
        source_project_id=source,
        workspace_project_id=workspace_project,
        directory=directory,
        input_version=assignment.input_version,
        baseline_fingerprint=baseline.fingerprint,
        changes=tuple(changes),
        truncated=truncated,
        created_at=created,
        fingerprint=digest,
    ))


def _patch_assignment(patch: WorkspacePatch) -> WorkspaceAssignment:
    return WorkspaceAssignment(
        mode="isolated_write",
        agent_id="integration",
        source_project_id=patch.source_project_id,
        workspace_project_id=patch.workspace_project_id,
        directory=patch.directory,
        baseline_fingerprint=patch.baseline_fingerprint,
        input_version=patch.input_version,
    )


def _artifact_matches(
    frozen: WorkspacePatch, fresh: WorkspacePatch, *, versioned: bool,
) -> bool:
    if not versioned:
        return frozen.fingerprint == fresh.fingerprint
    expected = fingerprint({
        "baseline": frozen.baseline_fingerprint,
        "changes": [change.model_dump(mode="json") for change in frozen.changes],
        "truncated": frozen.truncated,
    })
    if frozen.truncated or fresh.truncated or expected != frozen.fingerprint:
        return False
    if (frozen.mode, frozen.source_project_id, frozen.workspace_project_id,
            frozen.directory, frozen.input_version, frozen.baseline_fingerprint) != (
            fresh.mode, fresh.source_project_id, fresh.workspace_project_id,
            fresh.directory, fresh.input_version, fresh.baseline_fingerprint):
        return False
    # Review diff bytes can become unavailable when the source changes. The
    # artifact is unchanged only if every delivered path/content/hash is equal.
    def delivered(patch: WorkspacePatch) -> list[dict[str, Any]]:
        return [change.model_dump(mode="json", exclude={"diff", "diff_truncated"})
                for change in patch.changes]
    return delivered(frozen) == delivered(fresh)


async def _conflicting_paths(
    port: WorkspacePort, patch: WorkspacePatch, *, limits: WorkspaceLimits,
) -> tuple[str, ...]:
    conflicts: list[str] = []
    for change in patch.changes:
        if change.kind != "removed" and change.content is None:
            continue
        try:
            page = await port.read(patch.source_project_id, change.path, offset=0, limit=1)
        except ServiceError as error:
            if error.code != "not_found":
                raise
            actual = None
        else:
            actual = page.get("sha256")
            if not isinstance(actual, str) or re.fullmatch(r"[0-9a-f]{64}", actual) is None:
                raise ServiceError("facts_corrupt")
        if actual != change.base_sha256:
            conflicts.append(change.path)
    return tuple(conflicts)


def _conflict_outcome(
    patch: WorkspacePatch, *, conflicts: tuple[str, ...],
    applied: tuple[str, ...] = (), skipped: tuple[str, ...] = (),
    pending: tuple[str, ...] | None = None,
) -> IntegrationOutcome:
    payload: dict[str, Any] = {
        "state": "failed", "patch_fingerprint": patch.fingerprint,
        "applied": applied, "skipped": skipped,
        "pending": tuple(change.path for change in patch.changes) if pending is None else pending,
        "code": "workspace_conflict", "conflicts": conflicts,
    }
    return IntegrationOutcome.model_validate(payload)


async def integrate_patch(
    port: WorkspacePort,
    patch: WorkspacePatch,
    baseline: WorkspaceBaseline,
    *,
    limits: WorkspaceLimits = DEFAULT_LIMITS,
    expected_baseline_fingerprint: str | None = None,
) -> IntegrationOutcome:
    """Verify the frozen artifact and apply native per-file CAS operations.

    Legacy snapshots retain whole-tree gating. Versioned snapshots check only
    affected source paths, report concurrent conflicts and keep both sides.
    Native mutation CAS closes the preflight race. Binary changes are reported
    as skipped; confirmed partial effects retain their recovery suffix.
    """
    if expected_baseline_fingerprint is not None:
        if patch.baseline_fingerprint != expected_baseline_fingerprint:
            raise ServiceError("input_revision_conflict")
    versioned = _versioned_baseline(baseline)
    if (patch.baseline_fingerprint != baseline.fingerprint
            or baseline_fingerprint(baseline) != baseline.fingerprint):
        raise ServiceError("input_revision_conflict")
    if not versioned:
        # Frozen legacy operations retain the original whole-tree precondition.
        current = await capture_baseline(
            port, patch.source_project_id, mode=patch.mode,
            input_version=patch.input_version, limits=limits,
        )
        if current.fingerprint != patch.baseline_fingerprint:
            return IntegrationOutcome(
                state="baseline_changed",
                patch_fingerprint=patch.fingerprint,
                code="baseline_changed",
            )
    fresh = await collect_patch(
        port, _patch_assignment(patch), baseline, limits=limits,
        read_source_for_diff=not versioned,
    )
    if not _artifact_matches(patch, fresh, versioned=_versioned_baseline(baseline)):
        return IntegrationOutcome(
            state="artifact_changed",
            patch_fingerprint=patch.fingerprint,
            code="patch_artifact_changed",
        )
    # Legacy summary-only workspace_patch events decode with changes=().
    # Once _artifact_matches verifies fresh matches the frozen fingerprint,
    # materialize changes from fresh instead of silently applying zero files.
    effective_patch = (
        patch.model_copy(update={"changes": fresh.changes})
        if (not patch.changes and fresh.changes)
        else patch
    )
    if versioned:
        conflicts = await _conflicting_paths(port, effective_patch, limits=limits)
        if conflicts:
            return _conflict_outcome(effective_patch, conflicts=conflicts)
    applied: list[str] = []
    skipped: list[str] = []
    applied_changes: list[FileChange] = []
    source = effective_patch.source_project_id
    position = 0
    # Apply the frozen artifact. A newly rendered review diff is not authority
    # to change the approved content or its fingerprint.
    for change in effective_patch.changes:
        position += 1
        if change.kind != "removed" and change.content is None:
            skipped.append(change.path)
            continue
        try:
            if change.kind == "removed":
                assert change.base_sha256 is not None
                await port.remove(source, change.path, expected_sha256=change.base_sha256)
            elif change.kind == "added":
                if not versioned:
                    existing = await _read_bytes(
                        port, source, change.path, max_bytes=1, limits=limits,
                    )
                    if existing is not None:
                        raise ServiceError("input_revision_conflict")
                assert change.content is not None
                if "/" in change.path:
                    parent_dir = change.path.rsplit("/", 1)[0]
                    try:
                        await port.make_directory(source, parent_dir)
                    except ServiceError as mk_error:
                        if mk_error.code not in {"already_exists", "conflict", "exists"}:
                            raise
                # Native write(expected_sha256=None) is create-only. In V2 it
                # closes the race after the absence preflight without reading
                # a newly-created, potentially large concurrent file.
                await port.write(source, change.path, change.content)
            else:
                assert change.base_sha256 is not None and change.content is not None
                await port.write(
                    source, change.path, change.content, expected_sha256=change.base_sha256
                )
        except ServiceError as error:
            pending = tuple(item.path for item in effective_patch.changes[position - 1:])
            if versioned and error.code in {"artifact_conflict", "input_revision_conflict",
                                            "source_changed", "not_found"}:
                return _conflict_outcome(
                    effective_patch, conflicts=(change.path,), applied=tuple(applied),
                    skipped=tuple(skipped), pending=pending,
                )
            return IntegrationOutcome(
                state="failed",
                patch_fingerprint=effective_patch.fingerprint,
                applied=tuple(applied),
                skipped=tuple(skipped),
                # pending includes the failed path and preserves the suffix
                # contract used by remainder/review_current recovery.
                pending=pending,
                code=error.code,
            )
        applied.append(change.path)
        applied_changes.append(change)
    post_fingerprint: str | None = None
    try:
        if not versioned:
            # Whole-tree baseline matched before apply; compute post_fingerprint
            # incrementally without re-walking the entire repository over RPC.
            next_manifest = {item.path: item for item in baseline.manifest}
            for change in applied_changes:
                if change.kind == "removed":
                    next_manifest.pop(change.path, None)
                elif change.result_sha256 is not None:
                    next_manifest[change.path] = FileEntry(
                        path=change.path,
                        sha256=change.result_sha256,
                        size=change.size,
                    )
            entries = [next_manifest[path] for path in sorted(next_manifest)]
            head = await port.git_head(source)
            post_fingerprint = _manifest_fingerprint(
                mode=baseline.mode,
                project_id=baseline.project_id,
                input_version=effective_patch.input_version + 1,
                entries=entries,
                head=head,
                truncated=False,
            )
        else:
            post = await capture_current_baseline(
                port, baseline, input_version=effective_patch.input_version + 1, limits=limits,
            )
            post_fingerprint = post.fingerprint
    except ServiceError:
        post_fingerprint = None
    return IntegrationOutcome(
        state="integrated",
        patch_fingerprint=effective_patch.fingerprint,
        applied=tuple(applied),
        skipped=tuple(skipped),
        post_fingerprint=post_fingerprint,
    )


async def discard_workspace(
    port: WorkspacePort,
    assignment: WorkspaceAssignment,
    *,
    limits: WorkspaceLimits = DEFAULT_LIMITS,
    baseline: WorkspaceBaseline | None = None,
) -> int:
    """Remove the delivered files of an isolated workspace; the directory
    shell stays because the sandbox file surface has no directory removal."""
    if assignment.mode != "isolated_write" or not assignment.directory:
        raise ValueError("only isolated write workspaces can be discarded")
    scan_limits = _snapshot_scan_limits(baseline, limits) if baseline is not None else limits
    isolated, truncated = await _walk(
        port, assignment.workspace_project_id, root=assignment.directory, limits=scan_limits,
    )
    if truncated:
        raise ServiceError("artifact_limit")
    removed = 0
    for path in sorted(isolated, reverse=True):
        await port.remove(
            assignment.workspace_project_id, path, expected_sha256=isolated[path].sha256
        )
        removed += 1
    return removed


class WorkspaceIsolation:
    """One port plus bounds; allocation, delivery, integration and cleanup.

    ``assign`` is read-only: it captures the baseline (safe to call from the
    spawn-acceptance path, no approval needed) and returns the assignment
    record. Mutations are explicit and belong to a run's authorized surface:
    the isolated directory is created by ``ProcessAgentLoop`` through the
    port (approved like any sandbox write), and ``integrate`` runs inside the
    root's own run context. Delivery and integration are separate explicit
    steps so a crash between them keeps the patch artifact and the baseline
    consistent.
    """

    def __init__(self, port: WorkspacePort, *, limits: WorkspaceLimits | None = None) -> None:
        self._port = port
        self._limits = limits or DEFAULT_LIMITS

    async def assign(
        self,
        mode: WorkspaceMode,
        *,
        source_project_id: str,
        agent_id: str,
        input_version: int,
        baseline_source: Literal["git_head", "working_tree", "non_git"] | None = None,
        source_view_id: str | None = None,
    ) -> tuple[WorkspaceAssignment, WorkspaceBaseline]:
        if mode == "isolated_write":
            workspace_directory(agent_id)  # validate before any sandbox call
        baseline = await capture_baseline(
            self._port, source_project_id, mode=mode, input_version=input_version,
            limits=self._limits, baseline_source=baseline_source, source_view_id=source_view_id,
        )
        directory = workspace_directory(agent_id) if mode == "isolated_write" else None
        assignment = WorkspaceAssignment(
            mode=mode,
            agent_id=agent_id,
            source_project_id=source_project_id,
            workspace_project_id=source_project_id,
            directory=directory,
            baseline_fingerprint=baseline.fingerprint,
            input_version=input_version,
        )
        if baseline_source is not None:
            assignment = WorkspaceAssignment.model_validate({
                **assignment.model_dump(mode="python"), "baseline_source": baseline_source,
                "source_view_id": source_view_id,
            })
        return assignment, baseline

    async def collect(
        self, assignment: WorkspaceAssignment, baseline: WorkspaceBaseline
    ) -> WorkspacePatch:
        return await collect_patch(self._port, assignment, baseline, limits=self._limits)

    async def integrate(
        self,
        patch: WorkspacePatch,
        baseline: WorkspaceBaseline,
        *,
        expected_baseline_fingerprint: str | None = None,
    ) -> IntegrationOutcome:
        return await integrate_patch(
            self._port, patch, baseline, limits=self._limits,
            expected_baseline_fingerprint=expected_baseline_fingerprint,
        )

    async def discard(
        self, assignment: WorkspaceAssignment, baseline: WorkspaceBaseline | None = None,
    ) -> int:
        return await discard_workspace(
            self._port, assignment, limits=self._limits, baseline=baseline,
        )
