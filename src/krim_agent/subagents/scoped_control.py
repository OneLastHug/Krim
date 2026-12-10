"""Exact child controls layered on existing mailbox, approval and input services."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, Literal, cast

from pydantic import Field
from sqlalchemy import select, update

from krim_agent.contracts import ApprovalReply, ServiceError, StrictModel
from krim_agent.interaction.contracts import AnswerRequest, CancelRequest
from krim_agent.storage.interaction_models import interaction_requests
from krim_agent.storage.models import runs

from .scoped import ACTIVE_TASKS, ScopedSubagents


async def control_domain(
    domain: Any,
    actor: Any,
    workspace_id: str,
    session_id: str,
    agent_id: str,
    *,
    action: Literal["interrupt", "close"],
    activation_id: str,
    task_id: str,
    guard: Callable[[Any], Awaitable[None]],
) -> dict[str, Any]:
    """Freeze a subtree's exact instances before cancellation; never retarget late."""
    import time

    from krim_agent.storage import interaction as interaction_sql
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
        subagent_tasks as tasks,
    )
    from krim_agent.storage.subagent_models import (
        subagent_trees as trees,
    )

    if action not in {"interrupt", "close"} or domain.authorize_session is None:
        raise ServiceError("permission_denied", 403)
    await domain.authorize_session(actor, workspace_id, session_id, write=True)
    target = await domain.repository.get_agent(agent_id)
    async with domain._lock(target["tree_id"]):

        async def freeze(conn: Any) -> dict[str, Any]:
            await guard(conn)
            root = (
                (
                    await conn.execute(
                        select(members, trees.c.session_id, trees.c.workspace_id, trees.c.owner_id)
                        .select_from(
                            members.join(
                                trees,
                                members.c.tree_id == trees.c.id,
                            )
                        )
                        .where(members.c.id == agent_id)
                    )
                )
                .mappings()
                .first()
            )
            if (
                root is None
                or root["session_id"] != session_id
                or root["workspace_id"] != workspace_id
                or root["owner_id"] != actor.principal_id
            ):
                raise ServiceError("not_found", 404)
            if root["role"] == "root" or root["current_task_id"] != task_id:
                raise ServiceError("subagent_task_closed", 409)
            current = (
                (
                    await conn.execute(
                        select(activations)
                        .where(
                            activations.c.agent_id == agent_id,
                        )
                        .order_by(activations.c.instance.desc())
                        .limit(1)
                    )
                )
                .mappings()
                .first()
            )
            if current is None or current["id"] != activation_id:
                raise ServiceError("subagent_activation_closed", 409)
            subtree = (
                select(members.c.id)
                .where(members.c.id == agent_id)
                .cte(
                    "scoped_stop_subtree",
                    recursive=True,
                )
            )
            subtree = subtree.union_all(
                select(members.c.id)
                .join(
                    subtree,
                    members.c.parent_id == subtree.c.id,
                )
                .where(members.c.tree_id == root["tree_id"])
            )
            ids = list((await conn.execute(select(subtree.c.id))).scalars())
            instances = (
                (
                    await conn.execute(
                        select(activations)
                        .where(
                            activations.c.agent_id.in_(ids),
                            activations.c.status.in_(("starting", "resident", "closing")),
                        )
                        .order_by(activations.c.created_at, activations.c.id)
                    )
                )
                .mappings()
                .all()
            )
            activation_ids = [item["id"] for item in instances]
            run_ids = list(
                (
                    await conn.execute(
                        select(children.c.run_id).where(
                            children.c.activation_id.in_(activation_ids),
                            children.c.owner_session_id == session_id,
                            children.c.tree_id == root["tree_id"],
                        )
                    )
                ).scalars()
            )
            waiting = (await conn.execute(select(interaction_requests).where(
                interaction_requests.c.run_id.in_(run_ids),
                interaction_requests.c.session_id == session_id,
                interaction_requests.c.status == "pending",
            ))).mappings().all()
            # All reads above can yield. Recheck the original live scope before
            # the first effect; later local liveness checks roll back this batch.
            await guard(conn)

            def live() -> None:
                application = getattr(domain, "application", None)
                if application is not None:
                    application.sessions._live_principal(actor)
                actor.member(workspace_id, write=True)

            live()
            # Close admission before the lock is released, including tasks not started yet.
            await conn.execute(
                update(activations)
                .where(
                    activations.c.id.in_(activation_ids),
                    activations.c.status.in_(("starting", "resident")),
                )
                .values(status="closing")
            )
            live()
            await conn.execute(
                update(tasks)
                .where(
                    tasks.c.agent_id.in_(ids),
                    tasks.c.status.in_(ACTIVE_TASKS),
                )
                .values(input_closed=True, revision=tasks.c.revision + 1)
            )
            live()
            if action == "close":
                await conn.execute(
                    update(members)
                    .where(
                        members.c.id.in_(ids),
                        members.c.status == "active",
                    )
                    .values(status="closed", closed_at=time.time(), revision=members.c.revision + 1)
                )
                live()
            await conn.execute(
                update(runs)
                .where(
                    runs.c.id.in_(run_ids),
                    runs.c.status.in_(("queued", "running", "awaiting")),
                )
                .values(stop_requested=True)
            )
            live()
            for item in waiting:
                await interaction_sql.settle(
                    conn, dict(item), "cancelled", {"reason": "child_" + action}
                )
                live()
            return {"members": ids, "activations": activation_ids, "runs": run_ids}

        # An uncertain commit is not permission to repeat against a different instance.
        frozen = await domain.store.work_write(freeze, lambda: _unknown_control())
    from .delivery import settle_unstarted

    cleanup = []
    for identity in reversed(frozen["members"]):
        await settle_unstarted(
            domain.store,
            domain.repository,
            domain.budgets,
            identity,
            "member_closed" if action == "close" else "interrupted",
        )
    for identity in frozen["runs"]:
        await domain.runtime.cancel_delegate(identity)
    for identity in reversed(frozen["activations"]):
        cleanup.append(await domain.dispose(identity))
    for identity in frozen["members"]:
        await domain.wakeups.publish(identity)
    return {
        "agent_id": agent_id,
        action + "ed" if action == "interrupt" else "closed": True,
        "activation_id": activation_id,
        "task_id": task_id,
        "stopped_run_ids": frozen["runs"],
        "cleanup": cleanup,
    }


