"""Peer workspace recovery over frozen Code evidence; no second ledger or loop.

The host records one versioned descriptor event per recovery Run. Every later
check reloads it from ``run_events`` and the current database state inside the
caller's transaction: nothing is cached across an await, model input never
creates or edits a descriptor, and a retired preparation keeps its directory,
its facts and its denial record. Classification reads the same durable facts
the shared Code core wrote (operations, processes, approval replies, tool
events, resource requests) — absence of one row is never "not executed" on its
own. This module never deletes files, never re-admits a denied bootstrap and
never marks a preparation ready; completed-but-unregistered repair stays on
the host's own verified path.
"""
from __future__ import annotations

import time
from typing import Any, cast

from pydantic import JsonValue
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from krim_agent.collaboration.contracts import GrantContext
from krim_agent.collaboration.execution.phases import current_executions as deliveries_table
from krim_agent.contracts import TERMINAL, ServiceError, fingerprint, parse_json
from krim_agent.storage.collaboration_execution_models import execution_threads as threads_table
from krim_agent.storage.collaboration_resource_models import collaboration_resource_requests
from krim_agent.storage.development_models import development_operations, development_processes
from krim_agent.storage.models import run_events, runs, turns
from krim_agent.storage.peer_workspace_models import (
    peer_workspace_actions,
    peer_workspace_preparations,
)
from krim_agent.tools.core import Invocation, ToolSpec
from krim_agent.tools.outcomes import VERSION
from krim_agent.tools.session import SessionToolScope

FORMAT = "peer-workspace-recovery/1"
EVENT_ID = "peer-workspace-recovery"
EVENT_KIND = "workspace_recovery"
DESCRIPTOR_PREFIX = "peer-recovery-"
FACTS_FORMAT = "peer-workspace-recovery-facts/1"
RETIRE_FORMAT = "peer-workspace-recovery-retire/1"
_BOOTSTRAP = "bootstrap-"
_BOOTSTRAP_OPERATION = "op-bootstrap-"

# Exact session-surface tools the host registers for recovery runs. Their
# executors re-verify authority through facts()/finish(); authorization here
# only gates that a descriptor-bound run may call them at all.
RECOVERY_TOOLS = frozenset({"collab_workspace_status", "collab_workspace_recover"})
SOURCE_READ_TOOLS = frozenset({"read", "list", "find", "search"})
COPY_WRITE_TOOLS = frozenset({"write", "edit"})
PROCESS_TOOLS = frozenset({"process_status", "read_output", "stop_process"})

_REQUIRED_FIELDS = (
    "format", "descriptor_id", "run_id", "turn_id", "session_id", "delivery_id",
    "conversation_id", "agent_id", "preparation_id", "intent_identity",
    "original_run_id", "workspace_agent_id", "directory", "access",
    "grant_context_key", "baseline_fingerprint",
)


def _under_directory(path: str, directory: str) -> bool:
    return path == directory or path.startswith(directory + "/")


