"""Real C0 source-view values consumed by the G1 file adapters."""
from __future__ import annotations

import pytest
from test_workspace_cas_v2 import FilePort

from krim_agent.collaboration.execution.source_views import ChildWorkspaceFacts, ExecutionSourceView
from krim_agent.contracts import ServiceError
from krim_agent.subagents.parent_snapshot import capture_parent_baseline, parent_snapshot_identity
from krim_agent.subagents.providers.process import workspace_prepare_options
from krim_agent.subagents.workspace import WorkspaceAssignment
from krim_agent.subagents.workspace_view import WorkspaceViewBinding, WorkspaceViewPort

PROJECT = "11111111-1111-4111-8111-111111111111"
PARENT = ".krim/subagent-workspaces/parent"
CHILD = ".krim/subagent-workspaces/child"


async def real_facts(tmp_path, mode):
    (tmp_path / PARENT).mkdir(parents=True)
    (tmp_path / PARENT / "sentinel.txt").write_bytes(b"parent")
    source = ExecutionSourceView(
        id="parent-view", revision=1, principal_id="owner", principal_generation=1,
        owner_id="owner", workspace_id="workspace", project_id=PROJECT,
        environment_kind="development", environment_revision="e" * 64,
        environment_generation=1, segment_id="segment", preparation_id="prep",
        directory=PARENT, access="write", baseline_source="non_git",
    )
    target = ExecutionSourceView.model_validate({
        **source.model_dump(mode="python"), "id": "child-view", "parent_view_id": source.id,
        "parent_write_revision": 4, "directory": PARENT if mode == "shared_read_only" else CHILD,
        "access": "read" if mode == "shared_read_only" else "write",
        "baseline_source": "parent_snapshot", "tree_id": "tree", "agent_id": "child",
        "activation_id": "activation",
    })
    binding = WorkspaceViewBinding(PROJECT, PARENT, source.identity, False)

    async def reload():
        return binding

    baseline = await capture_parent_baseline(
        WorkspaceViewPort(FilePort(tmp_path), binding, reload), project_id=PROJECT,
        input_version=1, source_view_id=source.id, mode=mode,
    )
    assignment = WorkspaceAssignment(
        mode=mode, agent_id="child", source_project_id=PROJECT, workspace_project_id=PROJECT,
        directory=CHILD if mode == "isolated_write" else None,
        baseline_fingerprint=baseline.fingerprint, input_version=1,
        baseline_source="parent_snapshot", source_view_id=source.id,
    )
    return ChildWorkspaceFacts(source_view=source, target_view=target,
                               assignment=assignment, baseline=baseline)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["shared_read_only", "isolated_write"])
async def test_parent_capture_builds_c0_validated_facts(tmp_path, mode):
    facts = await real_facts(tmp_path, mode)
    assert facts.baseline.manifest[0].path == "sentinel.txt"
    assert facts.baseline.baseline_source == "parent_snapshot"
    assert facts.assignment.mode == mode
    assert facts.target_view.parent_write_revision == 4
    if mode == "isolated_write":
        options = workspace_prepare_options(facts.assignment, facts.baseline, child_workspace=facts)
        assert options["source_directory"] == PARENT
        assert options["child_workspace_identity"] == parent_snapshot_identity(facts)
        with pytest.raises(ServiceError, match="workspace_contract_required"):
            workspace_prepare_options(facts.assignment, facts.baseline)


@pytest.mark.asyncio
async def test_copy_identity_stable_but_tool_identity_changes_across_activation(tmp_path):
    facts = await real_facts(tmp_path, "isolated_write")
    changed = ChildWorkspaceFacts.model_validate({
        **facts.model_dump(mode="python"),
        "target_view": {**facts.target_view.model_dump(mode="python"),
                        "activation_id": "next-activation"},
    })
    assert changed.identity != facts.identity
    assert parent_snapshot_identity(changed) == parent_snapshot_identity(facts)
