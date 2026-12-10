"""Live, reader-scoped child history. No query here grants execution authority."""

from __future__ import annotations

import base64
import json
from collections.abc import Awaitable, Callable
from typing import Any, Literal, TypeVar, cast

from sqlalchemy import and_, or_, select

from krim_agent.collaboration.contracts import GrantContext, ParticipantRef
from krim_agent.contracts import ServiceError, fingerprint
from krim_agent.project_access.policy import resolve_project_access
from krim_agent.storage.collaboration_execution_models import execution_segments
from krim_agent.storage.collaboration_models import collab_grants
from krim_agent.storage.models import runs, sessions, turns
from krim_agent.storage.sandbox_models import sandbox_session_bindings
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

T = TypeVar("T")
PAGE_MAX = 50
ACTIVE_TASKS = frozenset({"accepted", "running", "waiting_input", "awaiting_approval"})


def encode_cursor(scope: str, kind: str, key: list[Any]) -> str:
    raw = json.dumps(
        {"v": 1, "scope": scope, "kind": kind, "key": key}, separators=(",", ":")
    ).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str | None, scope: str, kind: str) -> list[Any] | None:
    if cursor is None:
        return None
    try:
        if not cursor or len(cursor) > 2048:
            raise ValueError
        data = json.loads(
            base64.b64decode(
                cursor + "=" * (-len(cursor) % 4),
                altchars=b"-_",
                validate=True,
            )
        )
        if (
            not isinstance(data, dict)
            or set(data) != {"v", "scope", "kind", "key"}
            or data["v"] != 1
            or data["scope"] != scope
            or data["kind"] != kind
            or not isinstance(data["key"], list)
        ):
            raise ValueError
        return data["key"]
    except (ValueError, TypeError, UnicodeError):
        raise ServiceError("invalid_cursor", 422) from None


