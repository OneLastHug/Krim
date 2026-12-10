"""Two-view adapter for the existing fixed workspace action runner.

Patch paths remain relative to the child's frozen source. Native operations
are mapped to exactly the parent source or the child's own copy; shared root
paths are never a fallback. Native CAS, receipts and project leases remain in
the supplied DevelopmentActionPort, then PeerWorkspaceActionRunner gates it.
"""
from __future__ import annotations

from typing import Any, Literal

from krim_agent.collaboration.execution.source_views import ChildWorkspaceFacts
from krim_agent.contracts import ServiceError
from krim_agent.subagents.workspace import WorkspacePort
from krim_agent.subagents.workspace_view import _relative


class ChildActionPort:
    def __init__(
        self, port: WorkspacePort, facts: ChildWorkspaceFacts,
        *, kind: Literal["integrate", "discard"] = "integrate",
    ) -> None:
        self.port, self.facts, self.kind = port, facts, kind
        if kind not in {"integrate", "discard"}:
            raise ServiceError("invalid_input", 422)
        if facts.assignment.mode != "isolated_write" or facts.assignment is None:
            raise ServiceError("workspace_contract_required")
        if (facts.assignment.directory != facts.target_view.directory
                or facts.assignment.source_view_id != facts.source_view.id
                or facts.target_view.parent_view_id != facts.source_view.id):
            raise ServiceError("input_revision_conflict")

    def _read_path(self, project_id: str, path: str) -> str:
        self._project(project_id)
        relative = _relative(path)
        target = self.facts.target_view.directory
        if relative == target or relative.startswith(target + "/"):
            return relative
        # Managed paths can only name this exact child copy. A patch path
        # cannot reach another view by embedding .krim into a source path.
        if any(part in {".krim", ".git"} for part in relative.split("/")):
            raise ServiceError("permission_denied", 403)
        return self.facts.source_view.directory + ("/" + relative if relative else "")

    def _source_path(self, project_id: str, path: str) -> str:
        self._project(project_id)
        relative = _relative(path, allow_root=False)
        if any(part in {".krim", ".git"} for part in relative.split("/")):
            raise ServiceError("permission_denied", 403)
        return self.facts.source_view.directory + "/" + relative

    def _project(self, project_id: str) -> None:
        if project_id != self.facts.source_view.project_id:
            raise ServiceError("permission_denied", 403)

    async def read(
        self, project_id: str, path: str, *, offset: int = 0, limit: int = 65536,
    ) -> dict[str, Any]:
        return await self.port.read(
            project_id, self._read_path(project_id, path), offset=offset, limit=limit,
        )

    async def entries(self, project_id: str, path: str, *, offset: int = 0) -> dict[str, Any]:
        return await self.port.entries(project_id, self._read_path(project_id, path), offset=offset)

    async def write(
        self, project_id: str, path: str, content: str, *, expected_sha256: str | None = None,
    ) -> dict[str, Any]:
        if self.kind != "integrate":
            raise ServiceError("permission_denied", 403)
        return await self.port.write(
            project_id, self._source_path(project_id, path), content,
            expected_sha256=expected_sha256,
        )

    async def remove(
        self, project_id: str, path: str, *, expected_sha256: str,
    ) -> dict[str, Any]:
        if self.kind == "discard":
            self._project(project_id)
            relative = _relative(path, allow_root=False)
            prefix = self.facts.target_view.directory + "/"
            if not relative.startswith(prefix):
                raise ServiceError("permission_denied", 403)
            target = relative
        else:
            target = self._source_path(project_id, path)
        return await self.port.remove(project_id, target, expected_sha256=expected_sha256)

    async def make_directory(self, project_id: str, path: str) -> dict[str, Any]:
        raise ServiceError("permission_denied", 403)

    async def git_head(self, project_id: str) -> str | None:
        self._project(project_id)
        return None