async def _unknown_control() -> None:
    return None


class ChildHandle(StrictModel):
    fence: str = Field(pattern=r"^[0-9a-f]{64}$")
    activation_id: str = Field(min_length=1, max_length=36)
    task_id: str = Field(min_length=1, max_length=36)


class ChildMessage(ChildHandle):
    request_key: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")
    text: str = Field(min_length=1, max_length=262144)
    wake: Literal["auto", "queue_only"] = "auto"


class ChildApproval(ChildHandle):
    reply: ApprovalReply


class ChildAnswer(ChildHandle):
    call_id: str = Field(min_length=1, max_length=128)
    reply: AnswerRequest


class ChildCancel(ChildHandle):
    call_id: str = Field(min_length=1, max_length=128)
    reply: CancelRequest


async def require_handle(
    reader: ScopedSubagents,
    conn: Any,
    handle: ChildHandle,
    *,
    run_id: str | None = None,
    operation: Literal["write", "approve"] = "write",
    replay: bool = False,
) -> dict[str, Any]:
    if replay:
        # Only the domain's matching durable receipt can select this branch.
        scope = await reader.check(conn, run_id=run_id, operation=operation)
        from krim_agent.storage.subagent_models import subagent_activations, subagent_tasks

        original = await conn.scalar(
            select(subagent_tasks.c.id).where(
                subagent_tasks.c.id == handle.task_id,
                subagent_tasks.c.agent_id == reader.agent_id,
                subagent_tasks.c.tree_id == scope["tree_id"],
            )
        )
        activation = await conn.scalar(
            select(subagent_activations.c.id).where(
                subagent_activations.c.id == handle.activation_id,
                subagent_activations.c.agent_id == reader.agent_id,
                subagent_activations.c.tree_id == scope["tree_id"],
            )
        )
        selected = scope.get("selected")
        if (
            original is None
            or activation is None
            or (
                selected is not None
                and (
                    selected["task_id"] != handle.task_id
                    or selected["activation_id"] != handle.activation_id
                )
            )
        ):
            raise ServiceError("not_found", 404)
        return scope
    scope = await reader.check(
        conn, run_id=run_id, expected_fence=handle.fence, operation=operation, current=True
    )
    if scope["activation_id"] != handle.activation_id or scope["task_id"] != handle.task_id:
        raise ServiceError("subagent_activation_closed", 409)
    if operation == "approve" and not scope["capabilities"]["approve"]:
        raise ServiceError("permission_denied", 403)
    return scope


