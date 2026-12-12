"""Host-only work-mode planning transactions; no Run or SDK loop ownership.

The caller owns ordinary Session/Turn admission and SDK shutdown. This mixin
only freezes planner facts, commits a selection through the existing CAS, and
certifies a closed tool boundary. Missing schema/adapter hooks fail closed.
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

from krim_agent.collaboration.contracts import (
    AcceptedMessage,
    DeliveryClaim,
    GrantContext,
    MessageRecord,
    TurnLaunch,
)
from krim_agent.collaboration.work_modes import (
    WorkModeProposal,
    WorkModeResolution,
    current_user_preference,
    resolve_work_mode,
)
from krim_agent.contracts import (
    ServiceError,
    StrictModel,
    ToolObservation,
    encoded,
    fingerprint,
    parse_json,
)
from krim_agent.execution_environments.contracts import EnvironmentDecision
from krim_agent.project_access.policy import resolve_project_access
from krim_agent.storage.collaboration_execution_models import execution_segments as segments
from krim_agent.storage.collaboration_execution_models import execution_threads as threads
from krim_agent.storage.collaboration_models import collab_messages
from krim_agent.storage.collaboration_resource_models import collaboration_resource_requests
from krim_agent.storage.development_models import development_operations, development_processes
from krim_agent.storage.models import park_checkpoints, run_events, runs, turns
from krim_agent.storage.subagent_models import subagent_child_runs, subagent_members, subagent_trees
from krim_agent.tools.core import Invocation, ToolSpec
from krim_agent.tools.pipeline import _CALL, _PRODUCER
from krim_agent.tools.session import SessionToolScope

from .workspace_contracts import PeerWorkspaceSelection, PeerWorkspaceSelectionRequest
from .workspace_lifecycle import PeerWorkspaceLifecycle

_PLANNER_FORMAT = "peer-work-mode-planning/1"
_BOUNDARY_FORMAT = "peer-work-mode-boundary/1"
_PLANNING_STATES = frozenset({"planning", "proposed"})
_READ_NAMES = frozenset({"read", "list", "find", "search", "collab_work_mode_status"})
_PLANNER_TOOLS = _READ_NAMES | {"collab_propose_work_mode"}


class PlannerFacts(StrictModel):
    format: Literal["peer-work-mode-planning/1"] = "peer-work-mode-planning/1"
    delivery_id: str
    source_message_id: str
    source_message_revision: int = Field(ge=1)
    source_message_fingerprint: str
    cutoff_seq: int = Field(ge=1)
    source_projection_hash: str
    segment_id: str
    session_id: str
    turn_id: str
    grant_context_key: str
    agent_version_fingerprint: str
    principal_id: str
    principal_generation: int = Field(ge=1)
    workspace_id: str
    project_id: str
    environment_revision: str
    expected_selection_revision: int = Field(ge=0)
    gate_version: Literal["peer-planning-readonly/1"] = "peer-planning-readonly/1"


@dataclass(frozen=True)
class _PlannerContext:
    phase: dict[str, Any]
    continuation: dict[str, Any]
    planner: PlannerFacts
    claim: DeliveryClaim
    agent: Any
    message: MessageRecord
    selection: PeerWorkspaceSelection | None
    environment: EnvironmentDecision


def _continuations() -> Table:
    # C0 owns schema28. A schema27 host must not synthesize a permissive table.
    module = importlib.import_module("krim_agent.storage.collaboration_execution_models")
    table = getattr(module, "execution_continuations", None)
    if not isinstance(table, Table):
        raise ServiceError("schema_upgrade_required")
    return table


def _phases() -> Any:
    return importlib.import_module("krim_agent.collaboration.execution.phases")


def _planner(value: object) -> PlannerFacts:
    try:
        result = PlannerFacts.model_validate(value)
    except (ValidationError, ValueError, TypeError):
        raise ServiceError("facts_corrupt") from None
    if (result.format != _PLANNER_FORMAT or result.gate_version != "peer-planning-readonly/1"
            or result.source_message_revision != 1):
        raise ServiceError("facts_corrupt")
    return result


def planning_tool_allowed(spec: ToolSpec) -> bool:
    """Small native allowlist, including the entire wrapper/target chain."""
    current: ToolSpec | None = spec
    seen: set[int] = set()
    while current is not None:
        if id(current) in seen:
            raise ServiceError("tool_binding_changed")
        seen.add(id(current))
        if current.name not in _PLANNER_TOOLS or current.source is not None:
            return False
        if current.name != "collab_propose_work_mode" and current.risk != "read":
            return False
        if current.name in _READ_NAMES and current.name != "collab_work_mode_status":
            if current.capability not in {"read", "search"}:
                return False
        current = current.binding_target
    return True


def _proposal_call(scope: SessionToolScope, request: WorkModeProposal) -> Invocation:
    call, producer = _CALL.get(), _PRODUCER.get()
    if (call is None or producer is None or not call.active or not producer.active
            or call.producer is not producer or call.run_id != scope.run_id
            or producer.run_id != scope.run_id
            or call.invocation.name != "collab_propose_work_mode"
            or call.invocation.run_id != scope.run_id
            or call.call_id != call.invocation.call_id):
        raise ServiceError("permission_denied", 403)
    # Decode against the strict request schema; canonical key order is irrelevant.
    try:
        parsed = WorkModeProposal.model_validate_json(call.invocation.arguments_json)
    except (ValidationError, ValueError):
        raise ServiceError("permission_denied", 403) from None
    if parsed != request:
        raise ServiceError("permission_denied", 403)
    return call.invocation


def _request_hash(request: WorkModeProposal) -> str:
    return fingerprint(request.model_dump(mode="json"))


class WorkModeLifecycleMixin:
    """Methods are mixed into C0 ExecutionService; self is never model input."""

    async def _work_mode_message(
        self: Any, conn: AsyncConnection, grant: GrantContext, message_id: str,
        *, require_latest: bool,
    ) -> MessageRecord:
        await self._check_grant_chain(conn, grant)
        row = (await conn.execute(select(collab_messages).where(
            collab_messages.c.id == message_id,
            collab_messages.c.conversation_id == grant.output_audience.conversation_id,
        ))).mappings().one_or_none()
        if row is None or row["revision"] != 1:
            raise ServiceError("source_changed")
        try:
            message = AcceptedMessage.model_validate(row["accepted"]).message
        except (ValidationError, TypeError):
            raise ServiceError("facts_corrupt") from None
        if (message.id != row["id"] or message.revision != 1
                or message.workspace_id != grant.workspace_id
                or message.conversation_id != grant.output_audience.conversation_id):
            raise ServiceError("permission_denied", 403)
        if message.sender.kind == "agent":
            if message.sender != grant.requester or message.origin.source != "agent":
                raise ServiceError("permission_denied", 403)
            await self.validate_publication_in_transaction(conn, message, grant)
            await self._work_mode_origin_message(conn, grant, require_latest=require_latest)
        elif message.sender.kind == "human":
            if (message.origin.source != "krim"
                    or message.sender.id != grant.principal.principal_id):
                raise ServiceError("permission_denied", 403)
            if grant.requester.kind == "agent":
                origin = await self._work_mode_origin_message(
                    conn, grant, require_latest=require_latest,
                )
                if origin.id != message.id:
                    raise ServiceError("permission_denied", 403)
            elif message.sender != grant.requester:
                raise ServiceError("permission_denied", 403)
        else:
            raise ServiceError("permission_denied", 403)
        # Sending a second human message in a group chat must never break an
        # in-flight delivery addressed by an earlier message (C-B2).
        await self._check_grant_chain(conn, grant)
        return message

    async def _work_mode_origin_message(
        self: Any, conn: AsyncConnection, grant: GrantContext,
        *, require_latest: bool = True,
    ) -> MessageRecord:
        current = grant
        seen: set[str] = set()
        message_id = None
        while current.requester.kind == "agent":
            if current.grant_id in seen or len(seen) >= 32:
                raise ServiceError("permission_denied", 403)
            seen.add(current.grant_id)
            claim = await self._grant_source_claim(conn, current)
            current, message_id = claim.delivery.grant, claim.delivery.message_id
        if current.requester.kind != "human" or message_id is None:
            raise ServiceError("permission_denied", 403)
        return cast(MessageRecord, await self._work_mode_message(
            conn, current, message_id, require_latest=require_latest,
        ))

    async def work_mode_preference_message(
        self: Any, conn: AsyncConnection, grant: GrantContext, message: MessageRecord,
    ) -> MessageRecord:
        if grant.requester.kind == "agent":
            message = await self._work_mode_origin_message(conn, grant)
        return message

    async def initial_work_mode_in_transaction(
        self: Any, conn: AsyncConnection, claim: DeliveryClaim,
        selection: PeerWorkspaceSelection | None,
    ) -> PeerWorkspaceSelection | None:
        """Apply only this addressed user's explicit preference before admission."""
        grant = claim.delivery.grant
        if grant.project_id is None or grant.requester.kind != "human":
            return selection
        message = await self._work_mode_message(
            conn, grant, claim.delivery.message_id, require_latest=True,
        )
        preference = current_user_preference(message)
        prior_source = (getattr(selection.request, "baseline_source", None)
                        if selection is not None else None)
        if preference.mode is None and preference.baseline_source is None:
            if prior_source == "working_tree" and selection is not None:
                # working_tree is a single-delivery opt-in; revert cleanly to
                # git_head on subsequent ordinary messages instead of 403-bricking (C-B3).
                fallback_req = PeerWorkspaceSelectionRequest.model_validate({
                    "request_key": "user-mode-reset-" + claim.delivery.id,
                    "expected_revision": selection.revision,
                    "mode": selection.request.mode,
                    "suggested_mode": selection.request.suggested_mode,
                    "access": selection.request.access,
                    "reason": "Reset single-delivery working_tree baseline to git_head.",
                    "baseline_source": "git_head",
                    "source_message_id": message.id,
                    "selection_source": "default",
                })
                result = await self._workspace_lifecycle().set_selection(
                    conn, grant, claim.delivery.conversation_id,
                    claim.delivery.target.agent_id, fallback_req,
                )
                return cast(PeerWorkspaceSelection, result)
            return selection
        mode = (preference.mode or (selection.request.mode if selection is not None
                                    else self.collaboration.configuration.default_work_mode))
        baseline = preference.baseline_source or "git_head"
        request_key = "user-mode-" + claim.delivery.id
        if selection is not None and selection.request.request_key == request_key:
            previous = selection.request
            if (previous.mode != mode or getattr(previous, "baseline_source", None) != baseline
                    or getattr(previous, "source_message_id", None) != message.id):
                raise ServiceError("key_conflict")
            await self._work_mode_message(conn, grant, message.id, require_latest=True)
            return selection
        request = PeerWorkspaceSelectionRequest.model_validate({
            "request_key": request_key,
            "expected_revision": selection.revision if selection is not None else 0,
            "mode": mode,
            "suggested_mode": (selection.request.suggested_mode
                               if selection is not None else "shared"),
            "access": selection.request.access if selection is not None else "write",
            "reason": "Current addressed user instruction.",
            "baseline_source": baseline, "source_message_id": message.id,
            "selection_source": "user",
        })
        result = await self._workspace_lifecycle().set_selection(
            conn, grant, claim.delivery.conversation_id, claim.delivery.target.agent_id, request,
        )
        await self._work_mode_message(conn, grant, message.id, require_latest=True)
        return cast(PeerWorkspaceSelection, result)

    async def record_work_mode_planner_in_transaction(
        self: Any, conn: AsyncConnection, claim: DeliveryClaim, launch: TurnLaunch,
        *, expected_selection_revision: int, environment_revision: str,
        source_projection_hash: str,
    ) -> dict[str, Any]:
        """Call in initial auto admission transaction, before exposing its Turn."""
        table = _continuations()
        await self.deliveries._owned(conn, claim)
        await self.recheck_capability_source(conn, claim)
        if launch.delivery_id != claim.delivery.id or self.store.schema_version < 28:
            raise ServiceError("facts_corrupt")
        phase = await _phases().by_turn(conn, launch.turn_id, current=True)
        if (phase is None or phase["phase"] != 0
                or phase["delivery_id"] != claim.delivery.id
                or phase["segment_id"] != launch.context_segment_id
                or phase["projection_hash"] != source_projection_hash):
            raise ServiceError("facts_corrupt")
        segment = (await conn.execute(select(segments).where(
            segments.c.id == phase["segment_id"],
        ))).mappings().one()
        grant = claim.delivery.grant
        await self._project_identity(conn, launch.session_id, grant)
        if segment["session_id"] != launch.session_id or grant.project_id is None:
            raise ServiceError("permission_denied", 403)
        admitted_run = await conn.scalar(select(turns.c.run_id).where(
            turns.c.id == launch.turn_id,
        ))
        if admitted_run is not None:
            raise ServiceError("workspace_busy")
        message = await self._work_mode_message(
            conn, grant, claim.delivery.message_id, require_latest=True,
        )
        decision = await self.application.environments.check_session(
            conn, self.collaboration.resolve_principal(grant.principal.principal_id),
            launch.session_id,
        )
        if decision is None or decision.environment_revision != environment_revision:
            raise ServiceError("environment_binding_changed")
        selection = await self._workspace_lifecycle().selection(
            conn, grant, claim.delivery.conversation_id, claim.delivery.target.agent_id,
        )
        if ((selection.revision if selection is not None else 0) != expected_selection_revision
                or selection is not None and selection.request.mode != "auto"
                and selection.request.selection_source != "agent"):
            raise ServiceError("revision_conflict")
        workspace = segment["workspace"]
        if workspace is not None and (workspace.get("access") != "read"
                                      or workspace.get("mode") != "shared"):
            raise ServiceError("permission_denied", 403)
        facts = PlannerFacts(
            delivery_id=claim.delivery.id, source_message_id=message.id,
            source_message_revision=1, source_message_fingerprint=fingerprint(
                message.model_dump(mode="json"),
            ), cutoff_seq=phase["cutoff_seq"], source_projection_hash=source_projection_hash,
            segment_id=segment["id"], session_id=launch.session_id, turn_id=launch.turn_id,
            grant_context_key=grant.context_key(),
            agent_version_fingerprint=fingerprint(segment["agent"]),
            principal_id=grant.principal.principal_id,
            principal_generation=grant.principal.generation, workspace_id=grant.workspace_id,
            project_id=grant.project_id, environment_revision=environment_revision,
            expected_selection_revision=expected_selection_revision,
        )
        old = (await conn.execute(select(table).where(
            table.c.delivery_id == claim.delivery.id,
        ))).mappings().one_or_none()
        if old is not None:
            if old["planner"] != facts.model_dump(mode="json"):
                raise ServiceError("key_conflict")
            return dict(old)
        now = time.time()
        await conn.execute(insert(table).values(
            delivery_id=claim.delivery.id, revision=1, state="planning",
            planner=facts.model_dump(mode="json"), created_at=now, updated_at=now,
        ))
        await self.recheck_capability_source(conn, claim)
        return dict((await conn.execute(select(table).where(
            table.c.delivery_id == claim.delivery.id,
        ))).mappings().one())

    async def _work_mode_planner_context(
        self: Any, conn: AsyncConnection, phase: Mapping[str, Any],
        *, scope: SessionToolScope | None = None, producer: bool = True,
    ) -> _PlannerContext | None:
        table = _continuations()
        row = (await conn.execute(select(table).where(
            table.c.delivery_id == phase["delivery_id"],
        ))).mappings().one_or_none()
        if row is None or (row["state"] == "execution" and row["planner"] == {}):
            return None
        frozen = _planner(row["planner"])
        if (phase.get("phase") != 0 or phase.get("is_current") is not True
                or phase["segment_id"] != frozen.segment_id
                or phase["turn_id"] != frozen.turn_id or row["next_turn_id"] is not None):
            return None
        if producer:
            if phase["run_id"] is None:
                raise ServiceError("permission_denied", 403)
            self._host_producer_fence(phase["run_id"])
            executing = (await conn.execute(select(
                runs.c.status.label("run_status"), runs.c.stop_requested,
                turns.c.status.label("turn_status"),
            ).join(turns, turns.c.run_id == runs.c.id).where(
                runs.c.id == phase["run_id"], turns.c.id == phase["turn_id"],
            ))).mappings().one_or_none()
            if (executing is None or executing["run_status"] != "running"
                    or executing["turn_status"] != "running" or executing["stop_requested"]):
                raise ServiceError("permission_denied", 403)
        segment, agent, claim = await self._authority(conn, phase)
        grant = claim.delivery.grant
        if (claim.delivery.id != frozen.delivery_id
                or claim.delivery.message_id != frozen.source_message_id
                or grant.context_key() != frozen.grant_context_key
                or grant.principal.principal_id != frozen.principal_id
                or grant.principal.generation != frozen.principal_generation
                or grant.workspace_id != frozen.workspace_id
                or grant.project_id != frozen.project_id
                or segment["session_id"] != frozen.session_id
                or fingerprint(segment["agent"]) != frozen.agent_version_fingerprint
                or phase["projection_hash"] != frozen.source_projection_hash
                or phase["cutoff_seq"] != frozen.cutoff_seq):
            raise ServiceError("target_binding_changed")
        if scope is not None:
            scope.check()
            if (scope.run_id != phase["run_id"] or scope.turn_id != frozen.turn_id
                    or scope.session_id != frozen.session_id
                    or scope.workspace_id != frozen.workspace_id
                    or scope.project_id != frozen.project_id
                    or scope.actor.principal_id != frozen.principal_id
                    or scope.actor.generation != frozen.principal_generation):
                raise ServiceError("permission_denied", 403)
        message = await self._work_mode_message(
            conn, grant, frozen.source_message_id, require_latest=True,
        )
        if fingerprint(message.model_dump(mode="json")) != frozen.source_message_fingerprint:
            raise ServiceError("source_changed")
        actor = self.collaboration.resolve_principal(grant.principal.principal_id)
        decision = await self.application.environments.check_session(conn, actor, frozen.session_id)
        if decision is None or decision.environment_revision != frozen.environment_revision:
            raise ServiceError("environment_binding_changed")
        selection = await self._workspace_lifecycle().selection(
            conn, grant, claim.delivery.conversation_id, claim.delivery.target.agent_id,
        )
        if scope is not None:
            scope.check()
        await self._check_grant_chain(conn, grant)
        return _PlannerContext(dict(phase), dict(row), frozen, claim, agent,
                               message, selection, decision)

    async def work_mode_planning_in_transaction(
        self: Any, conn: AsyncConnection, execution_row: Mapping[str, Any],
    ) -> bool:
        context = await self._work_mode_planner_context(
            conn, execution_row, producer=False,
        )
        # A boundary-closed/blocked planner must never regain ordinary tools.
        return context is not None

    async def work_mode_planning_tool_in_transaction(
        self: Any, conn: AsyncConnection, scope: SessionToolScope, spec: ToolSpec,
    ) -> None:
        phase = await _phases().by_run(conn, scope.run_id, current=True)
        if phase is None:
            return
        context = await self._work_mode_planner_context(conn, phase, scope=scope)
        if context is not None and (
            context.continuation["state"] not in _PLANNING_STATES
            or not planning_tool_allowed(spec)
        ):
            raise ServiceError("permission_denied", 403)

    async def work_mode_planning_model_in_transaction(
        self: Any, conn: AsyncConnection, scope: SessionToolScope,
    ) -> None:
        phase = await _phases().by_run(conn, scope.run_id, current=True)
        if phase is None:
            return
        context = await self._work_mode_planner_context(conn, phase, scope=scope)
        if context is not None and context.continuation["state"] != "planning":
            raise ServiceError("workspace_busy")

    async def _work_mode_planner_quiet(
        self: Any, conn: AsyncConnection, context: _PlannerContext,
        invocation: Invocation, *, closed: bool = False,
    ) -> None:
        """Only the verified planner's own active Run is excluded, never its effects."""
        phase, grant = context.phase, context.claim.delivery.grant
        if context.continuation["state"] not in _PLANNING_STATES | {"boundary_closed"}:
            raise ServiceError("workspace_busy")
        host = self.workspace_host
        if host is None:
            raise ServiceError("workspace_contract_required")
        await host._conversation_agent(
            conn, grant, context.claim.delivery.conversation_id,
            context.claim.delivery.target.agent_id, "select",
        )
        actor = self.collaboration.resolve_principal(grant.principal.principal_id)
        await self.collaboration.conversations._authorized(
            conn, actor, grant.workspace_id, context.claim.delivery.conversation_id, manage=True,
        )
        current = _phases().current_executions
        if await conn.scalar(select(current.c.delivery_id).join(
            segments, current.c.segment_id == segments.c.id,
        ).join(threads, segments.c.thread_id == threads.c.id).where(
            threads.c.conversation_id == context.claim.delivery.conversation_id,
            threads.c.agent_id == context.claim.delivery.target.agent_id,
            current.c.status == "active", current.c.delivery_id != phase["delivery_id"],
        ).limit(1)) is not None:
            raise ServiceError("workspace_busy")
        reservations = (await conn.execute(select(threads).where(
            threads.c.conversation_id == context.claim.delivery.conversation_id,
            threads.c.agent_id == context.claim.delivery.target.agent_id,
            threads.c.preparing_delivery_id.is_not(None),
            threads.c.preparing_until > time.time(),
        ))).mappings().all()
        if any(reservation["preparing_delivery_id"] != phase["delivery_id"]
               or reservation["preparing_epoch"] != context.claim.epoch
               for reservation in reservations):
            raise ServiceError("workspace_busy")
        # The planner may not have any child, even an idle/read-only one.
        if await conn.scalar(select(subagent_members.c.id).join(
            subagent_trees, subagent_members.c.tree_id == subagent_trees.c.id,
        ).where(subagent_trees.c.root_turn_id == phase["turn_id"],
                subagent_members.c.role == "agent").limit(1)) is not None:
            raise ServiceError("workspace_busy")
        child_ids = set((await conn.execute(select(subagent_child_runs.c.run_id).where(
            subagent_child_runs.c.owner_turn_id == phase["turn_id"],
        ))).scalars())
        if child_ids:
            raise ServiceError("workspace_busy")
        ids = {phase["run_id"]}
        if await conn.scalar(select(development_processes.c.process_id).where(
            development_processes.c.run_id.in_(ids),
            development_processes.c.state.in_(("accepted", "running", "unknown")),
        ).limit(1)) is not None:
            raise ServiceError("workspace_busy")
        if await conn.scalar(select(collaboration_resource_requests.c.id).where(
            collaboration_resource_requests.c.owner_run_id.in_(ids),
            collaboration_resource_requests.c.status.in_(("waiting", "held", "job", "quarantined")),
        ).limit(1)) is not None:
            raise ServiceError("workspace_busy")
        operations = (await conn.execute(select(development_operations).where(
            development_operations.c.run_id.in_(ids),
        ))).mappings().all()
        _planner_operation_receipts(
            [dict(operation) for operation in operations], invocation, closed=closed,
        )
        # All older copies retain the original comprehensive quiet/dirty checks.
        await host._require_quiet_preparation(
            conn, grant, context.claim.delivery.target.agent_id, require_clean=True,
        )
        await self._check_grant_chain(conn, grant)

    def _work_mode_selection_lifecycle(
        self: Any, context: _PlannerContext, scope: SessionToolScope, invocation: Invocation,
    ) -> PeerWorkspaceLifecycle:
        ordinary = self._workspace_lifecycle()

        async def check(
            conn: AsyncConnection, grant: GrantContext, conversation_id: str,
            agent_id: str, action: str,
        ) -> None:
            if (grant.context_key() != context.claim.delivery.grant.context_key()
                    or conversation_id != context.claim.delivery.conversation_id
                    or agent_id != context.claim.delivery.target.agent_id):
                raise ServiceError("permission_denied", 403)
            if action != "select":
                await ordinary.check(conn, grant, conversation_id, agent_id, action)
                scope.check()
                return
            phase = await _phases().by_run(conn, scope.run_id, current=True)
            fresh = (await self._work_mode_planner_context(conn, phase, scope=scope)
                     if phase is not None else None)
            if fresh is None:
                raise ServiceError("permission_denied", 403)
            await self._work_mode_planner_quiet(conn, fresh, invocation)
            scope.check()

        return PeerWorkspaceLifecycle(check=check, verify_preparation=ordinary.verify_preparation)

    async def replay_work_mode_proposal(
        self: Any, scope: SessionToolScope, request: WorkModeProposal,
    ) -> dict[str, Any] | None:
        _proposal_call(scope, request)

        async def read(conn: AsyncConnection) -> dict[str, Any] | None:
            phase = await _phases().by_run(conn, scope.run_id, current=True)
            context = (await self._work_mode_planner_context(conn, phase, scope=scope)
                       if phase is not None else None)
            if context is None:
                raise ServiceError("permission_denied", 403)
            return cast(dict[str, Any] | None, self._work_mode_replayed(context, request))

        return cast(dict[str, Any] | None, await self.store.work_read(read))

    def _work_mode_replayed(
        self: Any, context: _PlannerContext, request: WorkModeProposal,
    ) -> dict[str, Any] | None:
        old = context.continuation
        if old["proposal"] is None:
            return None
        if (old["request_key"] != request.request_key
                or old["request_hash"] != _request_hash(request)):
            raise ServiceError("key_conflict")
        proposal = old["proposal"]
        if (not isinstance(proposal, dict) or not isinstance(proposal.get("receipt"), dict)
                or proposal.get("request") != request.model_dump(mode="json")):
            raise ServiceError("facts_corrupt")
        selected = context.selection
        if (selected is None or selected.id != proposal.get("selection_id")
                or selected.revision != proposal.get("selection_revision")):
            raise ServiceError("revision_conflict")
        if old["state"] in {"blocked", "cancelled"}:
            raise ServiceError("workspace_busy")
        return dict(proposal["receipt"])

    async def commit_work_mode_proposal(
        self: Any, scope: SessionToolScope, request: WorkModeProposal,
        resolution: WorkModeResolution,
    ) -> dict[str, Any]:
        invocation = _proposal_call(scope, request)
        table = _continuations()

        async def write(conn: AsyncConnection) -> dict[str, Any]:
            phase = await _phases().by_run(conn, scope.run_id, current=True)
            context = (await self._work_mode_planner_context(conn, phase, scope=scope)
                       if phase is not None else None)
            if context is None:
                raise ServiceError("permission_denied", 403)
            old = self._work_mode_replayed(context, request)
            if old is not None:
                return cast(dict[str, Any], old)
            if context.continuation["state"] != "planning":
                raise ServiceError("workspace_busy")
            revision = context.selection.revision if context.selection is not None else 0
            if (request.expected_selection_revision != revision
                    or revision != context.planner.expected_selection_revision):
                raise ServiceError("revision_conflict")
            selected = context.selection
            stored_mode = (selected.request.effective_mode if selected is not None
                           and selected.request.mode != "auto"
                           and selected.request.selection_source != "agent" else None)
            access = await resolve_project_access(conn, scope.actor, context.planner.project_id)
            available_modes: frozenset[Literal["shared", "isolated"]] = (
                               frozenset({"shared", "isolated"})
                               if access.access == "write"
                               and context.environment.kind == "development"
                               and self.workspace_host is not None else frozenset({"shared"}))
            preference_message = await self.work_mode_preference_message(
                conn, context.claim.delivery.grant, context.message,
            )
            actual = resolve_work_mode(
                context.message, request, stored_mode=stored_mode,
                user_preference=current_user_preference(preference_message),
                preference_message_id=preference_message.id,
                allowed_modes=available_modes,
            )
            if actual != resolution:
                raise ServiceError("source_changed")
            if (actual.mode == "isolated" and (
                    context.environment.kind != "development"
                    or context.environment.unavailable is not None or self.workspace_host is None)):
                raise ServiceError("workspace_contract_required")
            requested_access = (selected.request.access if selected is not None
                                and selected.request.selection_source != "agent" else
                                "write" if access.access == "write" else "read")
            access.require(write=requested_access == "write")
            await self._work_mode_planner_quiet(conn, context, invocation)
            choice = PeerWorkspaceSelectionRequest.model_validate({
                "request_key": request.request_key, "expected_revision": revision,
                "mode": actual.mode, "suggested_mode": request.suggested_mode,
                "access": requested_access, "reason": request.reason,
                "baseline_source": actual.baseline_source,
                "source_message_id": actual.source_message_id,
                "selection_source": actual.selection_source,
            })
            saved = await self._work_mode_selection_lifecycle(
                context, scope, invocation,
            ).set_selection(conn, context.claim.delivery.grant,
                            context.claim.delivery.conversation_id,
                            context.claim.delivery.target.agent_id, choice)
            next_revision = context.continuation["revision"] + 1
            receipt: dict[str, Any] = {
                "selection_id": saved.id, "selection_revision": saved.revision,
                "continuation_revision": next_revision, "mode": actual.mode,
                "baseline_source": actual.baseline_source,
                "source_message_id": actual.source_message_id, "transition_required": True,
            }
            proposal = {
                "format": "peer-work-mode-proposal/1", "request": request.model_dump(mode="json"),
                "resolution": actual.as_dict(), "selection_id": saved.id,
                "selection_revision": saved.revision, "call_id": invocation.call_id,
                "tool_hash": invocation.tool_hash, "run_id": scope.run_id,
                "arguments": parse_json(invocation.arguments_json),
                "provider_call_id": invocation.provider_call_id,
                "step_index": invocation.step_index,
                "receipt": receipt,
            }
            changed = await conn.execute(update(table).where(
                table.c.delivery_id == context.planner.delivery_id,
                table.c.revision == context.continuation["revision"], table.c.state == "planning",
                table.c.proposal.is_(None), table.c.next_turn_id.is_(None),
            ).values(state="proposed", revision=next_revision,
                     request_key=request.request_key, request_hash=_request_hash(request),
                     proposal=proposal, updated_at=time.time()))
            if changed.rowcount != 1:
                raise ServiceError("revision_conflict")
            await self.collaboration.repository.event_in_transaction(
                conn, context.claim.delivery.conversation_id, "work_mode.proposed",
                {"delivery_id": context.planner.delivery_id, **receipt},
            )
            await self._check_grant_chain(conn, context.claim.delivery.grant)
            self._producer_fence(scope.run_id, context.planner.delivery_id, completion=False)
            scope.check()
            return receipt

        async def confirm() -> dict[str, Any] | None:
            return cast(dict[str, Any] | None, await self.replay_work_mode_proposal(scope, request))

        return cast(dict[str, Any], await self.store.work_write(write, confirm))

    async def set_workspace_selection_from_message(
        self: Any, grant: GrantContext, conversation_id: str, agent_id: str,
        request: PeerWorkspaceSelectionRequest,
    ) -> PeerWorkspaceSelection:
        source = getattr(request, "baseline_source", None)
        message_id = getattr(request, "source_message_id", None)
        if source != "working_tree" or not isinstance(message_id, str):
            raise ServiceError("permission_denied", 403)

        async def write(conn: AsyncConnection) -> PeerWorkspaceSelection:
            if grant.output_audience.conversation_id != conversation_id:
                raise ServiceError("permission_denied", 403)
            message = await self._work_mode_message(conn, grant, message_id, require_latest=True)
            if current_user_preference(message).baseline_source != "working_tree":
                raise ServiceError("permission_denied", 403)
            result = await self._workspace_lifecycle().set_selection(
                conn, grant, conversation_id, agent_id, request,
            )
            # Recheck latest instruction and identity after every transaction I/O.
            await self._work_mode_message(conn, grant, message_id, require_latest=True)
            return cast(PeerWorkspaceSelection, result)

        async def confirm() -> PeerWorkspaceSelection | None:
            async def read(conn: AsyncConnection) -> PeerWorkspaceSelection | None:
                await self._work_mode_message(conn, grant, message_id, require_latest=True)
                result = await self._workspace_lifecycle().selection(
                    conn, grant, conversation_id, agent_id,
                )
                return result if result is not None and result.request == request else None
            return cast(PeerWorkspaceSelection | None, await self.store.work_read(read))

        return cast(PeerWorkspaceSelection, await self.store.work_write(write, confirm))

    async def verify_work_mode_continuation_in_transaction(
        self: Any, conn: AsyncConnection, claim: DeliveryClaim,
        old_turn: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Verify a closed planner is terminal/quiet; never relaunch its Run."""
        await self.deliveries._owned(conn, claim)
        phase = await _phases().current(conn, claim.delivery.id)
        if (phase is None or phase["phase"] != 0 or phase["turn_id"] != old_turn["id"]
                or phase["run_id"] is None or old_turn["run_id"] != phase["run_id"]):
            raise ServiceError("revision_conflict")
        saved_claim = DeliveryClaim.model_validate(phase["claim"])
        if saved_claim.delivery.grant.context_key() != claim.delivery.grant.context_key():
            raise ServiceError("permission_denied", 403)
        run = (await conn.execute(select(runs).where(
            runs.c.id == phase["run_id"],
        ))).mappings().one()
        if (old_turn["status"] not in {"completed", "interrupted"}
                or run["status"] not in {"completed", "interrupted"}
                or run["stop_requested"]):
            raise ServiceError("workspace_busy")
        evidence = await self.work_mode_boundary_in_transaction(conn, claim.delivery.id)
        context = await self._work_mode_planner_context(conn, phase, producer=False)
        if context is None:
            raise ServiceError("facts_corrupt")
        proposal = evidence["proposal"]
        invocation = Invocation(
            run_id=phase["run_id"], call_id=proposal["call_id"], span_id="work-mode-verify",
            step_index=proposal["step_index"], name="collab_propose_work_mode",
            arguments_json=encoded(proposal["arguments"]), tool_hash=proposal["tool_hash"],
            provider_call_id=proposal.get("provider_call_id"),
        )
        await self._work_mode_planner_quiet(conn, context, invocation, closed=True)
        await self.recheck_capability_source(conn, claim)
        return cast(dict[str, Any], evidence)

    async def work_mode_boundary_in_transaction(
        self: Any, conn: AsyncConnection, delivery_id: str,
    ) -> dict[str, Any]:
        """Revalidate persisted handoff evidence; this never admits a new Turn."""
        phase = await _phases().current(conn, delivery_id)
        if phase is None:
            raise ServiceError("not_found", 404)
        context = await self._work_mode_planner_context(conn, phase, producer=False)
        if context is None or context.continuation["state"] != "boundary_closed":
            raise ServiceError("workspace_busy")
        proposal, evidence = (context.continuation["proposal"],
                              context.continuation["boundary"])
        if (not isinstance(proposal, dict) or not isinstance(evidence, dict)
                or evidence.get("format") != _BOUNDARY_FORMAT
                or evidence.get("planner_run_id") != phase["run_id"]
                or evidence.get("planner_turn_id") != phase["turn_id"]
                or evidence.get("request_hash") != context.continuation["request_hash"]
                or context.selection is None
                or context.selection.id != evidence.get("selection_id")
                or context.selection.revision != evidence.get("selection_revision")):
            raise ServiceError("facts_corrupt")
        stored = (await conn.execute(select(park_checkpoints).where(
            park_checkpoints.c.run_id == phase["run_id"],
        ))).mappings().one_or_none()
        digest = evidence.get("checkpoint_fingerprint")
        if (stored is None or stored["fingerprint"] != digest
                or fingerprint(stored["checkpoint"]) != digest
                or fingerprint(stored["checkpoint"].get("messages"))
                != evidence.get("history_fingerprint")):
            raise ServiceError("facts_corrupt")
        _checkpoint_proposal(stored["checkpoint"], proposal)
        events = [dict(event) for event in (await conn.execute(select(run_events).where(
            run_events.c.run_id == phase["run_id"],
        ).order_by(run_events.c.seq))).mappings().all()]
        markers = [event for event in events
                   if event["event_id"] == "work-mode-boundary:" + delivery_id]
        if (len(markers) != 1 or markers[0]["kind"] != "work_mode_planning_closed"
                or markers[0]["data"] != evidence):
            raise ServiceError("facts_corrupt")
        if any(event["seq"] > markers[0]["seq"]
               and event["kind"] in {"model_start", "tool_intent", "tool_start", "tool_end"}
               for event in events):
            raise ServiceError("execution_unknown")
        # Caller still proves original Run/Turn terminal and tree/process/resource
        # quiet before admission; this method proves evidence, not stoppedness.
        await self._check_grant_chain(conn, context.claim.delivery.grant)
        return {"planner": context.planner.model_dump(mode="json"),
                "proposal": proposal, "boundary": evidence,
                "revision": context.continuation["revision"]}

    async def work_mode_input_boundary(
        self: Any, run_id: str, boundary: Any, checkpoint: Callable[..., dict[str, Any]],
    ) -> Any | None:
        """Save a closed planner step and return C0's normal host-stop value."""
        table = _continuations()
        if boundary.run_id != run_id:
            raise ServiceError("permission_denied", 403)

        async def load(conn: AsyncConnection) -> _PlannerContext | None:
            phase = await _phases().by_run(conn, run_id, current=True)
            if phase is None:
                return None
            context = await self._work_mode_planner_context(conn, phase)
            if context is None or context.continuation["state"] == "planning":
                return None
            if context.continuation["state"] not in {"proposed", "boundary_closed"}:
                raise ServiceError("workspace_busy")
            return cast(_PlannerContext, context)

        context = await self.store.work_read(load)
        if context is None:
            return None
        adapter = importlib.import_module("krim_agent.agent_sdk.adapter")
        stop = getattr(adapter, "HostBoundaryStop", None)
        if stop is None:
            raise ServiceError("workspace_contract_required")
        if context.continuation["state"] == "boundary_closed":
            # Never overwrite the closed checkpoint on replay: budget remaining
            # may differ, but its original immutable evidence must not drift.
            saved = await self.store.work_read(lambda conn:
                self.work_mode_boundary_in_transaction(conn, context.planner.delivery_id))
            history = [item.model_dump(mode="json") for item in boundary.messages]
            if fingerprint(history) != saved["boundary"]["history_fingerprint"]:
                raise ServiceError("revision_conflict")
            self._host_producer_fence(run_id)
            return stop(continuation_id=context.planner.delivery_id,
                        revision=saved["revision"],
                        evidence_fingerprint=fingerprint(saved["boundary"]))
        body = checkpoint(list(boundary.messages))
        digest = fingerprint(body)
        if (body.get("run_id") != run_id or body.get("response_complete") is not True
                or body.get("format") not in {"sdk-host-v2", "sdk-probe-v1"}):
            raise ServiceError("facts_corrupt")
        await self.store.write_checkpoint(run_id, body, digest)

        async def save(conn: AsyncConnection) -> dict[str, Any]:
            fresh = await load(conn)
            if fresh is None:
                raise ServiceError("revision_conflict")
            proposal = fresh.continuation["proposal"]
            if not isinstance(proposal, dict):
                raise ServiceError("facts_corrupt")
            if (fresh.selection is None
                    or fresh.selection.id != proposal.get("selection_id")
                    or fresh.selection.revision != proposal.get("selection_revision")):
                raise ServiceError("revision_conflict")
            call = Invocation(
                run_id=run_id, call_id=proposal["call_id"], span_id="work-mode-boundary",
                step_index=proposal["step_index"], name="collab_propose_work_mode",
                arguments_json=encoded(proposal["arguments"]),
                tool_hash=proposal["tool_hash"],
            )
            await self._work_mode_planner_quiet(conn, fresh, call, closed=True)
            stored = (await conn.execute(select(park_checkpoints).where(
                park_checkpoints.c.run_id == run_id,
            ))).mappings().one_or_none()
            if (stored is None or stored["fingerprint"] != digest
                    or fingerprint(stored["checkpoint"]) != digest):
                raise ServiceError("facts_corrupt")
            _checkpoint_proposal(stored["checkpoint"], proposal)
            events = (await conn.execute(select(run_events).where(
                run_events.c.run_id == run_id,
            ).order_by(run_events.c.seq))).mappings().all()
            proof = _closed_tool_proof(
                [dict(event) for event in events], proposal, boundary.messages,
            )
            evidence = {
                "format": _BOUNDARY_FORMAT, "planner_run_id": run_id,
                "planner_turn_id": fresh.planner.turn_id,
                "request_hash": fresh.continuation["request_hash"],
                "selection_id": proposal["selection_id"],
                "selection_revision": proposal["selection_revision"],
                "closed_step": boundary.step,
                "history_fingerprint": fingerprint(body["messages"]),
                "checkpoint_fingerprint": digest, "tool_end_seq": proof,
            }
            if fresh.continuation["state"] == "boundary_closed":
                prior = fresh.continuation["boundary"]
                if not isinstance(prior, dict) or prior != evidence:
                    raise ServiceError("revision_conflict")
                return {"revision": fresh.continuation["revision"], "evidence": evidence}
            changed = await conn.execute(update(table).where(
                table.c.delivery_id == fresh.planner.delivery_id,
                table.c.revision == fresh.continuation["revision"], table.c.state == "proposed",
                table.c.next_turn_id.is_(None),
            ).values(state="boundary_closed", boundary=evidence,
                     revision=fresh.continuation["revision"] + 1, updated_at=time.time()))
            if changed.rowcount != 1:
                raise ServiceError("revision_conflict")
            await self.store._event(
                conn, run_id, "work_mode_planning_closed", evidence,
                "work-mode-boundary:" + fresh.planner.delivery_id,
            )
            await self._check_grant_chain(conn, fresh.claim.delivery.grant)
            self._host_producer_fence(run_id)
            return {"revision": fresh.continuation["revision"] + 1, "evidence": evidence}

        async def confirm() -> dict[str, Any] | None:
            async def read(conn: AsyncConnection) -> dict[str, Any] | None:
                fresh = await load(conn)
                if fresh is None or fresh.continuation["state"] != "boundary_closed":
                    return None
                saved = await self.work_mode_boundary_in_transaction(
                    conn, fresh.planner.delivery_id,
                )
                evidence = saved["boundary"]
                if (evidence.get("checkpoint_fingerprint") != digest
                        or evidence.get("history_fingerprint") != fingerprint(body["messages"])
                        or evidence.get("closed_step") != boundary.step):
                    return None
                return {"revision": saved["revision"], "evidence": evidence}
            return cast(dict[str, Any] | None, await self.store.work_read(read))

        saved = await self.store.work_write(save, confirm)
        return stop(continuation_id=context.planner.delivery_id, revision=saved["revision"],
                    evidence_fingerprint=fingerprint(saved["evidence"]))


def _checkpoint_proposal(checkpoint: Mapping[str, Any], proposal: Mapping[str, Any]) -> None:
    entries = checkpoint.get("entries")
    key = proposal.get("provider_call_id")
    entry = entries.get(key) if isinstance(entries, dict) else None
    invocation = entry.get("invocation") if isinstance(entry, dict) else None
    if (not isinstance(invocation, dict)
            or invocation.get("call_id") != proposal.get("call_id")
            or invocation.get("run_id") != proposal.get("run_id")
            or invocation.get("name") != "collab_propose_work_mode"
            or invocation.get("tool_hash") != proposal.get("tool_hash")
            or invocation.get("step_index") != proposal.get("step_index")):
        raise ServiceError("facts_corrupt")
    try:
        arguments = parse_json(invocation["arguments_json"])
    except (ValueError, TypeError, KeyError):
        raise ServiceError("facts_corrupt") from None
    if arguments != proposal.get("arguments"):
        raise ServiceError("facts_corrupt")


def _planner_operation_receipts(
    operations: Sequence[Mapping[str, Any]], invocation: Invocation, *, closed: bool,
) -> None:
    expected = fingerprint({
        "name": invocation.name, "args": parse_json(invocation.arguments_json),
        "tool_hash": invocation.tool_hash,
    })
    for operation in operations:
        identity = operation["identity"]
        if (not isinstance(identity, dict) or identity.get("call_id") != invocation.call_id
                or identity.get("request_digest") != expected):
            raise ServiceError("workspace_busy")
        receipt = operation["receipt"]
        if (not isinstance(receipt, dict)
                or receipt.get("state") not in {"accepted", "running", "completed"}):
            raise ServiceError("execution_unknown")
        if closed and (receipt["state"] != "completed"
                       or receipt.get("result_ref") != invocation.call_id):
            raise ServiceError("execution_unknown")


def _closed_tool_proof(
    events: Sequence[Mapping[str, Any]], proposal: dict[str, Any], messages: Sequence[Any],
) -> int:
    """Use durable host tool evidence plus completely paired SDK history."""
    pending: set[str] = set()
    result_ids: set[str] = set()
    for message in messages:
        for call in getattr(message, "tool_calls", ()):
            pending.add(call.tool_call_id)
        for result in getattr(message, "tool_results", ()):
            result_ids.add(result.tool_call_id)
    if pending - result_ids or proposal.get("provider_call_id") not in result_ids:
        raise ServiceError("execution_unknown")
    answered = {
        event["data"].get("request_id") for event in events
        if event["kind"] in {"approval_reply", "execution_policy_allow", "user_input_reply"}
    }
    if any(event["kind"] in {"approval_request", "user_input_request"}
           and event["data"].get("request_id") not in answered for event in events):
        raise ServiceError("workspace_busy")
    found: list[tuple[int, ToolObservation]] = []
    for event in events:
        if event["kind"] != "tool_end" or event["data"].get("call_id") != proposal["call_id"]:
            continue
        try:
            observed = ToolObservation.model_validate(event["data"])
        except ValidationError:
            raise ServiceError("facts_corrupt") from None
        if (observed.name != "collab_propose_work_mode" or observed.status != "ok"
                or observed.result_available is not True
                or observed.arguments != proposal["arguments"]
                or observed.provider_call_id != proposal.get("provider_call_id")
                or observed.step_index != proposal["step_index"]
                or observed.value != proposal["receipt"]):
            raise ServiceError("execution_unknown")
        found.append((event["seq"], observed))
    if len(found) != 1:
        raise ServiceError("execution_unknown")
    if any(event["seq"] > found[0][0] and event["kind"] in {"model_start"}
           for event in events):
        raise ServiceError("execution_unknown")
    return found[0][0]
