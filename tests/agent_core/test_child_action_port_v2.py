"""Two explicit integrations with real files through the child action adapter.

This tests file routing/CAS, not the unassembled control Run or child host ACL.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from test_workspace_cas_v2 import FilePort

from krim_agent.contracts import ServiceError
from krim_agent.subagents.child_action_port import ChildActionPort
from krim_agent.subagents.parent_snapshot import capture_parent_baseline
from krim_agent.subagents.workspace import (
    WorkspaceAssignment,
    capture_baseline,
    collect_patch,
    integrate_patch,
)
from krim_agent.subagents.workspace_view import WorkspaceViewBinding, WorkspaceViewPort

PROJECT = "11111111-1111-4111-8111-111111111111"
PARENT = ".krim/subagent-workspaces/parent"
CHILD = ".krim/subagent-workspaces/child"


def facts(assignment):
    return SimpleNamespace(
        assignment=assignment,
        source_view=SimpleNamespace(id="parent-view", project_id=PROJECT, directory=PARENT),
        target_view=SimpleNamespace(parent_view_id="parent-view", directory=CHILD),
    )


@pytest.mark.asyncio
async def test_child_parent_shared_require_two_explicit_integrations(tmp_path):
    (tmp_path / "sentinel.txt").write_bytes(b"shared base\n")
    parent = tmp_path / PARENT
    parent.mkdir(parents=True)
    (parent / "sentinel.txt").write_bytes(b"parent uncommitted\n")
    child = tmp_path / CHILD
    child.mkdir(parents=True)
    (child / "sentinel.txt").write_bytes(b"child result\n")
    port = FilePort(tmp_path)
    shared_baseline = await capture_baseline(
        port, PROJECT, mode="isolated_write", input_version=1, baseline_source="non_git",
    )
    parent_assignment = WorkspaceAssignment(
        mode="isolated_write", agent_id="parent", source_project_id=PROJECT,
        workspace_project_id=PROJECT, directory=PARENT, input_version=1,
        baseline_source="non_git", baseline_fingerprint=shared_baseline.fingerprint,
    )
    binding = WorkspaceViewBinding(PROJECT, PARENT, "parent-view", False)

    async def reload():
        return binding

    parent_reader = WorkspaceViewPort(port, binding, reload)
    child_baseline = await capture_parent_baseline(
        parent_reader, project_id=PROJECT, input_version=1, source_view_id="parent-view",
    )
    child_assignment = WorkspaceAssignment(
        mode="isolated_write", agent_id="child", source_project_id=PROJECT,
        workspace_project_id=PROJECT, directory=CHILD, input_version=1,
        baseline_source="parent_snapshot", source_view_id="parent-view",
        baseline_fingerprint=child_baseline.fingerprint,
    )
    child_port = ChildActionPort(port, facts(child_assignment))
    patch = await collect_patch(child_port, child_assignment, child_baseline)
    assert patch.changes[0].base_sha256 == child_baseline.manifest[0].sha256
    first = await integrate_patch(child_port, patch, child_baseline)
    assert first.state == "integrated"
    assert (parent / "sentinel.txt").read_bytes() == b"child result\n"
    assert (tmp_path / "sentinel.txt").read_bytes() == b"shared base\n"
    parent_patch = await collect_patch(port, parent_assignment, shared_baseline)
    second = await integrate_patch(port, parent_patch, shared_baseline)
    assert second.state == "integrated"
    assert (tmp_path / "sentinel.txt").read_bytes() == b"child result\n"
    assert port.writes == [PARENT + "/sentinel.txt", "sentinel.txt"]


@pytest.mark.asyncio
async def test_child_action_rejects_other_view_or_shared_absolute_paths(tmp_path):
    assignment = SimpleNamespace(
        mode="isolated_write", directory=CHILD, source_view_id="parent-view",
    )
    port = ChildActionPort(FilePort(tmp_path), facts(assignment))
    for path in ("/shared.txt", "../shared.txt", ".krim/subagent-workspaces/other/value"):
        with pytest.raises(ServiceError):
            await port.write(PROJECT, path, "bad")
    with pytest.raises(ServiceError):
        await port.read("other-project", "value")
    assert not (tmp_path / "shared.txt").exists()
