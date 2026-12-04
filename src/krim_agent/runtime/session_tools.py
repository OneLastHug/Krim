"""Resolve generic tool authority from the active persisted turn, never arguments."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from krim_agent.contracts import ServiceError
from krim_agent.security import LOCAL, AccessPolicy
from krim_agent.storage.models import runs, sessions, turns
from krim_agent.storage.sandbox_models import sandbox_session_bindings
from krim_agent.tools.core import Invocation
from krim_agent.tools.pipeline import _CALL, _PRODUCER, CURRENT, _owns
from krim_agent.tools.session import SessionToolScope

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncConnection

    from krim_agent.accounts.service import IdentityService
    from krim_agent.runtime.service import RunService
    from krim_agent.storage.sqlite import SQLiteStore


class SessionToolHost:
    def __init__(
        self, store: SQLiteStore, identities: IdentityService | None = None,
        access_policy: AccessPolicy | None = None,
    ) -> None:
        self.store = store
        self.identities = identities
        self.access_policy = access_policy
        self.runtime: RunService | None = None
        self.authorize_scope: Callable[[SessionToolScope], Awaitable[None]] | None = None
        self.model_ready_in_transaction: (
            Callable[[AsyncConnection, SessionToolScope], Awaitable[None]] | None
        ) = None
        self.environment_check: Callable[[SessionToolScope], Awaitable[None]] | None = None
        self.environment_check_in_transaction: (
            Callable[[AsyncConnection, SessionToolScope], Awaitable[None]] | None
        ) = None
        self._scope_authorizer_transaction: tuple[
            Callable[[SessionToolScope], Awaitable[None]],
            Callable[[AsyncConnection, SessionToolScope], Awaitable[bool | None]],
        ] | None = None

    def bind_scope_authorizer(
        self, authorize: Callable[[SessionToolScope], Awaitable[None]], *,
        in_transaction: Callable[[AsyncConnection, SessionToolScope], Awaitable[bool | None]],
    ) -> None:
        """Register equivalent authorization hooks for this host.

        The transaction hook returns True only if it also checked this exact
        scope's frozen environment on the supplied connection.
        """
        self.authorize_scope = authorize
        self._scope_authorizer_transaction = (authorize, in_transaction)

    def _producer(self, run_id: str) -> None:
        runtime, producer = self.runtime, _PRODUCER.get()
        if (runtime is None or runtime.closed or producer is None
                or not producer.active or producer.service is not runtime
                or producer.run_id != run_id or producer.task.done()
                or runtime.tasks.get(run_id) is not producer.task
                or run_id in runtime._cancelled):
            raise ServiceError("permission_denied")

    def _active(self, invocation: Invocation) -> None:
        self._producer(invocation.run_id)
        runtime, call = self.runtime, _CALL.get()
        if (runtime is None or not _owns(runtime, runtime.tasks) or call is None
                or call.invocation != invocation):
            raise ServiceError("permission_denied")
        current = CURRENT.get()
        if current is not None:
            current.check()
            if current.invocation != invocation:
                raise ServiceError("permission_denied")

    async def resolve(self, invocation: Invocation) -> SessionToolScope:
        return await self._scope(invocation.run_id, lambda: self._active(invocation))

    async def by_run(
        self, run_id: str, check: Callable[[], None] = lambda: None,
    ) -> SessionToolScope:
        """Host model preparation is producer-owned, without a fabricated tool call."""
        # The full target check rebuilds tool schemas. Keep that synchronous
        # work out of the store lock, while retaining live producer and actor
        # checks inside the transaction and the full fence on the returned scope.
        self._producer(run_id)
        check()
        scope = await self._scope(run_id, lambda: self._producer(run_id))

        def fence() -> None:
            scope.check()
            check()

        fence()
        return replace(scope, check=fence)

    async def policy_scope(self, run_id: str) -> SessionToolScope:
        """Host-only reevaluation of persisted parked requests, never execution.

        This deliberately grants no producer/call ownership. The executor still
        resolves its ordinary live scope when the parked run actually resumes.
        """
        return await self._scope(run_id, lambda: None, allow_awaiting=True)

    async def child_run_owner(self, run_id: str) -> dict[str, Any] | None:
        """宿主域查询child run归属映射；组合层用它选择profile工具与deny集。

        只读、不设producer围栏：返回None表示该run不是子运行。
        """
        from krim_agent.storage.sessions import child_run_owner

        async def read(conn: Any) -> dict[str, Any] | None:
            return await child_run_owner(conn, run_id)

        return await self.store.work_read(read)

    async def _scope(
        self, run_id: str, fence: Callable[[], None], *, allow_awaiting: bool = False,
    ) -> SessionToolScope:
        fence()
        source_hook = self.authorize_scope
        pair = self._scope_authorizer_transaction
        source_check = (pair[1] if pair is not None and source_hook is pair[0] else None)

        async def read(conn: Any) -> dict[str, Any]:
            from krim_agent.storage.sessions import child_run_owner

            row = (
                await conn.execute(
                    select(
                        sessions.c.id.label("session_id"), sessions.c.workspace_id,
                        sessions.c.owner_id, sessions.c.status.label("session_status"),
                        turns.c.id.label("turn_id"), turns.c.status.label("turn_status"),
                        runs.c.stop_requested, runs.c.status.label("run_status"),
                    )
                    .select_from(turns.join(sessions, turns.c.session_id == sessions.c.id)
                                 .join(runs, turns.c.run_id == runs.c.id))
                    .where(runs.c.id == run_id)
                )
            ).mappings().first()
            if row is None:
                # 子运行没有turns行：经child_run映射继承根owner会话/turn；
                # 非会话非子运行的run仍按原错误拒绝。
                child = await child_run_owner(conn, run_id)
                if child is None or child["owner_turn_id"] is None:
                    raise ServiceError("workspace_contract_required", 409)
                result = dict(child)
                result["turn_id"] = child["owner_turn_id"]
                result["turn_status"] = "running"
                if child.get("tree_status") != "open" or child.get("root_stop_requested"):
                    # 根已停/树准入已关：孩子不得继续执行敏感工具。
                    raise ServiceError("cancelled")
            else:
                result = dict(row)
            binding = (
                await conn.execute(select(sandbox_session_bindings).where(
                    sandbox_session_bindings.c.session_id == result["session_id"],
                ))
            ).mappings().first()
            if binding is not None and binding["principal_id"] != result["owner_id"]:
                raise ServiceError("facts_corrupt")
            result["project_id"] = binding["project_id"] if binding is not None else None
            if self.environment_check_in_transaction is not None or source_check is not None:
                scope = self._scope_from_record(
                    result, run_id, fence, allow_awaiting=allow_awaiting,
                )
                if scope.project_id is not None and self.store.schema_version >= 19:
                    from krim_agent.project_access.policy import resolve_project_access

                    access = await resolve_project_access(conn, scope.actor, scope.project_id)
                    access.require()
                environment_checked = False
                if source_check is not None:
                    environment_checked = await source_check(conn, scope) is True
                    scope.check()
                if self.environment_check_in_transaction is not None and not environment_checked:
                    await self.environment_check_in_transaction(conn, scope)
                    scope.check()
                result["_validated_scope"] = scope
            return result

        record = await self.store.work_read(read)
        fence()
        if self.environment_check_in_transaction is not None or source_check is not None:
            candidate = record.get("_validated_scope")
            if not isinstance(candidate, SessionToolScope):
                raise ServiceError("facts_corrupt")
            scope = candidate
        else:
            # Legacy hosts without the transaction hook retain their original
            # scope/ACL path. No scope survives another call to this method.
            scope = self._scope_from_record(
                record, run_id, fence, allow_awaiting=allow_awaiting,
            )
            project_id = scope.project_id
            if project_id is not None and self.store.schema_version >= 19:
                from krim_agent.project_access.policy import resolve_project_access

                async def project_access(conn: Any) -> None:
                    access = await resolve_project_access(conn, scope.actor, project_id)
                    access.require()

                await self.store.work_read(project_access)
        scope.check()
        if self.environment_check is not None:
            await self.environment_check(scope)
            scope.check()
        if (self.authorize_scope is not None
                and not (source_check is not None and self.authorize_scope is source_hook)):
            await self.authorize_scope(scope)
            scope.check()
        return scope

    def _scope_from_record(
        self, record: dict[str, Any], run_id: str, fence: Callable[[], None],
        *, allow_awaiting: bool,
    ) -> SessionToolScope:
        """Validate one freshly-read record; never cache an authority decision."""
        fence()
        allowed_statuses = {"running", "awaiting"} if allow_awaiting else {"running"}
        if record["stop_requested"] or record["run_status"] not in allowed_statuses:
            raise ServiceError("cancelled")
        if record["session_status"] != "open":
            raise ServiceError("session_closed", 409)
        current = CURRENT.get()
        actor = getattr(current, "actor", None)
        if actor is None and current is not None:
            actor = getattr(getattr(current, "access", None), "principal", None)
        if actor is None:
            if self.identities is not None:
                actor = self.identities.resolve(record["owner_id"])
            elif self.access_policy is not None:
                from krim_agent.security import PrincipalContext

                credential = next((item for item in self.access_policy.credentials
                                   if item.principal_id == record["owner_id"]), None)
                if credential is None:
                    raise ServiceError("unauthorized", 401)
                actor = PrincipalContext(credential.principal_id, credential.generation,
                                         credential.memberships, credential.legacy)
            elif record["owner_id"] == LOCAL.principal_id:
                actor = LOCAL
            else:
                raise ServiceError("unauthorized", 401)
        if actor.principal_id != record["owner_id"]:
            raise ServiceError("permission_denied")
        actor.member(record["workspace_id"])
        if self.identities is not None:
            self.identities.validate(actor)
        environment = getattr(current, "environment", None)
        if environment is not None and environment.project_id != record["project_id"]:
            raise ServiceError("target_binding_changed")

        def check() -> None:
            fence()
            if self.identities is not None:
                self.identities.validate(actor)

        return SessionToolScope(
            actor=actor, workspace_id=record["workspace_id"],
            session_id=record["session_id"], turn_id=record["turn_id"],
            run_id=run_id, project_id=record["project_id"], check=check,
        )

    async def authorize_model_request(
        self, run_id: str, check: Callable[[], None] = lambda: None,
    ) -> None:
        if (self.authorize_scope is not None or self.environment_check is not None
                or self.environment_check_in_transaction is not None
                or self.model_ready_in_transaction is not None):
            scope = await self.by_run(run_id, check)
            ready = self.model_ready_in_transaction
            if ready is not None:
                await self.store.work_read(lambda conn: ready(conn, scope))
                scope.check()