async def exact_write(
    reader: ScopedSubagents,
    handle: ChildHandle,
    operation: Callable[[Callable[[Any], Awaitable[None]]], Awaitable[Any]],
    *,
    run_id: str | None = None,
    approve: bool = False,
) -> Any:
    """The domain must run guard on the connection that commits the effect."""

    async def guard(conn: Any, *, replay: bool = False) -> None:
        await require_handle(
            reader,
            conn,
            handle,
            run_id=run_id,
            operation="approve" if approve else "write",
            replay=replay,
        )

    # Do not reject a valid receipt replay just because the task has since completed.
    # The domain checks guard in its same-key receipt lookup or effect transaction.
    await reader.scope(run_id)
    reader.actor.member(reader.workspace_id, write=not approve, approve=approve)
    reader.live()
    result = await operation(guard)
    reader.live()
    return result


async def interactions(reader: ScopedSubagents, run_id: str) -> dict[str, Any]:
    async def read(conn: Any, scope: dict[str, Any]) -> dict[str, Any]:
        rows = (
            (
                await conn.execute(
                    select(interaction_requests)
                    .where(
                        interaction_requests.c.session_id == reader.session_id,
                        interaction_requests.c.workspace_id == reader.workspace_id,
                        interaction_requests.c.owner_id == reader.actor.principal_id,
                        interaction_requests.c.run_id == run_id,
                        interaction_requests.c.status == "pending",
                    )
                    .order_by(interaction_requests.c.created_at, interaction_requests.c.id)
                )
            )
            .mappings()
            .all()
        )
        mode, revision = "execute", 0
        if reader.app.store.schema_version >= 28:
            from krim_agent.storage import interaction as interaction_sql

            # Schema 28 adds the child partition argument; schema 27 never calls it.
            read_child_mode = cast(
                Callable[..., Awaitable[dict[str, Any]]],
                interaction_sql.mode,
            )
            current = await read_child_mode(conn, reader.session_id, run_id=run_id)
            mode, revision = current["mode"], current["revision"]
        return {"pending": [dict(row) for row in rows], "mode": mode, "revision": revision}

    state, scope = await reader.read(read, run_id=run_id)
    return {"scope": scope, **state}


async def answer_child(
    reader: ScopedSubagents, run_id: str, request_id: str, body: ChildAnswer
) -> dict[str, Any]:
    return await _settle_child_interaction(reader, run_id, request_id, body, action="answer")


async def cancel_child(
    reader: ScopedSubagents, run_id: str, request_id: str, body: ChildCancel
) -> dict[str, Any]:
    return await _settle_child_interaction(reader, run_id, request_id, body, action="cancel")


async def _settle_child_interaction(
    reader: ScopedSubagents,
    run_id: str,
    request_id: str,
    body: ChildAnswer | ChildCancel,
    *,
    action: Literal["answer", "cancel"],
) -> dict[str, Any]:
    service = reader.app.interactions
    if service is None:
        raise ServiceError("subagent_capability", 409)

    async def guard(conn: Any, *, replay: bool = False) -> None:
        await require_handle(reader, conn, body, run_id=run_id, operation="approve", replay=replay)
        item = (
            (
                await conn.execute(
                    select(interaction_requests).where(
                        interaction_requests.c.id == request_id,
                        interaction_requests.c.session_id == reader.session_id,
                        interaction_requests.c.run_id == run_id,
                    )
                )
            )
            .mappings()
            .first()
        )
        if item is None:
            raise ServiceError("not_found", 404)
        # Bind the HTTP answer to the actual parked call, not just a visible question ID.
        from krim_agent.storage.models import run_events

        records = (
            (
                await conn.execute(
                    select(run_events.c.data).where(
                        run_events.c.run_id == run_id,
                        run_events.c.kind == "user_input_request",
                    )
                )
            )
            .scalars()
            .all()
        )
        if not any(
            record.get("request_id") == request_id and record.get("call_id") == body.call_id
            for record in records
        ):
            raise ServiceError("input_revision_conflict", 409)
        state = (
            (
                await conn.execute(
                    select(runs.c.status, runs.c.stop_requested).where(
                        runs.c.id == run_id,
                    )
                )
            )
            .mappings()
            .first()
        )
        if not replay and (
            state is None or state["stop_requested"] or state["status"] != "awaiting"
        ):
            raise ServiceError("subagent_task_closed", 409)

    await reader.scope(run_id)
    reader.actor.member(reader.workspace_id, approve=True)
    reader.live()
    # Added by C0 to InteractionService; fail closed until the in-transaction hook exists.
    answer = getattr(service, action + "_scoped", None)
    if answer is None:
        raise ServiceError("workspace_contract_required", 409)
    return cast(
        dict[str, Any],
        await answer(
            reader.actor,
            reader.workspace_id,
            reader.session_id,
            request_id,
            body.reply,
            guard=guard,
        ),
    )
