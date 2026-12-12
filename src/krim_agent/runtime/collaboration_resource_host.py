"""Host-only project effects and durable process handoffs over the S2 coordinator.

Public tools never receive a lease or producer generation. Same-connection
callbacks must not reacquire the store lock or perform external I/O. Stop
observations enter only through trusted backend callbacks, never tool output.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from krim_agent.collaboration.contracts import (
    ResourceClaim,
    ResourceKey,
    ResourceLease,
    ResourceLock,
)
from krim_agent.collaboration.workspaces.adapters import SandboxLeaseBusy
from krim_agent.contracts import ServiceError, encoded, fingerprint
from krim_agent.development.contracts import OperationIdentity, OperationReceipt
from krim_agent.development.ports import ProcessRecord, RuntimeStatus
from krim_agent.project_access.policy import resolve_project_access
from krim_agent.runtime.collaboration_resources import (
    DurableResourceCoordinator,
    ResourceCanonicalizer,
)
from krim_agent.runtime.contracts import settled
from krim_agent.security import PrincipalContext
from krim_agent.storage.account_models import accounts
from krim_agent.storage.collaboration_resource_host_models import (
    collaboration_resource_stop_proofs as proofs,
)
from krim_agent.storage.collaboration_resource_models import (
    collaboration_resource_owners as owners,
)
from krim_agent.storage.collaboration_resource_models import (
    collaboration_resource_requests as requests,
)
from krim_agent.storage.development import _process_record, environment_binding
from krim_agent.storage.development_models import (
    development_environments as environments,
)
from krim_agent.storage.development_models import development_operations as dev_operations
from krim_agent.storage.development_models import development_processes as processes
from krim_agent.storage.models import runs, sessions, turns
from krim_agent.storage.sandbox_models import sandbox_operations, sandbox_projects
from krim_agent.storage.sandbox_models import sandbox_session_bindings as bindings
from krim_agent.tools.core import Invocation, ToolSpec
from krim_agent.tools.executor import ToolContext
from krim_agent.tools.pipeline import _CALL, _PRODUCER, CURRENT, _owns
from krim_agent.tools.project_names import LEGACY_PROJECT_NAMES, PROJECT_CAPABILITIES
from krim_agent.tools.session import SessionToolScope

if TYPE_CHECKING:
    from krim_agent.runtime.service import RunService
    from krim_agent.storage.sqlite import SQLiteStore

type JobKind = Literal["development", "sandbox"]
type Authority = Callable[[AsyncConnection, SessionToolScope, ToolSpec], Awaitable[None]]
type BeforeEffect = Callable[
    [AsyncConnection, SessionToolScope, Invocation, ToolSpec], Awaitable[None],
]
type DevelopmentStop = Callable[[ProcessRecord], Awaitable[RuntimeStatus | None]]
DevelopmentInspect = Callable[[ProcessRecord], Awaitable[Any]]

_CONTROL = frozenset({
    "dependency_capabilities", "dependency_status",
    "process_status", "read_output", "stop_process", "preview_status", "preview_stop",
    "preview_register", "browser_close", "sandbox_task_status", "sandbox_task_log",
    "sandbox_task_wait", "sandbox_task_cancel", "sandbox_project", "workspace_integrate",
    # These subagent tools read/request persisted patches, not project files.
    # Any resulting fixed action acquires its own ordinary project lease.
    "workspace_diff",
})
_READS = frozenset({
    "read", "list", "find", "search", "workspace_read", "workspace_search",
    "sandbox_read", "sandbox_list", "sandbox_find", "sandbox_search", "sandbox_preview_replace",
})
_COPY_LOCAL_TOOLS = frozenset({
    "shell", "read", "list", "find", "search", "write", "edit",
    "workspace_read", "workspace_search", "workspace_write", "command_run",
    "sandbox_read", "sandbox_list", "sandbox_find", "sandbox_search",
    "sandbox_preview_replace", "sandbox_write", "sandbox_mkdir",
    "sandbox_remove", "sandbox_patch", "sandbox_rename",
    "sandbox_command_run", "sandbox_task_start",
})


@dataclass
class _Effect:
    host: CollaborationResourceHost
    producer: Any
    invocation: Invocation
    spec: ToolSpec
    scope: SessionToolScope
    generation: int
    mode: Literal["shared", "exclusive"] | None
    isolated_copy_path: str = ""
    lease: ResourceLease | None = None
    active: bool = True


_EFFECT: ContextVar[_Effect | None] = ContextVar("krim-private-resource-effect", default=None)


@contextmanager
def producer_effect_context() -> Iterator[None]:
    """A new registered Run never borrows its spawning tool's effect context.

    Existing leases remain in the coordinator and still conflict normally. Only
    the task-local nesting marker is reset, at RunService's producer boundary.
    """
    token = _EFFECT.set(None)
    try:
        yield
    finally:
        _EFFECT.reset(token)


def _lease(row: Any) -> ResourceLease:
    claim = ResourceClaim.model_validate(row["claim"])
    if claim.owner_run_id != row["owner_run_id"]:
        raise ServiceError("facts_corrupt")
    return ResourceLease(id=row["id"], claim=claim, epoch=row["lease_epoch"],
                         expires_at=row["expires_at"], job_id=row["job_id"])


def _job(kind: JobKind, operation_id: str) -> str:
    value = kind + ":" + operation_id
    if kind not in {"development", "sandbox"} or not operation_id or len(value) > 128:
        raise ServiceError("invalid_input", 422)
    return value


class CollaborationResourceHost:
    """One instance per runtime/store; no second executor or process supervisor."""

    def __init__(
        self, store: SQLiteStore, runtime: RunService, *,
        resolve_principal: Callable[[str], PrincipalContext],
        authority: Authority | None = None,
        before_effect: BeforeEffect | None = None,
        canonicalize: ResourceCanonicalizer | None = None,
        development_stop: DevelopmentStop | None = None,
        development_inspect: DevelopmentInspect | None = None,
        lease_seconds: float = 120.0, poll_seconds: float = 0.05,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store, self.runtime = store, runtime
        self.resolve_principal, self.authority = resolve_principal, authority
        self.before_effect = before_effect
        self.registration, self.development_stop = canonicalize, development_stop
        self.development_inspect = development_inspect
        self.clock, self.closed = clock, False
        self._generation_lock = asyncio.Lock()
        self._generations: dict[str, tuple[Any, int]] = {}
        self.coordinator = DurableResourceCoordinator(
            store, authorize=self._authorize, canonicalize=self._canonicalize,
            legacy_busy=self._legacy_busy, fine_grained_project_locks=False,
            conflict_error=self._conflict_error,
            lease_seconds=lease_seconds, poll_seconds=poll_seconds, clock=clock,
        )

    def _producer(self, run_id: str, *, call: bool = False) -> Any:
        producer = _PRODUCER.get()
        if (self.closed or self.runtime.closed or producer is None
                or producer.service is not self.runtime or producer.run_id != run_id
                or not producer.active or producer.task.done()
                or self.runtime.tasks.get(run_id) is not producer.task
                or run_id in self.runtime._cancelled):
            raise ServiceError("permission_denied", 403)
        if call and not _owns(self.runtime, self.runtime.tasks):
            raise ServiceError("permission_denied", 403)
        return producer

    def _effect(self) -> _Effect:
        effect = _EFFECT.get()
        if effect is None or effect.host is not self or not effect.active:
            raise ServiceError("workspace_contract_required")
        if self._producer(effect.invocation.run_id, call=True) is not effect.producer:
            raise ServiceError("permission_denied", 403)
        call = _CALL.get()
        if (call is None or call.run_id != effect.invocation.run_id
                or call.call_id != effect.invocation.call_id):
            raise ServiceError("permission_denied", 403)
        effect.scope.check()
        return effect

    async def register_producer(self, run_id: str) -> int:
        """Call inside the real _producing scope; resume gets a persisted new epoch."""
        producer = self._producer(run_id)
        async with self._generation_lock:
            previous = self._generations.get(run_id)
            if previous is not None and previous[0] is producer:
                return previous[1]

            async def operation(conn: AsyncConnection) -> int:
                if self._producer(run_id) is not producer:
                    raise ServiceError("cancelled")
                run = (await conn.execute(select(runs).where(
                    runs.c.id == run_id,
                ))).mappings().first()
                if run is None or run["status"] != "running" or run["stop_requested"]:
                    raise ServiceError("run_closed")
                old = (await conn.execute(select(owners).where(
                    owners.c.run_id == run_id,
                ))).mappings().first()
                generation = 1 if old is None else old["producer_epoch"] + 1
                values = dict(producer_epoch=generation, cancelled=0, updated_at=self.clock())
                if old is None:
                    await conn.execute(insert(owners).values(run_id=run_id, **values))
                else:
                    await conn.execute(update(owners).where(
                        owners.c.run_id == run_id,
                    ).values(**values))
                    await conn.execute(update(requests).where(
                        requests.c.owner_run_id == run_id,
                        requests.c.status.in_(("held", "job")),
                    ).values(status="quarantined", updated_at=self.clock()))
                    await conn.execute(update(requests).where(
                        requests.c.owner_run_id == run_id, requests.c.status == "waiting",
                    ).values(status="cancelled", updated_at=self.clock()))
                if self._producer(run_id) is not producer:
                    raise ServiceError("cancelled")
                return generation

            async def confirm() -> int | None:
                # An unacknowledged generation is never guessed/reused.
                return None

            generation = await self.store.work_write(operation, confirm)
            if self._producer(run_id) is not producer:
                raise ServiceError("cancelled")
            self._generations[run_id] = producer, generation
            self.coordinator.changed.set()
            return generation

    async def _run_binding(self, conn: AsyncConnection, run_id: str) -> dict[str, Any]:
        row = (await conn.execute(select(
            sessions.c.id.label("session_id"), sessions.c.owner_id, sessions.c.workspace_id,
            sessions.c.status.label("session_status"), turns.c.id.label("turn_id"),
            runs.c.status.label("run_status"), runs.c.stop_requested,
        ).select_from(turns.join(sessions, turns.c.session_id == sessions.c.id)
                      .join(runs, turns.c.run_id == runs.c.id)).where(
                          runs.c.id == run_id,
                      ))).mappings().first()
        if row is None:
            from krim_agent.storage.sessions import child_run_owner

            child = await child_run_owner(conn, run_id)
            if child is None or child["owner_turn_id"] is None:
                raise ServiceError("workspace_contract_required")
            result = {**dict(child), "turn_id": child["owner_turn_id"]}
        else:
            result = dict(row)
        selected = (await conn.execute(select(bindings).where(
            bindings.c.session_id == result["session_id"],
        ))).mappings().first()
        if selected is not None and selected["principal_id"] != result["owner_id"]:
            raise ServiceError("facts_corrupt")
        result["project_id"] = selected["project_id"] if selected is not None else None
        return result

    async def _scope(
        self, conn: AsyncConnection, invocation: Invocation, spec: ToolSpec,
    ) -> SessionToolScope:
        producer = self._producer(invocation.run_id, call=True)
        bound = await self._run_binding(conn, invocation.run_id)
        if (bound["run_status"] != "running" or bound["stop_requested"]
                or bound["session_status"] != "open" or bound.get("root_stop_requested")
                or bound.get("tree_status", "open") != "open"):
            raise ServiceError("run_closed")
        actor = self.resolve_principal(bound["owner_id"])
        if actor.principal_id != bound["owner_id"]:
            raise ServiceError("permission_denied", 403)
        account = (await conn.execute(select(accounts).where(
            accounts.c.principal_id == actor.principal_id,
        ))).mappings().first()
        if account is None:
            if actor.principal_id != "local" or not actor.legacy:
                raise ServiceError("unauthorized", 401)
        elif (account["status"] != "active"
              or account["authorization_generation"] != actor.generation):
            raise ServiceError("unauthorized", 401)
        actor.member(bound["workspace_id"])

        def check() -> None:
            if (self._producer(invocation.run_id, call=True) is not producer
                    or self.resolve_principal(actor.principal_id) != actor):
                raise ServiceError("permission_denied", 403)

        scope = SessionToolScope(
            actor, bound["workspace_id"], bound["session_id"], bound["turn_id"],
            invocation.run_id, bound["project_id"], check,
        )
        if scope.project_id is not None:
            access = await resolve_project_access(conn, actor, scope.project_id)
            access.require()
            if access.workspace_id != scope.workspace_id:
                raise ServiceError("permission_denied", 403)
        if self.authority is not None:
            await self.authority(conn, scope, spec)
        check()
        return scope

    async def _authorize(self, claim: ResourceClaim, connection: AsyncConnection) -> None:
        conn = connection
        effect = self._effect()
        if (claim.owner_run_id != effect.invocation.run_id
                or claim.producer_epoch != effect.generation):
            raise ServiceError("permission_denied", 403)
        owner = (await conn.execute(select(owners).where(
            owners.c.run_id == claim.owner_run_id,
        ))).mappings().first()
        if (owner is None or owner["producer_epoch"] != claim.producer_epoch or owner["cancelled"]):
            raise ServiceError("cancelled")
        scope = await self._scope(conn, effect.invocation, effect.spec)
        if (scope.session_id, scope.project_id, scope.actor) != (
            effect.scope.session_id, effect.scope.project_id, effect.scope.actor,
        ):
            raise ServiceError("target_binding_changed")
        for lock in claim.locks:
            if (lock.resource.namespace != "project"
                    or lock.resource.resource_id != scope.project_id
                    or lock.resource.path != effect.isolated_copy_path):
                raise ServiceError("permission_denied", 403)
            access = await resolve_project_access(conn, scope.actor, lock.resource.resource_id)
            access.require(write=lock.mode == "exclusive")
        self._effect()

    async def _isolated_copy_path(
        self, conn: AsyncConnection, scope: SessionToolScope, spec: ToolSpec,
    ) -> str:
        """Return the managed isolated copy prefix for copy-local tools so isolated peers/subagents
        can execute concurrently without serializing on the shared project root (C-P2).
        """
        if scope.project_id is None or spec.source is not None:
            return ""
        name = LEGACY_PROJECT_NAMES.get(spec.name, spec.name)
        if name not in _COPY_LOCAL_TOOLS:
            return ""

        def _valid_copy(raw: Any) -> str:
            if (isinstance(raw, str) and raw.startswith(".krim/subagent-workspaces/")
                    and "\\" not in raw and ".." not in raw.split("/")):
                return raw.rstrip("/")
            return ""

        # 1. Check isolated collaboration peer segment (only once preparation is ready).
        from krim_agent.storage.collaboration_execution_models import execution_segments
        from krim_agent.storage.peer_workspace_models import peer_workspace_preparations

        seg = (await conn.execute(select(
            execution_segments.c.id, execution_segments.c.workspace,
        ).where(execution_segments.c.session_id == scope.session_id))).mappings().first()
        if seg is not None:
            ws = seg["workspace"]
            if isinstance(ws, dict) and ws.get("mode") == "isolated":
                prep = (await conn.execute(select(
                    peer_workspace_preparations.c.phase, peer_workspace_preparations.c.intent,
                ).where(
                    peer_workspace_preparations.c.segment_id == seg["id"],
                ))).mappings().first()
                if prep is not None and prep["phase"] == "ready":
                    directory = (
                        prep["intent"].get("assignment", {}).get("directory")
                        if isinstance(prep["intent"], dict) else None
                    )
                    return _valid_copy(directory)
            return ""

        # 2. Check isolated subagent child run (only once workspace_prepared is recorded).
        from krim_agent.storage.models import run_events
        from krim_agent.storage.subagent_models import subagent_child_runs

        child = (await conn.execute(select(
            subagent_child_runs.c.agent_id, subagent_child_runs.c.owner_session_id,
        ).where(subagent_child_runs.c.run_id == scope.run_id))).mappings().first()
        if child is not None:
            prepared_data = await conn.scalar(select(run_events.c.data).select_from(
                run_events.join(
                    subagent_child_runs, run_events.c.run_id == subagent_child_runs.c.run_id,
                )
            ).where(
                subagent_child_runs.c.agent_id == child["agent_id"],
                subagent_child_runs.c.owner_session_id == child["owner_session_id"],
                run_events.c.kind == "workspace_prepared",
            ).order_by(run_events.c.at.desc()).limit(1))
            if isinstance(prepared_data, dict):
                return _valid_copy(prepared_data.get("directory"))
        return ""

    async def _canonicalize(
        self, resource: ResourceKey, connection: AsyncConnection,
    ) -> ResourceKey:
        key, conn = resource, connection
        effect = self._effect()
        canonical = await self.registration(key, conn) if self.registration is not None else key
        if (canonical.namespace != "project" or canonical.resource_id != effect.scope.project_id
                or canonical.path != effect.isolated_copy_path):
            raise ServiceError("permission_denied", 403)
        project = await conn.scalar(select(sandbox_projects.c.project_id).where(
            sandbox_projects.c.project_id == canonical.resource_id,
        ))
        if project is None:
            raise ServiceError("not_found", 404)
        self._effect()
        return canonical

    async def _legacy_busy(self, resource: ResourceKey, connection: AsyncConnection) -> bool:
        return await SandboxLeaseBusy()(resource, connection)

    async def _conflict_error(
        self, claim: ResourceClaim, holder: Any, connection: AsyncConnection,
    ) -> str | None:
        job = holder["job_id"]
        if not isinstance(job, str) or not job.startswith("development:"):
            return None
        row = (await connection.execute(select(
            processes.c.lifecycle, processes.c.state, processes.c.project_id, processes.c.run_id,
        ).where(processes.c.operation_id == job.removeprefix("development:")))).mappings().first()
        if row is None:
            return None
        if (row["run_id"] != holder["owner_run_id"] or not any(
            lock.resource.namespace == "project" and lock.resource.resource_id == row["project_id"]
            for lock in claim.locks
        )):
            raise ServiceError("sandbox_cleanup_required")
        if (row["lifecycle"] == "project_service"
                and row["state"] in {"accepted", "running", "unknown"}):
            return "project_service_running"
        return None

    @staticmethod
    def _mode(spec: ToolSpec) -> Literal["shared", "exclusive"] | None:
        name = LEGACY_PROJECT_NAMES.get(spec.name, spec.name)
        if spec.source is not None:
            return "exclusive"  # external hints alone cannot establish read-only behavior
        if name in _CONTROL or name == "write_stdin":
            return None
        if name in _READS:
            return "shared"
        if name in PROJECT_CAPABILITIES or name in {
            "workspace_integrate", "workspace_write", "command_run", "sandbox_write",
            "sandbox_mkdir", "sandbox_remove", "sandbox_patch", "sandbox_rename",
            "sandbox_command_run", "sandbox_task_start",
        }:
            return "exclusive"
        if spec.capability in {"session_read", "session_state", "session_write"}:
            return None
        return "shared" if spec.risk == "read" else "exclusive"

    async def _before_effect(self, effect: _Effect) -> None:
        before = self.before_effect
        if (before is None or effect.scope.project_id is None
                or effect.mode == "shared" and effect.spec.risk == "read"):
            return

        async def write(conn: AsyncConnection) -> bool:
            scope = await self._scope(conn, effect.invocation, effect.spec)
            await before(conn, scope, effect.invocation, effect.spec)
            scope.check()
            return True

        async def confirm() -> bool | None:
            # Losing the write response grants no permission to execute an effect.
            return None

        await self.store.work_write(write, confirm)

    @asynccontextmanager
    async def effect_scope(
        self, invocation: Invocation, spec: ToolSpec, parameters: BaseModel, context: ToolContext,
    ) -> AsyncIterator[None]:
        parent = _EFFECT.get()
        if parent is not None and (parent.host is not self or not parent.active
                                   or parent.lease is not None or parent.mode is not None):
            raise ServiceError("self_wait")
        producer = self._producer(invocation.run_id, call=True)
        call = _CALL.get()
        if (call is None or call.invocation != invocation
                or spec.fingerprint != invocation.tool_hash):
            raise ServiceError("tool_binding_changed")
        if context.startup_gate is not None and context.startup_gate.gate is not None:
            raise ServiceError("self_wait")
        generation = await self.register_producer(invocation.run_id)

        async def read(conn: AsyncConnection) -> tuple[SessionToolScope, str]:
            resolved_scope = await self._scope(conn, invocation, spec)
            copy_path = await self._isolated_copy_path(conn, resolved_scope, spec)
            return resolved_scope, copy_path

        scope, isolated_copy_path = await self.store.work_read(read)
        mode = self._mode(spec)
        if (scope.project_id is None and spec.source is None
                and spec.capability in {"read", "write", "search", "command"}):
            raise ServiceError("workspace_contract_required")
        effect = _Effect(
            self, producer, invocation, spec, scope, generation, mode,
            isolated_copy_path=isolated_copy_path,
        )
        token = _EFFECT.set(effect)
        try:
            if scope.project_id is None or mode is None:
                if LEGACY_PROJECT_NAMES.get(spec.name, spec.name) == "write_stdin":
                    process_id = getattr(parameters, "process_id", None)
                    if not isinstance(process_id, str):
                        raise ServiceError("invalid_input", 422)
                    async def process_operation(conn: AsyncConnection) -> str:
                        value = await conn.scalar(select(processes.c.operation_id).where(
                            processes.c.process_id == process_id,
                        ))
                        if value is None:
                            raise ServiceError("not_found", 404)
                        return str(value)
                    operation_id = await self.store.work_read(process_operation)
                    await self.check_job(kind="development", operation_id=operation_id, write=True)
                await self._before_effect(effect)
                yield
                return
            locks = (ResourceLock(resource=ResourceKey(
                namespace="project", resource_id=scope.project_id, path=isolated_copy_path,
            ), mode=mode),)
            timeout = context.timeout
            rejected: BaseException | None = None
            attempt = 0
            while True:
                key_payload: dict[str, Any] = {
                    "run": invocation.run_id,
                    "call": invocation.call_id,
                }
                if attempt > 0:
                    key_payload["retry"] = attempt
                claim = ResourceClaim(
                    request_key="effect-" + fingerprint(key_payload),
                    owner_run_id=invocation.run_id,
                    producer_epoch=generation,
                    locks=locks,
                )
                acquire_cm = self.coordinator.acquire(claim, timeout=timeout)
                try:
                    lease = await acquire_cm.__aenter__()
                except ServiceError as error:
                    if error.code == "self_wait" and attempt == 0:
                        released = await self.reconcile_run(invocation.run_id, probe=True)
                        if released > 0:
                            attempt += 1
                            continue
                    raise
                try:
                    effect.lease = lease
                    try:
                        await self._sandbox_predispatch(effect, parameters, context)
                        await self._before_effect(effect)
                    except BaseException as error:
                        # The host has not yielded to ToolExecutor: no executor was
                        # dispatched. Exit the coordinator normally, then propagate
                        # the rejection outside it. An exception after our yield
                        # remains unknown even if no job was transferred.
                        rejected = error
                    else:
                        try:
                            yield
                        except BaseException as error:
                            native_read = (
                                spec.source is None
                                and mode == "shared"
                                and LEGACY_PROJECT_NAMES.get(spec.name, spec.name) in _READS
                                and spec.risk == "read"
                            )
                            if (native_read and isinstance(error, ServiceError)
                                    and effect.lease is not None and effect.lease.job_id is None):
                                # A completed native read's ServiceError cannot hide
                                # a surviving writer. Release its read lease normally,
                                # then propagate the unchanged failure to the executor.
                                # Cancellation, external tools and all writers retain
                                # the original quarantine semantics.
                                await settled(self.coordinator.complete_read(effect.lease))
                                rejected = error
                            else:
                                if effect.lease is not None and effect.lease.job_id is not None:
                                    await settled(self._quarantine(effect.lease))
                                raise
                except BaseException as exc:
                    if not await acquire_cm.__aexit__(type(exc), exc, exc.__traceback__):
                        raise
                else:
                    await acquire_cm.__aexit__(None, None, None)
                break
            if rejected is not None:
                raise rejected
        finally:
            effect.active = False
            _EFFECT.reset(token)

    async def _sandbox_predispatch(
        self, effect: _Effect, parameters: BaseModel, context: ToolContext,
    ) -> None:
        """Reject stale native sandbox requests after queueing, before dispatch.

        This check is not a substitute for the sandbox's own atomic reserve.
        Only its exact native bound executor/typed parameters are recognized;
        external tools, aliases and arbitrary executors receive no exemption.
        """
        from krim_agent.sandbox.command import SandboxCommand
        from krim_agent.sandbox.file_models import DirectoryCreate, FilePatch, FileRename
        from krim_agent.sandbox.operations import SandboxOperations, SessionCommandScope
        from krim_agent.sandbox.service import SandboxService

        scope = CURRENT.get()
        executor = effect.spec.scoped_executor
        if (effect.spec.source is not None or not isinstance(scope, SessionCommandScope)
                or not isinstance(context.scope, SessionCommandScope)
                or scope != replace(context.scope, invocation=effect.invocation)
                or type(scope.operations) is not SandboxOperations
                or getattr(executor, "__self__", None) is not scope.operations
                or getattr(executor, "__func__", None) is not SandboxOperations.execute):
            return
        service = scope.operations.service
        if (type(service) is not SandboxService or service.store is not self.store
                or service.closed or scope.actor != effect.scope.actor
                or scope.session_id != effect.scope.session_id
                or scope.workspace_id != effect.scope.workspace_id
                or scope.project_id != effect.scope.project_id):
            return
        canonical = scope.operations.registry().get(effect.spec.name)
        if (canonical.fingerprint != effect.spec.fingerprint
                or canonical.parameters is not effect.spec.parameters
                or canonical.scoped_executor != executor
                or effect.spec.parameters is not type(parameters)
                or not isinstance(parameters, (SandboxCommand, DirectoryCreate,
                                               FilePatch, FileRename))):
            return
        values = scope.operations.selected(scope, parameters)
        if values.project_id != effect.scope.project_id:
            raise ServiceError("target_binding_changed")
        operation_key = "command:" + fingerprint({
            "run": effect.invocation.run_id, "call": effect.invocation.call_id,
        })

        async def read(conn: AsyncConnection) -> None:
            # Preserve the native reserve's ordering: existing intent replay,
            # payload conflicts and authorization generation are handled there,
            # before checking the current project's generation for new intents.
            existing = await conn.scalar(select(sandbox_operations.c.operation_id).where(
                sandbox_operations.c.principal_id == scope.actor.principal_id,
                sandbox_operations.c.request_key == operation_key,
            ))
            if existing is not None:
                return
            project = (await conn.execute(select(sandbox_projects).where(
                sandbox_projects.c.project_id == effect.scope.project_id,
            ))).mappings().first()
            if project is None:
                raise ServiceError("not_found", 404)
            if (project["principal_id"] != scope.actor.principal_id
                    or project["workspace_id"] != scope.workspace_id):
                return  # Preserve native owner/workspace errors at dispatch.
            if project["generation"] != values.expected_generation:
                raise ServiceError("input_revision_conflict")

        await self.store.work_read(read)

    async def _operation(
        self, conn: AsyncConnection, kind: JobKind, operation_id: str,
    ) -> tuple[str, str, str, str]:
        if kind == "development":
            row = (await conn.execute(select(dev_operations).where(
                dev_operations.c.operation_id == operation_id,
            ))).mappings().first()
            if row is None:
                raise ServiceError("not_found", 404)
            identity = OperationIdentity.model_validate_json(encoded(row["identity"]))
            receipt = OperationReceipt.model_validate_json(encoded(row["receipt"]))
            if (identity != receipt.identity or identity.operation_id != operation_id
                    or identity.ownership.run_id != row["run_id"]
                    or identity.ownership.session_id != row["session_id"]
                    or identity.ownership.owner_id != row["owner_id"]
                    or identity.environment.project_id != row["project_id"]
                    or identity.environment.environment_id != row["environment_id"]
                    or row["command_digest"] is None):
                raise ServiceError("facts_corrupt")
            return row["run_id"], row["project_id"], row["session_id"], identity.call_id
        row = (await conn.execute(select(sandbox_operations).where(
            sandbox_operations.c.operation_id == operation_id,
        ))).mappings().first()
        if row is None:
            raise ServiceError("not_found", 404)
        intent = row["result"]
        if (row["kind"] != "command" or not isinstance(intent, dict)
                or intent.get("project_id") != row["project_id"]
                or not isinstance(intent.get("run_id"), str)
                or not isinstance(intent.get("call_id"), str)):
            raise ServiceError("facts_corrupt")
        bound = await self._run_binding(conn, intent["run_id"])
        if (bound["owner_id"] != row["principal_id"]
                or intent.get("session_id", bound["session_id"]) != bound["session_id"]):
            raise ServiceError("facts_corrupt")
        project = (await conn.execute(select(sandbox_projects).where(
            sandbox_projects.c.project_id == row["project_id"],
        ))).mappings().one()
        if (project["environment_id"] != intent.get("environment_id")
                or project["workspace_id"] != bound["workspace_id"]
                or project["principal_id"] != row["principal_id"]):
            raise ServiceError("facts_corrupt")
        expected = {
            "run": intent["run_id"], "call": intent["call_id"],
            "tool_hash": intent.get("tool_hash"), "command": intent.get("command"),
            "runtime": {"image": intent.get("image"),
                        "fingerprint": intent.get("runtime_fingerprint")},
        }
        if intent.get("background") is True:
            expected["background"] = True
        if (not isinstance(intent.get("command"), dict)
                or intent["command"].get("project_id") != row["project_id"]
                or row["request_hash"] != fingerprint(expected)
                or row["request_key"] != "command:" + fingerprint({
                    "run": intent["run_id"], "call": intent["call_id"],
                })):
            raise ServiceError("facts_corrupt")
        return intent["run_id"], row["project_id"], bound["session_id"], intent["call_id"]

    async def bind_job(self, *, kind: JobKind, operation_id: str) -> ResourceLease:
        effect = self._effect()
        lease = effect.lease
        if lease is None or effect.mode != "exclusive":
            raise ServiceError("workspace_contract_required")
        job = _job(kind, operation_id)
        async def read(conn: AsyncConnection) -> None:
            run_id, project, session, call = await self._operation(conn, kind, operation_id)
            if (run_id, project, session, call) != (
                effect.invocation.run_id, effect.scope.project_id,
                effect.scope.session_id, effect.invocation.call_id,
            ):
                raise ServiceError("permission_denied", 403)
        await self.store.work_read(read)
        if lease.job_id is not None:
            if lease.job_id != job:
                raise ServiceError("self_wait")
            await self.coordinator.check(lease)
            return lease
        async def transfer() -> ResourceLease:
            effect.lease = await self.coordinator.transfer_to_job(lease, job_id=job)
            return effect.lease
        # Join the durable transition even if the launching caller is cancelled.
        return await settled(transfer())

    async def _quarantine(self, lease: ResourceLease) -> None:
        async def operation(conn: AsyncConnection) -> bool:
            await conn.execute(update(requests).where(
                requests.c.id == lease.id, requests.c.lease_epoch == lease.epoch,
                requests.c.status.in_(("held", "job")),
            ).values(status="quarantined", updated_at=self.clock()))
            return True
        async def confirm() -> bool | None:
            row = await self.coordinator.inspect(lease.id)
            return True if row["status"] in {"quarantined", "released"} else None
        await self.store.work_write(operation, confirm)
        self.coordinator.changed.set()

    async def _jobs(
        self, *, job: str | None = None, run_id: str | None = None,
    ) -> list[ResourceLease]:
        async def read(conn: AsyncConnection) -> list[ResourceLease]:
            statement = select(requests).where(requests.c.status.in_(("job", "quarantined")))
            if job is not None:
                statement = statement.where(requests.c.job_id == job)
            if run_id is not None:
                statement = statement.where(requests.c.owner_run_id == run_id)
            return [_lease(row) for row in (await conn.execute(statement)).mappings().all()
                    if row["job_id"] is not None]
        return await self.store.work_read(read)

    @staticmethod
    def _matches(lease: ResourceLease, run_id: str, project_id: str) -> None:
        if (lease.claim.owner_run_id != run_id or len(lease.claim.locks) != 1
                or lease.claim.locks[0].resource != ResourceKey(
                    namespace="project", resource_id=project_id,
                ) or lease.claim.locks[0].mode != "exclusive"):
            raise ServiceError("facts_corrupt")

    async def _development(self, conn: AsyncConnection, operation_id: str) -> ProcessRecord:
        run_id, project, session, _call = await self._operation(conn, "development", operation_id)
        row = (await conn.execute(select(processes).where(
            processes.c.operation_id == operation_id,
        ))).mappings().first()
        if row is None:
            raise ServiceError("not_found", 404)
        record = _process_record(row)
        operation = (await conn.execute(select(dev_operations).where(
            dev_operations.c.operation_id == operation_id,
        ))).mappings().one()
        environment = (await conn.execute(select(environments).where(
            environments.c.environment_id == row["environment_id"],
        ))).mappings().first()
        if (environment is None or environment["project_id"] != project
                or environment["owner_id"] != row["owner_id"]
                or (record.request.ownership.run_id, record.request.environment.project_id,
                    record.request.ownership.session_id) != (run_id, project, session)
                or record.request_digest != operation["command_digest"]):
            raise ServiceError("facts_corrupt")
        candidates = [environment["record"], environment["previous_record"]]
        expected = environment_binding(record.request.environment)
        if not any(isinstance(item, dict) and isinstance(item.get("environment"), dict)
                   and tuple(item["environment"].get(key) for key in (
                       "owner_id", "project_id", "environment_id", "generation",
                   )) == expected for item in candidates):
            raise ServiceError("facts_corrupt")
        identity = OperationIdentity.model_validate_json(encoded(operation["identity"]))
        if (environment_binding(identity.environment) != expected
                or identity.ownership != record.request.ownership):
            raise ServiceError("facts_corrupt")
        bound = await self._run_binding(conn, run_id)
        if bound["session_id"] != session or bound["owner_id"] != row["owner_id"]:
            raise ServiceError("facts_corrupt")
        return record

    @staticmethod
    def _proof(record: ProcessRecord) -> dict[str, Any]:
        return {
            "kind": "development", "operation_id": record.request.operation_id,
            "process_id": record.handle.process_id, "execution_id": record.execution_id,
            "request_digest": record.request_digest, "run_id": record.request.ownership.run_id,
            "session_id": record.request.ownership.session_id,
            "project_id": record.request.environment.project_id,
            "environment": record.request.environment.model_dump(exclude={"state"}),
        }

    async def reconcile_development(
        self, record: ProcessRecord, *, stopped: RuntimeStatus | None = None,
        probe: bool = False,
    ) -> bool:
        """Verify ledger/proof only unless a lock-free caller explicitly enables I/O.

        on_saved may run under ProjectLocks: it must use the default probe=False.
        A trusted on_stopped callback supplies its existing RuntimeStatus instead
        of reacquiring backend locks to inspect the same execution again.
        """
        operation_id = record.request.operation_id
        async def read(conn: AsyncConnection) -> tuple[ProcessRecord, bool]:
            current = await self._development(conn, operation_id)
            if (current.request != record.request or current.execution_id != record.execution_id
                    or current.handle.process_id != record.handle.process_id
                    or record.revision > current.revision):
                raise ServiceError("input_revision_conflict")
            event = await conn.scalar(select(proofs.c.proof).where(
                proofs.c.run_id == current.request.ownership.run_id,
                proofs.c.job_id == _job("development", operation_id),
            ))
            if event is not None and event != self._proof(current):
                raise ServiceError("facts_corrupt")
            return current, event is not None
        current, proven = await self.store.work_read(read)
        leases = await self._jobs(job=_job("development", operation_id))
        for lease in leases:
            self._matches(
                lease, current.request.ownership.run_id, current.request.environment.project_id,
            )
        terminal = current.handle.state in {"exited", "cancelled", "failed"}
        if not terminal or current.execution_id is None:
            if current.handle.state == "unknown" or terminal:
                for lease in leases:
                    await self._quarantine(lease)
            return False
        if not proven:
            if probe and stopped is None and self.development_stop is not None:
                stopped = await self.development_stop(current)
            if (stopped is None or stopped.state != "exited"
                    or stopped.execution_id != current.execution_id
                    or current.handle.exit_code is not None
                    and current.handle.exit_code != stopped.exit_code):
                for lease in leases:
                    await self._quarantine(lease)
                return False
            await self._save_proof(current)
        for lease in leases:
            await self.coordinator.complete_job(lease, stopped=True)
        return True

    async def _save_proof(self, record: ProcessRecord) -> None:
        proof = self._proof(record)
        job_id = _job("development", record.request.operation_id)
        run_id = record.request.ownership.run_id
        async def operation(conn: AsyncConnection) -> bool:
            current = await self._development(conn, record.request.operation_id)
            if (self._proof(current) != proof
                    or current.handle.state not in {"exited", "cancelled", "failed"}):
                raise ServiceError("input_revision_conflict")
            existing = (await conn.execute(select(proofs).where(
                proofs.c.job_id == job_id,
            ))).mappings().first()
            if existing is not None:
                if existing["run_id"] != run_id or existing["proof"] != proof:
                    raise ServiceError("facts_corrupt")
                return True
            await conn.execute(insert(proofs).values(
                job_id=job_id, run_id=run_id, proof=proof, created_at=self.clock(),
            ))
            return True
        async def confirm() -> bool | None:
            async def read(conn: AsyncConnection) -> bool | None:
                data = await conn.scalar(select(proofs.c.proof).where(
                    proofs.c.run_id == run_id, proofs.c.job_id == job_id,
                ))
                return True if data == proof else None
            return await self.store.work_read(read)
        await self.store.work_write(operation, confirm)

    async def reconcile_sandbox(self, operation_id: str) -> bool:
        async def read(conn: AsyncConnection) -> tuple[str, str, bool, bool]:
            run_id, project, _session, _call = await self._operation(conn, "sandbox", operation_id)
            row = (await conn.execute(select(sandbox_operations).where(
                sandbox_operations.c.operation_id == operation_id,
            ))).mappings().one()
            receipt = row["result"].get("receipt")
            project_row = (await conn.execute(select(sandbox_projects).where(
                sandbox_projects.c.project_id == project,
            ))).mappings().one()
            clean = (row["status"] == "completed" and isinstance(receipt, dict)
                     and receipt.get("cleanup") == "clean"
                     and receipt.get("operation_id") == operation_id
                     and receipt.get("project_id") == project
                     and type(receipt.get("generation")) is int
                     and project_row["generation"] >= receipt["generation"]
                     and project_row["lease_id"] != operation_id)
            unknown = row["status"] == "unknown" or (
                row["status"] == "completed" and not clean
            )
            return run_id, project, clean, unknown
        run_id, project, clean, row_unknown = await self.store.work_read(read)
        leases = await self._jobs(job=_job("sandbox", operation_id))
        for lease in leases:
            self._matches(lease, run_id, project)
            if clean:
                await self.coordinator.complete_job(lease, stopped=True)
            elif row_unknown:
                await self._quarantine(lease)
        return clean

    async def check_job(
        self, *, kind: JobKind, operation_id: str, write: bool = True,
    ) -> ResourceLease:
        effect = self._effect()
        job = _job(kind, operation_id)
        async def operation(conn: AsyncConnection) -> tuple[ResourceLease | None, str | None]:
            scope = await self._scope(conn, effect.invocation, effect.spec)
            run_id, project, _session, _call = await self._operation(conn, kind, operation_id)
            if kind == "development":
                record = await self._development(conn, operation_id)
                if (record.request.authorization.actor_id != scope.actor.principal_id
                        or record.request.authorization.actor_generation != scope.actor.generation
                        or record.handle.state != "running"):
                    raise ServiceError("permission_denied", 403)
            if scope.project_id != project:
                raise ServiceError("permission_denied", 403)
            access = await resolve_project_access(conn, scope.actor, project)
            access.require(write=write)
            found = (await conn.execute(select(requests).where(
                requests.c.job_id == job, requests.c.status.in_(("job", "quarantined")),
            ))).mappings().all()
            if len(found) != 1:
                raise ServiceError("sandbox_cleanup_required")
            row = found[0]
            lease = _lease(row)
            self._matches(lease, run_id, project)
            owner = (await conn.execute(select(owners).where(
                owners.c.run_id == run_id,
            ))).mappings().one()
            owner_run = (await conn.execute(select(runs).where(
                runs.c.id == run_id,
            ))).mappings().one()
            if (owner_run["stop_requested"] or owner_run["status"] != "running"
                    or row["expires_at"] <= self.clock() or owner["cancelled"]) or (
                owner["producer_epoch"] != lease.claim.producer_epoch
            ):
                await conn.execute(update(requests).where(requests.c.id == lease.id).values(
                    status="quarantined", updated_at=self.clock(),
                ))
                return None, "sandbox_cleanup_required"
            if row["status"] != "job":
                return None, "sandbox_cleanup_required"
            return lease, None
        async def confirm() -> tuple[ResourceLease | None, str | None] | None:
            return None
        lease, code = await self.store.work_write(operation, confirm)
        if code is not None or lease is None:
            raise ServiceError(code or "sandbox_cleanup_required")
        return lease

    async def reconcile_run(self, run_id: str, *, probe: bool = False) -> int:
        """Reconcile committed ledgers; enable backend probes only outside project locks."""
        completed = 0
        for lease in await self._jobs(run_id=run_id):
            assert lease.job_id is not None
            kind, separator, operation_id = lease.job_id.partition(":")
            if not separator:
                continue
            try:
                if kind == "development":
                    async def read(
                        conn: AsyncConnection, operation_id: str = operation_id,
                    ) -> ProcessRecord:
                        return await self._development(conn, operation_id)
                    record = await self.store.work_read(read)
                    if (
                        probe
                        and record.handle.state in {"accepted", "running"}
                        and self.development_inspect is not None
                    ):
                        await self.development_inspect(record)
                        record = await self.store.work_read(read)
                        if not await self._jobs(job=_job("development", operation_id)):
                            completed += 1
                            continue
                    completed += await self.reconcile_development(record, probe=probe)
                elif kind == "sandbox":
                    completed += await self.reconcile_sandbox(operation_id)
            except ServiceError as error:
                if error.code == "storage_unavailable":
                    raise
                await self._quarantine(lease)
        return completed

    async def recover(self) -> dict[str, int]:
        if self.closed:
            raise ServiceError("closed")
        if any(not task.done() for task in self.runtime.tasks.values()):
            raise ServiceError("self_wait")
        self._generations.clear()
        async def stale_waiters(conn: AsyncConnection) -> bool:
            await conn.execute(update(requests).where(
                requests.c.status == "waiting",
            ).values(status="cancelled", updated_at=self.clock()))
            await conn.execute(update(owners).values(cancelled=1, updated_at=self.clock()))
            return True
        async def confirm() -> bool | None:
            return None
        await self.store.work_write(stale_waiters, confirm)
        quarantined = await self.coordinator.recover()
        leases = await self._jobs()
        released = 0
        for run_id in {lease.claim.owner_run_id for lease in leases}:
            released += await self.reconcile_run(run_id, probe=True)
        return {"quarantined": quarantined, "reconciled": released}

    async def on_stopping(self, run_id: str) -> None:
        await self.coordinator.cancel_owner(run_id)

    async def on_cancelled(self, run_id: str) -> None:
        await self.coordinator.cancel_owner(run_id)
        self._generations.pop(run_id, None)
        await self.reconcile_run(run_id)

    async def on_settled(self, run_id: str, status: str, code: str | None) -> None:
        await self.coordinator.cancel_owner(run_id)
        await self.reconcile_run(run_id)

    async def close(self) -> None:
        if self.closed:
            return
        if any(not task.done() for task in self.runtime.tasks.values()):
            raise ServiceError("self_wait")
        for run_id in {lease.claim.owner_run_id for lease in await self._jobs()}:
            await self.reconcile_run(run_id, probe=True)
        self.closed = True
        self._generations.clear()
        await self.coordinator.close()
