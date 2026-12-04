"""Peer artifact adapters over real temporary files; host execution stays separate."""
from __future__ import annotations

import base64
import hashlib
import shutil
from pathlib import Path

import pytest

from krim_agent.collaboration.contracts import (
    GrantContext,
    OutputAudience,
    ParticipantRef,
    PrincipalRef,
    WorkspaceBinding,
)
from krim_agent.collaboration.execution.workspace import (
    PeerWorkspaceArtifacts,
    PeerWorkspaceSnapshot,
)
from krim_agent.collaboration.workspaces.service import WorkspaceLocation
from krim_agent.contracts import ServiceError
from krim_agent.execution_environments.contracts import EnvironmentDecision
from krim_agent.subagents.workspace import WorkspaceIsolation

PROJECT = "project"
AGENT = "peer-one"


class FilePort:
    """Test-only file adapter; production passes its approved sandbox port."""

    def __init__(self, root: Path):
        self.root = root
        self.mutations = []
        self.on_read = None
        self.on_write = None
        self.fail_write = None

    def path(self, project_id, path):
        assert project_id == PROJECT
        result = (self.root / path).resolve()
        assert result.is_relative_to(self.root.resolve())
        return result

    async def read(self, project_id, path, *, offset=0, limit=65536):
        target = self.path(project_id, path)
        if not target.is_file():
            raise ServiceError("not_found", 404)
        data = target.read_bytes()
        chunk = data[offset:offset + limit]
        if self.on_read is not None:
            self.on_read()
        return {
            "sha256": hashlib.sha256(data).hexdigest(), "size": len(data),
            "data": base64.b64encode(chunk).decode(), "eof": offset + len(chunk) >= len(data),
        }

    async def entries(self, project_id, path, *, offset=0):
        target = self.path(project_id, path)
        if not target.is_dir():
            raise ServiceError("not_found", 404)
        return {
            "entries": [
                {"name": item.name, "type": "directory" if item.is_dir() else "file"}
                for item in sorted(target.iterdir())
            ][offset:], "next_offset": None,
        }

    async def git_head(self, project_id):
        assert project_id == PROJECT
        return None

    async def make_directory(self, project_id, path):
        self.path(project_id, path).mkdir(parents=True, exist_ok=True)
        return {}

    async def write(self, project_id, path, content, *, expected_sha256=None):
        if path == self.fail_write:
            raise ServiceError("input_revision_conflict")
        target = self.path(project_id, path)
        if expected_sha256 is not None:
            if (not target.is_file()
                    or hashlib.sha256(target.read_bytes()).hexdigest() != expected_sha256):
                raise ServiceError("input_revision_conflict")
        elif target.exists():
            raise ServiceError("input_revision_conflict")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        self.mutations.append(("write", path))
        if self.on_write is not None:
            self.on_write()
        return {}

    async def remove(self, project_id, path, *, expected_sha256):
        target = self.path(project_id, path)
        if (not target.is_file()
                or hashlib.sha256(target.read_bytes()).hexdigest() != expected_sha256):
            raise ServiceError("input_revision_conflict")
        target.unlink()
        self.mutations.append(("remove", path))
        return {}


async def setup(tmp_path, *, access="write"):
    root = tmp_path / "project"
    root.mkdir()
    (root / "a.txt").write_text("before\n", encoding="utf-8")
    (root / "b.txt").write_text("before\n", encoding="utf-8")
    port = FilePort(root)
    assignment, baseline = await WorkspaceIsolation(port).assign(
        "isolated_write", source_project_id=PROJECT, agent_id=AGENT, input_version=1,
    )
    directory = root / assignment.directory
    directory.mkdir(parents=True)
    shutil.copyfile(root / "a.txt", directory / "a.txt")
    shutil.copyfile(root / "b.txt", directory / "b.txt")
    grant = GrantContext(
        grant_id="grant", revision=1, workspace_id="workspace", owner_id="owner",
        principal=PrincipalRef(principal_id="owner", generation=1),
        requester=ParticipantRef(kind="human", id="owner"), project_id=PROJECT,
        output_audience=OutputAudience(conversation_id="group", visibility_revision=1),
    )
    binding = WorkspaceBinding(
        binding_id="workspace-one", project_id=PROJECT, project_workspace_id=PROJECT,
        mode="isolated", access=access, revision=1,
        baseline_fingerprint=baseline.fingerprint, temporary_namespace="tmp-peer-one",
    )
    location = WorkspaceLocation(binding, assignment.directory, assignment, baseline)
    environment = EnvironmentDecision(
        kind="development", target_key="target-development", mode="development",
        selection_source="project", project_id=PROJECT, reason="configured workspace",
    )
    snapshot = PeerWorkspaceSnapshot.from_location(
        location, grant=grant, agent_id=AGENT, environment=environment,
    )
    state = {"snapshot": snapshot, "allowed": True, "checks": 0, "actions": []}

    async def load():
        state["checks"] += 1
        if not state["allowed"]:
            raise ServiceError("permission_denied", 403)
        return state["snapshot"]

    async def authorize(action, current, expected_patch):
        assert current.identity == state["snapshot"].identity
        state["actions"].append((action, expected_patch))

    artifacts = PeerWorkspaceArtifacts(port, load=load, authorize=authorize)
    return port, directory, location, grant, environment, state, artifacts


