"""Host-owned peer workspace verification and switching gates.

The callbacks in this module borrow a caller-owned SQLite connection. They do
not start runs, acquire the store lock, or perform filesystem I/O in a DB
transaction. Filesystem/process inspection lives in ``inspect_preparation`` and
runs outside SQLite transactions.
"""
from __future__ import annotations

import time
from contextvars import ContextVar
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Literal, cast

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from krim_agent.collaboration.contracts import DeliveryClaim, GrantContext, WorkspaceBinding
from krim_agent.collaboration.execution import phases
from krim_agent.collaboration.execution.phases import current_executions, phase_history
from krim_agent.contracts import TERMINAL, ServiceError, encoded, fingerprint, parse_json
from krim_agent.storage.collaboration_execution_models import (
    execution_segments,
    execution_threads,
)
from krim_agent.storage.collaboration_models import (
    collab_agents,
    collab_conversations,
    collab_members,
)
from krim_agent.storage.collaboration_resource_models import collaboration_resource_requests
from krim_agent.storage.development_models import (
    development_environments,
    development_operations,
    development_processes,
)
from krim_agent.storage.models import run_events, runs, turns
from krim_agent.storage.subagent_models import subagent_child_runs

if TYPE_CHECKING:
    from krim_agent.collaboration.execution.workspace_contracts import (
        PeerPreparationEvidence,
        PeerWorkspaceAction,
        PeerWorkspaceIntent,
    )

Operation = Literal["read", "select", "prepare", "collect", "integrate", "discard"]
_BOOTSTRAP = "bootstrap-"
_BOOTSTRAP_OPERATION = "op-bootstrap-"
_RESULT_FORMAT = "isolated-bootstrap-result/1"
# A terminal bootstrap may only be certified by an explicitly authorized live
# recovery task. The ordinary producer path never consumes this permit.
_TERMINAL_REPAIR: ContextVar[tuple[Any, str, str, int] | None] = ContextVar(
    "peer-terminal-workspace-repair", default=None,
)


def _contracts() -> tuple[Any, Any]:
    try:
        from krim_agent.collaboration.execution.workspace_contracts import (
            PeerPreparationEvidence,
            PeerWorkspaceIntent,
        )
    except ImportError:
        raise ServiceError("workspace_contract_required") from None
    return PeerPreparationEvidence, PeerWorkspaceIntent


def _peer_tables() -> tuple[Any, Any]:
    try:
        from krim_agent.storage.peer_workspace_models import (
            peer_workspace_actions,
            peer_workspace_preparations,
        )
    except ImportError:
        raise ServiceError("workspace_contract_required") from None
    return peer_workspace_preparations, peer_workspace_actions


def _preparations_table() -> Any:
    return _peer_tables()[0]


def _bootstrap_command(directory: str, intent: Any = None) -> str:
    from krim_agent.subagents.isolated_bootstrap import bootstrap_command
    from krim_agent.subagents.providers.process import workspace_prepare_options
    from krim_agent.subagents.workspace import WorkspaceLimits

    options = (WorkspaceLimits().copy_bounds() if intent is None else workspace_prepare_options(
        intent.assignment, intent.baseline,
    ))
    return bootstrap_command(directory, options)


def _shell_fingerprint(target: Any) -> str:
    """Exact fingerprint of the run's frozen, unprojected shell definition."""
    if not isinstance(target, dict):
        raise ServiceError("facts_corrupt")
    for entry in target.get("tools", []):
        if isinstance(entry, dict) and entry.get("name") == "shell":
            return fingerprint(entry)
    raise ServiceError("facts_corrupt")


def _request_digest(shell_fingerprint: str, directory: str, intent: Any = None) -> str:
    return fingerprint({
        "name": "shell",
        "args": {"command": _bootstrap_command(directory, intent), "wait_seconds": 20},
        "tool_hash": shell_fingerprint,
    })


def _verified_manifest(events: Any, raw_receipt: Any) -> dict[str, Any]:
    """Use the bootstrap's exact result/identity validation on transaction rows."""
    from krim_agent.contracts import ToolObservation
    from krim_agent.development.contracts import OperationReceipt
    from krim_agent.subagents.isolated_bootstrap import (
        _persisted_result,
        _verified_result,
        _verify_result_evidence,
    )
    from krim_agent.subagents.workspace import WorkspaceLimits

    receipt = OperationReceipt.model_validate(raw_receipt)
    if (receipt.state != "completed"
            or receipt.result_ref != receipt.identity.call_id):
        raise ServiceError("facts_corrupt")
    records = [SimpleNamespace(kind=row["kind"], data=row["data"]) for row in events]
    evidence = _persisted_result(records, receipt)
    if evidence is not None:
        manifest = _verify_result_evidence(evidence, receipt, records)
    else:
        end = next((row for row in reversed(records) if row.kind == "tool_end"
                    and row.data.get("call_id") == receipt.identity.call_id), None)
        if end is None:
            raise ServiceError("facts_corrupt")
        observed = ToolObservation.model_validate(end.data)
        if (observed.name != "shell" or observed.status != "ok"
                or observed.result_available is not True):
            raise ServiceError("facts_corrupt")
        manifest = _verified_result(observed.value)
    count_bound = WorkspaceLimits().max_copy_files
    if manifest.get("version") == 2 and manifest.get("baseline_source") == "parent_snapshot":
        count_bound = 100000
    if (manifest.get("truncated") is not False or manifest.get("skipped") != 0
            or type(manifest.get("copied")) is not int
            or not 0 <= manifest["copied"] <= count_bound):
        raise ServiceError("workspace_contract_required")
    return manifest


