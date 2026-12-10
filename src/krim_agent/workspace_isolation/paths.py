"""Shared path validation and controlled workspace namespace primitives."""

from __future__ import annotations

import re

from krim_agent.contracts import ServiceError

# 项目根下保留给宿主簿记的命名空间；基线与补丁清单一律跳过，避免把任务
# 输入或他人工作区当作用户文件。敏感目录沿用沙箱面已有的过滤语义。
MANAGEMENT_ROOT = ".krim"
SKIP_DIRECTORIES = frozenset({
    ".git", ".krim", "node_modules", ".venv", "__pycache__", ".pytest_cache",
})
SKIP_FILE_SUFFIXES = (".pyc", ".pyo")
AGENT_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


def is_skipped_baseline_entry(name: str) -> bool:
    """Return True if a directory/file entry is excluded from workspace baselines."""
    return name in SKIP_DIRECTORIES or name.endswith(SKIP_FILE_SUFFIXES)


def workspace_directory(agent_id: str) -> str:
    """The controlled namespace inside the sandbox project; never a host path."""
    if AGENT_ID_PATTERN.fullmatch(agent_id) is None:
        raise ValueError("invalid agent identity for a workspace directory")
    return f"{MANAGEMENT_ROOT}/subagent-workspaces/{agent_id}"


def normalize_relative_path(path: str, *, allow_root: bool = True) -> str:
    """Validate and normalize a canonical project-relative POSIX path."""
    if allow_root and path in {"", "."}:
        return ""
    if (
        not isinstance(path, str)
        or not path
        or path.startswith("/")
        or "\\" in path
        or ":" in path
        or any(ord(character) < 32 for character in path)
        or any(part in {"", ".", ".."} for part in path.split("/"))
    ):
        raise ServiceError("invalid_input", 422)
    return path


def is_valid_managed_path(path: str) -> bool:
    """Return True iff ``path`` is a canonical project-relative path outside managed namespaces."""
    if (
        not isinstance(path, str)
        or not path
        or path.startswith("/")
        or "\\" in path
        or ":" in path
        or any(ord(char) < 32 for char in path)
        or any(part in {"", ".", ".."} for part in path.split("/"))
    ):
        return False
    return not any(is_skipped_baseline_entry(part) for part in path.split("/"))


def validate_managed_path(path: str) -> None:
    """Raise ``ValueError`` if ``path`` escapes the project or touches managed namespaces."""
    if (
        not isinstance(path, str)
        or not path
        or path.startswith("/")
        or "\\" in path
        or ":" in path
        or any(ord(char) < 32 for char in path)
        or any(part in {"", ".", ".."} for part in path.split("/"))
    ):
        raise ValueError("action paths must be canonical project-relative paths")
    if any(is_skipped_baseline_entry(part) for part in path.split("/")):
        raise ValueError("action paths must stay outside managed namespaces")
