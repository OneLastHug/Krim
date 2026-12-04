"""Pure-function verification of remainder patch reconstruction.

No I/O and no services: real fingerprinted baselines/patches/outcomes feed
``verified_remainder`` directly. Covers rebasing pending modifications onto
the current source, applied removals/additions, preserved binary skips,
external source drift, applied-value/head drift, forged patch/outcome
fingerprints, inconsistent outcome sets, and the empty remainder left by a
fully applied post-effect failure.
"""

from __future__ import annotations

import hashlib

import pytest

from krim_agent.collaboration.workspaces.remainder import verified_remainder
from krim_agent.contracts import ServiceError, fingerprint
from krim_agent.subagents.workspace import (
    FileChange,
    FileEntry,
    IntegrationOutcome,
    WorkspaceBaseline,
    WorkspacePatch,
    _manifest_fingerprint,
)

PROJECT = "p"
DIRECTORY = ".krim/subagent-workspaces/peer-r"


def sha(data: str | bytes) -> str:
    raw = data.encode("utf-8") if isinstance(data, str) else data
    return hashlib.sha256(raw).hexdigest()


def entry(path: str, text: str) -> FileEntry:
    return FileEntry(path=path, sha256=sha(text), size=len(text.encode("utf-8")))


def binary_entry(path: str, raw: bytes) -> FileEntry:
    return FileEntry(path=path, sha256=sha(raw), size=len(raw))


def make_baseline(entries: list[FileEntry], head: str | None = "head-1") -> WorkspaceBaseline:
    digest = _manifest_fingerprint(
        mode="isolated_write", project_id=PROJECT, input_version=1,
        entries=list(entries), head=head, truncated=False,
    )
    return WorkspaceBaseline(
        mode="isolated_write", project_id=PROJECT, input_version=1,
        manifest=tuple(entries), head=head, truncated=False, fingerprint=digest,
    )


def modify(path: str, base: str, result: str) -> FileChange:
    return FileChange(
        path=path, kind="modified", base_sha256=sha(base), result_sha256=sha(result),
        size=len(result.encode("utf-8")), diff="", content=result,
    )


def binary_modify(path: str, base: str, raw: bytes) -> FileChange:
    return FileChange(
        path=path, kind="modified", base_sha256=sha(base), result_sha256=sha(raw),
        size=len(raw), binary=True,
    )


def added(path: str, result: str) -> FileChange:
    return FileChange(
        path=path, kind="added", result_sha256=sha(result),
        size=len(result.encode("utf-8")), content=result,
    )


def removed(path: str, base: str) -> FileChange:
    return FileChange(path=path, kind="removed", base_sha256=sha(base))


def make_patch(baseline: WorkspaceBaseline, changes: list[FileChange]) -> WorkspacePatch:
    digest = fingerprint({
        "baseline": baseline.fingerprint,
        "changes": [change.model_dump(mode="json") for change in changes],
        "truncated": False,
    })
    return WorkspacePatch(
        mode="isolated_write", source_project_id=PROJECT, workspace_project_id=PROJECT,
        directory=DIRECTORY, input_version=baseline.input_version,
        baseline_fingerprint=baseline.fingerprint, changes=tuple(changes),
        truncated=False, created_at=100.0, fingerprint=digest,
    )


def failed(patch: WorkspacePatch, *, applied=(), skipped=(), pending=(),
           code: str = "input_revision_conflict") -> IntegrationOutcome:
    return IntegrationOutcome(
        state="failed", patch_fingerprint=patch.fingerprint, applied=tuple(applied),
        skipped=tuple(skipped), pending=tuple(pending), code=code,
    )


