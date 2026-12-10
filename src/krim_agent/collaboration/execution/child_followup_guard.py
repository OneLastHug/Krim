"""Transactional follow-up validation without selecting a new input on replay.

The message repository still validates the exact request key/body/task mapping.
This guard reloads the live source and activation and only compares persisted
child facts; it never recaptures a parent snapshot or prepares a workspace.
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import select

from krim_agent.collaboration.execution.source_views import ChildWorkspaceFacts
from krim_agent.contracts import ServiceError, encoded
from krim_agent.storage.models import turns
from krim_agent.storage.subagent_models import (
    subagent_activations,
    subagent_members,
    subagent_tasks,
    subagent_trees,
)


def _same_snapshot(left: ChildWorkspaceFacts, right: ChildWorkspaceFacts) -> bool:
    if (left.source_view != right.source_view or left.assignment != right.assignment
            or left.baseline != right.baseline):
        return False
    # Current activation/task are deliberately rebound by the host. Nothing
    # else about the persisted copy or its original parent capture may change.
    return left.target_view.model_dump(exclude={"activation_id", "task_id"}) == (
        right.target_view.model_dump(exclude={"activation_id", "task_id"})
    )


async def check_followup_in_transaction(
    host: Any, conn: Any, *, caller: Any, target: Any,
    facts: ChildWorkspaceFacts, actor: Any = None, replay: bool = False,
    task_id: str | None = None,
) -> None:
    """Validate both pre-commit and receipt-confirm paths with the same facts.

    Supply ``task_id`` on a receipt replay when the repository has it. Without
    it, the repository must already have checked the exact message body/hash;
    this guard then requires a matching persisted child task in this scope.
    No ``run_id`` is required for that queued task, so COMMIT confirmation does
    not accidentally look up an unstarted new task as its own previous Run.
    """
    host._available()
    facts = ChildWorkspaceFacts.model_validate(facts)
    current_actor = actor if actor is not None else getattr(caller.scope, "actor", None)
    if current_actor is None:
        raise ServiceError("permission_denied", 403)
    resolved = host.execution.collaboration.resolve_principal(current_actor.principal_id)
    if (resolved.principal_id != facts.source_view.principal_id
            or resolved.generation != facts.source_view.principal_generation
            or current_actor.principal_id != resolved.principal_id
            or current_actor.generation != resolved.generation):
        raise ServiceError("permission_denied", 403)
    member = (await conn.execute(select(subagent_members).where(
        subagent_members.c.id == target["agent_id"],
    ))).mappings().first()
    tree = (await conn.execute(select(subagent_trees).where(
        subagent_trees.c.id == facts.target_view.tree_id,
    ))).mappings().first()
    activation = (await conn.execute(select(subagent_activations).where(
        subagent_activations.c.id == facts.target_view.activation_id,
    ))).mappings().first()
    latest_activation = await conn.scalar(select(subagent_activations.c.id).where(
        subagent_activations.c.agent_id == facts.target_view.agent_id,
    ).order_by(subagent_activations.c.instance.desc()).limit(1))
    if (member is None or tree is None or activation is None
            or member["id"] != facts.target_view.agent_id
            or member["tree_id"] != facts.target_view.tree_id
            or member["role"] != "agent" or member["status"] != "active"
            or tree["status"] != "open" or tree["id"] != caller.tree["tree_id"]
            or tree["owner_id"] != resolved.principal_id
            or tree["workspace_id"] != facts.source_view.workspace_id
            or tree["project_id"] != facts.source_view.project_id
            or activation["agent_id"] != member["id"] or activation["tree_id"] != tree["id"]
            or activation["status"] not in {"starting", "resident"}
            or latest_activation != facts.target_view.activation_id):
        raise ServiceError("permission_denied", 403)
    parent_member = (await conn.execute(select(subagent_members).where(
        subagent_members.c.id == member["parent_id"],
    ))).mappings().first()
    if (parent_member is None or parent_member["role"] != "root"
            or parent_member["status"] != "active" or parent_member["tree_id"] != tree["id"]):
        raise ServiceError("permission_denied", 403)
    if actor is None and (caller.scope is None
                          or caller.member["agent_id"] != parent_member["id"]):
        raise ServiceError("permission_denied", 403)
    parent_turn = (await conn.execute(select(turns).where(
        turns.c.id == tree["root_turn_id"], turns.c.run_id == tree["root_run_id"],
    ))).mappings().first()
    if parent_turn is None or parent_turn["session_id"] != tree["session_id"]:
        raise ServiceError("target_binding_changed")
    from types import SimpleNamespace

    scope = SimpleNamespace(
        actor=resolved, run_id=tree["root_run_id"], session_id=tree["session_id"],
        turn_id=tree["root_turn_id"], workspace_id=tree["workspace_id"],
        project_id=tree["project_id"],
        check=caller.scope.check if caller.scope is not None else lambda: None,
    )
    parent = await host._parent(conn, scope, active=False)
    if parent is None or parent[3] != facts.source_view:
        raise ServiceError("target_binding_changed")
    rows = (await conn.execute(select(subagent_tasks).where(
        subagent_tasks.c.agent_id == member["id"], subagent_tasks.c.tree_id == tree["id"],
    ).order_by(subagent_tasks.c.ordinal.desc()))).mappings().all()
    matched = False
    for task in rows:
        raw = task["input"].get("child_workspace")
        if raw is None:
            continue
        saved = ChildWorkspaceFacts.model_validate_json(encoded(raw))
        profile = task["input"].get("profile_snapshot")
        if (not isinstance(profile, dict) or profile.get("provider") != "sdk_session"
                or profile.get("workspace") != facts.assignment.mode):
            raise ServiceError("facts_corrupt")
        if replay:
            if task_id is not None and task["id"] != task_id:
                continue
            if saved == facts:
                matched = True
                break
        elif _same_snapshot(saved, facts):
            if saved.target_view.activation_id != facts.target_view.activation_id:
                old = (await conn.execute(select(subagent_activations).where(
                    subagent_activations.c.id == saved.target_view.activation_id,
                ))).mappings().first()
                if (old is None or old["agent_id"] != member["id"] or old["tree_id"] != tree["id"]
                        or old["instance"] >= activation["instance"]
                        or old["status"] != "released"):
                    raise ServiceError("subagent_activation_closed")
            matched = True
            break
    if not matched:
        raise ServiceError("facts_corrupt")
    scope.check()
