from __future__ import annotations

import asyncio
import ipaddress
import time
from typing import TYPE_CHECKING, Any, Literal

from pydantic import Field, model_validator
from sqlalchemy import insert, select, update

from krim_agent.contracts import ServiceError, StrictModel, encoded, fingerprint
from krim_agent.network.egress_policy import EgressViolation
from krim_agent.project_access.egress import ProjectEgressPolicy
from krim_agent.project_access.types import NetworkGrant
from krim_agent.security import PrincipalContext
from krim_agent.storage.dependency_models import dependency_setting_requests as requests
from krim_agent.storage.dependency_models import dependency_settings as settings
from krim_agent.storage.development_models import project_access_records as records

if TYPE_CHECKING:
    from .service import DevelopmentService

POLICY_ID = "project-dependencies"
STANDARD_HOSTS = ("registry.npmjs.org", "pypi.org", "files.pythonhosted.org")


class DependencySettingsInput(StrictModel):
    request_key: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")
    expected_revision: int = Field(ge=0, strict=True)
    mode: Literal["offline", "standard", "custom"]
    hosts: list[str] = Field(default_factory=list, max_length=253)
    duration_days: Literal[1, 7] = 7

    @model_validator(mode="after")
    def valid_hosts(self) -> DependencySettingsInput:
        if self.mode != "custom" and self.hosts or len(set(self.hosts)) != len(self.hosts):
            raise ValueError("custom sources require custom mode and unique hosts")
        for host in self.hosts:
            if (host != host.lower() or host.endswith(".") or "." not in host
                    or host.endswith((".localhost", ".local", ".internal"))):
                raise ValueError("public exact DNS host required")
            try:
                ipaddress.ip_address(host.rstrip("."))
            except ValueError:
                continue
            raise ValueError("only exact DNS hosts are supported")
        return self