def test_pending_modification_is_rebased_without_mutating_inputs():
    original = make_baseline([entry("a.txt", "v1"), entry("b.txt", "v1")])
    patch = make_patch(original, [modify("a.txt", "v1", "v2"), modify("b.txt", "v1", "v3")])
    current = make_baseline([entry("a.txt", "v2"), entry("b.txt", "v1")])
    before = (patch.model_dump(), current.model_dump())

    basis, remainder = verified_remainder(
        original, patch, failed(patch, applied=("a.txt",), pending=("b.txt",)), current,
    )

    assert basis is current
    assert basis.model_dump() == before[1]
    assert patch.model_dump() == before[0]
    assert remainder.baseline_fingerprint == current.fingerprint
    assert remainder.input_version == current.input_version
    assert remainder.truncated is False
    assert [change.path for change in remainder.changes] == ["b.txt"]
    rebased = remainder.changes[0]
    assert rebased.kind == "modified"
    assert rebased.base_sha256 == sha("v1") == current_map_sha(current, "b.txt")
    assert rebased.result_sha256 == sha("v3") and rebased.content == "v3"
    assert remainder.fingerprint == fingerprint({
        "baseline": remainder.baseline_fingerprint,
        "changes": [change.model_dump(mode="json") for change in remainder.changes],
        "truncated": False,
    })


def current_map_sha(baseline: WorkspaceBaseline, path: str) -> str:
    return next(item.sha256 for item in baseline.manifest if item.path == path)


def test_applied_removal_and_addition_leave_only_the_tail():
    original = make_baseline([entry("a.txt", "gone"), entry("c.txt", "v1")])
    patch = make_patch(original, [
        removed("a.txt", "gone"), added("b.txt", "c-body"), modify("c.txt", "v1", "v2"),
    ])
    current = make_baseline([entry("b.txt", "c-body"), entry("c.txt", "v1")])

    _basis, remainder = verified_remainder(
        original, patch, failed(patch, applied=("a.txt", "b.txt"), pending=("c.txt",)), current,
    )

    assert [change.path for change in remainder.changes] == ["c.txt"]
    assert remainder.changes[0].base_sha256 == sha("v1")
    assert remainder.changes[0].result_sha256 == sha("v2")


def test_binary_skipped_item_is_preserved_in_the_remainder():
    raw = b"\x00binary"
    original = make_baseline([binary_entry("x.bin", raw), entry("y.txt", "v1")])
    patch = make_patch(original, [binary_modify("x.bin", raw, raw), modify("y.txt", "v1", "v2")])
    current = make_baseline([binary_entry("x.bin", raw), entry("y.txt", "v1")])

    _basis, remainder = verified_remainder(
        original, patch, failed(patch, skipped=("x.bin",), pending=("y.txt",)), current,
    )

    assert [change.path for change in remainder.changes] == ["x.bin", "y.txt"]
    kept = remainder.changes[0]
    assert kept.binary is True and kept.content is None
    assert kept.result_sha256 == sha(raw)
    assert remainder.changes[1].base_sha256 == sha("v1")


def test_external_source_change_is_rejected():
    original = make_baseline([entry("a.txt", "v1"), entry("b.txt", "v1")])
    patch = make_patch(original, [modify("a.txt", "v1", "v2"), modify("b.txt", "v1", "v3")])
    applied = failed(patch, applied=("a.txt",), pending=("b.txt",))
    extra = make_baseline([entry("a.txt", "v2"), entry("b.txt", "v1"), entry("z.txt", "new")])
    with pytest.raises(ServiceError) as conflict:
        verified_remainder(original, patch, applied, extra)
    assert conflict.value.code == "input_revision_conflict"
    drifted = make_baseline([entry("a.txt", "v2"), entry("b.txt", "moved-on")])
    with pytest.raises(ServiceError) as conflict:
        verified_remainder(original, patch, applied, drifted)
    assert conflict.value.code == "input_revision_conflict"


