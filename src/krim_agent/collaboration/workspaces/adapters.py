"""Host adapters for legacy project leases and canonical resource identities.

No adapter reads arbitrary host paths. RegisteredResourceCanonicalizer maps
installation-specific/project-workspace aliases to real sandbox project IDs and
managed directory prefixes. Existing file/cwd validation still rejects links
and escapes at the actual operation; identity normalization is not a sandbox.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from krim_agent.collaboration.contracts import ResourceKey
from krim_agent.contracts import ServiceError
from krim_agent.sandbox.filesystem import _parts
from krim_agent.storage.sandbox_models import sandbox_projects

from .service import WorkspaceLocation


class ResourceRegistration(Protocol):
    async def __call__(
        self, resource: ResourceKey, connection: AsyncConnection,
    ) -> ResourceKey:
        """Host registry canonicalizes project/terminal/account aliases and case."""
        ...


class RegisteredResourceCanonicalizer:
    def __init__(self, resolve: ResourceRegistration) -> None:
        self.resolve = resolve

    async def __call__(self, key: ResourceKey, connection: AsyncConnection) -> ResourceKey:
        result = await self.resolve(key, connection)
        if result.namespace != key.namespace:
            raise ServiceError("permission_denied", 403)
        if result.namespace == "project" and result.path:
            _parts(result.path, directory=True)
        return result


def project_resource(location: WorkspaceLocation, path: str = ".") -> ResourceKey:
    """One lock domain for a shared project and its managed copy subdirectories.

    An isolated directory is not a separate filesystem security boundary, so a
    root shell on the project excludes writes to those copies as well. Tools
    confined to a known directory may lock the corresponding relative prefix.
    """
    if path == ".":
        relative = location.directory
    else:
        _parts(path)
        relative = "/".join(part for part in (location.directory, path) if part)
    if relative:
        _parts(relative, directory=True)
    return ResourceKey(
        namespace="project", resource_id=location.binding.project_workspace_id, path=relative,
    )


class SandboxLeaseBusy:
    """Database half of the existing lease, optionally joined with broker facts.

    C0's actual tool must still obtain/reconcile ProjectLeases under the same
    resource guard. This read does not claim the old lease or prove an expired
    broker process stopped. A non-ready project fails closed rather than waits.
    """

    def __init__(
        self,
        broker_blocked: Callable[[str], Awaitable[bool]] | None = None,
    ) -> None:
        self.broker_blocked = broker_blocked

    async def __call__(self, key: ResourceKey, connection: AsyncConnection) -> bool:
        if key.namespace != "project":
            return False
        row = (await connection.execute(select(
            sandbox_projects.c.status, sandbox_projects.c.lease_id,
        ).where(sandbox_projects.c.project_id == key.resource_id))).mappings().first()
        if row is None:
            raise ServiceError("not_found", 404)
        if row["lease_id"] is not None or row["status"] == "running":
            return True
        if row["status"] != "ready":
            raise ServiceError("sandbox_cleanup_required")
        # This hook must use a local cached/verified broker state; no network I/O
        # should hold SQLite's transaction lock. Hosts needing an RPC should
        # refresh its state before acquisition and recheck on the tool boundary.
        return await self.broker_blocked(key.resource_id) if self.broker_blocked else False
