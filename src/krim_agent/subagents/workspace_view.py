"""Host-bound relative file view for a child rooted in a ready parent copy.

This adapter grants nothing: ``reload`` must resolve/recheck the persisted
parent/child descriptor, live actor, grant and generation on every call. The
underlying port retains its filesystem anti-symlink, approval and lease checks.
There is deliberately no fallback to an unprefixed shared project root.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from krim_agent.contracts import ServiceError
from krim_agent.subagents.workspace import WorkspacePort


@dataclass(frozen=True)
class WorkspaceViewBinding:
    """Already authorized host facts, not a model request or permission token."""

    project_id: str
    directory: str
    identity: str
    writable: bool

    def __post_init__(self) -> None:
        _relative(self.directory, allow_root=False)
        parts = self.directory.split("/")
        if (len(parts) < 3 or parts[:2] != [".krim", "subagent-workspaces"]
                or not self.identity or not self.project_id):
            raise ValueError("parent view must identify a controlled workspace")


def _relative(path: str, *, allow_root: bool = True) -> str:
    if allow_root and path in {"", "."}:
        return ""
    if (not isinstance(path, str) or not path or path.startswith("/") or "\\" in path
            or ":" in path or any(ord(character) < 32 for character in path)
            or any(part in {"", ".", ".."} for part in path.split("/"))):
        raise ServiceError("invalid_input", 422)
    return path


class WorkspaceViewPort:
    """Expose only the exact frozen parent directory through an authorized port.

    ``writable=False`` blocks every mutating method even when the underlying
    owner's port could write. Write-capable child ports still rely on the
    caller's fixed control action and native per-file CAS for integrations.
    """

    def __init__(
        self, port: WorkspacePort, binding: WorkspaceViewBinding,
        reload: Callable[[], Awaitable[WorkspaceViewBinding]],
    ) -> None:
        self._port, self._binding, self._reload = port, binding, reload
        self.after_effect_error: BaseException | None = None

    async def _check(self) -> None:
        if await self._reload() != self._binding:
            raise ServiceError("target_binding_changed")

    def _path(self, project_id: str, path: str) -> str:
        if project_id != self._binding.project_id:
            raise ServiceError("permission_denied", 403)
        relative = _relative(path)
        return self._binding.directory + ("/" + relative if relative else "")

    def _write(self) -> None:
        if not self._binding.writable:
            raise ServiceError("permission_denied", 403)

    async def _after_effect(self) -> None:
        try:
            await self._check()
        except ServiceError as error:
            # The confirmed native effect is still confirmed if authority
            # disappears immediately afterwards. Block the next I/O while the
            # fixed action runner records the result/requires inspection.
            self.after_effect_error = error

    async def _before(self) -> None:
        if self.after_effect_error is not None:
            raise self.after_effect_error
        await self._check()

    async def read(
        self, project_id: str, path: str, *, offset: int = 0, limit: int = 65536,
    ) -> dict[str, Any]:
        target = self._path(project_id, path)
        await self._before()
        result = await self._port.read(project_id, target, offset=offset, limit=limit)
        await self._check()
        return result

    async def entries(
        self, project_id: str, path: str, *, offset: int = 0,
    ) -> dict[str, Any]:
        target = self._path(project_id, path)
        await self._before()
        result = await self._port.entries(project_id, target, offset=offset)
        await self._check()
        return result

    async def make_directory(self, project_id: str, path: str) -> dict[str, Any]:
        self._write()
        target = self._path(project_id, path)
        await self._before()
        result = await self._port.make_directory(project_id, target)
        await self._after_effect()
        return result

    async def write(
        self, project_id: str, path: str, content: str, *, expected_sha256: str | None = None,
    ) -> dict[str, Any]:
        self._write()
        target = self._path(project_id, path)
        await self._before()
        result = await self._port.write(
            project_id, target, content, expected_sha256=expected_sha256,
        )
        await self._after_effect()
        return result

    async def remove(
        self, project_id: str, path: str, *, expected_sha256: str,
    ) -> dict[str, Any]:
        self._write()
        target = self._path(project_id, path)
        await self._before()
        result = await self._port.remove(project_id, target, expected_sha256=expected_sha256)
        await self._after_effect()
        return result

    async def git_head(self, project_id: str) -> str | None:
        self._path(project_id, ".")
        await self._before()
        reader = getattr(self._port, "git_head_in_view", None)
        if reader is None:
            # Returning the shared root's HEAD would misidentify the parent.
            return None
        result = await reader(project_id, self._binding.directory)
        await self._check()
        return result if isinstance(result, str) else None

    async def git_snapshot(self, project_id: str, *, baseline_source: str) -> dict[str, Any]:
        self._path(project_id, ".")
        await self._before()
        reader = getattr(self._port, "git_snapshot_in_view", None)
        if reader is None:
            raise ServiceError("workspace_contract_required")
        result = await reader(
            project_id, self._binding.directory, baseline_source=baseline_source,
        )
        await self._check()
        if not isinstance(result, dict):
            raise ServiceError("facts_corrupt")
        return result
