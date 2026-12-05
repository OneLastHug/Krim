"""Fixed parent->child snapshot over real Linux test-owned directories."""
from __future__ import annotations

import hashlib
import json
import runpy
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = runpy.run_path(str(
    Path(__file__).parents[2] / "src/krim_agent/subagents/parent_snapshot.py"
))["PARENT_SNAPSHOT_COMMAND"]
PARENT = ".krim/subagent-workspaces/parent"
CHILD = ".krim/subagent-workspaces/child"
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="Linux directory-fd worker")


def options(files: dict[str, bytes]):
    manifest = [{"path": path, "sha256": hashlib.sha256(raw).hexdigest(), "size": len(raw)}
                for path, raw in sorted(files.items())]
    payload = {"mode": "isolated_write", "project_id": "project", "input_version": 1,
               "manifest": manifest, "head": None, "truncated": False,
               "format": "workspace-baseline/2", "baseline_source": "parent_snapshot",
               "source_view_id": "parent-view"}
    return {"baseline_source": "parent_snapshot", "source_view_id": "parent-view",
            "source_directory": PARENT, "expected_head": None, "project_id": "project",
            "input_version": 1, "child_workspace_identity": "c" * 64,
            "baseline_fingerprint": hashlib.sha256(json.dumps(
                payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            ).encode()).hexdigest()}


def prepare(root, frozen):
    return subprocess.run([sys.executable, "-I", "-c", SCRIPT, CHILD, json.dumps(frozen)],
                          cwd=root, capture_output=True, text=True)


def test_parent_snapshot_inherits_uncommitted_sentinel_not_shared(tmp_path):
    files = {"sentinel.txt": b"parent current", "src/deep.txt": b"parent code"}
    (tmp_path / "sentinel.txt").write_bytes(b"shared different")
    parent = tmp_path / PARENT
    parent.mkdir(parents=True)
    for path, raw in files.items():
        destination = parent / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(raw)
    result = prepare(tmp_path, options(files))
    assert result.returncode == 0, result.stderr
    assert (tmp_path / CHILD / "sentinel.txt").read_bytes() == b"parent current"
    assert (tmp_path / CHILD / "src/deep.txt").read_bytes() == b"parent code"
    assert (tmp_path / "sentinel.txt").read_bytes() == b"shared different"
    assert json.loads(result.stdout)["baseline_source"] == "parent_snapshot"
    repeat = prepare(tmp_path, options(files))
    assert repeat.returncode == 0, repeat.stderr
    assert json.loads(repeat.stdout)["reused"] is True


def test_stale_parent_snapshot_never_creates_child_ready_marker(tmp_path):
    (tmp_path / PARENT).mkdir(parents=True)
    (tmp_path / PARENT / "sentinel.txt").write_bytes(b"parent changed")
    result = prepare(tmp_path, options({"sentinel.txt": b"frozen parent"}))
    assert result.returncode != 0
    assert not (tmp_path / CHILD).exists()
    assert not (tmp_path / (CHILD + ".prepared.json")).exists()


def test_symlink_in_parent_is_rejected_without_following(tmp_path):
    (tmp_path / PARENT).mkdir(parents=True)
    private = tmp_path / "private"
    private.mkdir()
    (private / "sentinel.txt").write_bytes(b"untouched")
    (tmp_path / PARENT / "escape").symlink_to(private, target_is_directory=True)
    result = prepare(tmp_path, options({}))
    assert result.returncode != 0
    assert not (tmp_path / (CHILD + ".prepared.json")).exists()
    assert (private / "sentinel.txt").read_bytes() == b"untouched"


def test_snapshot_script_fits_native_command_budget():
    assert len(SCRIPT.encode()) + 1500 < 8192