class DependencySettings:
    def __init__(self, service: DevelopmentService) -> None:
        self.service = service
        self._updates: dict[str, asyncio.Lock] = {}

    async def ensure_default_standard(
        self, actor: PrincipalContext, project_id: str,
    ) -> bool:
        """Enable standard read-only package sources (PyPI/npm) once for unconfigured projects."""
        service = self.service
        if not getattr(service, "default_standard_dependencies", False) or service.store.readonly:
            return False
        service.identities.validate(actor)
        try:
            project = await service.sandbox.project(actor, project_id, write=True)
            actor.owns(project["workspace_id"], project["principal_id"], write=True, approve=True)
        except ServiceError:
            return False
        async with service.store.lock, service.store.engine.connect() as conn:
            existing = await conn.scalar(select(settings.c.revision).where(
                settings.c.project_id == project_id,
            ))
        if existing is not None:
            return False
        try:
            await self.configure(
                actor,
                project_id,
                DependencySettingsInput(
                    request_key=f"standalone-default-{project_id[:64]}",
                    expected_revision=0,
                    mode="standard",
                    duration_days=7,
                ),
            )
            return True
        except ServiceError as error:
            if error.code in {"revision_conflict", "key_conflict"}:
                return True
            raise

    async def read(
        self, actor: PrincipalContext, project_id: str, *, _allow_default: bool = True,
    ) -> dict[str, Any]:
        service = self.service
        service.identities.validate(actor)
        project = await service.sandbox.project(actor, project_id)
        async with service.store.lock, service.store.engine.connect() as conn:
            from krim_agent.project_access.policy import resolve_project_access

            access = await resolve_project_access(conn, actor, project_id)
            document = await conn.scalar(select(settings.c.document).where(
                settings.c.project_id == project_id, settings.c.owner_id == project["principal_id"],
            ))
            grant = await conn.scalar(select(records.c.document).where(
                records.c.project_id == project_id, records.c.kind == "network",
                records.c.resource_id == (document or {}).get("policy_id", POLICY_ID),
            ))
        can_manage = False
        try:
            actor.owns(access.workspace_id, access.owner_id, write=True, approve=True)
            can_manage = access.access == "write"
        except ServiceError:
            pass
        if (
            _allow_default
            and document is None
            and can_manage
            and getattr(service, "default_standard_dependencies", False)
            and not service.store.readonly
        ):
            if await self.ensure_default_standard(actor, project_id):
                return await self.read(actor, project_id, _allow_default=False)
        value = document or {"mode": "unconfigured", "revision": 0, "hosts": [],
                             "expires_at": None, "policy_id": None}
        status = value["mode"]
        if status in {"standard", "custom"}:
            if grant is None or grant["revoked"]:
                status = "revoked"
            elif grant["expires_at"] <= time.time():
                status = "expired"
            elif (tuple(grant["hosts"]) != tuple(value["hosts"])
                  or grant["expires_at"] != value["expires_at"]):
                status = "changed"
            else:
                status = "ready"
        service.identities.validate(actor)
        return {**value, "project_id": project_id, "status": status,
                "actor_id": actor.principal_id, "actor_generation": actor.generation,
                "can_manage": can_manage, "can_write": access.access == "write",
                "standard_hosts": list(STANDARD_HOSTS), "managers": ["npm", "pip"],
                "limits": {"session_seconds": 900, "request_seconds": 120,
                           "concurrent_requests": 8, "file_bytes": 512 * 1024**2,
                           "session_bytes": 2 * 1024**3}}

    async def configure(self, actor: PrincipalContext, project_id: str,
                        body: DependencySettingsInput) -> dict[str, Any]:
        service = self.service
        service.identities.validate(actor)
        project = await service.sandbox.project(actor, project_id, write=True)
        actor.owns(project["workspace_id"], project["principal_id"], write=True, approve=True)
        hosts = tuple(dict.fromkeys((*STANDARD_HOSTS, *body.hosts)))
        expires = time.time() + body.duration_days * 86400
        policy = NetworkGrant(owner_id=project["principal_id"], project_id=project_id,
                              policy_id=POLICY_ID, revision=1, hosts=hosts,
                              expires_at=expires, revoked=body.mode == "offline")
        try:
            ProjectEgressPolicy(policy)
        except (ValueError, EgressViolation):
            raise ServiceError("invalid_input", 422) from None
        request_hash = fingerprint(body.model_dump(mode="json"))
        where = (requests.c.project_id == project_id, requests.c.actor_id == actor.principal_id,
                 requests.c.actor_generation == actor.generation,
                 requests.c.request_key == body.request_key)

        async def write(conn: Any) -> dict[str, Any]:
            service.identities.validate(actor)
            from krim_agent.project_access.policy import resolve_project_access

            access = await resolve_project_access(conn, actor, project_id)
            access.require(write=True)
            actor.owns(access.workspace_id, access.owner_id, write=True, approve=True)
            old_request = (await conn.execute(select(requests).where(*where))).mappings().first()
            if old_request is not None:
                if old_request["request_hash"] != request_hash:
                    raise ServiceError("key_conflict", 409)
                return dict(old_request["result"])
            old = (await conn.execute(select(settings).where(
                settings.c.project_id == project_id,
            ))).mappings().first()
            revision = old["revision"] if old is not None else 0
            if revision != body.expected_revision:
                raise ServiceError("revision_conflict", 409)
            policy_id = POLICY_ID + "-" + str(revision + 1)
            result = {"mode": body.mode, "revision": revision + 1,
                      "policy_id": policy_id,
                      "hosts": list(hosts) if body.mode != "offline" else [],
                      "expires_at": expires if body.mode != "offline" else None}
            if old is not None:
                old_policy_id = old["document"]["policy_id"]
                prior = await conn.scalar(select(records.c.document).where(
                    records.c.project_id == project_id, records.c.kind == "network",
                    records.c.resource_id == old_policy_id,
                ))
                if prior is not None:
                    revoked_grant = NetworkGrant.model_validate_json(
                        encoded(prior),
                    ).model_copy(update={"revoked": True, "revision": prior["revision"] + 1})
                    await conn.execute(update(records).where(
                        records.c.project_id == project_id, records.c.kind == "network",
                        records.c.resource_id == old_policy_id,
                    ).values(document=revoked_grant.model_dump(mode="json"),
                             revision=revoked_grant.revision, updated_at=time.time()))
            record_where = (records.c.project_id == project_id, records.c.kind == "network",
                            records.c.resource_id == policy_id)
            prior_revision = await conn.scalar(select(records.c.revision).where(*record_where))
            grant = policy.model_copy(update={"revision": (prior_revision or 0) + 1,
                                               "policy_id": policy_id})
            values = {"owner_id": access.owner_id, "revision": grant.revision,
                      "document": grant.model_dump(mode="json"), "updated_at": time.time()}
            if prior_revision is None:
                await conn.execute(insert(records).values(
                    project_id=project_id, kind="network", resource_id=policy_id, **values,
                ))
            else:
                await conn.execute(update(records).where(*record_where).values(**values))
            settings_values = {"owner_id": access.owner_id, "revision": revision + 1,
                               "document": result}
            if old is None:
                await conn.execute(insert(settings).values(
                    project_id=project_id, **settings_values,
                ))
            else:
                await conn.execute(update(settings).where(settings.c.project_id == project_id)
                                   .values(**settings_values))
            await conn.execute(insert(requests).values(
                project_id=project_id, actor_id=actor.principal_id,
                actor_generation=actor.generation,
                request_key=body.request_key, request_hash=request_hash, result=result,
            ))
            return result

        async def confirm() -> dict[str, Any] | None:
            async with service.store.lock, service.store.engine.connect() as conn:
                row = (await conn.execute(select(requests).where(*where))).mappings().first()
                if row is not None and row["request_hash"] == request_hash:
                    return dict(row["result"])
                return None

        async with self._updates.setdefault(project_id, asyncio.Lock()):
            async with service.store.lock, service.store.engine.connect() as conn:
                replay = (await conn.execute(select(requests).where(*where))).mappings().first()
                if replay is not None:
                    if replay["request_hash"] != request_hash:
                        raise ServiceError("key_conflict", 409)
                    return dict(replay["result"])
            async with service._access_update(project["principal_id"], project_id):
                return await service.store.work_write(write, confirm)

    async def policy(self, actor: PrincipalContext, project_id: str) -> str | None:
        value = await self.read(actor, project_id)
        return str(value["policy_id"]) if value["status"] == "ready" else None
