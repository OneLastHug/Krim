"""Host-only peer workspace validation and explicit artifact operations.

The host supplies a live location loader and an already-authorized sandbox port.
This module neither prepares copies nor grants execution/merge permission. The
port retains its native run, approval, resource-lock and filesystem checks.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

from krim_agent.collaboration.contracts import GrantContext, WorkspaceBinding
from krim_agent.collaboration.workspaces.service import WorkspaceLocation
from krim_agent.contracts import ServiceError, fingerprint
from krim_agent.execution_environments.contracts import EnvironmentDecision
from krim_agent.sandbox.filesystem import _parts
from krim_agent.subagents.workspace import (
    SKIP_DIRECTORIES,
    IntegrationOutcome,
    SandboxWorkspaceReader,
    WorkspaceAssignment,
    WorkspaceBaseline,
    WorkspaceIsolation,
    WorkspaceLimits,
    WorkspacePatch,
    WorkspacePort,
    workspace_directory,
)

ArtifactAction = Literal["collect", "integrate", "discard"]


class PeerBaselineReader(SandboxWorkspaceReader):
    """Read-only baseline capture with a fresh source grant check at every I/O."""

    def __init__(
        self, service: Any, actor: Any, *, project_id: str,
        check: Callable[[], Awaitable[None]],
    ) -> None:
        super().__init__(service, actor)
        self.project_id, self.check = project_id, check

    async def read(
        self, project_id: str, path: str, *, offset: int = 0, limit: int = 65536,
    ) -> dict[str, Any]:
        if project_id != self.project_id:
            raise ServiceError("permission_denied", 403)
        await self.check()
        result = await super().read(project_id, path, offset=offset, limit=limit)
        await self.check()
        return result

    async def entries(
        self, project_id: str, path: str, *, offset: int = 0,
    ) -> dict[str, Any]:
        if project_id != self.project_id:
            raise ServiceError("permission_denied", 403)
        await self.check()
        result = await super().entries(project_id, path, offset=offset)
        await self.check()
        return result


def _baseline_digest(baseline: WorkspaceBaseline) -> str:
    return fingerprint({
        "mode": baseline.mode,
        "project_id": baseline.project_id,
        "input_version": baseline.input_version,
        "manifest": [entry.model_dump(mode="json") for entry in baseline.manifest],
        "head": baseline.head,
        "truncated": baseline.truncated,
    })


def _file_path(path: str) -> None:
    _parts(path)
    if any(part in SKIP_DIRECTORIES for part in path.split("/")):
        raise ServiceError("input_revision_conflict")


def validate_peer_assignment(
    assignment: WorkspaceAssignment, baseline: WorkspaceBaseline, *,
    project_id: str, workspace_agent_id: str,
) -> None:
    if (assignment.mode != "isolated_write" or baseline.mode != "isolated_write"
            or assignment.agent_id != workspace_agent_id
            or assignment.source_project_id != project_id
            or assignment.workspace_project_id != project_id or baseline.project_id != project_id
            or baseline.truncated or assignment.input_version != baseline.input_version
            or assignment.baseline_fingerprint != baseline.fingerprint):
        raise ServiceError("input_revision_conflict")
    try:
        directory = workspace_directory(workspace_agent_id)
    except ValueError:
        raise ServiceError("input_revision_conflict") from None
    if assignment.directory != directory:
        raise ServiceError("input_revision_conflict")
    paths = [entry.path for entry in baseline.manifest]
    if paths != sorted(set(paths)) or _baseline_digest(baseline) != baseline.fingerprint:
        raise ServiceError("input_revision_conflict")
    for path in paths:
        _file_path(path)


@dataclass(frozen=True)
class PeerWorkspaceSnapshot:
    """Validated identity loaded from the host's verified workspace registry.

    Construct with ``from_location`` after WorkspaceService.location has checked
    the persisted binding and the host verifier has checked preparation evidence.
    Equal source project IDs are intentional: these copies live under .krim in
    that project, and do not introduce a new filesystem security boundary.
    """

    agent_id: str
    binding: WorkspaceBinding
    assignment: WorkspaceAssignment
    baseline: WorkspaceBaseline
    environment_revision: str
    authority_key: str

    @classmethod
    def from_location(
        cls,
        location: WorkspaceLocation,
        *,
        grant: GrantContext,
        agent_id: str,
        environment: EnvironmentDecision,
        workspace_agent_id: str | None = None,
    ) -> PeerWorkspaceSnapshot:
        binding, assignment, baseline = (
            location.binding, location.assignment, location.baseline,
        )
        if (binding.mode != "isolated" or assignment is None or baseline is None
                or environment.kind != "development"
                or environment.target_key != "target-development"
                or environment.unavailable is not None):
            raise ServiceError("workspace_contract_required")
        if (grant.project_id is None
                or grant.principal.principal_id != grant.owner_id
                or binding.project_id != grant.project_id
                or binding.project_workspace_id != grant.project_id
                or assignment.source_project_id != grant.project_id
                or assignment.workspace_project_id != grant.project_id
                or environment.project_id != grant.project_id):
            raise ServiceError("permission_denied", 403)
        copy_id = workspace_agent_id if workspace_agent_id is not None else agent_id
        validate_peer_assignment(
            assignment, baseline, project_id=grant.project_id, workspace_agent_id=copy_id,
        )
        if (binding.baseline_fingerprint != baseline.fingerprint
                or location.directory != assignment.directory):
            raise ServiceError("input_revision_conflict")
        return cls(
            agent_id=agent_id, binding=binding, assignment=assignment, baseline=baseline,
            environment_revision=environment.environment_revision,
            authority_key=grant.context_key(),
        )

    @property
    def identity(self) -> str:
        return fingerprint({
            "version": "peer-workspace/1",
            "agent_id": self.agent_id,
            "binding": self.binding.model_dump(mode="json"),
            "assignment": self.assignment.model_dump(mode="json"),
            "baseline": self.baseline.model_dump(mode="json"),
            "environment_revision": self.environment_revision,
            "authority_key": self.authority_key,
        })

    def check_patch(self, patch: WorkspacePatch) -> None:
        """Reject a caller's patch from any other assignment or baseline."""
        if (patch.mode != "isolated_write" or patch.truncated
                or patch.source_project_id != self.assignment.source_project_id
                or patch.workspace_project_id != self.assignment.workspace_project_id
                or patch.directory != self.assignment.directory
                or patch.input_version != self.assignment.input_version
                or patch.baseline_fingerprint != self.baseline.fingerprint):
            raise ServiceError("input_revision_conflict")
        paths = [change.path for change in patch.changes]
        if paths != sorted(set(paths)):
            raise ServiceError("input_revision_conflict")
        for path in paths:
            _file_path(path)
        expected = fingerprint({
            "baseline": patch.baseline_fingerprint,
            "changes": [change.model_dump(mode="json") for change in patch.changes],
            "truncated": patch.truncated,
        })
        if patch.fingerprint != expected:
            raise ServiceError("artifact_conflict")