def test_applied_value_drift_and_head_drift_are_rejected():
    original = make_baseline([entry("a.txt", "v1"), entry("b.txt", "v1")])
    patch = make_patch(original, [modify("a.txt", "v1", "v2"), modify("b.txt", "v1", "v3")])
    outcome = failed(patch, applied=("a.txt",), pending=("b.txt",))
    wrong_value = make_baseline([entry("a.txt", "tampered"), entry("b.txt", "v1")])
    with pytest.raises(ServiceError) as conflict:
        verified_remainder(original, patch, outcome, wrong_value)
    assert conflict.value.code == "input_revision_conflict"
    moved_head = make_baseline([entry("a.txt", "v2"), entry("b.txt", "v1")], head="head-2")
    with pytest.raises(ServiceError) as conflict:
        verified_remainder(original, patch, outcome, moved_head)
    assert conflict.value.code == "input_revision_conflict"


def test_forged_patch_outcome_and_non_failed_state_are_rejected():
    original = make_baseline([entry("a.txt", "v1"), entry("b.txt", "v1")])
    patch = make_patch(original, [modify("a.txt", "v1", "v2"), modify("b.txt", "v1", "v3")])
    current = make_baseline([entry("a.txt", "v2"), entry("b.txt", "v1")])
    forged_patch = patch.model_copy(update={"fingerprint": "0" * 64})
    with pytest.raises(ServiceError) as conflict:
        verified_remainder(original, forged_patch, failed(forged_patch), current)
    assert conflict.value.code == "artifact_conflict"
    forged_outcome = failed(patch, applied=("a.txt",), pending=("b.txt",)).model_copy(
        update={"patch_fingerprint": "f" * 64},
    )
    with pytest.raises(ServiceError) as conflict:
        verified_remainder(original, patch, forged_outcome, current)
    assert conflict.value.code == "artifact_conflict"
    integrated = IntegrationOutcome(state="integrated", patch_fingerprint=patch.fingerprint)
    with pytest.raises(ServiceError) as conflict:
        verified_remainder(original, patch, integrated, current)
    assert conflict.value.code == "artifact_conflict"


def test_inconsistent_outcome_sets_are_rejected():
    original = make_baseline([entry("a.txt", "v1"), entry("b.txt", "v1")])
    patch = make_patch(original, [modify("a.txt", "v1", "v2"), modify("b.txt", "v1", "v3")])
    current = make_baseline([entry("a.txt", "v2"), entry("b.txt", "v1")])
    ghost = failed(patch, applied=("ghost.txt",), pending=("b.txt",))
    with pytest.raises(ServiceError) as conflict:
        verified_remainder(original, patch, ghost, current)
    assert conflict.value.code == "artifact_conflict"
    overlap = failed(patch, applied=("a.txt",), skipped=("a.txt",), pending=("b.txt",))
    with pytest.raises(ServiceError) as conflict:
        verified_remainder(original, patch, overlap, current)
    assert conflict.value.code == "artifact_conflict"
    original = make_baseline([entry("a.txt", "v1"), entry("b.txt", "v1"), entry("c.txt", "v1")])
    patch = make_patch(original, [
        modify("a.txt", "v1", "v2"), modify("b.txt", "v1", "v2"), modify("c.txt", "v1", "v3"),
    ])
    current = make_baseline([entry("a.txt", "v2"), entry("b.txt", "v1"), entry("c.txt", "v1")])
    torn = failed(patch, applied=("a.txt", "b.txt"), pending=("c.txt", "b.txt"))
    with pytest.raises(ServiceError) as conflict:
        verified_remainder(original, patch, torn, current)
    assert conflict.value.code == "artifact_conflict"


def test_fully_applied_post_effect_failure_leaves_an_empty_remainder():
    original = make_baseline([entry("a.txt", "v1"), entry("b.txt", "v1")])
    patch = make_patch(original, [modify("a.txt", "v1", "v2"), modify("b.txt", "v1", "v3")])
    current = make_baseline([entry("a.txt", "v2"), entry("b.txt", "v3")])
    everything = failed(patch, applied=("a.txt", "b.txt"),
                        code="sandbox_backend_unavailable")

    _basis, remainder = verified_remainder(original, patch, everything, current)

    assert remainder.changes == ()
    assert remainder.baseline_fingerprint == current.fingerprint
