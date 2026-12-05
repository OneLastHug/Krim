"""Real temporary Git repositories for the versioned fixed bootstrap."""
from __future__ import annotations

import hashlib
import io
import json
import os
import runpy
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

# The script is self-contained; loading it directly also permits this real-Git
# test on Windows without importing the Linux-only runtime/storage package.
_script = runpy.run_path(str(
    Path(__file__).parents[2] / "src/krim_agent/subagents/workspace_bootstrap.py"
))
PREPARE_WORKSPACE_V2_COMMAND = _script["PREPARE_WORKSPACE_V2_COMMAND"]
PREPARE_WORKSPACE_V2_SCRIPT = _script["PREPARE_WORKSPACE_V2_SCRIPT"]
GIT_SNAPSHOT_SCRIPT = runpy.run_path(str(
    Path(__file__).parents[2] / "src/krim_agent/subagents/workspace_snapshot.py"
))["GIT_SNAPSHOT_SCRIPT"]

TARGET = ".krim/subagent-workspaces/test-agent"


def git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=True,
        env={**os.environ, "GIT_CONFIG_NOSYSTEM": "1"},
    )
    return result.stdout.strip()


def repository(root: Path, count: int = 2) -> str:
    git(root, "init", "-q")
    for index in range(count):
        (root / f"file-{index:04}.txt").write_text(f"committed {index}\n", encoding="utf-8")
    (root / ".gitignore").write_text("ignored.txt\n.krim/\n", encoding="utf-8")
    git(root, "add", ".")
    git(root, "-c", "user.name=Workspace Test", "-c", "user.email=test@example.invalid",
        "commit", "-qm", "baseline")
    return git(root, "rev-parse", "HEAD")


def frozen_fingerprint(root: Path, head: str | None, source: str) -> str:
    entries = []
    if source == "git_head":
        raw_archive = subprocess.run(["git", "-C", str(root), "archive", str(head)],
                                     check=True, capture_output=True).stdout
        with tarfile.open(fileobj=io.BytesIO(raw_archive)) as archive:
            for member in archive:
                path = member.name
                if not member.isfile() or any(
                    part in {".git", ".krim", "node_modules", ".venv"}
                    for part in path.split("/")
                ):
                    continue
                stream = archive.extractfile(member)
                assert stream is not None
                raw = stream.read()
                entries.append({"path": path, "size": len(raw),
                                "sha256": hashlib.sha256(raw).hexdigest()})
    else:
        for path in root.rglob("*"):
            relative = path.relative_to(root)
            if (any(part in {".git", ".krim", "node_modules", ".venv"}
                    for part in relative.parts) or not path.is_file()):
                continue
            if source == "working_tree" and subprocess.run(
                ["git", "-C", str(root), "check-ignore", "-q", relative.as_posix()],
                capture_output=True,
            ).returncode == 0:
                continue
            raw = path.read_bytes()
            entries.append({"path": relative.as_posix(), "size": len(raw),
                            "sha256": hashlib.sha256(raw).hexdigest()})
    payload = {"mode": "isolated_write", "project_id": "test-project", "input_version": 1,
               "manifest": sorted(entries, key=lambda item: item["path"]), "head": head,
               "truncated": False, "format": "workspace-baseline/2",
               "baseline_source": source, "source_view_id": None}
    return hashlib.sha256(json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode()).hexdigest()


def prepare(root: Path, head: str | None, source: str, **extra: object):
    options = {
        "baseline_source": source, "expected_head": head,
        "project_id": "test-project", "input_version": 1,
        "baseline_fingerprint": extra.get("baseline_fingerprint")
        or frozen_fingerprint(root, head, source), "max_files": 400,
        "max_file_bytes": 1048576, **extra,
    }
    return subprocess.run(
        [sys.executable, "-I", "-c", PREPARE_WORKSPACE_V2_COMMAND, TARGET, json.dumps(options)],
        cwd=root, capture_output=True, text=True,
        env={**os.environ, "GIT_CEILING_DIRECTORIES": str(root.parent)},
    )


def test_git_head_over_400_files_does_not_copy_uncommitted_content(tmp_path: Path):
    head = repository(tmp_path, 451)
    (tmp_path / "file-0000.txt").write_text("user dirty\n", encoding="utf-8")
    (tmp_path / "untracked.txt").write_text("user temporary\n", encoding="utf-8")
    (tmp_path / "ignored.txt").write_text("private ignored\n", encoding="utf-8")
    result = prepare(tmp_path, head, "git_head")
    assert result.returncode == 0, result.stderr
    receipt = json.loads(result.stdout)
    assert receipt["copied"] == 0
    assert receipt["baseline_source"] == "git_head"
    copy = tmp_path / TARGET
    assert (copy / "file-0000.txt").read_text() == "committed 0\n"
    assert len(list(copy.glob("file-*.txt"))) == 451
    assert not (copy / "untracked.txt").exists()
    assert not (copy / "ignored.txt").exists()
    assert git(copy, "rev-parse", "HEAD") == head
    repeated = prepare(tmp_path, head, "git_head")
    assert repeated.returncode == 0, repeated.stderr
    assert json.loads(repeated.stdout)["reused"] is True
    changed_identity = prepare(tmp_path, head, "git_head", baseline_fingerprint="b" * 64)
    assert changed_identity.returncode != 0
    assert (copy / "file-0000.txt").read_text() == "committed 0\n"


