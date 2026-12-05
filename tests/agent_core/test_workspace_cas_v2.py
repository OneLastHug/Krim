"""Versioned per-path integration against real, test-owned files."""
from __future__ import annotations

import base64
import hashlib
from pathlib import Path

import pytest

from krim_agent.contracts import ServiceError
from krim_agent.subagents.workspace import (
    WorkspaceIsolation,
    baseline_fingerprint,
    capture_baseline,
    collect_patch,
    integrate_patch,
)

PROJECT = "11111111-1111-4111-8111-111111111111"


class FilePort:
    def __init__(self, root: Path):
        self.root = root
        self.writes: list[str] = []

    async def git_head(self, project_id):
        return None

    async def entries(self, project_id, path, *, offset=0):
        directory = self.root if path == "." else self.root / path
        children = sorted(directory.iterdir())
        return {"entries": [
            {"name": child.name, "type": "directory" if child.is_dir() else "file"}
            for child in children[offset:offset + 100]
        ], "next_offset": offset + 100 if len(children) > offset + 100 else None}

    async def read(self, project_id, path, *, offset=0, limit=65536):
        try:
            raw = (self.root / path).read_bytes()
        except FileNotFoundError:
            raise ServiceError("not_found", 404) from None
        return {"data": base64.b64encode(raw[offset:offset + limit]).decode(),
                "size": len(raw), "sha256": hashlib.sha256(raw).hexdigest(),
                "eof": offset + limit >= len(raw)}

    async def write(self, project_id, path, content, *, expected_sha256=None):
        destination = self.root / path
        actual = (hashlib.sha256(destination.read_bytes()).hexdigest()
                  if destination.exists() else None)
        if actual != expected_sha256:
            raise ServiceError("artifact_conflict")
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(content.encode())
        self.writes.append(path)
        return {}

    async def remove(self, project_id, path, *, expected_sha256):
        destination = self.root / path
        if (not destination.exists()
                or hashlib.sha256(destination.read_bytes()).hexdigest() != expected_sha256):
            raise ServiceError("artifact_conflict")
        destination.unlink()
        self.writes.append(path)
        return {}

    async def make_directory(self, project_id, path):
        (self.root / path).mkdir(parents=True, exist_ok=True)
        return {}


async def artifact(root: Path, *, versioned=True):
    (root / "edited.txt").write_bytes(b"base\n")
    (root / "unrelated.txt").write_bytes(b"unrelated\n")
    port = FilePort(root)
    assignment, baseline = await WorkspaceIsolation(port).assign(
        "isolated_write", source_project_id=PROJECT, agent_id="child", input_version=1,
    )
    if versioned:
        # The public fields are owned/applied by C0. model_copy lets these
        # tests run only once those fields are present in the assembled branch.
        assert "baseline_source" in type(baseline).model_fields
        baseline = baseline.model_copy(update={"baseline_source": "non_git"})
        baseline = baseline.model_copy(update={"fingerprint": baseline_fingerprint(baseline)})
        assignment = assignment.model_copy(update={
            "baseline_source": "non_git", "baseline_fingerprint": baseline.fingerprint,
        })
    copy = root / str(assignment.directory)
    copy.mkdir(parents=True)
    (copy / "edited.txt").write_bytes(b"agent\n")
    (copy / "unrelated.txt").write_bytes(b"unrelated\n")
    patch = await collect_patch(port, assignment, baseline)
    return port, baseline, patch


@pytest.mark.asyncio
async def test_unrelated_changes_do_not_reject_versioned_patch(tmp_path):
    port, baseline, patch = await artifact(tmp_path)
    (tmp_path / "unrelated.txt").write_bytes(b"user changed and can undo\n")
    result = await integrate_patch(port, patch, baseline)
    assert result.state == "integrated"
    assert result.applied == ("edited.txt",)
    assert (tmp_path / "edited.txt").read_bytes() == b"agent\n"
    assert (tmp_path / "unrelated.txt").read_bytes() == b"user changed and can undo\n"


@pytest.mark.asyncio
async def test_same_path_conflict_keeps_both_sides_and_reports_path(tmp_path):
    port, baseline, patch = await artifact(tmp_path)
    (tmp_path / "edited.txt").write_bytes(b"user concurrent\n")
    result = await integrate_patch(port, patch, baseline)
    assert result.state == "failed"
    assert result.code == "workspace_conflict"
    assert result.conflicts == ("edited.txt",)
    assert result.pending == ("edited.txt",)
    assert not result.applied and not port.writes
    assert (tmp_path / "edited.txt").read_bytes() == b"user concurrent\n"
    assert (tmp_path / patch.directory / "edited.txt").read_bytes() == b"agent\n"


@pytest.mark.asyncio
async def test_copy_content_change_is_artifact_change_even_with_source_conflict(tmp_path):
    port, baseline, patch = await artifact(tmp_path)
    (tmp_path / "edited.txt").write_bytes(b"user concurrent\n")
    (tmp_path / patch.directory / "edited.txt").write_bytes(b"late agent edit\n")
    result = await integrate_patch(port, patch, baseline)
    assert result.state == "artifact_changed"
    assert not port.writes


@pytest.mark.asyncio
async def test_old_baseline_retains_whole_tree_rejection(tmp_path):
    port, baseline, patch = await artifact(tmp_path, versioned=False)
    (tmp_path / "unrelated.txt").write_bytes(b"changed\n")
    result = await integrate_patch(port, patch, baseline)
    assert result.state == "baseline_changed"
    assert not port.writes


@pytest.mark.asyncio
async def test_changed_source_larger_than_diff_limit_still_reports_conflict(tmp_path):
    port, baseline, patch = await artifact(tmp_path)
    (tmp_path / "edited.txt").write_bytes(b"x" * 100000)
    result = await integrate_patch(port, patch, baseline)
    assert result.code == "workspace_conflict"
    assert result.conflicts == ("edited.txt",)
    assert not port.writes


@pytest.mark.asyncio
async def test_non_git_v2_hash_is_separate_from_legacy_hash(tmp_path):
    (tmp_path / "a.txt").write_bytes(b"a")
    port = FilePort(tmp_path)
    old = await capture_baseline(port, PROJECT, mode="isolated_write", input_version=1)
    new = await capture_baseline(
        port, PROJECT, mode="isolated_write", input_version=1, baseline_source="non_git",
    )
    assert old.fingerprint != new.fingerprint
    assert baseline_fingerprint(old) == old.fingerprint
    assert baseline_fingerprint(new) == new.fingerprint