@pytest.mark.asyncio
async def test_collect_preserves_source_and_explicit_integrate_uses_exact_patch(tmp_path):
    port, directory, _, _, _, state, artifacts = await setup(tmp_path)
    (directory / "a.txt").write_text("after\n", encoding="utf-8")
    patch = await artifacts.collect()
    assert port.mutations == []
    assert (port.root / "a.txt").read_text() == "before\n"
    with pytest.raises(ServiceError, match="artifact_conflict"):
        await artifacts.integrate(patch, expected_patch_fingerprint="0" * 64)
    assert port.mutations == []
    outcome = await artifacts.integrate(patch, expected_patch_fingerprint=patch.fingerprint)
    assert outcome.state == "integrated" and outcome.applied == ("a.txt",)
    assert (port.root / "a.txt").read_text() == "after\n"
    assert (directory / "a.txt").read_text() == "after\n"
    assert state["checks"] > 10


@pytest.mark.asyncio
@pytest.mark.parametrize("drift", ["source", "copy"])
async def test_drift_prevents_integration_without_writes(tmp_path, drift):
    port, directory, _, _, _, _, artifacts = await setup(tmp_path)
    (directory / "a.txt").write_text("after\n", encoding="utf-8")
    patch = await artifacts.collect()
    target = port.root if drift == "source" else directory
    (target / "b.txt").write_text("other\n", encoding="utf-8")
    outcome = await artifacts.integrate(patch, expected_patch_fingerprint=patch.fingerprint)
    assert outcome.state == ("baseline_changed" if drift == "source" else "artifact_changed")
    assert port.mutations == []


@pytest.mark.asyncio
async def test_partial_cas_failure_keeps_patch_and_pending_paths(tmp_path):
    port, directory, _, _, _, _, artifacts = await setup(tmp_path)
    for name in ("a.txt", "b.txt"):
        (directory / name).write_text("after\n", encoding="utf-8")
    patch = await artifacts.collect()
    port.fail_write = "b.txt"
    outcome = await artifacts.integrate(patch, expected_patch_fingerprint=patch.fingerprint)
    assert outcome.state == "failed"
    assert outcome.applied == ("a.txt",) and outcome.pending == ("b.txt",)
    assert (directory / "b.txt").read_text() == "after\n"
    assert patch.changes[1].content == "after\n"


@pytest.mark.asyncio
async def test_revocation_during_read_stops_before_next_effect(tmp_path):
    port, _, _, _, _, state, artifacts = await setup(tmp_path)
    port.on_read = lambda: state.update(allowed=False)
    with pytest.raises(ServiceError, match="permission_denied"):
        await artifacts.collect()
    assert port.mutations == []


@pytest.mark.asyncio
async def test_readonly_binding_cannot_integrate_or_discard(tmp_path):
    port, _, _, _, _, _, artifacts = await setup(tmp_path, access="read")
    patch = await artifacts.collect()
    with pytest.raises(ServiceError, match="permission_denied"):
        await artifacts.integrate(patch, expected_patch_fingerprint=patch.fingerprint)
    with pytest.raises(ServiceError, match="permission_denied"):
        await artifacts.discard(expected_patch_fingerprint=patch.fingerprint)
    assert port.mutations == []


