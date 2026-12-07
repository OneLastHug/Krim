"""S2 WorkspaceResolver, reusing project ACL and existing isolated patch facts.

Selecting shared performs no file mutation. Selecting isolated only resolves a
copy already materialized by an authorized host operation; it never starts a
copy/shell implicitly. register_isolated is a host completion seam called after
that operation, with its real producer and operation receipt rechecked.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, cast

from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from krim_agent.collaboration.contracts import (
    EffectiveWorkMode,
    GrantContext,
    WorkspaceBinding,
    WorkspaceDecision,
    WorkspaceRequest,
)
from krim_agent.collaboration.ports import CollaborationAuthorizer
from krim_agent.contracts import ServiceError, encoded, fingerprint
from krim_agent.project_access.policy import ProjectAccessSnapshot, resolve_project_access
from krim_agent.security import PrincipalContext
from krim_agent.storage.collaboration_resource_models import (
    collaboration_workspace_bindings as bindings,
)
from krim_agent.storage.collaboration_resource_models import (
    collaboration_workspace_current as current,
)
from krim_agent.storage.collaboration_resource_models import (
    collaboration_workspace_decisions as decisions,
)
from krim_agent.storage.sandbox_models import sandbox_projects
from krim_agent.subagents.workspace import WorkspaceAssignment, WorkspaceBaseline

if TYPE_CHECKING:
    from krim_agent.storage.sqlite import SQLiteStore


class ResolvePrincipal(Protocol):
    def __call__(self, principal_id: str) -> PrincipalContext: ...


class IsolatedCompletion(Protocol):
    async def __call__(
        self,
        grant: GrantContext,
        assignment: WorkspaceAssignment,
        baseline: WorkspaceBaseline,
        operation_id: str,
        connection: AsyncConnection,
    ) -> None:
        """Verify the actual completed copy receipt, source, output and live authority."""
        ...


class PeerIsolatedCompletion(Protocol):
    async def __call__(
        self,
        grant: GrantContext,
        agent_id: str,
        assignment: WorkspaceAssignment,
        baseline: WorkspaceBaseline,
        operation_id: str,
        connection: AsyncConnection,
    ) -> None:
        """Verify the unique copy identity belongs to this real peer preparation."""
        ...


class SafeSwitch(Protocol):
    async def __call__(
        self,
        previous: WorkspaceBinding,
        requested: WorkspaceBinding,
        grant: GrantContext,
        connection: AsyncConnection,
    ) -> None:
        """Fail unless no active tools/jobs/dirty state make the switch unsafe."""
        ...


@dataclass(frozen=True)
class WorkspaceLocation:
    """Host-only subdirectory facts; never accepted as a model-selected cwd."""

    binding: WorkspaceBinding
    directory: str
    assignment: WorkspaceAssignment | None
    baseline: WorkspaceBaseline | None


def select_mode(request: WorkspaceRequest) -> EffectiveWorkMode:
    if request.requested_mode in {"shared", "isolated"}:
        return cast(EffectiveWorkMode, request.requested_mode)
    return "isolated" if request.stable_input else request.suggested_mode


def legacy_profile_mode(binding: WorkspaceBinding) -> str:
    """Read-only remains read-only; shared write needs a real new host route."""
    if binding.mode == "isolated":
        return "isolated_write"
    if binding.access == "read":
        return "shared_read_only"
    raise ServiceError("subagent_capability", 422)


class WorkspaceService:
    def __init__(
        self,
        store: SQLiteStore,
        *,
        authorizer: CollaborationAuthorizer,
        resolve_principal: ResolvePrincipal,
        verify_isolated: IsolatedCompletion | None = None,
        verify_peer_isolated: PeerIsolatedCompletion | None = None,
        safe_switch: SafeSwitch | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store = store
        self.authorizer = authorizer
        self.resolve_principal = resolve_principal
        self.verify_isolated = verify_isolated
        self.verify_peer_isolated = verify_peer_isolated
        self.safe_switch = safe_switch
        self.clock = clock

    async def _authority(
        self, connection: AsyncConnection, grant: GrantContext, project_id: str, *, write: bool,
    ) -> tuple[ProjectAccessSnapshot, Any]:
        await self.authorizer.recheck(grant, connection=connection)
        if grant.project_id != project_id:
            raise ServiceError("permission_denied", 403)
        actor = self.resolve_principal(grant.principal.principal_id)
        if actor.generation != grant.principal.generation:
            raise ServiceError("unauthorized", 401)
        actor.member(grant.workspace_id, write=write)
        access = await resolve_project_access(connection, actor, project_id)
        access.require(write=write)
        if access.workspace_id != grant.workspace_id or access.owner_id != grant.owner_id:
            raise ServiceError("permission_denied", 403)
        project = (await connection.execute(select(sandbox_projects).where(
            sandbox_projects.c.project_id == project_id,
        ))).mappings().one()
        if project["status"] not in {"ready", "running"}:
            raise ServiceError("workspace_unavailable")
        return access, project

    @staticmethod
    def _binding(row: Any) -> WorkspaceBinding:
        return WorkspaceBinding.model_validate(row["binding"])

    async def _validated(
        self, connection: AsyncConnection, binding: WorkspaceBinding, grant: GrantContext,
    ) -> Any:
        row = (await connection.execute(select(bindings).where(
            bindings.c.binding_id == binding.binding_id,
        ))).mappings().first()
        if row is None:
            raise ServiceError("not_found", 404)
        if self._binding(row) != binding or row["status"] != "ready":
            raise ServiceError("target_binding_changed")
        if row["authority_key"] != grant.context_key():
            raise ServiceError("permission_denied", 403)
        access, project = await self._authority(
            connection, grant, binding.project_id, write=binding.access == "write",
        )
        if access.revision != row["project_access_revision"]:
            raise ServiceError("target_binding_changed")
        if binding.mode == "isolated" and self.verify_isolated is None:
            raise ServiceError("workspace_contract_required")
        if project["environment_id"] is None:
            raise ServiceError("workspace_unavailable")
        return row

    async def select(
        self, request: WorkspaceRequest, *, grant: GrantContext, activate: bool = True,
    ) -> WorkspaceDecision:
        mode = select_mode(request)
        if not activate and (mode != "shared" or request.access != "read"):
            raise ServiceError("permission_denied", 403)
        # A busy source remains shared; resource admission waits later. There is
        # no automatic copy as a workaround for another writer's lease.
        digest = fingerprint(request.model_dump(mode="json") if activate else {
            "request": request.model_dump(mode="json"), "activate": False,
        })
        authority_key = grant.context_key()

        async def operation(connection: AsyncConnection) -> WorkspaceDecision:
            access, project = await self._authority(
                connection, grant, request.project_id, write=request.access == "write",
            )
            old = (await connection.execute(select(decisions).where(
                decisions.c.authority_key == authority_key,
                decisions.c.request_key == request.request_key,
            ))).mappings().first()
            if old is not None:
                if old["request_hash"] != digest:
                    raise ServiceError("key_conflict")
                result = WorkspaceDecision.model_validate(old["decision"])
                await self._validated(connection, result.binding, grant)
                return result
            if mode == "isolated":
                row = (await connection.execute(select(bindings).where(
                    bindings.c.authority_key == authority_key,
                    bindings.c.agent_id == request.agent_id,
                    bindings.c.project_id == request.project_id,
                    bindings.c.mode == "isolated", bindings.c.access == request.access,
                    bindings.c.status == "ready",
                ).order_by(bindings.c.created_at.desc()))).mappings().first()
                if row is None:
                    # The host must prepare a copy through its existing approval
                    # surface, then register the actual receipt and retry.
                    raise ServiceError("workspace_contract_required")
                binding = self._binding(row)
                await self._validated(connection, binding, grant)
            else:
                key = fingerprint({
                    "authority": authority_key, "agent": request.agent_id,
                    "project": request.project_id, "access": request.access,
                    "mode": "shared", "project_access_revision": access.revision,
                })
                binding_id = "workspace-" + key[:48]
                row = (await connection.execute(select(bindings).where(
                    bindings.c.binding_id == binding_id,
                ))).mappings().first()
                if row is None:
                    binding = WorkspaceBinding(
                        binding_id=binding_id, project_id=request.project_id,
                        project_workspace_id=request.project_id, mode="shared",
                        access=request.access, revision=1, temporary_namespace="tmp-" + key[:48],
                    )
                    await connection.execute(insert(bindings).values(
                        binding_id=binding_id, agent_id=request.agent_id,
                        authority_key=authority_key, grant=grant.model_dump(mode="json"),
                        binding=binding.model_dump(mode="json"), project_id=request.project_id,
                        project_workspace_id=request.project_id, directory="", mode="shared",
                        access=request.access, project_generation=project["generation"],
                        project_access_revision=access.revision, assignment=None, baseline=None,
                        operation_id=None, status="ready", revision=1, created_at=self.clock(),
                    ))
                else:
                    binding = self._binding(row)
                    await self._validated(connection, binding, grant)
            prior = None
            if activate:
                prior = (await connection.execute(select(current).where(
                    current.c.authority_key == authority_key,
                    current.c.agent_id == request.agent_id,
                ))).mappings().first()
            if prior is not None and prior["binding_id"] != binding.binding_id:
                previous_row = (await connection.execute(select(bindings).where(
                    bindings.c.binding_id == prior["binding_id"],
                ))).mappings().one()
                if self.safe_switch is None:
                    raise ServiceError("workspace_busy")
                await self.safe_switch(self._binding(previous_row), binding, grant, connection)
            if activate and prior is None:
                await connection.execute(insert(current).values(
                    authority_key=authority_key, agent_id=request.agent_id,
                    binding_id=binding.binding_id, revision=1,
                ))
            elif prior is not None and prior["binding_id"] != binding.binding_id:
                await connection.execute(update(current).where(
                    current.c.authority_key == authority_key,
                    current.c.agent_id == request.agent_id,
                ).values(binding_id=binding.binding_id, revision=prior["revision"] + 1))
            result = WorkspaceDecision(
                request_key=request.request_key, requested_mode=request.requested_mode,
                binding=binding, selection_source=request.selection_source, reason=request.reason,
            )
            await connection.execute(insert(decisions).values(
                authority_key=authority_key, request_key=request.request_key, request_hash=digest,
                decision=result.model_dump(mode="json"), created_at=self.clock(),
            ))
            return result

        async def confirm() -> WorkspaceDecision | None:
            async def read(connection: AsyncConnection) -> WorkspaceDecision | None:
                row = (await connection.execute(select(decisions).where(
                    decisions.c.authority_key == authority_key,
                    decisions.c.request_key == request.request_key,
                ))).mappings().first()
                if row is None or row["request_hash"] != digest:
                    return None
                return WorkspaceDecision.model_validate(row["decision"])
            return await self.store.work_read(read)

        return await self.store.work_write(operation, confirm)

    async def register_isolated(
        self,
        *,
        agent_id: str,
        grant: GrantContext,
        assignment: WorkspaceAssignment,
        baseline: WorkspaceBaseline,
        operation_id: str,
        access: str = "write",
    ) -> WorkspaceBinding:
        """Host-only completion; no file/process mutation or implicit integration."""
        peer_copy = assignment.agent_id != agent_id
        if self.verify_isolated is None or peer_copy and self.verify_peer_isolated is None:
            raise ServiceError("workspace_contract_required")
        if access not in {"read", "write"}:
            raise ServiceError("invalid_input", 422)
        if (assignment.mode != "isolated_write" or not assignment.directory
                or assignment.source_project_id != baseline.project_id
                or assignment.source_project_id != grant.project_id
                or assignment.baseline_fingerprint != baseline.fingerprint
                or baseline.truncated):
            raise ServiceError("input_revision_conflict")
        if assignment.workspace_project_id != assignment.source_project_id:
            # Existing qa isolated copies are inside the same sandbox project.
            # A new external mount needs an explicitly extended host verifier.
            raise ServiceError("workspace_contract_required")
        identity = fingerprint({
            "authority": grant.context_key(), "agent": agent_id,
            "assignment": assignment.model_dump(mode="json"), "operation": operation_id,
            "access": access,
        })
        binding = WorkspaceBinding(
            binding_id="workspace-" + identity[:48], project_id=assignment.source_project_id,
            project_workspace_id=assignment.workspace_project_id, mode="isolated",
            access=cast(Any, access), revision=1,
            baseline_fingerprint=assignment.baseline_fingerprint,
            temporary_namespace="tmp-" + identity[:48],
        )

        async def operation(connection: AsyncConnection) -> WorkspaceBinding:
            project_access, project = await self._authority(
                connection, grant, assignment.source_project_id, write=True,
            )
            verifier = self.verify_isolated
            if verifier is None:
                raise ServiceError("workspace_contract_required")
            if peer_copy:
                peer_verifier = self.verify_peer_isolated
                if peer_verifier is None:
                    raise ServiceError("workspace_contract_required")
                await peer_verifier(grant, agent_id, assignment, baseline, operation_id, connection)
            else:
                await verifier(grant, assignment, baseline, operation_id, connection)
            prior = (await connection.execute(select(bindings).where(
                bindings.c.binding_id == binding.binding_id,
            ))).mappings().first()
            if prior is not None:
                if self._binding(prior) != binding:
                    raise ServiceError("key_conflict")
                return binding
            await connection.execute(insert(bindings).values(
                binding_id=binding.binding_id, agent_id=agent_id,
                authority_key=grant.context_key(), grant=grant.model_dump(mode="json"),
                binding=binding.model_dump(mode="json"), project_id=assignment.source_project_id,
                project_workspace_id=assignment.workspace_project_id,
                directory=assignment.directory, mode="isolated", access=access,
                project_generation=project["generation"],
                project_access_revision=project_access.revision,
                assignment=assignment.model_dump(mode="json"),
                baseline=baseline.model_dump(mode="json"),
                operation_id=operation_id, status="ready", revision=1, created_at=self.clock(),
            ))
            return binding

        async def confirm() -> WorkspaceBinding | None:
            async def read(connection: AsyncConnection) -> WorkspaceBinding | None:
                row = (await connection.execute(select(bindings).where(
                    bindings.c.binding_id == binding.binding_id,
                ))).mappings().first()
                return self._binding(row) if row is not None else None
            return await self.store.work_read(read)

        return await self.store.work_write(operation, confirm)

    async def recheck(self, binding: WorkspaceBinding, *, grant: GrantContext) -> None:
        async def read(connection: AsyncConnection) -> None:
            await self._validated(connection, binding, grant)
        await self.store.work_read(read)

    async def location(
        self, binding: WorkspaceBinding, *, grant: GrantContext,
    ) -> WorkspaceLocation:
        async def read(connection: AsyncConnection) -> WorkspaceLocation:
            row = await self._validated(connection, binding, grant)
            return WorkspaceLocation(
                binding=binding, directory=row["directory"],
                assignment=WorkspaceAssignment.model_validate_json(encoded(row["assignment"]))
                if row["assignment"] is not None else None,
                baseline=WorkspaceBaseline.model_validate_json(encoded(row["baseline"]))
                if row["baseline"] is not None else None,
            )
        return await self.store.work_read(read)

    async def retire(self, binding: WorkspaceBinding, *, grant: GrantContext) -> None:
        async def operation(connection: AsyncConnection) -> bool:
            row = await self._validated(connection, binding, grant)
            await connection.execute(update(bindings).where(
                bindings.c.binding_id == row["binding_id"],
            ).values(status="retired", revision=row["revision"] + 1))
            return True

        async def confirm() -> bool | None:
            async def read(connection: AsyncConnection) -> bool | None:
                status = await connection.scalar(select(bindings.c.status).where(
                    bindings.c.binding_id == binding.binding_id,
                ))
                return True if status == "retired" else None
            return await self.store.work_read(read)
        await self.store.work_write(operation, confirm)


def fresh_request_key() -> str:
    """Host convenience for explicit new mode decisions, never a replay retry."""
    return str(uuid.uuid4())