# A load must recheck current grant, project ACL, binding status and preparation
# evidence. An authorize must verify the actual host operation, not a DTO flag;
# integrate/discard also require proof that no live writer/job owns the copy.
LoadWorkspace = Callable[[], Awaitable[PeerWorkspaceSnapshot]]
AuthorizeArtifact = Callable[
    [ArtifactAction, PeerWorkspaceSnapshot, str | None], Awaitable[None],
]


class _CheckedPort:
    def __init__(
        self, port: WorkspacePort, snapshot: PeerWorkspaceSnapshot,
        check: Callable[[], Awaitable[None]], *, action: ArtifactAction,
    ) -> None:
        self.port, self.snapshot, self.check, self.action = port, snapshot, check, action
        self._after_effect_error: ServiceError | None = None

    async def _before(self) -> None:
        if self._after_effect_error is not None:
            raise self._after_effect_error
        await self.check()

    async def _after_effect(self) -> None:
        try:
            await self.check()
        except ServiceError as error:
            # The port returned a confirmed mutation. Let the reusable CAS
            # integrator count that path as applied, then fence the next read
            # or effect; throwing here would falsely label it still pending.
            self._after_effect_error = error

    def _target(self, project_id: str, path: str, *, mutation: bool = False) -> None:
        if project_id != self.snapshot.assignment.source_project_id:
            raise ServiceError("permission_denied", 403)
        if mutation:
            if self.snapshot.binding.access != "write":
                raise ServiceError("permission_denied", 403)
            directory = self.snapshot.assignment.directory
            if self.action == "discard":
                if directory is None or not path.startswith(directory + "/"):
                    raise ServiceError("permission_denied", 403)
                _file_path(path[len(directory) + 1:])
            elif self.action == "integrate":
                _file_path(path)
            else:
                raise ServiceError("permission_denied", 403)

    async def read(
        self, project_id: str, path: str, *, offset: int = 0, limit: int = 65536,
    ) -> dict[str, Any]:
        self._target(project_id, path)
        await self._before()
        result = await self.port.read(project_id, path, offset=offset, limit=limit)
        await self.check()
        return result

    async def entries(
        self, project_id: str, path: str, *, offset: int = 0,
    ) -> dict[str, Any]:
        self._target(project_id, path)
        await self._before()
        result = await self.port.entries(project_id, path, offset=offset)
        await self.check()
        return result

    async def git_head(self, project_id: str) -> str | None:
        self._target(project_id, ".")
        await self._before()
        result = await self.port.git_head(project_id)
        await self.check()
        return result

    async def make_directory(self, project_id: str, path: str) -> dict[str, Any]:
        # Existing patch integration creates parents via its approved write port.
        raise ServiceError("permission_denied", 403)

    async def write(
        self, project_id: str, path: str, content: str, *, expected_sha256: str | None = None,
    ) -> dict[str, Any]:
        self._target(project_id, path, mutation=True)
        await self._before()
        result = await self.port.write(
            project_id, path, content, expected_sha256=expected_sha256,
        )
        await self._after_effect()
        return result

    async def remove(
        self, project_id: str, path: str, *, expected_sha256: str,
    ) -> dict[str, Any]:
        self._target(project_id, path, mutation=True)
        await self._before()
        result = await self.port.remove(project_id, path, expected_sha256=expected_sha256)
        await self._after_effect()
        return result


