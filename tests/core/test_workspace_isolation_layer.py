"""Architecture boundary and contract tests for the shared workspace_isolation layer."""

from __future__ import annotations

import ast
import hashlib
from pathlib import Path

import pytest

from krim_agent.contracts import ServiceError, encoded, fingerprint
from krim_agent.workspace_isolation import (
    FileChange,
    FileEntry,
    WorkspaceBaseline,
    WorkspacePatch,
    baseline_fingerprint,
    is_valid_managed_path,
    normalize_relative_path,
    patch_fingerprint,
    patch_from_event,
    validate_managed_path,
    workspace_directory,
)

ROOT = Path(__file__).resolve().parents[2]


def test_workspace_isolation_has_no_reverse_imports() -> None:
    """``workspace_isolation`` must stay beneath ``subagents`` and ``collaboration``."""
    layer_dir = ROOT / "src/krim_agent/workspace_isolation"
    for path in sorted(layer_dir.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith(
                        ("krim_agent.subagents", "krim_agent.collaboration")
                    ), f"{path.name} imports {alias.name}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith(
                    ("krim_agent.subagents", "krim_agent.collaboration")
                ), f"{path.name} imports from {node.module}"


def test_collaboration_does_not_import_private_subagent_symbols() -> None:
    """``collaboration`` must not reach into underscore-private helpers of ``subagents``."""
    collab_dir = ROOT / "src/krim_agent/collaboration"
    violations: list[str] = []
    for path in sorted(collab_dir.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                if node.module.startswith("krim_agent.subagents"):
                    for alias in node.names:
                        if alias.name.startswith("_"):
                            violations.append(
                                f"{path.relative_to(ROOT)}:{node.lineno} "
                                f"imports {node.module}.{alias.name}"
                            )
    assert violations == []


def test_path_validation_and_workspace_directory() -> None:
    assert workspace_directory("worker-1") == ".krim/subagent-workspaces/worker-1"
    with pytest.raises(ValueError):
        workspace_directory("../escape")

    assert normalize_relative_path("", allow_root=True) == ""
    assert normalize_relative_path(".", allow_root=True) == ""
    assert normalize_relative_path("src/app.py") == "src/app.py"
    with pytest.raises(ServiceError):
        normalize_relative_path("", allow_root=False)
    for bad in ("/abs/path", "a\\b", "c:drive", "../up", "a/./b", "a\x00b"):
        with pytest.raises(ServiceError):
            normalize_relative_path(bad)
        assert not is_valid_managed_path(bad)
        with pytest.raises(ValueError):
            validate_managed_path(bad)

    for managed in (".git/HEAD", ".krim/state.json", "node_modules/pkg/index.js", ".venv/bin"):
        assert not is_valid_managed_path(managed)
        with pytest.raises(ValueError):
            validate_managed_path(managed)

    assert is_valid_managed_path("src/main.py")
    validate_managed_path("src/main.py")


def test_fingerprints_and_patch_from_event_match_legacy_contract() -> None:
    digest = hashlib.sha256(b"hello").hexdigest()
    entry = FileEntry(path="src/a.py", sha256=digest, size=5)
    expected_baseline_fp = fingerprint(
        {
            "mode": "isolated_write",
            "project_id": "proj-1",
            "input_version": 1,
            "manifest": [entry.model_dump(mode="json")],
            "head": None,
            "truncated": False,
        }
    )
    baseline = WorkspaceBaseline(
        mode="isolated_write",
        project_id="proj-1",
        input_version=1,
        manifest=(entry,),
        head=None,
        truncated=False,
        fingerprint=expected_baseline_fp,
    )
    assert baseline_fingerprint(baseline) == expected_baseline_fp

    change = FileChange(
        path="src/a.py",
        kind="modified",
        base_sha256=digest,
        result_sha256=hashlib.sha256(b"world").hexdigest(),
        size=5,
        content="world",
    )
    expected_patch_fp = fingerprint(
        {
            "baseline": expected_baseline_fp,
            "changes": [change.model_dump(mode="json")],
            "truncated": False,
        }
    )
    patch = WorkspacePatch(
        source_project_id="proj-1",
        workspace_project_id="proj-1",
        directory=".krim/subagent-workspaces/w1",
        input_version=1,
        baseline_fingerprint=expected_baseline_fp,
        changes=(change,),
        truncated=False,
        created_at=1.0,
        fingerprint=expected_patch_fp,
    )
    assert patch_fingerprint(patch) == expected_patch_fp

    # Round-trip both nested SDK event payload and legacy flat summary payload.
    decoded_nested = patch_from_event({"patch": patch.model_dump(mode="json")})
    assert decoded_nested == patch
    decoded_legacy = patch_from_event(
        {
            "source_project_id": "proj-1",
            "directory": ".krim/subagent-workspaces/w1",
            "baseline_fingerprint": expected_baseline_fp,
            "patch_fingerprint": expected_patch_fp,
        }
    )
    assert decoded_legacy.fingerprint == expected_patch_fp
    assert encoded(decoded_legacy.model_dump(mode="json"))


def test_production_modules_do_not_import_legacy_execution_or_budget_gateway() -> None:
    """Production runtime modules must not depend on legacy ``execution/`` or ``budget_gateway``."""
    src_root = ROOT / "src/krim_agent"
    violations: list[str] = []
    for path in sorted(src_root.rglob("*.py")):
        rel = path.relative_to(src_root).as_posix()
        if rel.startswith("execution/"):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if (
                        alias.name == "krim_agent.execution"
                        or alias.name.startswith("krim_agent.execution.")
                        or "budget_gateway" in alias.name
                    ):
                        violations.append(f"{rel}:{node.lineno} imports {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.module:
                if (
                    node.module == "krim_agent.execution"
                    or node.module.startswith("krim_agent.execution.")
                    or "budget_gateway" in node.module
                ):
                    violations.append(f"{rel}:{node.lineno} imports from {node.module}")
    assert violations == []