class PeerWorkspaceRecovery:
    """Agent-side business state over the frozen Code recovery contract."""

    def __init__(self, collaboration: Any) -> None:
        self.collaboration = collaboration
        self.store = collaboration.store

    # ---- descriptor loading and live context ----------------------------

    def _execution(self) -> Any:
        execution = self.collaboration.execution
        if execution is None:
            raise ServiceError("workspace_contract_required")
        return execution

    async def _load_descriptor(self, conn: AsyncConnection, run_id: str) -> dict[str, JsonValue]:
        row = (await conn.execute(select(run_events).where(
            run_events.c.run_id == run_id, run_events.c.event_id == EVENT_ID,
        ))).mappings().first()
        if row is None:
            return {}
        data = row["data"]
        if not isinstance(data, dict):
            raise ServiceError("facts_corrupt")
        stored = data.get("fingerprint")
        body = {key: value for key, value in data.items() if key != "fingerprint"}
        if (row["kind"] != EVENT_KIND or not isinstance(data, dict)
                or not isinstance(stored, str)
                or not isinstance(data.get("descriptor_id"), str)
                or data.get("format") != FORMAT
                or any(key not in data or not isinstance(data[key], str)
                       for key in _REQUIRED_FIELDS)
                or data["descriptor_id"] != DESCRIPTOR_PREFIX + fingerprint({
                    key: value for key, value in body.items() if key != "descriptor_id"
                })[:48]
                or fingerprint(body) != stored):
            raise ServiceError("facts_corrupt")
        if (data["run_id"] != run_id
                or type(data.get("preparation_revision")) is not int
                or type(data.get("selection_revision")) is not int):
            raise ServiceError("facts_corrupt")
        return data

    async def _live_context(self, conn: AsyncConnection, run_id: str) -> Any:
        row = (await conn.execute(select(
            runs.c.status, runs.c.stop_requested,
        ).where(runs.c.id == run_id))).mappings().first()
        if row is None or row["stop_requested"] or row["status"] not in {"running", "awaiting"}:
            raise ServiceError("run_closed")
        execution = self._execution()
        execution_row = await execution._execution_for_run(conn, run_id)
        if execution_row is None:
            raise ServiceError("facts_corrupt")
        turn_run = (await conn.execute(select(turns.c.run_id).where(
            turns.c.id == execution_row["turn_id"],
        ))).scalar_one_or_none()
        if turn_run != run_id:
            raise ServiceError("facts_corrupt")  # only root runs carry recovery
        return execution, execution_row

    async def context_in_transaction(
        self, conn: AsyncConnection, run_id: str,
    ) -> dict[str, Any] | None:
        """Reload descriptor + live authority every call; never cache."""
        data = await self._load_descriptor(conn, run_id)
        if not data:
            return None
        execution, execution_row = await self._live_context(conn, run_id)
        if (execution_row["turn_id"] != data["turn_id"]
                or execution_row["delivery_id"] != data["delivery_id"]):
            raise ServiceError("facts_corrupt")
        try:
            segment, agent, claim = await execution._authority(conn, execution_row)
        except ServiceError as error:
            if error.code in {"not_found", "permission_denied", "unauthorized"}:
                from krim_agent.tools.outcomes import HostToolError

                raise HostToolError("permission_denied", 403) from error
            raise
        if (segment["session_id"] != data["session_id"]
                or agent.agent.agent_id != data["agent_id"]
                or claim.delivery.grant.context_key() != data["grant_context_key"]):
            raise ServiceError("facts_corrupt")
        record = await execution._workspace_lifecycle().for_segment(conn, segment["id"])
        if (record is None or record.intent.preparation_id != data["preparation_id"]
                or record.intent.identity != data["intent_identity"]):
            raise ServiceError("facts_corrupt")
        if record.intent.phase not in {"failed", "unknown", "retired", "ready"}:
            raise ServiceError("facts_corrupt")
        preparation_revision = cast(int, data["preparation_revision"])
        original_run_id = cast(str, data["original_run_id"])
        dispositioned = False
        if record.revision != preparation_revision:
            row = (await conn.execute(select(peer_workspace_preparations.c.receipt).where(
                peer_workspace_preparations.c.id == record.intent.preparation_id,
            ))).scalar_one()
            if data.get("issue_reason") == "active-unknown-action":
                # Issued for exactly one active unknown action: only that
                # action's disposition, performed on this same recovery run,
                # may close the revision drift. The repaired shortcut of
                # bootstrap-issued descriptors never applies here.
                dispositioned = (record.intent.phase == "ready"
                                 and isinstance(row, dict)
                                 and row.get("disposition_format")
                                 == "peer-workspace-action-disposition/1"
                                 and row.get("closed_action_id") == data.get("action_id")
                                 and row.get("expected_revision") == preparation_revision
                                 and row.get("closed_action_run_id") == data["run_id"]
                                 and record.revision == preparation_revision + 1)
                if not dispositioned:
                    raise ServiceError("revision_conflict")
            else:
                retired = (record.intent.phase == "retired" and isinstance(row, dict)
                           and row.get("descriptor_id") == data["descriptor_id"])
                repaired = (record.intent.phase == "ready" and record.binding is not None
                            and isinstance(row, dict)
                            and row.get("run_id") == data["original_run_id"]
                            and row.get("operation_id") == _BOOTSTRAP_OPERATION
                            + original_run_id)
                if (not (retired or repaired)
                        or retired and record.revision != preparation_revision + 1
                        or repaired and record.revision < preparation_revision + 1):
                    raise ServiceError("revision_conflict")
        if (record.intent.run_id != data["original_run_id"]
                or record.intent.environment.model_dump(mode="json") != data.get("environment")
                or record.intent.assignment.directory != data["directory"]
                or record.intent.access != data["access"]):
            raise ServiceError("target_binding_changed")
        source = GrantContext.model_validate(data["source_grant"])
        await execution._check_grant_chain(conn, source)
        if source.context_key() != record.intent.grant_context_key:
            raise ServiceError("facts_corrupt")
        selection = await execution._workspace_lifecycle().selection(
            conn, claim.delivery.grant, data["conversation_id"], data["agent_id"],
        )
        if (selection.id if selection is not None else None) != data.get("selection_id"):
            raise ServiceError("target_binding_changed")
        if (selection.revision if selection is not None else 0) != data.get("selection_revision"):
            raise ServiceError("target_binding_changed")
        conversation = await conn.scalar(select(threads_table.c.conversation_id).where(
            threads_table.c.id == segment["thread_id"],
        ))
        if conversation != data["conversation_id"]:
            raise ServiceError("facts_corrupt")
        active_action = await conn.scalar(select(
            peer_workspace_preparations.c.active_action_id,
        ).where(peer_workspace_preparations.c.id == record.intent.preparation_id))
        active_unknown = False
        if active_action is not None:
            active_unknown = (await conn.scalar(select(
                peer_workspace_actions.c.state,
            ).where(peer_workspace_actions.c.id == active_action))) == "unknown"
        return {
            "descriptor": data, "phase": record.intent.phase,
            "tools_allowed": record.intent.phase in {"failed", "unknown"},
            "active_unknown": active_unknown, "active_action_id": active_action,
            "dispositioned": dispositioned,
            "record": record, "segment": segment, "agent": agent, "claim": claim,
            "grant": claim.delivery.grant,
        }

    # ---- start -----------------------------------------------------------

    async def start(self, run_id: str, *, code: str | None = None) -> dict[str, JsonValue] | None:
        existing = await self.store.work_read(
            lambda conn: self._load_descriptor(conn, run_id),
        )
        if existing:
            value = await self.store.work_read(
                lambda conn: self.context_in_transaction(conn, run_id),
            )
            if value is not None and value["phase"] == "ready" and not (
                    value.get("active_unknown") or value.get("dispositioned")):
                return None  # the repaired copy uses the ordinary isolated gates
            return cast(dict[str, JsonValue], existing)
        if code is not None:
            async def fail_current(conn: AsyncConnection) -> None:
                execution, row = await self._live_context(conn, run_id)
                await execution._authority(conn, row)
                record = await execution._workspace_lifecycle().for_segment(conn, row["segment_id"])
                if (record is not None and record.intent.phase == "pending"
                        and record.intent.run_id == run_id):
                    await execution._workspace_lifecycle().fail_preparation(
                        conn, record.intent.preparation_id, run_id=run_id,
                        expected_revision=record.revision, unknown=True,
                    )
            await self.store.work_write(fail_current, lambda: _none())
        descriptor = await self.store.work_read(
            lambda conn: self._build_descriptor(conn, run_id, code),
        )
        if descriptor is None:
            return None
        event = await self.store.append(run_id, EVENT_KIND, descriptor, event_id=EVENT_ID)
        stored = cast(dict[str, JsonValue], event.data)
        body = {key: value for key, value in stored.items() if key != "fingerprint"}
        if fingerprint(body) != stored.get("fingerprint"):
            raise ServiceError("facts_corrupt")
        # Lock-free I/O happened between the first read and the append; recheck
        # the run, the execution binding and the preparation identity.
        await self.store.work_read(lambda conn: self.context_in_transaction(conn, run_id))
        if original := stored.get("original_run_id"):
            if original != run_id:
                facts = await self.facts(run_id)
                if facts["classification"] == "complete_unregistered":
                    async def current(conn: AsyncConnection) -> dict[str, Any]:
                        value = await self.context_in_transaction(conn, run_id)
                        if value is None:
                            raise ServiceError("facts_corrupt")
                        return value
                    value = await self.store.work_read(current)
                    try:
                        await self.collaboration.workspace_host.repair_terminal_preparation(
                            run_id, value["grant"], value["record"].intent,
                            expected_revision=value["record"].revision,
                        )
                    except ServiceError as error:
                        if error.code not in {"input_revision_conflict", "workspace_busy"}:
                            raise
                    else:
                        return None
        return stored

    async def _verify_existing(
        self, conn: AsyncConnection, run_id: str, data: dict[str, JsonValue],
    ) -> None:
        _execution, execution_row = await self._live_context(conn, run_id)
        if (execution_row["turn_id"] != data["turn_id"]
                or execution_row["delivery_id"] != data["delivery_id"]):
            raise ServiceError("facts_corrupt")
        record = await self._execution()._workspace_lifecycle().for_segment(
            conn, execution_row["segment_id"],
        )
        if (record is None or record.intent.preparation_id != data["preparation_id"]
                or record.intent.identity != data["intent_identity"]):
            raise ServiceError("facts_corrupt")

    async def _build_descriptor(
        self, conn: AsyncConnection, run_id: str, code: str | None,
    ) -> dict[str, JsonValue] | None:
        run_row = (await conn.execute(select(
            runs.c.status, runs.c.stop_requested,
        ).where(runs.c.id == run_id))).mappings().first()
        if run_row is None or run_row["stop_requested"] or run_row["status"] != "running":
            return None  # terminal runs are never revived into recovery
        execution = self._execution()
        execution_row = await execution._execution_for_run(conn, run_id)
        if execution_row is None:
            return None
        turn_run = (await conn.execute(select(turns.c.run_id).where(
            turns.c.id == execution_row["turn_id"],
        ))).scalar_one_or_none()
        if turn_run != run_id:
            return None  # only the root run of its own turn carries recovery
        try:
            segment, agent, claim = await execution._authority(conn, execution_row)
        except ServiceError:
            return None
        record = await execution._workspace_lifecycle().for_segment(conn, segment["id"])
        active_unknown = False
        active_action_id = None
        if record is not None and record.intent.phase == "ready":
            # A ready preparation whose active integrate action ended unknown is
            # itself a recovery carrier: its blocking ownership may be disposed.
            active_action_id = await conn.scalar(select(
                peer_workspace_preparations.c.active_action_id,
            ).where(peer_workspace_preparations.c.id == record.intent.preparation_id))
            if active_action_id is not None:
                active_unknown = (await conn.scalar(select(
                    peer_workspace_actions.c.state,
                ).where(peer_workspace_actions.c.id == active_action_id))) == "unknown"
        if (record is None or record.intent.phase not in {"failed", "unknown"}
                and not (record.intent.phase == "ready" and active_unknown)):
            return None
        original_run = record.intent.run_id
        if not isinstance(original_run, str):
            return None
        same_run = original_run == run_id and code is not None
        if original_run == run_id and not same_run:
            return None
        old = (await conn.execute(select(
            runs.c.status, runs.c.stop_requested, runs.c.code,
        ).where(runs.c.id == original_run))).mappings().first()
        if old is None or not same_run and old["status"] not in TERMINAL:
            return None
        if not same_run and (await conn.scalar(select(deliveries_table.c.delivery_id).where(
            deliveries_table.c.run_id == original_run,
            deliveries_table.c.status == "active",
        ))) is not None:
            return None
        conversation = await conn.scalar(select(threads_table.c.conversation_id).where(
            threads_table.c.id == segment["thread_id"],
        ))
        source_grant = GrantContext.model_validate((await conn.execute(
            select(peer_workspace_preparations.c.grant).where(
                peer_workspace_preparations.c.id == record.intent.preparation_id,
            ),
        )).scalar_one())
        descriptor: dict[str, JsonValue] = {
            "format": FORMAT,
            "outcome_version": VERSION,
            "run_id": run_id,
            "turn_id": execution_row["turn_id"],
            "session_id": segment["session_id"],
            "delivery_id": execution_row["delivery_id"],
            "conversation_id": conversation,
            "agent_id": agent.agent.agent_id,
            "preparation_id": record.intent.preparation_id,
            "preparation_revision": record.revision,
            "intent_identity": record.intent.identity,
            "original_run_id": original_run,
            "original_run_status": old["status"],
            "original_run_code": old["code"],
            "workspace_agent_id": record.intent.workspace_agent_id,
            "directory": record.intent.assignment.directory,
            "selection_id": record.intent.selection_id,
            "selection_revision": record.intent.selection_revision,
            "access": record.intent.access,
            "grant_context_key": record.intent.grant_context_key,
            "source_grant": source_grant.model_dump(mode="json"),
            "environment": record.intent.environment.model_dump(mode="json"),
            "baseline_fingerprint": record.intent.baseline.fingerprint,
            "terminal_code": code,
        }
        if active_unknown:
            # Only the active-unknown-action carrier carries these marker
            # fields; preparation-issued descriptors stay byte-identical to the
            # pre-existing format.
            descriptor["issue_reason"] = "active-unknown-action"
            descriptor["action_id"] = active_action_id
        descriptor["descriptor_id"] = DESCRIPTOR_PREFIX + fingerprint({
            key: value for key, value in descriptor.items() if key != "descriptor_id"
        })[:48]
        descriptor["fingerprint"] = fingerprint(descriptor)
        return descriptor

    # ---- tool authorization ---------------------------------------------

    async def authorize_tool_in_transaction(
        self, conn: AsyncConnection, scope: SessionToolScope,
        invocation: Invocation, spec: ToolSpec,
    ) -> bool:
        context = await self.context_in_transaction(conn, scope.run_id)
        if context is None:
            return False
        data = context["descriptor"]
        grant = context["grant"]
        if context["phase"] == "ready" and not (context.get("active_unknown")
                                                or context.get("dispositioned")):
            return False  # the repaired copy uses the ordinary isolated gates
        if not context["tools_allowed"] and invocation.name not in RECOVERY_TOOLS:
            # Retirement only permits idempotent status/finish and the final
            # model response; no further file or process effects.
            raise ServiceError("permission_denied", 403)
        if (scope.session_id != data["session_id"] or scope.turn_id != data["turn_id"]
                or scope.project_id != grant.project_id or scope.workspace_id != grant.workspace_id
                or scope.actor.principal_id != grant.principal.principal_id
                or scope.actor.generation != grant.principal.generation):
            raise ServiceError("permission_denied", 403)
        if (invocation.name != spec.name or spec.fingerprint != invocation.tool_hash
                or invocation.run_id != scope.run_id or spec.source is not None):
            raise ServiceError("tool_binding_changed")
        target = await conn.scalar(select(runs.c.target).where(runs.c.id == scope.run_id))
        if not isinstance(target, dict):
            raise ServiceError("facts_corrupt")
        frozen = next((item for item in target.get("tools", [])
                       if isinstance(item, dict) and item.get("name") == spec.name), None)
        if frozen is None or fingerprint(frozen) != spec.fingerprint:
            raise ServiceError("tool_binding_changed")
        source = GrantContext.model_validate(data["source_grant"])
        if source.tools is not None and invocation.name not in source.tools:
            raise ServiceError("permission_denied", 403)
        agent = context["agent"]
        await self.collaboration.authorizer.tool(
            grant, agent, spec, connection=conn,
        )
        if grant.tools is not None and invocation.name not in grant.tools:
            raise ServiceError("permission_denied", 403)
        arguments = parse_json(invocation.arguments_json)
        if not isinstance(arguments, dict):
            raise ServiceError("invalid_input", 422)
        name = invocation.name
        if name in RECOVERY_TOOLS:
            return True
        if name in SOURCE_READ_TOOLS:
            path = arguments.get("path", ".")
            if not isinstance(path, str):
                raise ServiceError("invalid_input", 422)
            from krim_agent.sandbox.filesystem import _parts

            if path.startswith("/") or ".." in path.split("/") or "\\" in path:
                raise ServiceError("permission_denied", 403)
            _parts(path, directory=name in {"list", "find", "search"})
            if path.startswith(".krim") and not _under_directory(path, data["directory"]):
                raise ServiceError("permission_denied", 403)
            if name in {"find", "search"} and path == ".":
                # Recursive root traversal would include other managed copies.
                # List the source root, then inspect an explicit source subtree
                # or this descriptor's own copy instead.
                raise ServiceError("permission_denied", 403)
            return True
        if name in COPY_WRITE_TOOLS:
            if data["access"] != "write":
                raise ServiceError("permission_denied", 403)
            path = arguments.get("path")
            if not isinstance(path, str) or not _under_directory(path, data["directory"]):
                raise ServiceError("permission_denied", 403)
            from krim_agent.sandbox.filesystem import _parts

            if path.startswith("/") or ".." in path.split("/") or "\\" in path:
                raise ServiceError("permission_denied", 403)
            _parts(path)
            return True
        if name in PROCESS_TOOLS:
            process_id = arguments.get("process_id")
            if not isinstance(process_id, str):
                raise ServiceError("invalid_input", 422)
            record = (await conn.execute(select(
                development_processes.c.run_id, development_processes.c.session_id,
                development_processes.c.owner_id, development_processes.c.project_id,
                development_processes.c.handle,
            ).where(development_processes.c.process_id == process_id))).mappings().first()
            if (record is None
                    or record["run_id"] not in {data["original_run_id"], data["run_id"]}
                    or record["session_id"] != data["session_id"]
                    or record["owner_id"] != grant.owner_id
                    or record["project_id"] != grant.project_id):
                raise ServiceError("permission_denied", 403)
            environment = record["handle"].get("environment", {})
            descriptor_environment = data["environment"]
            decision = context["record"].intent.environment
            if (environment.get("owner_id") != grant.owner_id
                    or environment.get("project_id") != decision.project_id
                    or not isinstance(descriptor_environment, dict)):
                raise ServiceError("permission_denied", 403)
            return True
        # shell/stdin/spawn/external/other workspaces never widen through recovery.
        raise ServiceError("permission_denied", 403)

    # ---- durable facts ---------------------------------------------------

    async def facts(self, run_id: str) -> dict[str, JsonValue]:
        async def read(conn: AsyncConnection) -> dict[str, JsonValue]:
            context = await self.context_in_transaction(conn, run_id)
            if context is None:
                return cast(dict[str, JsonValue], await self._execution()
                            ._workspace_action_facts_in_transaction(conn, run_id))
            return await self._facts_in_transaction(conn, context)

        return cast(dict[str, JsonValue], await self.store.work_read(read))

    async def _facts_in_transaction(
        self, conn: AsyncConnection, context: dict[str, Any],
    ) -> dict[str, JsonValue]:
        data = context["descriptor"]
        record = context["record"]
        original_run = data["original_run_id"]
        call_id = _BOOTSTRAP + original_run
        operation_id = _BOOTSTRAP_OPERATION + original_run
        operation = (await conn.execute(select(
            development_operations.c.receipt,
        ).where(development_operations.c.operation_id == operation_id))).mappings().first()
        process = (await conn.execute(select(
            development_processes.c.process_id, development_processes.c.state,
            development_processes.c.execution_id, development_processes.c.handle,
        ).where(development_processes.c.operation_id == operation_id))).mappings().first()
        prepared = (await conn.execute(select(
            run_events.c.seq, run_events.c.data,
        ).where(
            run_events.c.run_id == original_run, run_events.c.kind == "workspace_prepared",
        ).order_by(run_events.c.seq))).mappings().all()
        prepared = [row for row in prepared if row["data"].get("operation_id") == operation_id]
        events = (await conn.execute(select(
            run_events.c.kind, run_events.c.data,
        ).where(run_events.c.run_id == original_run).order_by(run_events.c.seq))).mappings().all()
        requests: dict[str, dict[str, Any]] = {}
        denied = False
        started = False
        for event in events:
            payload = event["data"]
            if event["kind"] == "approval_request" and payload.get("call_id") == call_id:
                request = payload.get("request_id")
                if isinstance(request, str):
                    requests[request] = payload
            elif event["kind"] == "approval_reply":
                request = payload.get("request_id")
                reply = payload.get("reply")
                if (isinstance(request, str) and request in requests
                        and isinstance(reply, dict) and reply.get("allow") is False
                        and all(reply.get(key) == requests[request].get(key)
                                for key in ("call_id", "tool_hash", "arguments_hash"))):
                    denied = True
            elif event["kind"] == "tool_intent" and payload.get("call_id") == call_id:
                started = True
            elif (event["kind"] == "tool_end" and payload.get("call_id") == call_id
                    and payload.get("executor_started") is not False):
                started = True
        active_resources = await conn.scalar(select(func.count()).select_from(
            collaboration_resource_requests,
        ).where(
            collaboration_resource_requests.c.owner_run_id == original_run,
            collaboration_resource_requests.c.status.in_(
                ("waiting", "held", "job", "quarantined"),
            ),
        ))
        op_state = None
        if operation is not None:
            from krim_agent.collaboration.workspaces.host import _request_digest, _shell_fingerprint
            from krim_agent.development.contracts import OperationReceipt

            receipt = OperationReceipt.model_validate(operation["receipt"])
            identity = receipt.identity
            original_target = await conn.scalar(select(runs.c.target).where(
                runs.c.id == original_run,
            ))
            if (identity.operation_id != operation_id or identity.call_id != call_id
                    or identity.ownership.run_id != original_run
                    or identity.ownership.session_id != data["session_id"]
                    or identity.ownership.owner_id != context["grant"].owner_id
                    or identity.environment.project_id != context["grant"].project_id
                    or identity.request_digest != _request_digest(
                        _shell_fingerprint(original_target), data["directory"], record.intent,
                    )):
                raise ServiceError("facts_corrupt")
            op_state = receipt.state
        exit_code = process["handle"].get("exit_code") if process is not None else None
        active_action = (await conn.execute(select(
            peer_workspace_preparations.c.active_action_id,
        ).where(peer_workspace_preparations.c.id == data["preparation_id"]))).scalar_one_or_none()
        if data.get("issue_reason") == "active-unknown-action":
            # Issued for a ready preparation's active unknown action: the
            # bootstrap itself is registered; the unknown fact is that action
            # (or its authorized disposition on this same recovery run).
            classification = "unknown"
        elif prepared and op_state == "completed":
            classification = "complete_unregistered"
        elif (denied and operation is None and process is None and not started and not prepared
              and not active_resources):
            # Denial plus no admitted operation, intent, process or resource.
            # An accepted/unknown row is never proof of zero effects.
            classification = "denied_not_started"
        elif op_state == "failed" or (
            process is not None and process["state"] in {"exited", "failed", "cancelled"}
            and exit_code not in {None, 0}
        ):
            classification = "known_failed"
        else:
            classification = "unknown"
        return {
            "format": FACTS_FORMAT,
            "descriptor_id": data["descriptor_id"],
            "phase": context["phase"],
            "preparation_id": data["preparation_id"],
            "preparation_revision": record.revision,
            "access": data["access"],
            "directory": data["directory"],
            "original_run": {
                "run_id": original_run, "status": data["original_run_status"],
                "code": data["original_run_code"],
            },
            "classification": classification,
            "operation": None if op_state is None else {
                "operation_id": operation_id, "receipt_state": op_state,
            },
            "process": None if process is None else {
                "process_id": process["process_id"], "state": process["state"],
                "exit_code": exit_code, "execution_id": process["execution_id"],
            },
            "denied": denied, "bootstrap_started": started,
            "prepared_event_seq": prepared[-1]["seq"] if prepared else None,
            "active_resources": int(active_resources or 0),
            "active_action_id": active_action,
            "replay_forbidden": True,
            "note": "分类来自持久事实；complete_unregistered 仍需宿主核验后才可能 ready，"
                    "unknown 不得重派原调用。",
        }

    async def finish_action(
        self, run_id: str, action_id: str, expected_revision: int,
    ) -> dict[str, JsonValue]:
        """Close an unknown action's blocking ownership, never replay it."""
        execution = self._execution()

        async def write(conn: AsyncConnection) -> dict[str, JsonValue]:
            current_execution = await execution._execution_for_run(conn, run_id)
            if current_execution is None:
                raise ServiceError("permission_denied", 403)
            await self._live_context(conn, run_id)
            segment, _, claim = await execution._authority(conn, current_execution)
            record = await execution._workspace_lifecycle().for_segment(conn, segment["id"])
            action = await execution.workspace_action_context_in_transaction(
                conn, action_id=action_id,
            )
            if (record is None or action is None
                    or action.action.preparation_id != record.intent.preparation_id
                    or action.source_grant.context_key() != claim.delivery.grant.context_key()
                    or action.action.state != "unknown"):
                raise ServiceError("permission_denied", 403)
            row = (await conn.execute(select(peer_workspace_preparations).where(
                peer_workspace_preparations.c.id == record.intent.preparation_id,
            ))).mappings().one()
            marker = row["receipt"]
            if (row["active_action_id"] is None and isinstance(marker, dict)
                    and marker.get("closed_action_id") == action_id
                    and marker.get("expected_revision") == expected_revision):
                return {"closed": True, "replayed": True, "action_id": action_id,
                        "state": "unknown", "preserved": True}
            if row["revision"] != expected_revision or row["active_action_id"] != action_id:
                raise ServiceError("revision_conflict")
            old_run = action.action.operation_run_id
            if old_run is None:
                raise ServiceError("facts_corrupt")
            await self.collaboration.workspace_host._require_runs_quiet(conn, {old_run})
            from krim_agent.storage.collaboration_resource_host_models import (
                collaboration_resource_stop_proofs,
            )

            processes = (await conn.execute(select(development_processes).where(
                development_processes.c.run_id == old_run,
            ))).mappings().all()
            for process in processes:
                proof = await conn.scalar(select(collaboration_resource_stop_proofs.c.proof).where(
                    collaboration_resource_stop_proofs.c.run_id == old_run,
                    collaboration_resource_stop_proofs.c.job_id
                    == "development:" + process["operation_id"],
                ))
                if (not isinstance(proof, dict)
                        or proof.get("process_id") != process["process_id"]
                        or proof.get("execution_id") != process["execution_id"]
                        or proof.get("request_digest") != process["request_digest"]):
                    raise ServiceError("workspace_busy")
            if not isinstance(marker, dict):
                raise ServiceError("facts_corrupt")
            # Persist the disposition separately from the unknown action and its
            # receipt. New effects use current reads/CAS; the old id stays unknown.
            await conn.execute(update(peer_workspace_preparations).where(
                peer_workspace_preparations.c.id == record.intent.preparation_id,
                peer_workspace_preparations.c.revision == expected_revision,
            ).values(active_action_id=None, revision=expected_revision + 1,
                     receipt={**marker, "closed_action_id": action_id,
                              "closed_action_run_id": run_id,
                              "expected_revision": expected_revision, "preserved": True,
                              "disposition_format": "peer-workspace-action-disposition/1"},
                     updated_at=time.time()))
            # Read the action again in this transaction: no state/result rewrite.
            state = await conn.scalar(select(peer_workspace_actions.c.state).where(
                peer_workspace_actions.c.id == action_id,
            ))
            if state != "unknown":
                raise ServiceError("revision_conflict")
            return {"closed": True, "replayed": False, "action_id": action_id,
                    "state": "unknown", "preserved": True}

        return cast(dict[str, JsonValue], await self.store.work_write(write, lambda: _none()))

    # ---- retire ----------------------------------------------------------

    async def finish(
        self, run_id: str, expected_revision: int, *, preserve: bool = True,
    ) -> dict[str, JsonValue]:
        if preserve is not True:
            # This round only closes a preparation; deletion is never implicit.
            raise ServiceError("invalid_input", 422)

        async def write(conn: AsyncConnection) -> dict[str, JsonValue]:
            context = await self.context_in_transaction(conn, run_id)
            if context is None:
                raise ServiceError("workspace_contract_required")
            data = context["descriptor"]
            digest = fingerprint({
                "descriptor_id": data["descriptor_id"],
                "expected_revision": expected_revision, "preserve": True,
            })
            row = (await conn.execute(select(peer_workspace_preparations).where(
                peer_workspace_preparations.c.id == data["preparation_id"],
            ))).mappings().one()
            if row["state"] == "retired":
                receipt = row["receipt"]
                if (isinstance(receipt, dict) and receipt.get("format") == RETIRE_FORMAT
                        and receipt.get("descriptor_id") == data["descriptor_id"]
                        and receipt.get("request_fingerprint") == digest):
                    return {
                        "retired": True, "replayed": True,
                        "preparation_id": data["preparation_id"],
                        "revision": row["revision"], "expected_revision": expected_revision,
                        "classification": receipt.get("classification"), "preserved": True,
                    }
                raise ServiceError("revision_conflict")
            if row["state"] not in {"failed", "unknown"} or row["active_action_id"] is not None:
                raise ServiceError("workspace_busy")
            if row["revision"] != expected_revision:
                raise ServiceError("revision_conflict")
            host = self.collaboration.workspace_host
            if host is None:
                raise ServiceError("workspace_contract_required")
            if data["original_run_id"] != run_id:
                await host._require_runs_quiet(conn, {data["original_run_id"]})
            else:
                from krim_agent.storage.subagent_models import subagent_child_runs

                children = set((await conn.scalars(select(subagent_child_runs.c.run_id).where(
                    subagent_child_runs.c.owner_session_id == data["session_id"],
                ))).all())
                if children:
                    await host._require_runs_quiet(conn, children)
                active_process = await conn.scalar(select(development_processes.c.process_id).where(
                    development_processes.c.run_id == run_id,
                    development_processes.c.state.in_(("accepted", "running", "unknown")),
                ))
                # The recovery session_state tool itself owns no project lease.
                active_resource = await conn.scalar(select(
                    collaboration_resource_requests.c.id,
                ).where(
                    collaboration_resource_requests.c.owner_run_id == run_id,
                    collaboration_resource_requests.c.status.in_(
                        ("waiting", "held", "job", "quarantined"),
                    ),
                ))
                if active_process is not None or active_resource is not None:
                    raise ServiceError("workspace_busy")
            facts = await self._facts_in_transaction(conn, context)
            receipt_payload = {
                "format": RETIRE_FORMAT,
                "descriptor_id": data["descriptor_id"],
                "run_id": run_id,
                "request_fingerprint": digest,
                "classification": facts["classification"],
                "original_run_id": data["original_run_id"],
                "directory": data["directory"],
                "preserved": True,
                "removed_files": 0,
                "finished_at": time.time(),
            }
            await conn.execute(update(peer_workspace_preparations).where(
                peer_workspace_preparations.c.id == data["preparation_id"],
                peer_workspace_preparations.c.revision == expected_revision,
            ).values(state="retired", receipt=receipt_payload,
                     revision=expected_revision + 1, updated_at=time.time()))
            return {
                "retired": True, "replayed": False,
                "preparation_id": data["preparation_id"],
                "revision": expected_revision + 1, "expected_revision": expected_revision,
                "classification": facts["classification"], "preserved": True,
            }

        async def confirm() -> dict[str, JsonValue] | None:
            async def read(conn: AsyncConnection) -> dict[str, JsonValue] | None:
                context = await self.context_in_transaction(conn, run_id)
                if context is None:
                    return None
                row = (await conn.execute(select(
                    peer_workspace_preparations.c.state,
                    peer_workspace_preparations.c.revision,
                    peer_workspace_preparations.c.receipt,
                ).where(peer_workspace_preparations.c.id == context["descriptor"][
                    "preparation_id"
                ]))).mappings().first()
                if row is None or row["state"] != "retired" or not isinstance(
                    row["receipt"], dict,
                ):
                    return None
                data = context["descriptor"]
                expected = fingerprint({"descriptor_id": data["descriptor_id"],
                                        "expected_revision": expected_revision, "preserve": True})
                if (row["receipt"].get("descriptor_id") != data["descriptor_id"]
                        or row["receipt"].get("request_fingerprint") != expected):
                    return None
                return {
                    "retired": True, "replayed": True,
                    "preparation_id": context["descriptor"]["preparation_id"],
                    "revision": row["revision"], "expected_revision": expected_revision,
                    "classification": row["receipt"].get("classification"), "preserved": True,
                }

            return cast(dict[str, JsonValue] | None, await self.store.work_read(read))

        return cast(dict[str, JsonValue], await self.store.work_write(write, confirm))


async def _none() -> None:
    return None