@pytest.mark.asyncio
async def test_discard_only_removes_selected_copy(tmp_path):
    port, directory, _, _, _, _, artifacts = await setup(tmp_path)
    sibling = directory.parent / "peer-other"
    sibling.mkdir()
    (sibling / "keep.txt").write_text("keep\n", encoding="utf-8")
    patch = await artifacts.collect()
    assert await artifacts.discard(expected_patch_fingerprint=patch.fingerprint) == 2
    assert (port.root / "a.txt").exists() and (sibling / "keep.txt").exists()
    assert all(path.startswith(".krim/subagent-workspaces/peer-one/") for _, path in port.mutations)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field", ["directory", "agent", "baseline", "project", "sandbox", "shared"],
)
async def test_snapshot_rejects_mismatched_host_facts(tmp_path, field):
    _, _, location, grant, environment, _, _ = await setup(tmp_path)
    if field == "directory":
        location = WorkspaceLocation(
            location.binding, "src", location.assignment, location.baseline,
        )
    elif field == "agent":
        assignment = location.assignment.model_copy(update={"agent_id": "other"})
        location = WorkspaceLocation(
            location.binding, location.directory, assignment, location.baseline,
        )
    elif field == "baseline":
        baseline = location.baseline.model_copy(update={"manifest": ()})
        location = WorkspaceLocation(
            location.binding, location.directory, location.assignment, baseline,
        )
    elif field == "project":
        grant = grant.model_copy(update={"project_id": "other"})
    elif field == "sandbox":
        environment = environment.model_copy(update={
            "kind": "sandbox", "target_key": "target-http",
        })
    else:
        binding = location.binding.model_copy(update={"mode": "shared"})
        location = WorkspaceLocation(
            binding, location.directory, location.assignment, location.baseline,
        )
    with pytest.raises(ServiceError):
        PeerWorkspaceSnapshot.from_location(
            location, grant=grant, agent_id=AGENT, environment=environment,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("files", [("a.txt",), ("a.txt", "b.txt")])
async def test_revocation_after_confirmed_write_reports_applied_files(tmp_path, files):
    port, directory, _, _, _, state, artifacts = await setup(tmp_path)
    for name in files:
        (directory / name).write_text("after\n", encoding="utf-8")
    patch = await artifacts.collect()
    port.on_write = lambda: state.update(allowed=False)
    outcome = await artifacts.integrate(patch, expected_patch_fingerprint=patch.fingerprint)
    assert outcome.state == "failed" and outcome.code == "permission_denied"
    assert outcome.applied == ("a.txt",)
    assert outcome.pending == (() if len(files) == 1 else ("b.txt",))
    assert port.mutations == [("write", "a.txt")]


@pytest.mark.asyncio
async def test_forged_patch_content_is_rejected_before_writes(tmp_path):
    port, directory, _, _, _, _, artifacts = await setup(tmp_path)
    (directory / "a.txt").write_text("after\n", encoding="utf-8")
    patch = await artifacts.collect()
    forged = patch.model_copy(update={
        "changes": (patch.changes[0].model_copy(update={"content": "forged\n"}),),
    })
    with pytest.raises(ServiceError, match="artifact_conflict"):
        await artifacts.integrate(forged, expected_patch_fingerprint=patch.fingerprint)
    assert port.mutations == []


@pytest.mark.asyncio
async def test_discard_requires_current_reviewed_patch(tmp_path):
    port, directory, _, _, _, _, artifacts = await setup(tmp_path)
    patch = await artifacts.collect()
    (directory / "a.txt").write_text("unreviewed\n", encoding="utf-8")
    with pytest.raises(ServiceError, match="artifact_conflict"):
        await artifacts.discard(expected_patch_fingerprint=patch.fingerprint)
    assert port.mutations == []


@pytest.mark.asyncio
async def test_authorization_receives_the_exact_requested_patch(tmp_path):
    _, _, _, _, _, state, artifacts = await setup(tmp_path)
    patch = await artifacts.collect()
    await artifacts.integrate(patch, expected_patch_fingerprint=patch.fingerprint)
    assert ("integrate", patch.fingerprint) in state["actions"]
    assert all(expected == patch.fingerprint for action, expected in state["actions"]
               if action == "integrate")