class PeerWorkspaceArtifacts:
    """Explicit host operations; never auto-merge or auto-delete on peer stop.

    ``load`` and ``authorize`` are invoked for each port boundary. The actual
    sandbox port must still check authority at its own effect boundary; these
    additional checks do not replace run/approval receipts or resource leases.
    Persist the returned patch/outcome before exposing it as a delivered fact.
    """

    def __init__(
        self, port: WorkspacePort, *, load: LoadWorkspace,
        authorize: AuthorizeArtifact, limits: WorkspaceLimits | None = None,
    ) -> None:
        self.port, self.load, self.authorize, self.limits = port, load, authorize, limits

    async def _open(
        self, action: ArtifactAction, *, expected_patch_fingerprint: str | None = None,
    ) -> tuple[PeerWorkspaceSnapshot, WorkspaceIsolation, _CheckedPort]:
        snapshot = await self.load()
        expected_identity = snapshot.identity

        async def check() -> None:
            current = await self.load()
            if current.identity != expected_identity:
                raise ServiceError("target_binding_changed")
            await self.authorize(action, current, expected_patch_fingerprint)

        await check()
        if action != "collect" and snapshot.binding.access != "write":
            raise ServiceError("permission_denied", 403)
        port = _CheckedPort(self.port, snapshot, check, action=action)
        return snapshot, WorkspaceIsolation(port, limits=self.limits), port

    async def collect(self) -> WorkspacePatch:
        snapshot, isolation, _ = await self._open("collect")
        patch = await isolation.collect(snapshot.assignment, snapshot.baseline)
        snapshot.check_patch(patch)
        return patch

    async def integrate(
        self, patch: WorkspacePatch, *, expected_patch_fingerprint: str,
    ) -> IntegrationOutcome:
        if expected_patch_fingerprint != patch.fingerprint:
            raise ServiceError("artifact_conflict")
        snapshot, isolation, port = await self._open(
            "integrate", expected_patch_fingerprint=expected_patch_fingerprint,
        )
        snapshot.check_patch(patch)
        outcome = await isolation.integrate(
            patch, snapshot.baseline,
            expected_baseline_fingerprint=snapshot.baseline.fingerprint,
        )
        if outcome.state == "integrated" and port._after_effect_error is not None:
            return outcome.model_copy(update={
                "state": "failed", "code": port._after_effect_error.code,
            })
        return outcome

    async def discard(self, *, expected_patch_fingerprint: str) -> int:
        snapshot, isolation, port = await self._open(
            "discard", expected_patch_fingerprint=expected_patch_fingerprint,
        )
        fresh = await isolation.collect(snapshot.assignment, snapshot.baseline)
        snapshot.check_patch(fresh)
        if fresh.fingerprint != expected_patch_fingerprint:
            raise ServiceError("artifact_conflict")
        removed = await isolation.discard(snapshot.assignment)
        if port._after_effect_error is not None:
            raise port._after_effect_error
        return removed