def test_working_tree_only_overlays_controlled_dirty_paths(tmp_path: Path):
    head = repository(tmp_path)
    (tmp_path / "file-0000.txt").write_text("dirty\n", encoding="utf-8")
    (tmp_path / "file-0001.txt").unlink()
    (tmp_path / "new.txt").write_text("new\n", encoding="utf-8")
    (tmp_path / "ignored.txt").write_text("ignored\n", encoding="utf-8")
    result = prepare(tmp_path, head, "working_tree")
    assert result.returncode == 0, result.stderr
    copy = tmp_path / TARGET
    assert (copy / "file-0000.txt").read_text() == "dirty\n"
    assert not (copy / "file-0001.txt").exists()
    assert (copy / "new.txt").read_text() == "new\n"
    assert not (copy / "ignored.txt").exists()
    assert json.loads(result.stdout)["copied"] == 3


def test_git_worktree_failure_never_falls_back_to_dirty_copy(tmp_path: Path):
    repository(tmp_path)
    result = prepare(tmp_path, "0" * 40, "git_head", baseline_fingerprint="a" * 64)
    assert result.returncode != 0
    assert not (tmp_path / TARGET).exists()
    assert not (tmp_path / (TARGET + ".prepared.json")).exists()


def test_non_git_copy_remains_bounded_and_git_source_cannot_downgrade(tmp_path: Path):
    (tmp_path / "a.txt").write_text("a\n", encoding="utf-8")
    result = prepare(tmp_path, None, "non_git", max_files=1)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / TARGET / "a.txt").read_text() == "a\n"
    other = tmp_path / "repo"
    other.mkdir()
    repository(other)
    result = prepare(other, None, "non_git")
    assert result.returncode != 0
    assert not (other / TARGET).exists()


def test_working_tree_rejects_oversized_dirty_file(tmp_path: Path):
    head = repository(tmp_path)
    (tmp_path / "file-0000.txt").write_text("too large", encoding="utf-8")
    result = prepare(tmp_path, head, "working_tree", max_file_bytes=2)
    assert result.returncode != 0
    assert not (tmp_path / TARGET).exists()


def test_readonly_git_snapshot_reads_head_and_explicit_dirty_view(tmp_path: Path):
    head = repository(tmp_path, 451)
    (tmp_path / "file-0000.txt").write_text("user dirty\n", encoding="utf-8")
    (tmp_path / "untracked.txt").write_text("new\n", encoding="utf-8")
    (tmp_path / "ignored.txt").write_text("ignored\n", encoding="utf-8")
    for source in ("git_head", "working_tree"):
        result = subprocess.run(
            [sys.executable, "-I", "-c", GIT_SNAPSHOT_SCRIPT, json.dumps({
                "baseline_source": source, "expected_head": head,
            })], cwd=tmp_path, capture_output=True, text=True,
        )
        assert result.returncode == 0, result.stderr
        snapshot = json.loads(result.stdout)
        assert snapshot["head"] == head
        entries = {entry["path"]: entry for entry in snapshot["manifest"]}
        raw = (subprocess.run(
            ["git", "-C", str(tmp_path), "show", f"{head}:file-0000.txt"],
            check=True, capture_output=True,
        ).stdout if source == "git_head" else (tmp_path / "file-0000.txt").read_bytes())
        assert entries["file-0000.txt"]["sha256"] == hashlib.sha256(raw).hexdigest()
        assert ("untracked.txt" in entries) is (source == "working_tree")
        assert "ignored.txt" not in entries
        assert len(entries) == (452 if source == "git_head" else 453)
    assert not (tmp_path / ".krim").exists()


def test_git_snapshot_and_bootstrap_work_from_linked_worktree(tmp_path: Path):
    head = repository(tmp_path)
    linked = tmp_path / "linked"
    git(tmp_path, "worktree", "add", "--detach", str(linked), head)
    assert (linked / ".git").is_file()
    result = prepare(linked, head, "git_head")
    assert result.returncode == 0, result.stderr
    assert (linked / TARGET / "file-0000.txt").read_text() == "committed 0\n"
    assert json.loads(result.stdout)["head"] == head


def test_wrong_frozen_manifest_keeps_partial_copy_unready(tmp_path: Path):
    head = repository(tmp_path)
    result = prepare(tmp_path, head, "git_head", baseline_fingerprint="c" * 64)
    assert result.returncode != 0
    assert (tmp_path / TARGET).is_dir()
    assert not (tmp_path / (TARGET + ".prepared.json")).exists()
    retry = prepare(tmp_path, head, "git_head", baseline_fingerprint="c" * 64)
    assert retry.returncode != 0


def test_script_transport_fits_existing_sandbox_command_budget():
    assert len(PREPARE_WORKSPACE_V2_SCRIPT.encode()) > 8192
    assert len(PREPARE_WORKSPACE_V2_COMMAND.encode()) + 1024 < 8192


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX worker symlink boundary")
def test_working_tree_symlink_does_not_escape_source(tmp_path: Path):
    head = repository(tmp_path)
    outside = tmp_path.parent / (tmp_path.name + "-outside")
    outside.write_text("untouched", encoding="utf-8")
    (tmp_path / "escape").symlink_to(outside)
    result = prepare(tmp_path, head, "working_tree")
    assert result.returncode != 0
    assert outside.read_text() == "untouched"
    assert not (tmp_path / TARGET).exists()