def _intent_view(raw: Any, *, phase: str, run_id: Any) -> SimpleNamespace:
    """Rebuild the persisted intent without importing the R3 contract module."""
    from krim_agent.subagents.workspace import WorkspaceAssignment, WorkspaceBaseline

    if not isinstance(raw, dict):
        raise ServiceError("facts_corrupt")
    return SimpleNamespace(
        preparation_id=raw.get("preparation_id"),
        segment_id=raw.get("segment_id"),
        agent_id=raw.get("agent_id"),
        workspace_agent_id=raw.get("workspace_agent_id"),
        grant_context_key=raw.get("grant_context_key"),
        assignment=WorkspaceAssignment.model_validate(raw.get("assignment")),
        baseline=WorkspaceBaseline.model_validate_json(encoded(raw.get("baseline"))),
        phase=phase,
        run_id=run_id,
    )


class PeerWorkspaceHost:
    """Host callbacks used by peer workspace selection and execution."""

    def __init__(self, collaboration: Any) -> None:
        self.collaboration = collaboration
        self.application = collaboration.application
        self.store = collaboration.store
        self.authorizer = collaboration.authorizer

    async def source_reader(self, scope: Any) -> Any:
        """The same authorized file surface used by native development reads.

        No local path is exposed. Each read/list rechecks the persisted peer
        scope, grant, ready preparation and frozen development environment.
        The caller separately binds a parent prefix with WorkspaceViewPort.
        """
        from krim_agent.collaboration.execution.workspace import PeerBaselineReader

        execution = getattr(self.collaboration, "execution", None)
        sandbox = getattr(self.application, "sandbox", None)
        if execution is None or sandbox is None or scope.project_id is None:
            raise ServiceError("workspace_contract_required")

        async def check() -> None:
            await execution.authorize_scope(scope)
            scope.check()

        await check()
        return PeerBaselineReader(
            sandbox, scope.actor, project_id=scope.project_id, check=check,
        )

    async def _conversation_agent(
        self,
        conn: AsyncConnection,
        grant: GrantContext,
        conversation_id: str,
        agent_id: str,
        operation: str,
    ) -> None:
        if grant.output_audience.conversation_id != conversation_id:
            raise ServiceError("permission_denied", 403)
        await self.authorizer.recheck(grant, connection=conn)
        if grant.project_id is None and operation in {"prepare", "collect", "integrate", "discard"}:
            raise ServiceError("permission_denied", 403)
        conversation = (await conn.execute(select(collab_conversations).where(
            collab_conversations.c.id == conversation_id,
            collab_conversations.c.workspace_id == grant.workspace_id,
            collab_conversations.c.owner_id == grant.owner_id,
        ))).mappings().first()
        if conversation is None:
            raise ServiceError("not_found", 404)
        agent = (await conn.execute(select(collab_agents).where(
            collab_agents.c.id == agent_id,
            collab_agents.c.workspace_id == grant.workspace_id,
            collab_agents.c.status != "archived",
        ))).mappings().first()
        if agent is None:
            raise ServiceError("permission_denied", 403)
        member = (await conn.execute(select(collab_members).where(
            collab_members.c.conversation_id == conversation_id,
            collab_members.c.participant_id == agent_id,
            collab_members.c.kind == "agent",
            collab_members.c.status != "left",
        ))).mappings().first()
        if member is None:
            raise ServiceError("permission_denied", 403)

    async def check_workspace(
        self,
        conn: AsyncConnection,
        grant: GrantContext,
        conversation_id: str,
        agent_id: str,
        operation: Operation,
    ) -> None:
        if operation not in {"read", "select", "prepare", "collect", "integrate", "discard"}:
            raise ServiceError("invalid_input", 422)
        await self._conversation_agent(conn, grant, conversation_id, agent_id, operation)
        if operation == "select":
            # Selection is owner-managed across grant revisions. An older
            # authorized sender's active delivery cannot be bypassed by a new grant.
            active = await conn.scalar(select(current_executions.c.delivery_id).join(
                execution_segments,
                current_executions.c.segment_id == execution_segments.c.id,
            ).join(execution_threads,
                   execution_segments.c.thread_id == execution_threads.c.id).where(
                execution_threads.c.conversation_id == conversation_id,
                execution_threads.c.agent_id == agent_id,
                current_executions.c.status == "active",
            ).limit(1))
            preparing = await conn.scalar(select(execution_threads.c.id).where(
                execution_threads.c.conversation_id == conversation_id,
                execution_threads.c.agent_id == agent_id,
                execution_threads.c.preparing_delivery_id.is_not(None),
                execution_threads.c.preparing_until > time.time(),
            ).limit(1))
            if active is not None or preparing is not None:
                raise ServiceError("workspace_busy")
            # Leaving an unintegrated copy silently would lose its work.
            await self._require_quiet_preparation(conn, grant, agent_id, require_clean=True)
        if operation in {"collect", "integrate", "discard"}:
            # Dirty is exactly what collect delivers: only live writers/actions
            # must be stopped; never require a prior clean revision here.
            await self._require_quiet_preparation(conn, grant, agent_id, require_clean=False)

    async def check_quiescent(
        self,
        conn: AsyncConnection,
        grant: GrantContext,
        conversation_id: str,
        agent_id: str,
        action: str,
    ) -> None:
        if action not in {"read", "select", "prepare", "collect", "integrate", "discard"}:
            raise ServiceError("invalid_input", 422)
        await self.check_workspace(conn, grant, conversation_id, agent_id, cast(Operation, action))

    async def _require_quiet_preparation(
        self, conn: AsyncConnection, grant: GrantContext, agent_id: str, *, require_clean: bool,
    ) -> None:
        preparations = _preparations_table()
        statement = select(preparations).where(preparations.c.agent_id == agent_id)
        if require_clean:
            # A grant revision must not hide an older dirty or unknown copy
            # when changing the conversation's owner-managed workspace policy.
            statement = statement.join(
                execution_segments, preparations.c.segment_id == execution_segments.c.id,
            ).join(
                execution_threads, execution_segments.c.thread_id == execution_threads.c.id,
            ).where(
                execution_threads.c.conversation_id == grant.output_audience.conversation_id,
            )
        else:
            statement = statement.where(preparations.c.authority_key == grant.context_key())
        rows = (await conn.execute(statement)).mappings().all()
        for row in rows:
            if row["state"] in {"pending", "unknown"} or row["active_action_id"] is not None:
                raise ServiceError("workspace_busy")
            if require_clean and row["state"] == "ready" and (
                row["clean_write_revision"] != row["last_write_revision"]
            ):
                raise ServiceError("workspace_busy")
            binding = row["workspace_binding"]
            run_ids = ({row["run_id"]} if isinstance(row["run_id"], str) else set())
            if isinstance(binding, dict) and isinstance(binding.get("binding_id"), str):
                run_ids.update(await self._run_ids_for_binding(conn, binding["binding_id"]))
            await self._require_runs_quiet(conn, run_ids)

    async def _run_ids_for_binding(self, conn: AsyncConnection, binding_id: str) -> set[str]:
        segments = (await conn.execute(select(
            execution_segments.c.id, execution_segments.c.session_id,
        ).where(
            execution_segments.c.workspace["binding_id"].as_string() == binding_id,
        ))).mappings().all()
        segment_ids = [item["id"] for item in segments] or ["__none__"]
        run_ids = set((await conn.execute(select(turns.c.run_id).join(
            phase_history, phase_history.c.turn_id == turns.c.id,
        ).where(phase_history.c.segment_id.in_(segment_ids)))).scalars().all())
        run_ids.discard(None)
        session_ids = {item["session_id"] for item in segments if item["session_id"]}
        session_ids.update((await conn.execute(select(turns.c.session_id).where(
            turns.c.run_id.in_(run_ids or {"__none__"}),
        ))).scalars().all())
        for session_id in session_ids:
            run_ids.update((await conn.execute(select(subagent_child_runs.c.run_id).where(
                subagent_child_runs.c.owner_session_id == session_id,
            ))).scalars().all())
        return run_ids

    async def _require_runs_quiet(self, conn: AsyncConnection, run_ids: set[str]) -> None:
        ids = set(run_ids)
        parent_sessions = set((await conn.execute(select(turns.c.session_id).where(
            turns.c.run_id.in_(ids or {"__none__"}),
        ))).scalars())
        if parent_sessions:
            ids.update((await conn.execute(select(subagent_child_runs.c.run_id).where(
                subagent_child_runs.c.owner_session_id.in_(parent_sessions),
            ))).scalars())
        ids = ids or {"__none__"}
        if await conn.scalar(select(turns.c.id).where(
            turns.c.run_id.in_(ids), turns.c.status.in_(("queued", "running")),
        )) is not None:
            raise ServiceError("workspace_busy")
        if await conn.scalar(select(runs.c.id).where(
            runs.c.id.in_(ids),
            runs.c.status.not_in(tuple(TERMINAL)),
        )) is not None:
            raise ServiceError("workspace_busy")
        if await conn.scalar(select(development_processes.c.process_id).where(
            development_processes.c.run_id.in_(ids),
            development_processes.c.state.in_(("accepted", "running", "unknown")),
        )) is not None:
            raise ServiceError("workspace_busy")
        if await conn.scalar(select(collaboration_resource_requests.c.id).where(
            collaboration_resource_requests.c.owner_run_id.in_(ids),
            collaboration_resource_requests.c.status.in_(("waiting", "held", "job", "quarantined")),
        )) is not None:
            raise ServiceError("workspace_busy")

    async def _verify_bootstrap(
        self,
        conn: AsyncConnection,
        grant: GrantContext,
        intent: Any,
        *,
        prepared_seq: int | None,
        request_digest: str | None,
        manifest_fingerprint: str | None,
    ) -> tuple[int, str]:
        """Verify one completed bootstrap against live durable facts.

        Accepts a preparation that is still pending: ``register_isolated`` runs
        before ``record_prepared`` persists the ready state. Returns
        ``(prepared seq, fingerprint of the verified manifest)``.
        """
        run_id = intent.run_id
        if not isinstance(run_id, str) or not run_id:
            raise ServiceError("facts_corrupt")
        operation_id = _BOOTSTRAP_OPERATION + run_id
        call_id = _BOOTSTRAP + run_id
        delivery = await phases.by_run(conn, run_id)
        if delivery is not None and delivery["segment_id"] != intent.segment_id:
            raise ServiceError("permission_denied", 403)
        repair = _TERMINAL_REPAIR.get()
        terminal_repair = repair is not None
        if delivery is None:
            raise ServiceError("permission_denied", 403)
        claim = DeliveryClaim.model_validate(delivery["claim"])
        if (claim.delivery.grant.context_key() != grant.context_key()
                or claim.delivery.grant.context_key() != intent.grant_context_key
                or claim.epoch < 1):
            raise ServiceError("permission_denied", 403)
        execution = getattr(self.collaboration, "execution", None)
        run = (await conn.execute(select(runs).where(runs.c.id == run_id))).mappings().first()
        if terminal_repair:
            assert repair is not None
            task, recovery_run, preparation_id, expected_revision = repair
            from krim_agent.tools.pipeline import _PRODUCER

            producer = _PRODUCER.get()
            if (producer is None or producer.task is not task or execution is None
                    or preparation_id != intent.preparation_id
                    or recovery_run == run_id or run is None or run["status"] not in TERMINAL
                    or delivery["status"] == "active"):
                raise ServiceError("permission_denied", 403)
            value = await self.collaboration.workspace_recovery.context_in_transaction(
                conn, recovery_run,
            )
            current = (await conn.execute(select(_preparations_table()).where(
                _preparations_table().c.id == preparation_id,
            ))).mappings().one()
            if (value is None or current["revision"] != expected_revision
                    or current["run_id"] != run_id):
                raise ServiceError("revision_conflict")
            await self._require_runs_quiet(conn, {run_id})
            execution._workspace_producer(recovery_run)
        else:
            if delivery["status"] != "active" or claim.expires_at <= time.time():
                raise ServiceError("permission_denied", 403)
            if execution is not None:
                execution._workspace_producer(run_id)
            if run is None or run["stop_requested"] or run["status"] != "running":
                raise ServiceError("run_closed")
        turn = (await conn.execute(
            select(turns).where(turns.c.run_id == run_id),
        )).mappings().first()
        if turn is None:
            raise ServiceError("facts_corrupt")
        expected_digest = _request_digest(
            _shell_fingerprint(run["target"]), intent.assignment.directory, intent,
        )
        operation = (await conn.execute(select(development_operations).where(
            development_operations.c.operation_id == operation_id,
        ))).mappings().first()
        if operation is None:
            raise ServiceError("facts_corrupt")
        receipt = operation["receipt"]
        if not isinstance(receipt, dict) or receipt.get("state") != "completed":
            raise ServiceError("facts_corrupt")
        identity = receipt.get("identity")
        if not isinstance(identity, dict):
            raise ServiceError("facts_corrupt")
        if identity.get("operation_id") != operation_id or identity.get("call_id") != call_id:
            raise ServiceError("facts_corrupt")
        if identity.get("request_digest") != expected_digest:
            raise ServiceError("facts_corrupt")
        if request_digest is not None and request_digest != expected_digest:
            raise ServiceError("facts_corrupt")
        ownership = identity.get("ownership")
        environment = identity.get("environment")
        if (not isinstance(ownership, dict) or ownership.get("run_id") != run_id
                or ownership.get("session_id") != turn["session_id"]
                or ownership.get("owner_id") != grant.owner_id
                or not isinstance(environment, dict)
                or environment.get("project_id") != grant.project_id
                or environment.get("owner_id") != grant.owner_id):
            raise ServiceError("facts_corrupt")
        record = (await conn.execute(select(development_environments.c.record).where(
            development_environments.c.project_id == grant.project_id,
            development_environments.c.owner_id == grant.owner_id,
        ))).scalar_one_or_none()
        if not isinstance(record, dict) or record.get("environment") != environment:
            raise ServiceError("environment_not_ready")
        events = (await conn.execute(select(run_events).where(
            run_events.c.run_id == run_id,
        ).order_by(run_events.c.seq))).mappings().all()
        prepared = [
            row for row in events
            if row["kind"] == "workspace_prepared"
            and row["data"].get("operation_id") == operation_id
        ]
        if not prepared:
            raise ServiceError("facts_corrupt")
        chosen = prepared[-1]
        data = chosen["data"]
        if prepared_seq is not None and chosen["seq"] != prepared_seq:
            raise ServiceError("facts_corrupt")
        if (data.get("call_id") != call_id
                or data.get("agent_id") != intent.workspace_agent_id
                or data.get("task_id") != intent.preparation_id
                or data.get("directory") != intent.assignment.directory
                or data.get("baseline_fingerprint") != intent.baseline.fingerprint
                or data.get("exit_code") != 0 or data.get("truncated") is True):
            raise ServiceError("facts_corrupt")
        manifest = _verified_manifest(events, receipt)
        if manifest.get("truncated") is True:
            raise ServiceError("facts_corrupt")
        baseline_source = getattr(intent.baseline, "baseline_source", None)
        if baseline_source is not None and (
            manifest.get("version") != 2
            or manifest.get("baseline_source") != baseline_source
            or manifest.get("baseline_fingerprint") != intent.baseline.fingerprint
            or manifest.get("head") != intent.baseline.head
            or manifest.get("source_view_id") != getattr(intent.baseline, "source_view_id", None)
        ):
            raise ServiceError("facts_corrupt")
        actual_fingerprint = fingerprint(manifest)
        if manifest_fingerprint is not None and actual_fingerprint != manifest_fingerprint:
            raise ServiceError("facts_corrupt")
        return int(chosen["seq"]), actual_fingerprint

    async def verify_preparation(
        self,
        conn: AsyncConnection,
        grant: GrantContext,
        intent: PeerWorkspaceIntent,
        evidence: PeerPreparationEvidence,
    ) -> None:
        await self.authorizer.recheck(grant, connection=conn)
        if (grant.project_id is None or grant.context_key() != intent.grant_context_key
                or grant.principal.principal_id != grant.owner_id):
            raise ServiceError("permission_denied", 403)
        if (intent.phase not in {"pending", "ready"}
                and (_TERMINAL_REPAIR.get() is None or intent.phase not in {"failed", "unknown"})):
            raise ServiceError("permission_denied", 403)
        if intent.run_id != evidence.run_id:
            raise ServiceError("permission_denied", 403)
        if (evidence.operation_id != _BOOTSTRAP_OPERATION + evidence.run_id
                or evidence.call_id != _BOOTSTRAP + evidence.run_id
                or evidence.result_ref != evidence.call_id):
            raise ServiceError("facts_corrupt")
        await self._verify_bootstrap(
            conn, grant, intent,
            prepared_seq=evidence.workspace_prepared_seq,
            request_digest=evidence.request_digest,
            manifest_fingerprint=evidence.manifest_fingerprint,
        )

    async def inspect_preparation(
        self, run_id: str, intent: PeerWorkspaceIntent, grant: GrantContext,
    ) -> PeerPreparationEvidence:
        """Production inspection outside SQLite transactions.

        Verifies the persisted bootstrap result on one live read, then
        re-captures the source baseline and checks the fresh copy against it.
        Evidence carries the fingerprint of the verified bootstrap manifest.
        """
        evidence_type, _ = _contracts()
        if intent.run_id != run_id:
            raise ServiceError("facts_corrupt")
        project_id = grant.project_id
        directory = intent.assignment.directory
        if project_id is None or directory is None:
            raise ServiceError("workspace_contract_required")
        await self.authorizer.recheck(grant)
        prepared_seq, manifest_fingerprint = await self.store.work_read(
            lambda conn: self._verify_bootstrap(
                conn, grant, intent,
                prepared_seq=None, request_digest=None, manifest_fingerprint=None,
            ),
        )
        await self.authorizer.recheck(grant)
        actor = self.collaboration.resolve_principal(grant.principal.principal_id)
        if actor.generation != grant.principal.generation:
            raise ServiceError("unauthorized", 401)
        sandbox = getattr(self.application, "sandbox", None)
        if sandbox is None:
            raise ServiceError("workspace_contract_required")
        from krim_agent.subagents.workspace import (
            SandboxWorkspaceReader,
            WorkspaceIsolation,
            capture_baseline,
        )

        port = SandboxWorkspaceReader(sandbox, actor)
        if getattr(intent.baseline, "baseline_source", None) is None:
            current = await capture_baseline(
                port, project_id, mode="isolated_write",
                input_version=intent.assignment.input_version,
            )
            if current.fingerprint != intent.baseline.fingerprint:
                raise ServiceError("input_revision_conflict")
        else:
            # V2 preparation independently hashed the actual copy before
            # writing its identity-bound marker. Source drift is not a reason
            # to reinterpret the frozen input snapshot.
            current = intent.baseline
        patch = await WorkspaceIsolation(port).collect(intent.assignment, current)
        if patch.truncated or patch.changes:
            # A fresh copy must still equal its source baseline; any drift is
            # preserved on disk and reported, never silently accepted.
            raise ServiceError("input_revision_conflict")
        await self.authorizer.recheck(grant)
        snapshot = await self.store.snapshot(run_id)
        operation_id = _BOOTSTRAP_OPERATION + run_id
        return cast("PeerPreparationEvidence", evidence_type(
            run_id=run_id,
            operation_id=operation_id,
            call_id=_BOOTSTRAP + run_id,
            request_digest=_request_digest(_shell_fingerprint(snapshot.target), directory, intent),
            result_ref=_BOOTSTRAP + run_id,
            workspace_prepared_seq=prepared_seq,
            manifest_fingerprint=manifest_fingerprint,
        ))

    async def verify_isolated(
        self,
        grant: GrantContext,
        assignment: Any,
        baseline: Any,
        operation_id: str,
        connection: AsyncConnection,
    ) -> None:
        if grant.project_id is None or not operation_id.startswith(_BOOTSTRAP_OPERATION):
            raise ServiceError("permission_denied", 403)
        if (assignment.source_project_id != grant.project_id
                or assignment.workspace_project_id != grant.project_id):
            raise ServiceError("workspace_contract_required")
        preparations = _preparations_table()
        rows = (await connection.execute(select(preparations).where(
            preparations.c.authority_key == grant.context_key(),
            preparations.c.state.in_(("pending", "ready", "failed", "unknown")
                                     if _TERMINAL_REPAIR.get() is not None
                                     else ("pending", "ready")),
        ))).mappings().all()
        run_id = operation_id[len(_BOOTSTRAP_OPERATION):]
        row = next((item for item in rows if item["run_id"] == run_id), None)
        if row is None:
            raise ServiceError("input_revision_conflict")
        intent = _intent_view(row["intent"], phase=row["state"], run_id=row["run_id"])
        if (intent.assignment != assignment
                or intent.baseline.fingerprint != baseline.fingerprint):
            raise ServiceError("input_revision_conflict")
        await self._verify_bootstrap(
            connection, grant, intent,
            prepared_seq=None, request_digest=None, manifest_fingerprint=None,
        )

    async def verify_peer_isolated(
        self,
        grant: GrantContext,
        agent_id: str,
        assignment: Any,
        baseline: Any,
        operation_id: str,
        connection: AsyncConnection,
    ) -> None:
        """Peer path: the copy id and the real agent are both verified."""
        preparations = _preparations_table()
        row = (await connection.execute(select(preparations).where(
            preparations.c.authority_key == grant.context_key(),
            preparations.c.workspace_agent_id == assignment.agent_id,
            preparations.c.agent_id == agent_id,
            preparations.c.state.in_(("pending", "ready", "failed", "unknown")
                                     if _TERMINAL_REPAIR.get() is not None
                                     else ("pending", "ready")),
        ))).mappings().first()
        if row is None:
            raise ServiceError("permission_denied", 403)
        await self.verify_isolated(grant, assignment, baseline, operation_id, connection)

    async def complete_preparation(
        self, run_id: str, grant: GrantContext, intent: PeerWorkspaceIntent,
    ) -> tuple[WorkspaceBinding, PeerPreparationEvidence]:
        evidence = await self.inspect_preparation(run_id, intent, grant)
        binding = await self.collaboration.workspaces.register_isolated(
            agent_id=intent.agent_id, grant=grant, assignment=intent.assignment,
            baseline=intent.baseline, operation_id=evidence.operation_id, access=intent.access,
        )
        return binding, evidence

    async def repair_terminal_preparation(
        self, recovery_run_id: str, grant: GrantContext, intent: PeerWorkspaceIntent,
        *, expected_revision: int,
    ) -> tuple[WorkspaceBinding, PeerPreparationEvidence]:
        """Certify an already completed old copy; never execute its bootstrap."""
        if intent.run_id is None or intent.run_id == recovery_run_id:
            raise ServiceError("run_closed")
        from krim_agent.tools.pipeline import _PRODUCER

        producer = _PRODUCER.get()
        if producer is None or producer.run_id != recovery_run_id:
            raise ServiceError("permission_denied", 403)
        token = _TERMINAL_REPAIR.set((
            producer.task, recovery_run_id, intent.preparation_id, expected_revision,
        ))
        try:
            binding, evidence = await self.complete_preparation(intent.run_id, grant, intent)

            async def save(conn: AsyncConnection) -> bool:
                table = _preparations_table()
                row = (await conn.execute(select(table).where(
                    table.c.id == intent.preparation_id,
                ))).mappings().one()
                if (row["revision"] != expected_revision or row["run_id"] != intent.run_id
                        or row["state"] not in {"failed", "unknown"}
                        or row["active_action_id"] is not None):
                    raise ServiceError("revision_conflict")
                await self.verify_preparation(conn, grant, intent, evidence)
                await conn.execute(update(table).where(
                    table.c.id == intent.preparation_id, table.c.revision == expected_revision,
                ).values(state="ready", workspace_binding=binding.model_dump(mode="json"),
                         receipt=evidence.model_dump(mode="json"), clean_write_revision=0,
                         revision=expected_revision + 1, updated_at=time.time()))
                await conn.execute(update(execution_segments).where(
                    execution_segments.c.id == intent.segment_id,
                ).values(workspace=binding.model_dump(mode="json")))
                return True

            async def confirm() -> bool | None:
                async def read(conn: AsyncConnection) -> bool | None:
                    row = (await conn.execute(select(_preparations_table()).where(
                        _preparations_table().c.id == intent.preparation_id,
                    ))).mappings().one()
                    return True if (row["state"] == "ready"
                                    and row["workspace_binding"] == binding.model_dump(mode="json")
                                    and row["receipt"] == evidence.model_dump(
                                        mode="json")) else None
                return cast(bool | None, await self.store.work_read(read))

            await self.store.work_write(save, confirm)
            return binding, evidence
        finally:
            _TERMINAL_REPAIR.reset(token)

    async def start_artifact_action(
        self, grant: GrantContext, action: PeerWorkspaceAction,
    ) -> PeerWorkspaceAction:
        """Idempotently ensure the same grant-bound control Session/Turn.

        The lifecycle has already persisted the accepted action row; this host
        seam only schedules the fixed control surface and returns the durable
        mapping. The session id is persisted (CAS) before Turn submission, so a
        crash can never create a second Run; a partially mapped or terminal
        action is a durable fact — it is returned or refused as unknown, never
        re-scheduled. The decision pins the development environment explicitly
        and the source session keeps the host default model selection.
        """
        from krim_agent.sessions.types import SessionCreate, TurnRequest

        try:
            from krim_agent.collaboration.execution.workspace_lifecycle import _action
        except ImportError:
            raise ServiceError("workspace_contract_required") from None

        actions = _peer_tables()[1]
        actor = self.collaboration.resolve_principal(grant.principal.principal_id)
        if (actor.principal_id != grant.owner_id
                or actor.generation != grant.principal.generation):
            raise ServiceError("permission_denied", 403)
        sessions = getattr(self.application, "sessions", None)
        if sessions is None:
            raise ServiceError("closed")

        async def load(conn: AsyncConnection) -> Any:
            row = (await conn.execute(select(actions).where(
                actions.c.id == action.id,
            ))).mappings().first()
            if row is None:
                raise ServiceError("not_found", 404)
            if GrantContext.model_validate(row["grant"]).context_key() != grant.context_key():
                raise ServiceError("permission_denied", 403)
            return row

        row = await self.store.work_read(load)
        if row["operation_session_id"] and row["operation_turn_id"]:
            return _action(row)
        if row["operation_session_id"] or row["state"] != "accepted":
            raise ServiceError("execution_unknown")
        await self.authorizer.recheck(grant)

        async def decide(conn: AsyncConnection) -> Any:
            return await self.collaboration.environments.decide_in_transaction(
                conn, principal=actor, project_id=grant.project_id,
                requested="development",
            )

        async def confirm() -> None:
            return None

        environment = await self.store.work_write(decide, confirm)
        if (environment.kind != "development" or environment.unavailable is not None
                or environment.project_id != grant.project_id):
            raise ServiceError("workspace_contract_required")
        session = await sessions.create(
            actor, grant.workspace_id,
            SessionCreate(
                request_key="peer-action-session-" + action.id,
                title="Workspace action", project_id=grant.project_id,
                environment="development", model_selection=None,
            ),
            use_default_project=False, resolved_environment=environment,
            origin="collaboration",
        )
        await self.authorizer.recheck(grant)

        async def map_session(conn: AsyncConnection) -> bool:
            result = await conn.execute(update(actions).where(
                actions.c.id == action.id, actions.c.operation_session_id.is_(None),
            ).values(operation_session_id=session.id, updated_at=time.time()))
            return bool(result.rowcount == 1)

        if not await self.store.work_write(map_session, confirm):
            raise ServiceError("revision_conflict")
        turn = await sessions.submit(
            actor, grant.workspace_id, session.id,
            TurnRequest(
                request_key="peer-action-turn-" + action.id,
                text="workspace action " + action.id,
                expected_revision=session.revision,
            ),
        )

        async def map_turn(conn: AsyncConnection) -> bool:
            current = (await conn.execute(select(actions).where(
                actions.c.id == action.id,
            ))).mappings().one()
            if current["operation_session_id"] != session.id:
                raise ServiceError("revision_conflict")
            if current["operation_turn_id"] == turn.id:
                return True
            if current["operation_turn_id"] is not None:
                raise ServiceError("revision_conflict")
            result = await conn.execute(update(actions).where(
                actions.c.id == action.id, actions.c.operation_turn_id.is_(None),
            ).values(operation_turn_id=turn.id, updated_at=time.time()))
            return bool(result.rowcount == 1)

        if not await self.store.work_write(map_turn, confirm):
            raise ServiceError("revision_conflict")

        async def reload(conn: AsyncConnection) -> Any:
            return (await conn.execute(select(actions).where(
                actions.c.id == action.id,
            ))).mappings().one()

        scheduled = _action(await self.store.work_read(reload))
        if (scheduled.id != action.id or scheduled.request != action.request
                or scheduled.preparation_id != action.preparation_id
                or scheduled.operation_session_id != session.id
                or scheduled.operation_turn_id != turn.id):
            raise ServiceError("facts_corrupt")
        return scheduled

    async def preparation_tool_allowed(
        self,
        conn: AsyncConnection,
        scope: Any,
        intent: PeerWorkspaceIntent,
        invocation: Any,
        spec: Any,
    ) -> bool:
        """Only the fixed bootstrap shell and its own process reads may run.

        Read-only durable checks; no contextvars and no writes in the
        transaction. The live producer fence stays in the effect hook, which
        resolves the delivery authority before this gate is consulted.
        """
        if (intent.phase != "pending" or intent.run_id is None
                or intent.assignment.directory is None or scope.run_id != intent.run_id):
            return False
        if invocation.run_id != intent.run_id or spec.fingerprint != invocation.tool_hash:
            return False
        run_target = (await conn.execute(select(runs.c.target).where(
            runs.c.id == intent.run_id,
        ))).scalar_one_or_none()
        if not isinstance(run_target, dict):
            return False
        specs = {entry.get("name"): entry for entry in run_target.get("tools", [])
                 if isinstance(entry, dict)}
        entry = specs.get(invocation.name)
        if entry is None or fingerprint(entry) != invocation.tool_hash:
            return False
        phase = await phases.by_run(conn, intent.run_id, current=True)
        if (phase is None or phase["segment_id"] != intent.segment_id
                or phase["status"] != "active"):
            return False
        claim = DeliveryClaim.model_validate(phase["claim"])
        if claim.delivery.grant.context_key() != intent.grant_context_key:
            return False
        arguments = parse_json(invocation.arguments_json)
        if not isinstance(arguments, dict):
            return False
        if invocation.name == "shell":
            if (invocation.call_id != _BOOTSTRAP + intent.run_id
                    or set(arguments) != {"command", "wait_seconds"}):
                return False
            return (
                arguments.get("command") == _bootstrap_command(intent.assignment.directory, intent)
                and arguments.get("wait_seconds") == 20
            )
        if invocation.name in {"process_status", "read_output"}:
            process_id = arguments.get("process_id")
            if not isinstance(process_id, str) or not process_id:
                return False
            operation = (await conn.execute(select(development_processes.c.operation_id).where(
                development_processes.c.process_id == process_id,
                development_processes.c.run_id == intent.run_id,
            ))).scalar_one_or_none()
            return operation == _BOOTSTRAP_OPERATION + intent.run_id
        return False

    async def safe_switch(
        self,
        previous: WorkspaceBinding,
        requested: WorkspaceBinding,
        grant: GrantContext,
        connection: AsyncConnection,
    ) -> None:
        if previous.binding_id == requested.binding_id:
            return
        await self.authorizer.recheck(grant, connection=connection)
        if previous.project_id != grant.project_id:
            raise ServiceError("permission_denied", 403)
        # Any live execution holding the previous binding keeps the switch busy,
        # whether the binding is shared or isolated.
        await self._require_runs_quiet(
            connection, await self._run_ids_for_binding(connection, previous.binding_id),
        )
        holding = (await connection.execute(select(
            execution_segments.c.thread_id,
        ).where(
            execution_segments.c.workspace["binding_id"].as_string() == previous.binding_id,
        ))).scalars().all()
        if holding:
            thread = (await connection.execute(select(execution_threads).where(
                execution_threads.c.id.in_(holding),
                execution_threads.c.preparing_delivery_id.is_not(None),
                execution_threads.c.preparing_until > time.time(),
            ))).mappings().first()
            if thread is not None:
                from krim_agent.collaboration.execution import phases

                selected = await phases.current(connection, thread["preparing_delivery_id"])
                continuation_allowed = False
                execution = self.collaboration.execution
                if (selected is not None and selected["phase"] == 0
                        and selected["segment_id"] in {
                            row["id"] for row in (await connection.execute(select(
                                execution_segments.c.id,
                            ).where(execution_segments.c.workspace["binding_id"].as_string()
                                    == previous.binding_id))).mappings()
                        } and execution is not None):
                    claim = DeliveryClaim.model_validate(selected["claim"])
                    if (claim.epoch == thread["preparing_epoch"]
                            and claim.delivery.grant.context_key() == grant.context_key()):
                        old_turn = (await connection.execute(select(turns).where(
                            turns.c.id == selected["turn_id"],
                        ))).mappings().one()
                        await execution.verify_work_mode_continuation_in_transaction(
                            connection, claim, dict(old_turn),
                        )
                        continuation_allowed = True
                if not continuation_allowed:
                    raise ServiceError("workspace_busy")
        if previous.mode != "isolated":
            return
        preparations = _preparations_table()
        rows = (await connection.execute(select(preparations).where(
            preparations.c.authority_key == grant.context_key(),
        ))).mappings().all()
        row = next((item for item in rows if (
            isinstance(item.get("workspace_binding"), dict)
            and item["workspace_binding"].get("binding_id") == previous.binding_id
        )), None)
        if row is None:
            raise ServiceError("target_binding_changed")
        if row["state"] == "retired":
            return
        if row["state"] in {"pending", "unknown"} or row["active_action_id"] is not None:
            raise ServiceError("workspace_busy")
        if row["state"] != "ready":
            raise ServiceError("workspace_busy")
        if row["clean_write_revision"] != row["last_write_revision"]:
            raise ServiceError("workspace_busy")
