"""Fixed read-only review of one stopped writer copy, within the same delivery.

C0 owns consumer Session/Turn admission, phase2 projection, SDK parking, and
RunService reconciliation. This module owns only source references, their live
checks, and wait references to the existing workspace-action ledger.
"""
from __future__ import annotations

import importlib
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, cast

from pydantic import Field, ValidationError
from sqlalchemy import Table, insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from krim_agent.collaboration.contracts import DeliveryClaim, GrantContext
from krim_agent.contracts import ServiceError, StrictModel, ToolObservation, fingerprint
from krim_agent.storage.collaboration_execution_models import execution_segments as segments
from krim_agent.storage.collaboration_resource_host_models import collaboration_resource_stop_proofs
from krim_agent.storage.collaboration_resource_models import collaboration_resource_requests
from krim_agent.storage.development_models import development_operations, development_processes
from krim_agent.storage.models import park_checkpoints, run_events, runs, turns
from krim_agent.storage.peer_workspace_models import peer_workspace_actions
from krim_agent.storage.subagent_models import (
    subagent_activations,
    subagent_child_runs,
    subagent_members,
    subagent_tasks,
    subagent_trees,
)
from krim_agent.tools.core import ToolSpec
from krim_agent.tools.session import SessionToolScope

from .workspace_contracts import PeerWorkspacePreparation

_TERMINAL_RUNS = frozenset({"completed", "failed", "aborted", "interrupted"})
_TERMINAL_TASKS = frozenset({
    "completed", "aborted", "error", "max_tokens", "refusal", "interrupted",
})
_CONSUMER_TOOLS = frozenset({
    "collab_work_mode_status", "collab_workspace_status", "collab_workspace_collect",
    "collab_workspace_action", "collab_workspace_integrate", "collab_workspace_discard", "ask_user",
})
_ACTION_TOOLS = frozenset({"collab_workspace_integrate", "collab_workspace_discard"})
_WAIT_FORMAT = "peer-workspace-action-wait/1"


class ConsumerSource(StrictModel):
    format: Literal["peer-workspace-consumer-source/1"] = "peer-workspace-consumer-source/1"
    delivery_id: str
    conversation_id: str
    agent_id: str
    source_phase: Literal[0, 1]
    source_segment_id: str
    source_session_id: str
    source_turn_id: str
    source_run_id: str
    preparation_id: str
    preparation_identity: str
    binding_fingerprint: str
    snapshot_identity: str
    grant_context_key: str
    environment_revision: str
    closed_write_revision: int = Field(ge=0)
    selection_id: str | None
    selection_revision: int = Field(ge=0)

    @property
    def identity(self) -> str:
        return fingerprint(self.model_dump(mode="json"))


class ConsumerRecord(StrictModel):
    format: Literal["peer-workspace-consumer/1"] = "peer-workspace-consumer/1"
    gate_version: Literal["peer-workspace-consumer-tools/1"] = "peer-workspace-consumer-tools/1"
    source: ConsumerSource
    source_fingerprint: str
    current_wait: dict[str, Any] | None = None


@dataclass(frozen=True)
class ConsumerContext:
    phase: dict[str, Any]
    continuation: dict[str, Any]
    record: ConsumerRecord
    claim: DeliveryClaim
    source_phase: dict[str, Any]
    preparation: PeerWorkspacePreparation


@dataclass(frozen=True)
class ConsumerArtifactSource:
    preparation: PeerWorkspacePreparation
    claim: DeliveryClaim
    phase: dict[str, Any]
    reader_phase: dict[str, Any]


def _phases() -> Any:
    return importlib.import_module("krim_agent.collaboration.execution.phases")


def _table() -> Table:
    module = importlib.import_module("krim_agent.storage.collaboration_execution_models")
    table = getattr(module, "execution_continuations", None)
    required = {"consumer_state", "consumer_record", "consumer_revision", "consumer_turn_id",
                "consumer_segment_id", "consumer_session_id", "consumer_run_id",
                "consumer_launch", "consumer_agent_grant", "consumer_projection_hash"}
    if not isinstance(table, Table) or not required.issubset(table.c.keys()):
        raise ServiceError("schema_upgrade_required")
    return table


def _record(value: object) -> ConsumerRecord:
    try:
        result = ConsumerRecord.model_validate(value)
    except (ValidationError, ValueError, TypeError):
        raise ServiceError("facts_corrupt") from None
    if result.source_fingerprint != result.source.identity:
        raise ServiceError("facts_corrupt")
    return result


def consumer_tool_allowed(spec: ToolSpec) -> bool:
    """No project file/command surface, even when a wrapper claims read risk."""
    seen: set[int] = set()
    current: ToolSpec | None = spec
    while current is not None:
        if id(current) in seen:
            raise ServiceError("tool_binding_changed")
        seen.add(id(current))
        if (current.name not in _CONSUMER_TOOLS or current.source is not None
                or current.capability not in {"session_read", "session_state"}):
            return False
        current = current.binding_target
    return True


