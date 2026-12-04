"""Peer artifact deletion uses the native project mutation lock and hash fence."""
from __future__ import annotations

import hashlib
import json
import os

import pytest

from krim_agent.development import file_worker
from krim_agent.development.file_tools import RemoveInput, mutation_chunks


def request(path: str, data: bytes) -> dict:
    return json.loads("".join(mutation_chunks(RemoveInput(
        path=path, expected_sha256=hashlib.sha256(data).hexdigest(),
    ))))


def test_remove_uses_exact_native_payload(tmp_path):
    target = tmp_path / "value.bin"
    data = b"\x00\xffvalue"
    target.write_bytes(data)
    payload = request("value.bin", data)
    assert payload["operation"] == "remove"
    result = file_worker.mutate(str(tmp_path), payload)
    assert result == {
        "path": "value.bin", "size": len(data), "removed": True,
        "sha256": hashlib.sha256(data).hexdigest(),
    }
    assert not target.exists()


def test_remove_changed_or_missing_file_preserves_content(tmp_path):
    target = tmp_path / "value.txt"
    target.write_bytes(b"new")
    with pytest.raises(file_worker.FileRejected, match="source_changed"):
        file_worker.mutate(str(tmp_path), request("value.txt", b"old"))
    assert target.read_bytes() == b"new"
    with pytest.raises(file_worker.FileRejected, match="source_changed"):
        file_worker.mutate(str(tmp_path), request("missing.txt", b"old"))


def test_remove_rejects_hard_links_and_symlinks(tmp_path):
    target = tmp_path / "value.txt"
    target.write_bytes(b"old")
    os.link(target, tmp_path / "hard.txt")
    with pytest.raises(file_worker.FileRejected, match="artifact_invalid"):
        file_worker.mutate(str(tmp_path), request("hard.txt", b"old"))
    (tmp_path / "link.txt").symlink_to(target)
    with pytest.raises(OSError):
        file_worker.mutate(str(tmp_path), request("link.txt", b"old"))
    assert target.read_bytes() == b"old"


def test_remove_rechecks_directory_entry_identity_after_hash(tmp_path, monkeypatch):
    target = tmp_path / "value.txt"
    target.write_bytes(b"old")
    real_stat = file_worker.os.stat
    replaced = False

    def stat(path, *args, **kwargs):
        nonlocal replaced
        if path == "value.txt" and kwargs.get("follow_symlinks") is False and not replaced:
            replaced = True
            replacement = tmp_path / "new.txt"
            replacement.write_bytes(b"new")
            os.replace(replacement, target)
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(file_worker.os, "stat", stat)
    with pytest.raises(file_worker.FileRejected, match="source_changed"):
        file_worker.mutate(str(tmp_path), request("value.txt", b"old"))
    assert replaced and target.read_bytes() == b"new"
