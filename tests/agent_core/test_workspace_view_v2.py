"""A child file view never falls back to a shared project path."""
from __future__ import annotations

import base64
from dataclasses import replace

import pytest
from test_workspace_cas_v2 import FilePort

from krim_agent.contracts import ServiceError
from krim_agent.subagents.workspace_view import WorkspaceViewBinding, WorkspaceViewPort

PROJECT = "11111111-1111-4111-8111-111111111111"
PARENT = ".krim/subagent-workspaces/parent"


@pytest.mark.asyncio
async def test_readonly_child_reads_parent_sentinel_not_shared_root(tmp_path):
    (tmp_path / "sentinel.txt").write_text("shared", encoding="utf-8")
    (tmp_path / PARENT).mkdir(parents=True)
    (tmp_path / PARENT / "sentinel.txt").write_text("parent", encoding="utf-8")
    binding = WorkspaceViewBinding(PROJECT, PARENT, "ready-view-1", False)

    async def reload():
        return binding

    port = WorkspaceViewPort(FilePort(tmp_path), binding, reload)
    value = await port.read(PROJECT, "sentinel.txt")
    assert base64.b64decode(value["data"]) == b"parent"
    for write in (
        lambda: port.write(PROJECT, "sentinel.txt", "bad"),
        lambda: port.remove(PROJECT, "sentinel.txt", expected_sha256=value["sha256"]),
        lambda: port.make_directory(PROJECT, "new"),
    ):
        with pytest.raises(ServiceError, match="permission_denied"):
            await write()
    assert (tmp_path / "sentinel.txt").read_text() == "shared"
    assert (tmp_path / PARENT / "sentinel.txt").read_text() == "parent"


@pytest.mark.asyncio
async def test_view_rechecks_identity_after_io_and_rejects_path_escape(tmp_path):
    (tmp_path / PARENT).mkdir(parents=True)
    (tmp_path / PARENT / "a.txt").write_bytes(b"a")
    binding = WorkspaceViewBinding(PROJECT, PARENT, "ready-view-1", False)
    reads = 0

    async def reload():
        nonlocal reads
        reads += 1
        return binding if reads == 1 else replace(binding, identity="revoked-view")

    port = WorkspaceViewPort(FilePort(tmp_path), binding, reload)
    with pytest.raises(ServiceError, match="target_binding_changed"):
        await port.read(PROJECT, "a.txt")
    for path in ("../a.txt", "/a.txt", "a/../../x", "a\\x", "a:x"):
        with pytest.raises(ServiceError):
            await port.read(PROJECT, path)
    with pytest.raises(ServiceError, match="permission_denied"):
        await port.read("different-project", "a.txt")


@pytest.mark.asyncio
async def test_child_write_view_only_mutates_own_copy(tmp_path):
    (tmp_path / PARENT).mkdir(parents=True)
    (tmp_path / PARENT / "sentinel.txt").write_bytes(b"parent")
    child = PARENT + "/.krim/subagent-workspaces/child"
    (tmp_path / child).mkdir(parents=True)
    binding = WorkspaceViewBinding(PROJECT, child, "child-ready-view-1", True)

    async def reload():
        return binding

    underlying = FilePort(tmp_path)
    port = WorkspaceViewPort(underlying, binding, reload)
    await port.write(PROJECT, "sentinel.txt", "child")
    assert (tmp_path / child / "sentinel.txt").read_bytes() == b"child"
    assert (tmp_path / PARENT / "sentinel.txt").read_bytes() == b"parent"
    assert underlying.writes == [child + "/sentinel.txt"]


@pytest.mark.asyncio
async def test_parent_git_head_never_returns_shared_root_head(tmp_path):
    binding = WorkspaceViewBinding(PROJECT, PARENT, "ready-view-1", False)

    async def reload():
        return binding

    port = WorkspaceViewPort(FilePort(tmp_path), binding, reload)
    assert await port.git_head(PROJECT) is None
    with pytest.raises(ServiceError, match="workspace_contract_required"):
        await port.git_snapshot(PROJECT, baseline_source="git_head")