def pending_consumer_waits(events: Sequence[Mapping[str, Any]]) -> tuple[dict[str, Any], ...]:
    """References only; the action ledger supplies every result and permission."""
    resolved = {event["data"].get("wait_id"): event["data"] for event in events
                if event["kind"] == "workspace_action_wait_resolved"}
    waits: dict[str, dict[str, Any]] = {}
    for event in events:
        if event["kind"] != "workspace_action_wait":
            continue
        body = event["data"]
        wait_id = body.get("wait_id")
        if (body.get("format") != _WAIT_FORMAT or not isinstance(wait_id, str)
                or not isinstance(body.get("action_id"), str)):
            raise ServiceError("facts_corrupt")
        if wait_id in waits and waits[wait_id] != body:
            raise ServiceError("facts_corrupt")
        if wait_id in resolved:
            if resolved[wait_id].get("action_id") != body["action_id"]:
                raise ServiceError("facts_corrupt")
        else:
            waits[wait_id] = dict(body)
    return tuple(waits.values())


class WorkspaceConsumerMixin:
    """Domain hooks only. No runtimes, dispatch loops, approvals, or file effects."""

    async def _workspace_consumer_source_quiet(
        self: Any, conn: AsyncConnection, source_phase: Mapping[str, Any],
    ) -> None:
        """A terminal writer's aggregate delivery lease is not a live Run."""
        actual = (await conn.execute(select(
            turns.c.id, turns.c.run_id, turns.c.status.label("turn_status"),
            runs.c.status.label("run_status"), runs.c.stop_requested,
        ).join(runs, turns.c.run_id == runs.c.id).where(
            turns.c.id == source_phase["turn_id"],
        ))).mappings().one_or_none()
        if (actual is None or actual["run_id"] != source_phase["run_id"]
                or actual["run_status"] != "completed" or actual["turn_status"] != "completed"
                or actual["stop_requested"]):
            raise ServiceError("workspace_busy")
        source_session = await conn.scalar(select(segments.c.session_id).where(
            segments.c.id == source_phase["segment_id"],
        ))
        related_segments = (await conn.execute(select(segments).where(
            segments.c.id == source_phase["segment_id"],
        ))).mappings().all()
        binding_ids = [row["workspace"].get("binding_id") for row in related_segments
                       if isinstance(row["workspace"], dict)]
        related = _phases().phase_history
        writer_ids = set((await conn.execute(select(related.c.run_id).join(
            segments, related.c.segment_id == segments.c.id,
        ).where(segments.c.workspace["binding_id"].as_string().in_(binding_ids or ["__none__"]),
                related.c.phase.in_((0, 1))))).scalars())
        writer_ids.discard(None)
        writer_ids.add(source_phase["run_id"])
        if await conn.scalar(select(turns.c.id).join(
            segments, turns.c.session_id == segments.c.session_id,
        ).where(segments.c.workspace["binding_id"].as_string().in_(binding_ids or ["__none__"]),
                turns.c.status.in_(("queued", "running"))).limit(1)) is not None:
            raise ServiceError("workspace_busy")
        source_sessions = set((await conn.execute(select(segments.c.session_id).where(
            segments.c.workspace["binding_id"].as_string().in_(binding_ids or ["__none__"]),
        ))).scalars())
        source_sessions.add(source_session)
        source_sessions.discard(None)
        child_ids = set((await conn.execute(select(subagent_child_runs.c.run_id).where(
            subagent_child_runs.c.owner_session_id.in_(source_sessions),
        ))).scalars())
        tree_ids = select(subagent_trees.c.id).where(
            subagent_trees.c.session_id.in_(source_sessions),
        )
        if await conn.scalar(select(subagent_tasks.c.id).where(
            subagent_tasks.c.tree_id.in_(tree_ids),
            subagent_tasks.c.status.not_in(tuple(_TERMINAL_TASKS)),
        ).limit(1)) is not None:
            raise ServiceError("workspace_busy")
        if await conn.scalar(select(subagent_activations.c.id).join(
            subagent_members, subagent_activations.c.agent_id == subagent_members.c.id,
        ).where(subagent_activations.c.tree_id.in_(tree_ids),
                subagent_members.c.role == "agent",
                subagent_activations.c.status != "released").limit(1)) is not None:
            raise ServiceError("workspace_busy")
        ids = child_ids | writer_ids
        if await conn.scalar(select(runs.c.id).where(
            runs.c.id.in_(ids), runs.c.status.not_in(tuple(_TERMINAL_RUNS)),
        ).limit(1)) is not None:
            raise ServiceError("workspace_busy")
        if await conn.scalar(select(development_processes.c.process_id).where(
            development_processes.c.run_id.in_(ids),
            development_processes.c.state.in_(("accepted", "running", "unknown")),
        ).limit(1)) is not None:
            raise ServiceError("workspace_busy")
        stopped = (await conn.execute(select(development_processes).where(
            development_processes.c.run_id.in_(ids),
        ))).mappings().all()
        for process in stopped:
            proof = await conn.scalar(select(collaboration_resource_stop_proofs.c.proof).where(
                collaboration_resource_stop_proofs.c.job_id
                == "development:" + process["operation_id"],
                collaboration_resource_stop_proofs.c.run_id == process["run_id"],
            ))
            if (not isinstance(proof, dict) or proof.get("process_id") != process["process_id"]
                    or proof.get("execution_id") != process["execution_id"]
                    or proof.get("request_digest") != process["request_digest"]):
                raise ServiceError("workspace_busy")
        if await conn.scalar(select(development_operations.c.operation_id).where(
            development_operations.c.run_id.in_(ids),
            development_operations.c.receipt["state"].as_string().in_(
                ("accepted", "running", "unknown"),
            ),
        ).limit(1)) is not None:
            raise ServiceError("execution_unknown")
        if await conn.scalar(select(collaboration_resource_requests.c.id).where(
            collaboration_resource_requests.c.owner_run_id.in_(ids),
            collaboration_resource_requests.c.status.in_(("waiting", "held", "job", "quarantined")),
        ).limit(1)) is not None:
            raise ServiceError("workspace_busy")

    async def reserve_workspace_consumer_in_transaction(
        self: Any, conn: AsyncConnection, claim: DeliveryClaim, writer_turn: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        """Freeze one stopped copy; C0 then admits exactly one consumer Turn."""
        table = _table()
        await self.deliveries._owned(conn, claim)
        phase = await _phases().current(conn, claim.delivery.id)
        if (phase is None or phase["phase"] not in {0, 1}
                or phase["turn_id"] != writer_turn["id"]):
            raise ServiceError("revision_conflict")
        segment, _, source_claim = await self._authority(conn, phase)
        if source_claim.delivery.grant.context_key() != claim.delivery.grant.context_key():
            raise ServiceError("permission_denied", 403)
        preparation = await self._workspace_lifecycle().for_segment(conn, phase["segment_id"])
        if preparation is None:
            return None
        await self._workspace_consumer_source_quiet(conn, phase)
        if (preparation.intent.phase != "ready" or preparation.binding is None
                or preparation.intent.agent_id != claim.delivery.target.agent_id):
            raise ServiceError("workspace_unavailable")
        row = (await conn.execute(select(table).where(
            table.c.delivery_id == claim.delivery.id,
        ))).mappings().one_or_none()
        prior = (_record(row["consumer_record"])
                 if row is not None and row["consumer_record"] is not None else None)
        prep_row = await self._workspace_lifecycle().get_preparation(
            conn, preparation.intent.preparation_id,
        )
        if prep_row.clean_write_revision == prep_row.last_write_revision:
            return None
        from krim_agent.storage.peer_workspace_models import peer_workspace_preparations

        active_action = await conn.scalar(select(
            peer_workspace_preparations.c.active_action_id,
        ).where(peer_workspace_preparations.c.id == preparation.intent.preparation_id))
        if active_action is not None:
            raise ServiceError("workspace_busy")
        grant = claim.delivery.grant
        selection = await self._workspace_lifecycle().selection(
            conn, grant, claim.delivery.conversation_id, claim.delivery.target.agent_id,
        )
        snapshot = await self._workspace_snapshot(conn, preparation, grant)
        source = ConsumerSource(
            delivery_id=claim.delivery.id, conversation_id=claim.delivery.conversation_id,
            agent_id=claim.delivery.target.agent_id, source_phase=phase["phase"],
            source_segment_id=phase["segment_id"], source_session_id=segment["session_id"],
            source_turn_id=phase["turn_id"], source_run_id=phase["run_id"],
            preparation_id=preparation.intent.preparation_id,
            preparation_identity=preparation.intent.identity,
            binding_fingerprint=fingerprint(preparation.binding.model_dump(mode="json")),
            snapshot_identity=snapshot.identity, grant_context_key=grant.context_key(),
            environment_revision=preparation.intent.environment.environment_revision,
            closed_write_revision=preparation.last_write_revision,
            selection_id=selection.id if selection is not None else None,
            selection_revision=selection.revision if selection is not None else 0,
        )
        if prior is not None:
            if prior.source != source or row is None:
                raise ServiceError("revision_conflict")
            await self._check_grant_chain(conn, grant)
            return dict(row)
        record = ConsumerRecord(source=source, source_fingerprint=source.identity)
        now = time.time()
        if row is None:
            await conn.execute(insert(table).values(
                delivery_id=claim.delivery.id, revision=1, state="execution", planner={},
                consumer_state="reserved", consumer_record=record.model_dump(mode="json"),
                consumer_revision=1, created_at=now, updated_at=now,
            ))
        else:
            if row["consumer_state"] is not None:
                raise ServiceError("revision_conflict")
            changed = await conn.execute(update(table).where(
                table.c.delivery_id == claim.delivery.id,
                table.c.consumer_record.is_(None), table.c.consumer_state.is_(None),
                table.c.revision == row["revision"],
            ).values(consumer_state="reserved", consumer_record=record.model_dump(mode="json"),
                     consumer_revision=1, revision=row["revision"] + 1, updated_at=now))
            if changed.rowcount != 1:
                raise ServiceError("revision_conflict")
        await self._check_grant_chain(conn, grant)
        return dict((await conn.execute(select(table).where(
            table.c.delivery_id == claim.delivery.id,
        ))).mappings().one())

    async def workspace_consumer_context_in_transaction(
        self: Any, conn: AsyncConnection, phase: Mapping[str, Any], *,
        scope: SessionToolScope | None = None, producer: bool = False,
        allow_retired: bool = True, active: bool = True,
    ) -> ConsumerContext | None:
        if phase.get("phase") != 2:
            return None
        table = _table()
        row = (await conn.execute(select(table).where(
            table.c.delivery_id == phase["delivery_id"],
        ))).mappings().one_or_none()
        if row is None:
            raise ServiceError("facts_corrupt")
        record = _record(row["consumer_record"])
        if (phase.get("is_current") is not True or row["consumer_state"] not in {
                "admitted", "waiting", "completed"}
                or phase["segment_id"] != row["consumer_segment_id"]
                or phase["turn_id"] != row["consumer_turn_id"]):
            raise ServiceError("permission_denied", 403)
        if producer:
            self._host_producer_fence(phase["run_id"])
            live = (await conn.execute(select(runs.c.status, runs.c.stop_requested).where(
                runs.c.id == phase["run_id"],
            ))).mappings().one_or_none()
            if live is None or live["status"] != "running" or live["stop_requested"]:
                raise ServiceError("permission_denied", 403)
        segment, _, claim = await self._authority(conn, phase, active=active or producer)
        source = record.source
        if (segment["workspace"] is not None
                or segment["session_id"] != row["consumer_session_id"]
                or claim.delivery.id != source.delivery_id
                or claim.delivery.conversation_id != source.conversation_id
                or claim.delivery.target.agent_id != source.agent_id
                or claim.delivery.grant.context_key() != source.grant_context_key):
            raise ServiceError("target_binding_changed")
        if scope is not None:
            scope.check()
            grant = claim.delivery.grant
            if (scope.run_id != phase["run_id"] or scope.turn_id != phase["turn_id"]
                    or scope.session_id != segment["session_id"]
                    or scope.workspace_id != grant.workspace_id
                    or scope.project_id != grant.project_id
                    or scope.actor.principal_id != grant.principal.principal_id
                    or scope.actor.generation != grant.principal.generation):
                raise ServiceError("permission_denied", 403)
        source_phase = await _phases().by_turn(conn, source.source_turn_id)
        if (source_phase is None or source_phase["phase"] != source.source_phase
                or source_phase["run_id"] != source.source_run_id
                or source_phase["segment_id"] != source.source_segment_id
                or source_phase["delivery_id"] != source.delivery_id):
            raise ServiceError("facts_corrupt")
        # A successful action may have retired the old writable binding. Read
        # its exact historical source without re-authorizing it as a ready writer.
        prior_claim = DeliveryClaim.model_validate(source_phase["claim"])
        if prior_claim.delivery.grant.context_key() != source.grant_context_key:
            raise ServiceError("target_binding_changed")
        await self.recheck_capability_source(conn, prior_claim)
        await self._project_identity(
            conn, source.source_session_id, prior_claim.delivery.grant,
        )
        preparation = await self._workspace_lifecycle().get_preparation(conn, source.preparation_id)
        if (preparation.intent.identity != source.preparation_identity
                or preparation.intent.segment_id != source.source_segment_id
                or preparation.last_write_revision != source.closed_write_revision
                or preparation.binding is None
                or fingerprint(preparation.binding.model_dump(mode="json"))
                != source.binding_fingerprint
                or preparation.intent.environment.environment_revision
                != source.environment_revision):
            raise ServiceError("target_binding_changed")
        allowed = {"ready", "retired"} if allow_retired else {"ready"}
        if preparation.intent.phase not in allowed:
            raise ServiceError("workspace_unavailable")
        if preparation.intent.phase == "ready":
            snapshot = await self._workspace_snapshot(conn, preparation, claim.delivery.grant)
            if snapshot.identity != source.snapshot_identity:
                raise ServiceError("target_binding_changed")
        selected = await self._workspace_lifecycle().selection(
            conn, claim.delivery.grant, source.conversation_id, source.agent_id,
        )
        if ((selected.id if selected is not None else None) != source.selection_id
                or (selected.revision if selected is not None else 0) != source.selection_revision):
            raise ServiceError("revision_conflict")
        await self._check_grant_chain(conn, claim.delivery.grant)
        if scope is not None:
            scope.check()
        return ConsumerContext(dict(phase), dict(row), record, claim,
                               dict(source_phase), preparation)

    async def resolve_workspace_consumer_source_in_transaction(
        self: Any, conn: AsyncConnection, phase: Mapping[str, Any], *,
        requested_delivery_id: str, operation: str, allow_retired: bool = False,
    ) -> ConsumerArtifactSource | None:
        context = await self.workspace_consumer_context_in_transaction(
            conn, phase, producer=False, allow_retired=allow_retired, active=False,
        )
        if context is None:
            return None
        source = context.record.source
        if requested_delivery_id != source.delivery_id or operation not in {
            "read", "collect", "integrate", "discard",
        }:
            raise ServiceError("permission_denied", 403)
        await self._workspace_consumer_source_quiet(conn, context.source_phase)
        await self._workspace_lifecycle().check(
            conn, context.claim.delivery.grant, source.conversation_id, source.agent_id, operation,
        )
        return ConsumerArtifactSource(context.preparation, context.claim,
                                      context.source_phase, context.phase)

    async def authorize_workspace_consumer_tool_in_transaction(
        self: Any, conn: AsyncConnection, scope: SessionToolScope, spec: ToolSpec,
    ) -> None:
        phase = await _phases().by_run(conn, scope.run_id, current=True)
        if phase is None:
            return
        context = await self.workspace_consumer_context_in_transaction(
            conn, phase, scope=scope, producer=True,
        )
        if context is not None and (not consumer_tool_allowed(spec)
                                    or context.continuation["consumer_state"] == "waiting"):
            raise ServiceError("permission_denied", 403)

    async def authorize_workspace_consumer_model_in_transaction(
        self: Any, conn: AsyncConnection, scope: SessionToolScope,
    ) -> None:
        phase = await _phases().by_run(conn, scope.run_id, current=True)
        if phase is None:
            return
        context = await self.workspace_consumer_context_in_transaction(
            conn, phase, scope=scope, producer=True,
        )
        if context is not None and context.continuation["consumer_state"] == "waiting":
            wait = context.record.current_wait
            if wait is None or not wait.get("resolved"):
                raise ServiceError("workspace_busy")

    async def _workspace_consumer_wait_evidence(
        self: Any, conn: AsyncConnection, context: ConsumerContext, wait: Mapping[str, Any],
    ) -> None:
        await verify_consumer_wait_evidence(
            conn, context.phase["run_id"], context.record.source.preparation_id, wait,
        )

    async def workspace_consumer_boundary(
        self: Any, run_id: str, boundary: Any, checkpoint: Callable[..., dict[str, Any]],
    ) -> Any | None:
        """Park only to observe an already accepted exact host action."""
        if boundary.run_id != run_id:
            raise ServiceError("permission_denied", 403)
        table = _table()

        async def load(conn: AsyncConnection) -> ConsumerContext | None:
            phase = await _phases().by_run(conn, run_id, current=True)
            return (await self.workspace_consumer_context_in_transaction(
                conn, phase, producer=True,
            ) if phase is not None else None)

        context = await self.store.work_read(load)
        if context is None:
            return None
        events = await self.store.work_read(lambda conn: conn.execute(select(run_events).where(
            run_events.c.run_id == run_id,
        ).order_by(run_events.c.seq)))
        rows = [dict(row) for row in events.mappings()]
        resolved = {event["data"].get("action_id") for event in rows
                    if event["kind"] == "workspace_action_wait_resolved"}
        accepted = _accepted_action_results(rows, resolved)
        if not accepted:
            return None
        if len(accepted) != 1:
            raise ServiceError("workspace_busy")
        observation = accepted[0]
        observed_action = cast(dict[str, Any], observation.value)
        action_id = observed_action["id"]
        park_type = getattr(importlib.import_module("krim_agent.agent_sdk.adapter"),
                            "HostBoundaryPark", None)
        if park_type is None:
            raise ServiceError("workspace_contract_required")
        if (context.record.current_wait is not None
                and not context.record.current_wait.get("resolved")):
            async def prior(conn: AsyncConnection) -> dict[str, Any]:
                fresh = await load(conn)
                if fresh is None or fresh.record.current_wait is None:
                    raise ServiceError("revision_conflict")
                wait = fresh.record.current_wait
                if wait.get("action_id") != action_id:
                    raise ServiceError("workspace_busy")
                await self._workspace_consumer_wait_evidence(conn, fresh, wait)
                return dict(wait)
            wait = await self.store.work_read(prior)
            return park_type(wait_id=wait["wait_id"], evidence_fingerprint=fingerprint(wait))
        _paired_boundary(boundary.messages)
        saved = checkpoint(list(boundary.messages))
        digest = fingerprint(saved)
        if (saved.get("format") not in {"sdk-host-v2", "sdk-probe-v1"}
                or saved.get("run_id") != run_id or saved.get("response_complete") is not True):
            raise ServiceError("facts_corrupt")
        await self.store.write_checkpoint(run_id, saved, digest)

        async def write(conn: AsyncConnection) -> dict[str, Any]:
            fresh = await load(conn)
            if fresh is None:
                raise ServiceError("permission_denied", 403)
            action = await self._workspace_consumer_action(conn, fresh, action_id)
            if observed_action["request"] != action["request"]:
                raise ServiceError("facts_corrupt")
            marker = {
                "format": _WAIT_FORMAT,
                "wait_id": "consumer-wait-" + fingerprint({"run_id": run_id,
                                                          "action_id": action_id})[:48],
                "consumer_run_id": run_id, "preparation_id": fresh.record.source.preparation_id,
                "action_id": action_id, "action_request_hash": action["request_hash"],
                "checkpoint_fingerprint": digest, "closed_step": boundary.step,
                "call_id": observation.call_id, "provider_call_id": observation.provider_call_id,
                "resolved": False,
            }
            _action_checkpoint(saved, observation)
            current_wait = fresh.record.current_wait
            if current_wait is not None and not current_wait.get("resolved"):
                if current_wait != marker:
                    raise ServiceError("workspace_busy")
                return marker
            stored = (await conn.execute(select(park_checkpoints).where(
                park_checkpoints.c.run_id == run_id,
            ))).mappings().one_or_none()
            if (stored is None or stored["fingerprint"] != digest
                    or fingerprint(stored["checkpoint"]) != digest):
                raise ServiceError("facts_corrupt")
            record = fresh.record.model_copy(update={"current_wait": marker})
            changed = await conn.execute(update(table).where(
                table.c.delivery_id == fresh.claim.delivery.id,
                table.c.consumer_revision == fresh.continuation["consumer_revision"],
                table.c.consumer_turn_id == fresh.phase["turn_id"],
            ).values(consumer_state="waiting", consumer_record=record.model_dump(mode="json"),
                     consumer_revision=fresh.continuation["consumer_revision"] + 1,
                     updated_at=time.time()))
            if changed.rowcount != 1:
                raise ServiceError("revision_conflict")
            await self.store._event(conn, run_id, "workspace_action_wait", marker,
                                    "workspace-action-wait:" + marker["wait_id"])
            await self._check_grant_chain(conn, fresh.claim.delivery.grant)
            self._host_producer_fence(run_id)
            return marker

        async def confirm() -> dict[str, Any] | None:
            async def read(conn: AsyncConnection) -> dict[str, Any] | None:
                fresh = await load(conn)
                wait = fresh.record.current_wait if fresh is not None else None
                if fresh is None or wait is None or wait.get("action_id") != action_id:
                    return None
                if (wait.get("checkpoint_fingerprint") != digest
                        or wait.get("call_id") != observation.call_id):
                    return None
                await self._workspace_consumer_wait_evidence(conn, fresh, wait)
                return dict(wait)
            return cast(dict[str, Any] | None, await self.store.work_read(read))

        marker = await self.store.work_write(write, confirm)
        return park_type(wait_id=marker["wait_id"], evidence_fingerprint=fingerprint(marker))

    async def _workspace_consumer_action(
        self: Any, conn: AsyncConnection, context: ConsumerContext, action_id: str,
    ) -> dict[str, Any]:
        row = (await conn.execute(select(peer_workspace_actions).where(
            peer_workspace_actions.c.id == action_id,
            peer_workspace_actions.c.preparation_id == context.record.source.preparation_id,
        ))).mappings().one_or_none()
        if row is None:
            raise ServiceError("permission_denied", 403)
        grant = GrantContext.model_validate(row["grant"])
        if grant.context_key() != context.record.source.grant_context_key:
            raise ServiceError("permission_denied", 403)
        await self._check_grant_chain(conn, grant)
        if fingerprint(row["request"]) != row["request_hash"]:
            raise ServiceError("facts_corrupt")
        return dict(row)

    async def resolved_workspace_consumer_action_facts(
        self: Any, run_id: str,
    ) -> dict[str, Any] | None:
        """Authorized host history input after resume; never new user authority."""
        async def read(conn: AsyncConnection) -> dict[str, Any] | None:
            phase = await _phases().by_run(conn, run_id, current=True)
            if phase is None:
                return None
            context = await self.workspace_consumer_context_in_transaction(
                conn, phase, producer=True,
            )
            if context is None:
                return None
            wait = context.record.current_wait
            if wait is None or not wait.get("resolved"):
                return None
            action = await self._workspace_consumer_action(conn, context, wait["action_id"])
            if action["request_hash"] != wait.get("action_request_hash"):
                raise ServiceError("facts_corrupt")
            resolved = await conn.scalar(select(run_events.c.data).where(
                run_events.c.run_id == run_id,
                run_events.c.event_id == "workspace-action-wait-resolved:" + wait["wait_id"],
            ))
            if (not isinstance(resolved, dict) or resolved.get("action_id") != action["id"]
                    or resolved.get("state") != action["state"]
                    or resolved.get("result_fingerprint") != fingerprint({
                        "state": action["state"], "outcome": action["outcome"],
                        "removed_files": action["removed_files"],
                    })):
                raise ServiceError("facts_corrupt")
            return {
                "host_operation": "workspace_action_result", "wait_id": wait["wait_id"],
                "preparation_id": context.record.source.preparation_id,
                "action_id": action["id"], "state": action["state"],
                "outcome": action["outcome"], "removed_files": action["removed_files"],
                "replay_forbidden": True,
            }

        return cast(dict[str, Any] | None, await self.store.work_read(read))

    async def reconcile_workspace_consumer_wait_in_transaction(
        self: Any, conn: AsyncConnection, run_id: str,
    ) -> dict[str, Any] | None:
        """Resolve an observation reference; C0's RunService owns actual resume."""
        phase = await _phases().by_run(conn, run_id, current=True)
        if phase is None:
            return None
        context = await self.workspace_consumer_context_in_transaction(conn, phase)
        if context is None:
            return None
        wait = context.record.current_wait
        if wait is None:
            return None
        if wait.get("consumer_run_id") != run_id or wait.get("format") != _WAIT_FORMAT:
            raise ServiceError("facts_corrupt")
        if not wait.get("resolved"):
            await self._workspace_consumer_wait_evidence(conn, context, wait)
        action = await self._workspace_consumer_action(conn, context, wait["action_id"])
        if action["request_hash"] != wait.get("action_request_hash"):
            raise ServiceError("facts_corrupt")
        if action["state"] == "accepted":
            return None
        if action["state"] not in {"completed", "failed", "unknown"}:
            raise ServiceError("facts_corrupt")
        resolved = {
            "wait_id": wait["wait_id"], "action_id": action["id"],
            "state": action["state"],
            "result_fingerprint": fingerprint({
                "state": action["state"], "outcome": action["outcome"],
                "removed_files": action["removed_files"],
            }),
        }
        if wait.get("resolved"):
            prior = await conn.scalar(select(run_events.c.data).where(
                run_events.c.run_id == run_id,
                run_events.c.event_id == "workspace-action-wait-resolved:" + wait["wait_id"],
            ))
            if prior != resolved:
                raise ServiceError("facts_corrupt")
            return resolved
        await self.store._event(conn, run_id, "workspace_action_wait_resolved", resolved,
                                "workspace-action-wait-resolved:" + wait["wait_id"])
        record = context.record.model_copy(update={"current_wait": {**wait, "resolved": True}})
        table = _table()
        changed = await conn.execute(update(table).where(
            table.c.delivery_id == context.claim.delivery.id,
            table.c.consumer_revision == context.continuation["consumer_revision"],
            table.c.consumer_turn_id == phase["turn_id"],
        ).values(consumer_state="admitted", consumer_record=record.model_dump(mode="json"),
                 consumer_revision=context.continuation["consumer_revision"] + 1,
                 updated_at=time.time()))
        if changed.rowcount != 1:
            raise ServiceError("revision_conflict")
        await self._check_grant_chain(conn, context.claim.delivery.grant)
        return resolved


def _action_checkpoint(saved: Mapping[str, Any], observation: ToolObservation) -> None:
    entries = saved.get("entries")
    entry = (entries.get(observation.provider_call_id)
             if isinstance(entries, dict) else None)
    invocation = entry.get("invocation") if isinstance(entry, dict) else None
    if (not isinstance(invocation, dict)
            or invocation.get("call_id") != observation.call_id
            or invocation.get("provider_call_id") != observation.provider_call_id
            or invocation.get("name") != observation.name
            or invocation.get("step_index") != observation.step_index):
        raise ServiceError("facts_corrupt")
    from krim_agent.contracts import parse_json

    if parse_json(invocation.get("arguments_json", "")) != observation.arguments:
        raise ServiceError("facts_corrupt")


def _paired_boundary(messages: Sequence[Any]) -> None:
    calls: set[str] = set()
    results: set[str] = set()
    for message in messages:
        calls.update(part.tool_call_id for part in getattr(message, "tool_calls", ()))
        results.update(part.tool_call_id for part in getattr(message, "tool_results", ()))
    if calls - results:
        raise ServiceError("execution_unknown")


def _accepted_action_results(
    events: Sequence[Mapping[str, Any]], resolved_action_ids: set[str],
) -> tuple[ToolObservation, ...]:
    result: dict[str, ToolObservation] = {}
    for event in events:
        body = event["data"]
        if (event["kind"] != "tool_end" or body.get("name") not in _ACTION_TOOLS
                or body.get("status") != "ok"):
            continue
        try:
            observation = ToolObservation.model_validate(body)
        except ValidationError:
            raise ServiceError("facts_corrupt") from None
        action = observation.value
        if (observation.result_available is not True or not isinstance(action, dict)
                or not isinstance(action.get("id"), str)
                or not isinstance(action.get("request"), dict)):
            raise ServiceError("facts_corrupt")
        action_id = cast(str, action["id"])
        if action_id not in resolved_action_ids:
            prior = result.get(action_id)
            if prior is not None and prior.value != observation.value:
                raise ServiceError("facts_corrupt")
            result[action_id] = observation
    return tuple(result.values())


async def verify_consumer_wait_evidence(
    conn: AsyncConnection, run_id: str, preparation_id: str, wait: Mapping[str, Any],
) -> None:
    """Validate stored checkpoint and closed SDK batch, without granting authority."""
    if (wait.get("format") != _WAIT_FORMAT or wait.get("consumer_run_id") != run_id
            or wait.get("preparation_id") != preparation_id
            or wait.get("wait_id") != "consumer-wait-" + fingerprint({
                "run_id": run_id, "action_id": wait.get("action_id"),
            })[:48]):
        raise ServiceError("facts_corrupt")
    stored = (await conn.execute(select(park_checkpoints).where(
        park_checkpoints.c.run_id == run_id,
    ))).mappings().one_or_none()
    if (stored is None or stored["fingerprint"] != wait.get("checkpoint_fingerprint")
            or fingerprint(stored["checkpoint"]) != wait.get("checkpoint_fingerprint")
            or stored["checkpoint"].get("format") not in {"sdk-host-v2", "sdk-probe-v1"}
            or stored["checkpoint"].get("run_id") != run_id
            or stored["checkpoint"].get("step") != wait.get("closed_step")
            or stored["checkpoint"].get("response_complete") is not True):
        raise ServiceError("facts_corrupt")
    from ai import messages as sdk_messages

    try:
        history = [sdk_messages.Message.model_validate(item)
                   for item in stored["checkpoint"]["messages"]]
    except (ValueError, TypeError, KeyError):
        raise ServiceError("facts_corrupt") from None
    _paired_boundary(history)
    events = [dict(event) for event in (await conn.execute(select(run_events).where(
        run_events.c.run_id == run_id,
    ).order_by(run_events.c.seq))).mappings().all()]
    marker = next((event for event in events
                   if event["event_id"] == "workspace-action-wait:" + str(wait.get("wait_id"))),
                  None)
    if marker is None or marker["kind"] != "workspace_action_wait":
        raise ServiceError("facts_corrupt")
    original = {**dict(wait), "resolved": False}
    if marker["data"] != original:
        raise ServiceError("facts_corrupt")
    observations = [event for event in events if event["kind"] == "tool_end"
                    and event["data"].get("call_id") == wait.get("call_id")]
    if len(observations) != 1 or observations[0]["seq"] >= marker["seq"]:
        raise ServiceError("facts_corrupt")
    try:
        observed = ToolObservation.model_validate(observations[0]["data"])
    except ValidationError:
        raise ServiceError("facts_corrupt") from None
    action = observed.value
    if (observed.status != "ok" or observed.result_available is not True
            or observed.name not in _ACTION_TOOLS
            or observed.provider_call_id != wait.get("provider_call_id")
            or not isinstance(action, dict) or action.get("id") != wait.get("action_id")):
        raise ServiceError("facts_corrupt")
    ledger = (await conn.execute(select(peer_workspace_actions).where(
        peer_workspace_actions.c.id == wait["action_id"],
        peer_workspace_actions.c.preparation_id == preparation_id,
    ))).mappings().one_or_none()
    if (ledger is None or ledger["request"] != action.get("request")
            or fingerprint(ledger["request"]) != ledger["request_hash"]
            or ledger["request_hash"] != wait.get("action_request_hash")):
        raise ServiceError("facts_corrupt")
    request = ledger["request"]
    arguments = observed.arguments
    if not isinstance(arguments, dict):
        raise ServiceError("facts_corrupt")
    if (request.get("kind") != ("integrate" if observed.name.endswith("integrate") else "discard")
            or any(arguments.get(key) != request.get(key) for key in {
                "request_key", "artifact_id", "expected_patch_fingerprint",
                "expected_write_revision",
            })):
        raise ServiceError("facts_corrupt")
    _action_checkpoint(stored["checkpoint"], observed)
    if (not wait.get("resolved") and any(event["seq"] > marker["seq"]
            and event["kind"] in {"model_start", "tool_intent", "tool_start", "tool_end"}
            for event in events)):
        raise ServiceError("execution_unknown")