class ScopedSubagents:
    """A request-local reader; every operation reloads its complete ownership chain."""

    def __init__(
        self,
        application: Any,
        actor: Any,
        workspace_id: str,
        session_id: str,
        agent_id: str | None = None,
        root_turn_id: str | None = None,
    ) -> None:
        self.app, self.actor = application, actor
        self.workspace_id, self.session_id = workspace_id, session_id
        self.agent_id, self.root_turn_id = agent_id, root_turn_id

    def live(self) -> None:
        if self.app.sessions is None:
            raise ServiceError("schema_upgrade_required")
        self.app.sessions._live_principal(self.actor)
        self.actor.member(self.workspace_id)

    async def check(
        self,
        conn: Any,
        *,
        run_id: str | None = None,
        expected_fence: str | None = None,
        operation: Literal["read", "write", "approve"] = "read",
        current: bool = False,
    ) -> dict[str, Any]:
        self.live()
        self.actor.member(
            self.workspace_id, write=operation == "write", approve=operation == "approve"
        )
        session = (
            (
                await conn.execute(
                    select(sessions).where(
                        sessions.c.id == self.session_id,
                        sessions.c.workspace_id == self.workspace_id,
                    )
                )
            )
            .mappings()
            .first()
        )
        if session is None or session["owner_id"] != self.actor.principal_id:
            raise ServiceError("not_found", 404)
        if operation != "read" and session["status"] != "open":
            raise ServiceError("session_closed", 409)
        if self.root_turn_id is not None:
            owner = await conn.scalar(
                select(turns.c.session_id).where(
                    turns.c.id == self.root_turn_id,
                )
            )
            if owner != self.session_id:
                raise ServiceError("not_found", 404)
        binding = (
            (
                await conn.execute(
                    select(sandbox_session_bindings).where(
                        sandbox_session_bindings.c.session_id == self.session_id,
                    )
                )
            )
            .mappings()
            .first()
        )
        project_revision = None
        if binding is not None:
            if binding["principal_id"] != self.actor.principal_id:
                raise ServiceError("permission_denied", 403)
            if binding["project_id"] is not None:
                access = await resolve_project_access(conn, self.actor, binding["project_id"])
                access.require()
                project_revision = access.revision
        segment = (
            (
                await conn.execute(
                    select(execution_segments).where(
                        execution_segments.c.session_id == self.session_id,
                    )
                )
            )
            .mappings()
            .first()
        )
        peer: dict[str, Any] | None = None
        if segment is not None:
            collaboration = self.app.collaboration
            if collaboration is None:
                raise ServiceError("permission_denied", 403)
            source = GrantContext.model_validate(segment["grant"])
            await collaboration.execution._check_grant_chain(conn, source)
            await collaboration.execution._project_identity(conn, self.session_id, source)
            conversation_id = source.output_audience.conversation_id
            await collaboration.conversations._authorized(
                conn,
                self.actor,
                self.workspace_id,
                conversation_id,
            )
            reader_id = (
                "human-"
                + fingerprint(
                    {
                        "actor": self.actor.principal_id,
                        "conversation": conversation_id,
                    }
                )[:56]
            )
            reader = (
                (
                    await conn.execute(
                        select(collab_grants).where(
                            collab_grants.c.id == reader_id,
                            collab_grants.c.conversation_id == conversation_id,
                            collab_grants.c.revoked.is_(False),
                        )
                    )
                )
                .mappings()
                .first()
            )
            if reader is None:
                raise ServiceError("permission_denied", 403)
            grant = GrantContext.model_validate(reader["context"])
            if (
                grant.requester != ParticipantRef(kind="human", id=self.actor.principal_id)
                or grant.principal.generation != self.actor.generation
            ):
                raise ServiceError("permission_denied", 403)
            await collaboration.authorizer.recheck(grant, connection=conn)
            peer = {
                "conversation_id": conversation_id,
                "segment_id": segment["id"],
                "segment_generation": segment["generation"],
                "source_context": source.context_key(),
                "reader_context": grant.context_key(),
                "workspace": segment["workspace"],
            }
        result: dict[str, Any] = {
            "principal_id": self.actor.principal_id,
            "generation": self.actor.generation,
            "workspace_id": self.workspace_id,
            "session_id": self.session_id,
            "peer_session_id": self.session_id if peer else None,
            "peer": peer,
            "range": "root_turn" if self.root_turn_id else "session",
            "root_turn_id": self.root_turn_id,
            "tree_id": None,
            "agent_id": self.agent_id,
            "task_id": None,
            "activation_id": None,
            "run_id": run_id,
            "binding_revision": binding["revision"] if binding is not None else None,
            "project_id": binding["project_id"] if binding is not None else None,
            "project_access_revision": project_revision,
        }
        membership = self.actor.member(self.workspace_id)
        writable = membership.role != "viewer" and session["status"] == "open"
        controllable = False
        if self.agent_id is not None:
            row = (
                (
                    await conn.execute(
                        select(
                            members,
                            trees.c.session_id,
                            trees.c.workspace_id,
                            trees.c.owner_id,
                            trees.c.root_turn_id,
                            trees.c.revision.label("tree_revision"),
                            trees.c.status.label("tree_status"),
                        )
                        .select_from(members.join(trees, members.c.tree_id == trees.c.id))
                        .where(
                            members.c.id == self.agent_id,
                            trees.c.session_id == self.session_id,
                            trees.c.workspace_id == self.workspace_id,
                            trees.c.owner_id == self.actor.principal_id,
                        )
                    )
                )
                .mappings()
                .first()
            )
            if row is None:
                raise ServiceError("not_found", 404)
            if self.root_turn_id is not None:
                belongs = await conn.scalar(
                    select(members.c.id).where(
                        members.c.id == self.agent_id,
                        self._turn_member_condition(),
                    )
                )
                if belongs is None:
                    raise ServiceError("not_found", 404)
            activation = (
                (
                    await conn.execute(
                        select(activations)
                        .where(
                            activations.c.agent_id == self.agent_id,
                            activations.c.tree_id == row["tree_id"],
                        )
                        .order_by(activations.c.instance.desc())
                        .limit(1)
                    )
                )
                .mappings()
                .first()
            )
            task = None
            if row["current_task_id"] is not None:
                task = (
                    (
                        await conn.execute(
                            select(tasks).where(
                                tasks.c.id == row["current_task_id"],
                                tasks.c.agent_id == self.agent_id,
                                tasks.c.tree_id == row["tree_id"],
                            )
                        )
                    )
                    .mappings()
                    .first()
                )
                if task is None:
                    raise ServiceError("facts_corrupt")
            result.update(
                {
                    "tree_id": row["tree_id"],
                    "tree_revision": row["tree_revision"],
                    "tree_status": row["tree_status"],
                    "member_revision": row["revision"],
                    "member_status": row["status"],
                    "root_turn_id": self.root_turn_id or row["root_turn_id"],
                    "tree_root_turn_id": row["root_turn_id"],
                    "task_id": task["id"] if task else None,
                    "task_revision": task["revision"] if task else None,
                    "activation_id": activation["id"] if activation else None,
                    "activation_instance": activation["instance"] if activation else None,
                }
            )
            controllable = (
                writable
                and row["role"] != "root"
                and row["status"] == "active"
                and row["tree_status"] == "open"
                and activation is not None
                and activation["status"] in {"starting", "resident"}
                and task is not None
                and task["status"] in ACTIVE_TASKS
                and not task["input_closed"]
            )
            if self.root_turn_id is not None and task is not None:
                current_in_turn = await conn.scalar(
                    select(tasks.c.id).where(
                        tasks.c.id == task["id"],
                        self._turn_task_condition(),
                    )
                )
                controllable = controllable and current_in_turn is not None
            if run_id is not None:
                child = (
                    (
                        await conn.execute(
                            select(
                                children,
                                tasks.c.status.label("task_status"),
                                tasks.c.revision,
                            )
                            .select_from(
                                children.join(
                                    tasks,
                                    and_(
                                        tasks.c.id == children.c.task_id,
                                        tasks.c.agent_id == children.c.agent_id,
                                        tasks.c.tree_id == children.c.tree_id,
                                    ),
                                ).join(
                                    activations,
                                    and_(
                                        activations.c.id == children.c.activation_id,
                                        activations.c.agent_id == children.c.agent_id,
                                        activations.c.tree_id == children.c.tree_id,
                                    ),
                                )
                            )
                            .where(
                                children.c.run_id == run_id,
                                children.c.agent_id == self.agent_id,
                                children.c.tree_id == row["tree_id"],
                                children.c.owner_session_id == self.session_id,
                            )
                        )
                    )
                    .mappings()
                    .first()
                )
                if child is None or (
                    self.root_turn_id is not None and child["owner_turn_id"] != self.root_turn_id
                ):
                    raise ServiceError("not_found", 404)
                result["selected"] = {
                    "task_id": child["task_id"],
                    "activation_id": child["activation_id"],
                    "owner_turn_id": child["owner_turn_id"],
                    "source_version": child["source_version"],
                }
                controllable = bool(
                    controllable
                    and task is not None
                    and child["task_id"] == task["id"]
                    and task["run_id"] == run_id
                    and activation is not None
                    and child["activation_id"] == activation["id"]
                    and child["task_status"] in ACTIVE_TASKS
                )
            if current and not controllable:
                raise ServiceError("subagent_task_closed", 409)
        result["capabilities"] = {
            "read": True,
            "write": controllable,
            "approve": controllable and membership.approve,
        }
        result["fence"] = fingerprint(result)
        self.live()
        if expected_fence is not None and result["fence"] != expected_fence:
            raise ServiceError("input_revision_conflict", 409)
        return result

    async def read(
        self, operation: Callable[[Any, dict[str, Any]], Awaitable[T]], *, run_id: str | None = None
    ) -> tuple[T, dict[str, Any]]:
        self.live()
        await self.app.sessions.get(self.actor, self.workspace_id, self.session_id)

        async def checked(conn: Any) -> tuple[T, dict[str, Any]]:
            scope = await self.check(conn, run_id=run_id)
            value = await operation(conn, scope)
            await self.check(conn, run_id=run_id, expected_fence=scope["fence"])
            return value, scope

        result = cast(tuple[T, dict[str, Any]], await self.app.store.work_read(checked))
        self.live()
        # Reload grant/binding as well as actor after leaving the data transaction.
        await self.app.store.work_read(
            lambda conn: self.check(
                conn,
                run_id=run_id,
                expected_fence=result[1]["fence"],
            )
        )
        self.live()
        return result

    async def scope(self, run_id: str | None = None) -> dict[str, Any]:
        async def identity(conn: Any, scope: dict[str, Any]) -> dict[str, Any]:
            return scope

        _, scope = await self.read(identity, run_id=run_id)
        return scope

    def _turn_task_condition(self) -> Any:
        # Accepted tasks have no child_run yet, but their immutable parent_run_id is frozen.
        return or_(
            tasks.c.id.in_(
                select(children.c.task_id).where(
                    children.c.owner_session_id == self.session_id,
                    children.c.owner_turn_id == self.root_turn_id,
                )
            ),
            tasks.c.parent_run_id.in_(
                select(turns.c.run_id).where(
                    turns.c.id == self.root_turn_id,
                    turns.c.session_id == self.session_id,
                )
            ),
            tasks.c.parent_run_id.in_(
                select(children.c.run_id).where(
                    children.c.owner_session_id == self.session_id,
                    children.c.owner_turn_id == self.root_turn_id,
                )
            ),
        )

    def _turn_member_condition(self) -> Any:
        # A tree is reused across root Turns; its mutable root_turn_id is not history.
        return members.c.id.in_(select(tasks.c.agent_id).where(self._turn_task_condition()))

    async def members_page(self, *, cursor: str | None = None, limit: int = 20) -> dict[str, Any]:
        if not 1 <= limit <= PAGE_MAX:
            raise ServiceError("invalid_input", 422)

        async def page(conn: Any, scope: dict[str, Any]) -> dict[str, Any]:
            partition = fingerprint(
                {
                    "principal_id": scope["principal_id"],
                    "generation": scope["generation"],
                    "workspace_id": self.workspace_id,
                    "session_id": self.session_id,
                    "root_turn_id": self.root_turn_id,
                }
            )
            key = decode_cursor(cursor, partition, "members")
            if key is not None and (len(key) != 2 or any(not isinstance(x, str) for x in key)):
                raise ServiceError("invalid_cursor", 422)
            conditions = [
                trees.c.session_id == self.session_id,
                trees.c.workspace_id == self.workspace_id,
                trees.c.owner_id == self.actor.principal_id,
            ]
            if self.root_turn_id is not None:
                conditions.append(self._turn_member_condition())
            if key is not None:
                conditions.append(
                    or_(
                        members.c.path > key[0],
                        and_(
                            members.c.path == key[0],
                            members.c.id > key[1],
                        ),
                    )
                )
            rows = (
                (
                    await conn.execute(
                        select(members, trees.c.root_turn_id, trees.c.status.label("tree_status"))
                        .select_from(members.join(trees, members.c.tree_id == trees.c.id))
                        .where(*conditions)
                        .order_by(members.c.path, members.c.id)
                        .limit(limit + 1)
                    )
                )
                .mappings()
                .all()
            )
            items = []
            for row in rows[:limit]:
                child = ScopedSubagents(
                    self.app,
                    self.actor,
                    self.workspace_id,
                    self.session_id,
                    row["id"],
                    self.root_turn_id,
                )
                child_scope = await child.check(conn)
                items.append(
                    {
                        "agent_id": row["id"],
                        "tree_id": row["tree_id"],
                        "root_turn_id": row["root_turn_id"],
                        "path": row["path"],
                        "role": row["role"],
                        "status": row["status"],
                        "profile": row["profile"],
                        "depth": row["depth"],
                        "scope": child_scope,
                    }
                )
            next_cursor = (
                encode_cursor(
                    partition, "members", [rows[limit - 1]["path"], rows[limit - 1]["id"]]
                )
                if len(rows) > limit
                else None
            )
            return {"subagents": items, "next_cursor": next_cursor}

        result, scope = await self.read(page)
        return {**result, "scope": scope}

    async def history(
        self,
        kind: Literal["tasks", "activations", "runs"],
        *,
        cursor: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        if self.agent_id is None or not 1 <= limit <= PAGE_MAX:
            raise ServiceError("invalid_input", 422)

        async def page(conn: Any, scope: dict[str, Any]) -> dict[str, Any]:
            partition = fingerprint(
                {
                    "principal_id": scope["principal_id"],
                    "generation": scope["generation"],
                    "workspace_id": self.workspace_id,
                    "session_id": self.session_id,
                    "agent_id": self.agent_id,
                    "tree_id": scope["tree_id"],
                    "root_turn_id": self.root_turn_id,
                }
            )
            key = decode_cursor(cursor, partition, kind)
            table = {"tasks": tasks, "activations": activations, "runs": children}[kind]
            conditions = [table.c.agent_id == self.agent_id, table.c.tree_id == scope["tree_id"]]
            order: tuple[Any, ...]
            if kind == "runs":
                conditions.append(children.c.owner_session_id == self.session_id)
                if self.root_turn_id:
                    conditions.append(children.c.owner_turn_id == self.root_turn_id)
                columns = (
                    children,
                    runs.c.status,
                    runs.c.code,
                    runs.c.trace_id,
                    runs.c.root_span_id,
                )
                query = select(*columns).select_from(
                    children.join(runs, children.c.run_id == runs.c.id)
                )
                order = (children.c.created_at, children.c.run_id)
                if key is not None:
                    if (
                        len(key) != 2
                        or not isinstance(key[0], (float, int))
                        or isinstance(key[0], bool)
                        or not isinstance(key[1], str)
                    ):
                        raise ServiceError("invalid_cursor", 422)
                    conditions.append(
                        or_(order[0] > key[0], and_(order[0] == key[0], order[1] > key[1]))
                    )
            else:
                query = select(table)
                if self.root_turn_id is not None:
                    conditions.append(
                        self._turn_task_condition()
                        if kind == "tasks"
                        else table.c.id.in_(
                            select(children.c.activation_id).where(
                                children.c.agent_id == self.agent_id,
                                children.c.owner_session_id == self.session_id,
                                children.c.owner_turn_id == self.root_turn_id,
                            )
                        )
                    )
                order = (table.c.ordinal,) if kind == "tasks" else (table.c.instance,)
                if key is not None:
                    if len(key) != 1 or type(key[0]) is not int or key[0] < 1:
                        raise ServiceError("invalid_cursor", 422)
                    conditions.append(order[0] > key[0])
            rows = (
                (await conn.execute(query.where(*conditions).order_by(*order).limit(limit + 1)))
                .mappings()
                .all()
            )
            items = [dict(row) for row in rows[:limit]]
            if kind == "runs":
                for item in items:
                    await self.check(conn, run_id=item["run_id"])
            next_cursor = None
            if len(rows) > limit and items:
                last = items[-1]
                last_key = (
                    [last["created_at"], last["run_id"]]
                    if kind == "runs"
                    else [last["ordinal" if kind == "tasks" else "instance"]]
                )
                next_cursor = encode_cursor(partition, kind, last_key)
            return {kind: items, "next_cursor": next_cursor}

        value, scope = await self.read(page)
        return {**value, "scope": scope}

    async def events(
        self, run_id: str, *, cursor: str | None = None, from_seq: int = 0, limit: int = 64
    ) -> dict[str, Any]:
        if not 1 <= limit <= 64 or from_seq < 0 or (cursor is not None and from_seq != 0):
            raise ServiceError("invalid_cursor", 422)

        async def page(conn: Any, scope: dict[str, Any]) -> dict[str, Any]:
            partition = fingerprint(
                {
                    "principal_id": scope["principal_id"],
                    "generation": scope["generation"],
                    "workspace_id": self.workspace_id,
                    "session_id": self.session_id,
                    "agent_id": self.agent_id,
                    "root_turn_id": self.root_turn_id,
                    "run_id": run_id,
                }
            )
            key = decode_cursor(cursor, partition, "events")
            if key is not None and (len(key) != 1 or type(key[0]) is not int or key[0] < 0):
                raise ServiceError("invalid_cursor", 422)
            start = key[0] if key is not None else from_seq
            result = await self.app.store._event_page(conn, run_id, start, limit)
            after = start + len(result.events)
            return {
                "events": [event.model_dump(mode="json") for event in result.events],
                "event_count": result.event_count,
                "status": result.status,
                "next_cursor": encode_cursor(partition, "events", [after])
                if after < result.event_count
                else None,
                "next_from_seq": after if after < result.event_count else None,
            }

        result, scope = await self.read(page, run_id=run_id)
        return {**result, "scope": scope}

    async def run_value(self, run_id: str, load: Callable[[], Awaitable[T]]) -> dict[str, Any]:
        scope = await self.scope(run_id)
        value = await load()
        fresh = await self.scope(run_id)
        if fresh["fence"] != scope["fence"]:
            raise ServiceError("input_revision_conflict", 409)
        return {"scope": fresh, "value": value}
