from __future__ import annotations

import hashlib
import json
import shlex
import time
from typing import TYPE_CHECKING, Any, Literal, cast

from pydantic import Field, field_validator
from sqlalchemy import insert, select, update

from krim_agent.contracts import ServiceError, StrictModel
from krim_agent.development.contracts import CommandRequest, OperationIdentity
from krim_agent.storage.dependency_models import dependency_entrypoints as entrypoints
from krim_agent.storage.dependency_models import dependency_preparations as tasks

if TYPE_CHECKING:
    from .service import DevelopmentScope, DevelopmentService

MANIFESTS = ("package.json", "package-lock.json", "pyproject.toml", "requirements.txt",
             "requirements-dev.txt", "pnpm-lock.yaml", "yarn.lock", "uv.lock")


class PrepareDependenciesInput(StrictModel):
    cwd: str = Field(default=".", min_length=1, max_length=4096)
    manager: Literal["auto", "npm", "pip"] = "auto"

    _cwd = field_validator("cwd")(cast(Any, CommandRequest.project_relative_cwd).__func__)


class DependencyStatusInput(StrictModel):
    preparation_id: str = Field(min_length=1, max_length=128)


class DependencyCapabilityInput(StrictModel):
    pass


class Dependencies:
    def __init__(self, service: DevelopmentService) -> None:
        self.service = service

    async def bind_entrypoint(self, actor: Any, project_id: str, session_id: str,
                              body: PrepareDependenciesInput) -> None:
        document = {"actor_id": actor.principal_id, "actor_generation": actor.generation,
                    "project_id": project_id,
                    "source_session_id": getattr(body, "source_session_id", None),
                    "parameters": {"cwd": body.cwd, "manager": body.manager}}

        async def write(conn: Any) -> None:
            old = await conn.scalar(select(entrypoints.c.document).where(
                entrypoints.c.session_id == session_id,
            ))
            if old is not None:
                if old != document:
                    raise ServiceError("key_conflict", 409)
                return
            await conn.execute(insert(entrypoints).values(session_id=session_id, document=document))

        async def confirm() -> None:
            return None

        await self.service.store.work_write(write, confirm)

    async def entrypoint(self, session_id: str) -> dict[str, Any] | None:
        async with self.service.store.lock, self.service.store.engine.connect() as conn:
            value = await conn.scalar(select(entrypoints.c.document).where(
                entrypoints.c.session_id == session_id,
            ))
            return dict(value) if value is not None else None

    async def manifests(self, scope: DevelopmentScope, cwd: str) -> str:
        value = {}
        for name in MANIFESTS:
            path = name if cwd == "." else cwd.rstrip("/") + "/" + name
            try:
                data = await self.service.sandbox.read_file(
                    scope.actor, scope.environment.project_id, path=path, limit=1,
                )
            except ServiceError as error:
                if error.code == "not_found":
                    continue
                raise
            value[name] = data["sha256"]
        if not value:
            raise ServiceError("dependency_manifest_missing", 409)
        return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()

    async def prepare(self, scope: DevelopmentScope, body: PrepareDependenciesInput,
                      identity: OperationIdentity, approval: str | None) -> dict[str, Any]:
        service = self.service
        existing = await self.get(scope.actor, scope.environment.project_id, identity.operation_id,
                                  missing_ok=True)
        if existing:
            return existing
        settings = await service.dependency_settings.read(scope.actor, scope.environment.project_id)
        digest = await self.manifests(scope, body.cwd)
        async with service.store.lock, service.store.engine.connect() as conn:
            previous = (await conn.execute(select(tasks).where(
                tasks.c.project_id == scope.environment.project_id,
                tasks.c.actor_id == scope.actor.principal_id,
                tasks.c.actor_generation == scope.actor.generation,
            ).order_by(tasks.c.created_at.desc()).limit(100))).mappings().all()
        for row in previous:
            prior = row["document"]
            if (prior["cwd"] == body.cwd and prior["manager"] == body.manager
                    and prior["environment"] == scope.environment.model_dump(mode="json")
                    and prior["image_id"] == service.configuration.image_id
                    and prior["settings_revision"] == settings["revision"]
                    and (prior["input_digest"] == digest or (
                        prior["state"] == "ready"
                        and (prior.get("result") or {}).get("manifest_digest") == digest))
                    and prior["state"] not in {"ready", "failed", "cancelled"}):
                return await self.get(scope.actor, scope.environment.project_id, row["id"])
        shell = self.shell(body, digest)
        request = await service._command(scope, shell, identity, approval, activate=False)
        document = {"id": identity.operation_id, "cwd": body.cwd, "manager": body.manager,
                    "input_digest": digest, "state": "preparing", "process_id": None,
                    "settings_revision": settings["revision"],
                    "environment": scope.environment.model_dump(mode="json"),
                    "image_id": service.configuration.image_id,
                    "identity": identity.model_dump(mode="json"),
                    "request": request.model_dump(mode="json")}

        async def write(conn: Any) -> None:
            old = await conn.scalar(select(tasks.c.document).where(
                tasks.c.id == identity.operation_id,
            ))
            if old is not None:
                if old["request"] != document["request"]:
                    raise ServiceError("key_conflict", 409)
                return
            await conn.execute(insert(tasks).values(
                id=identity.operation_id, project_id=scope.environment.project_id,
                owner_id=scope.ownership.owner_id, actor_id=scope.actor.principal_id,
                actor_generation=scope.actor.generation, run_id=scope.ownership.run_id,
                operation_id=identity.operation_id, document=document,
                created_at=time.time(), updated_at=time.time(),
            ))

        async def confirm() -> None:
            return None

        await service.store.work_write(write, confirm)
        await service.repositories.operations.bind_command(identity, request)
        handle = await service.terminal.submit(request)
        document.update(state="installing", process_id=handle.process_id)
        await self.save(identity.operation_id, document)
        return await self.get(scope.actor, scope.environment.project_id, identity.operation_id)

    @staticmethod
    def shell(body: PrepareDependenciesInput, digest: str) -> Any:
        from .dependency_worker import command
        from .service import ShellInput

        return ShellInput(command=command(body.manager, digest), cwd=body.cwd,
                          timeout_seconds=840, wait_seconds=1)

    async def activate(self, scope: DevelopmentScope, cwd: str, command: str) -> str:
        async with self.service.store.lock, self.service.store.engine.connect() as conn:
            rows = (await conn.execute(select(tasks.c.document).where(
                tasks.c.project_id == scope.environment.project_id,
            ).order_by(tasks.c.created_at.desc()).limit(100))).scalars().all()
        for document in rows:
            if document["cwd"] != cwd or document["state"] != "ready":
                continue
            if (document["environment"]["environment_id"] != scope.environment.environment_id
                    or document["environment"]["generation"] != scope.environment.generation
                    or document["image_id"] != self.service.configuration.image_id):
                return command
            result = document.get("result") or {}
            if not any(item.get("manager") == "pip" for item in result.get("ecosystems", [])):
                return command
            try:
                digest = await self.manifests(scope, cwd)
            except ServiceError as error:
                if error.code == "dependency_manifest_missing":
                    return command
                raise
            if result.get("manifest_digest") != digest:
                return command
            venv = "/workspace/" + ("" if cwd == "." else cwd.rstrip("/") + "/") + ".venv"
            return ("test -x " + shlex.quote(venv + "/bin/python")
                    + " || { printf '%s\\n' "
                    "'dependency_environment_missing: prepare dependencies again' >&2; exit 78; }; "
                    + "export VIRTUAL_ENV=" + shlex.quote(venv)
                    + '; export PATH="$VIRTUAL_ENV/bin:$PATH"; ' + command)
        return command

    async def save(self, task_id: str, document: dict[str, Any]) -> dict[str, Any]:
        async def write(conn: Any) -> dict[str, Any]:
            current = await conn.scalar(select(tasks.c.document).where(tasks.c.id == task_id))
            if current is None:
                raise ServiceError("not_found", 404)
            if current["state"] in {"ready", "failed", "cancelled"}:
                return dict(current)
            await conn.execute(update(tasks).where(tasks.c.id == task_id).values(
                document=document, updated_at=time.time(),
            ))
            return document

        async def confirm() -> dict[str, Any] | None:
            async with self.service.store.lock, self.service.store.engine.connect() as conn:
                current = await conn.scalar(select(tasks.c.document).where(tasks.c.id == task_id))
                return dict(current) if current is not None else None

        return cast(dict[str, Any], await self.service.store.work_write(write, confirm))

    async def get(self, actor: Any, project_id: str, task_id: str,
                  *, missing_ok: bool = False, cancel: bool = False) -> dict[str, Any]:
        service = self.service
        service.identities.validate(actor)
        await service.sandbox.project(actor, project_id, write=cancel)
        async with service.store.lock, service.store.engine.connect() as conn:
            row = (await conn.execute(select(tasks).where(
                tasks.c.project_id == project_id, tasks.c.id == task_id,
            ))).mappings().first()
        if row is None:
            if missing_ok:
                return {}
            raise ServiceError("not_found", 404)
        if row["actor_id"] != actor.principal_id or row["actor_generation"] != actor.generation:
            raise ServiceError("permission_denied", 403)
        document = dict(row["document"])
        if document["state"] not in {"ready", "failed", "cancelled"}:
            record = await service.repositories.processes.by_operation(
                OperationIdentity.model_validate(document["identity"]),
            )
            if record is None:
                document["state"] = "unknown"
            else:
                handle = (await service.terminal.cancel(record.handle) if cancel
                          else await service.terminal.inspect(record.handle))
                document["process_id"] = handle.process_id
                document["exit_code"] = handle.exit_code
                document["state"] = {"accepted": "installing", "running": "installing",
                                     "exited": "verifying"}.get(handle.state, handle.state)
                if handle.state == "exited":
                    page = await service.terminal.read_output(handle, 0)
                    cursor = page.next_cursor
                    tail = page.text
                    for _ in range(63):
                        if page.eof:
                            break
                        page = await service.terminal.read_output(handle, cursor)
                        cursor = page.next_cursor
                        tail = (tail + page.text)[-65536:]
                    marker = "KRIM_DEPENDENCY_RESULT "
                    result = None
                    for line in tail.splitlines():
                        if line.startswith(marker):
                            try:
                                result = json.loads(line[len(marker):])
                            except ValueError:
                                continue
                    valid = (isinstance(result, dict) and result.get("ok") is True
                             and result.get("input_digest") == document["input_digest"]
                             and page.eof and handle.exit_code == 0)
                    document["state"] = ("ready" if valid else "failed"
                                         if handle.exit_code != 0 else "unknown")
                    document["result"] = result
                    document["code"] = None if valid else (
                        result.get("code", "dependency_verification_failed")
                        if isinstance(result, dict) else "dependency_result_unavailable")
            document = await self.save(task_id, document)
        result = {key: value for key, value in document.items()
                  if key not in {"request", "identity"}}
        result["tests_run"] = False
        result["next_action"] = ("Run project build/tests and inspect actual exit codes."
                                 if document["state"] == "ready" else
                                 "Use dependency_status/read_output; "
                                 "never repeat an unknown installation.")
        return result

    async def list(self, actor: Any, project_id: str) -> list[dict[str, Any]]:
        self.service.identities.validate(actor)
        await self.service.sandbox.project(actor, project_id)
        async with self.service.store.lock, self.service.store.engine.connect() as conn:
            rows = (await conn.execute(select(tasks.c.document).where(
                tasks.c.project_id == project_id, tasks.c.actor_id == actor.principal_id,
                tasks.c.actor_generation == actor.generation,
            ).order_by(tasks.c.created_at.desc()).limit(20))).scalars().all()
        return [{key: value for key, value in row.items() if key not in {"request", "identity"}}
                for row in rows]

    async def output(self, actor: Any, project_id: str, task_id: str,
                     cursor: int) -> dict[str, Any]:
        task = await self.get(actor, project_id, task_id)
        if task["process_id"] is None:
            raise ServiceError("dependency_output_unavailable", 409)
        record = await self.service.repositories.processes.get(task["process_id"])
        page = await self.service.terminal.read_output(record.handle, cursor)
        self.service.identities.validate(actor)
        await self.service.sandbox.project(actor, project_id)
        return page.model_dump(mode="json")
