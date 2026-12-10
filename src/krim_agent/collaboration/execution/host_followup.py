"""Exact host child authority after natural peer completion; never a publish permit."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, NoReturn

from sqlalchemy import select

from krim_agent.collaboration.contracts import AgentVersion, DeliveryClaim, WorkspaceBinding
from krim_agent.contracts import ServiceError, fingerprint
from krim_agent.storage.collaboration_execution_models import execution_segments
from krim_agent.storage.collaboration_models import collab_deliveries
from krim_agent.storage.models import runs, turns
from krim_agent.storage.subagent_models import (
    subagent_activations as activations,
)
from krim_agent.storage.subagent_models import (
    subagent_child_runs as children,
)
from krim_agent.storage.subagent_models import (
    subagent_members as members,
)
from krim_agent.storage.subagent_models import (
    subagent_messages as messages,
)
from krim_agent.storage.subagent_models import (
    subagent_tasks as tasks,
)
from krim_agent.storage.subagent_models import (
    subagent_trees as trees,
)
from krim_agent.subagents.scoped import ScopedSubagents


@dataclass(frozen=True)
class HostFollowup:
    """Transaction-local result, scoped to one live child; do not cache or serialize."""

    phase: dict[str, Any]
    segment: Any
    agent: AgentVersion
    claim: DeliveryClaim
    child: dict[str, Any]
    receipt_id: str
    scope: dict[str, Any]


async def check_host_followup_admission(
    execution: Any,
    conn: Any,
    actor: Any,
    tree: Any,
    member: Any,
) -> bool:
    """Recheck host admission, including replay, on the caller's effect connection.

    True identifies a checked peer tree; False means no peer mapping (the normal
    host checks still apply). No task/receipt is created or treated as authority.
    Pass repository views (tree_id/agent_id); reread them after a legitimate
    reopen/rebind before invoking again. This check grants no Run/public permit.
    """

    async def row(table: Any, identity: Any) -> Any:
        return (await conn.execute(select(table).where(table.c.id == identity))).mappings().first()

    def deny() -> NoReturn:
        raise ServiceError("permission_denied", 403)

    current = await row(trees, tree["tree_id"])
    if current is None:
        deny()
    phase = (
        await execution._execution_for_run(conn, current["root_run_id"])
        if current["root_run_id"] is not None
        else None
    )
    if phase is None:
        peer = await conn.scalar(
            select(execution_segments.c.id).where(
                execution_segments.c.session_id == current["session_id"],
            )
        )
        if peer is not None:
            deny()  # A peer Session with an unmapped new Turn is not LOCAL.
        return False
    target = await row(members, member["agent_id"])
    root = await row(runs, current["root_run_id"])
    turn = await row(turns, current["root_turn_id"])
    if any(value is None for value in (target, root, turn)):
        deny()
    if (
        any(
            tree[key] != current[key]
            for key in (
                "session_id",
                "workspace_id",
                "owner_id",
                "project_id",
                "root_run_id",
                "root_turn_id",
            )
        )
        or member["tree_id"] != current["id"]
        or target["tree_id"] != current["id"]
        or target["role"] != "agent"
        or target["status"] != "active"
        or actor.principal_id != current["owner_id"]
        or phase["run_id"] != root["id"]
        or phase["turn_id"] != turn["id"]
        or not phase.get("is_current", False)
        or turn["run_id"] != root["id"]
        or turn["session_id"] != current["session_id"]
        or root["stop_requested"]
    ):
        deny()
    parent = await row(members, target["parent_id"])
    if parent is None or parent["tree_id"] != current["id"] or parent["status"] != "active":
        deny()
    reader = ScopedSubagents(
        execution.application,
        actor,
        current["workspace_id"],
        current["session_id"],
        target["id"],
    )
    # No current=True: the previous child task may already be completed/released.
    scope = await reader.check(conn, operation="write")
    segment, _, claim = await execution._authority(conn, phase, active=False)
    delivery = (
        (
            await conn.execute(
                select(collab_deliveries).where(
                    collab_deliveries.c.id == phase["delivery_id"],
                )
            )
        )
        .mappings()
        .one()
    )
    source = claim.delivery.grant
    if (
        segment["session_id"] != current["session_id"]
        or source.owner_id != actor.principal_id
        or source.principal.principal_id != actor.principal_id
        or source.principal.generation != actor.generation
        or source.workspace_id != current["workspace_id"]
        or source.project_id != current["project_id"]
        or delivery["epoch"] != claim.epoch
        or delivery["worker_id"] != claim.worker_id
    ):
        deny()
    if phase["status"] == "active":
        # Active peers retain all existing mode/producer gates and lease checks.
        if current["status"] != "open" or root["status"] not in {"queued", "running", "awaiting"}:
            deny()
        await execution._authority(conn, phase)
    else:
        if (
            phase["status"] != "completed"
            or phase.get("aggregate_status") != "completed"
            or delivery["status"] != "completed"
            or root["status"] != "completed"
            or turn["status"] != "completed"
            or parent["role"] != "root"
        ):
            deny()
        if not (
            (current["status"] == "closed" and current["close_reason"] == "root-input-closed")
            or (current["status"] == "open" and current["close_reason"] == "host-followup")
        ):
            deny()
        binding = (
            WorkspaceBinding.model_validate(segment["workspace"])
            if segment["workspace"] is not None
            else None
        )
        if (
            phase.get("phase") != 0
            or binding is None
            or binding.mode != "shared"
            or binding.project_id != current["project_id"]
        ):
            raise ServiceError("workspace_contract_required", 409)
        # Match the shared-only resolver even if a prior task carried an isolated view.
        if target["current_task_id"] is not None:
            previous = await row(tasks, target["current_task_id"])
            if (
                previous is None
                or previous["agent_id"] != target["id"]
                or previous["tree_id"] != current["id"]
            ):
                deny()
            if previous["input"].get("child_workspace") is not None:
                raise ServiceError("workspace_contract_required", 409)
    await reader.check(conn, operation="write", expected_fence=scope["fence"])
    reader.live()
    actor.member(current["workspace_id"], write=True)
    return True


async def resolve_host_followup(execution: Any, conn: Any, run_id: str) -> HostFollowup | None:
    """Resolve only shared-workspace host follow-ups; all other gates stay strict.

    None means the caller must use its existing active authority check, never
    that this Run is authorized. _authority(active=False) MUST remain the raw
    historical source validator: do not wire this helper back into _authority.
    """
    child = (
        (
            await conn.execute(
                select(children).where(
                    children.c.run_id == run_id,
                )
            )
        )
        .mappings()
        .first()
    )
    if child is None:
        return None
    phase = await execution._execution_for_run(conn, run_id)
    if phase is None or phase["status"] == "active":
        return None

    async def row(table: Any, identity: str) -> Any:
        return (await conn.execute(select(table).where(table.c.id == identity))).mappings().first()

    tree = await row(trees, child["tree_id"])
    if tree is None or tree["close_reason"] != "host-followup":
        return None

    def deny() -> NoReturn:
        raise ServiceError("permission_denied", 403)

    task = await row(tasks, child["task_id"])
    member = await row(members, child["agent_id"])
    activation = await row(activations, child["activation_id"])
    run = await row(runs, run_id)
    root = await row(runs, tree["root_run_id"])
    turn = await row(turns, tree["root_turn_id"])
    if any(value is None for value in (task, member, activation, run, root, turn)):
        deny()
    if (
        tree["status"] != "open"
        or phase["status"] != "completed"
        or phase.get("phase") != 0
        or not phase.get("is_current", False)
        or phase.get("aggregate_status") != "completed"
        or phase["run_id"] != root["id"]
        or phase["turn_id"] != turn["id"]
        or turn["run_id"] != root["id"]
        or turn["session_id"] != tree["session_id"]
        or turn["status"] != "completed"
        or root["status"] != "completed"
        or root["stop_requested"]
        or run["stop_requested"]
        or run["status"] not in {"running", "awaiting"}
        or child["owner_session_id"] != tree["session_id"]
        or child["owner_turn_id"] != turn["id"]
        or child["source_version"] != tree["input_version"]
        or task["source_version"] != child["source_version"]
        or task["agent_id"] != member["id"]
        or task["tree_id"] != tree["id"]
        or task["run_id"] != run_id
        or task["status"] not in {"accepted", "running", "waiting_input", "awaiting_approval"}
        or task["input_closed"]
        or member["tree_id"] != tree["id"]
        or member["role"] != "agent"
        or member["status"] != "active"
        or member["current_task_id"] != task["id"]
        or activation["agent_id"] != member["id"]
        or activation["tree_id"] != tree["id"]
        or activation["status"] not in {"starting", "resident"}
    ):
        deny()
    parent = await row(members, member["parent_id"])
    if (
        parent is None
        or parent["tree_id"] != tree["id"]
        or parent["role"] != "root"
        or parent["status"] != "active"
    ):
        deny()
    latest = await conn.scalar(
        select(activations.c.id)
        .where(
            activations.c.agent_id == member["id"],
        )
        .order_by(activations.c.instance.desc())
        .limit(1)
    )
    if latest != activation["id"]:
        deny()
    receipts = (
        (
            await conn.execute(
                select(messages).where(
                    messages.c.task_id == task["id"],
                    messages.c.tree_id == tree["id"],
                    messages.c.target_id == member["id"],
                    messages.c.sender_id.is_(None),
                    messages.c.kind == "task",
                )
            )
        )
        .mappings()
        .all()
    )
    if len(receipts) != 1:
        deny()
    receipt = receipts[0]
    actor = execution.collaboration.resolve_principal(tree["owner_id"])
    body = receipt["body"]
    if (
        body != task["input"]
        or fingerprint(body) != receipt["body_hash"]
        or receipt["body_hash"] != task["input_hash"]
        or fingerprint(receipt["send_key"]) != receipt["send_key_hash"]
        or task["request_key"] != receipt["send_key"] + "@" + member["id"]
        or body.get("sender_kind") != "user"
        or body.get("principal_id") != actor.principal_id
        or type(body.get("generation")) is not int
        or body["generation"] != actor.generation
        or body.get("parent_run_id") != root["id"]
    ):
        deny()
    reader = ScopedSubagents(
        execution.application,
        actor,
        tree["workspace_id"],
        tree["session_id"],
        member["id"],
        turn["id"],
    )
    scope = await reader.check(conn, run_id=run_id, operation="write", current=True)
    segment, agent, claim = await execution._authority(conn, phase, active=False)
    delivery = (
        (
            await conn.execute(
                select(collab_deliveries).where(
                    collab_deliveries.c.id == phase["delivery_id"],
                )
            )
        )
        .mappings()
        .one()
    )
    source = claim.delivery.grant
    if (
        delivery["status"] != "completed"
        or delivery["epoch"] != claim.epoch
        or delivery["worker_id"] != claim.worker_id
        or segment["session_id"] != tree["session_id"]
        or source.owner_id != actor.principal_id
        or source.principal.principal_id != actor.principal_id
        or source.principal.generation != actor.generation
        or source.workspace_id != tree["workspace_id"]
        or source.project_id != tree["project_id"]
    ):
        deny()
    # Shared only. An isolated child needs its complete source/preparation proof;
    # a missing descriptor must never become a shared-root fallback.
    raw_binding = segment["workspace"]
    if raw_binding is None:
        raise ServiceError("workspace_contract_required", 409)
    binding = WorkspaceBinding.model_validate(raw_binding)
    if (
        binding.mode != "shared"
        or binding.project_id != tree["project_id"]
        or task["input"].get("child_workspace") is not None
    ):
        raise ServiceError("workspace_contract_required", 409)
    await reader.check(
        conn, run_id=run_id, operation="write", current=True, expected_fence=scope["fence"]
    )
    reader.live()
    actor.member(tree["workspace_id"], write=True)
    return HostFollowup(dict(phase), segment, agent, claim, dict(child), receipt["id"], scope)
