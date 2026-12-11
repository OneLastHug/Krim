"""Durable questions and owner-confirmed plan mode, independent of a run loop."""

from __future__ import annotations

import time
import uuid
from collections.abc import Awaitable, Callable, Collection
from copy import deepcopy
from typing import TYPE_CHECKING, Any, TypeVar

from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncConnection

from krim_agent.contracts import ServiceError, fingerprint, parse_json
from krim_agent.security import PrincipalContext
from krim_agent.storage import interaction as sql
from krim_agent.storage.interaction_models import interaction_mutations, interaction_requests
from krim_agent.storage.models import sessions
from krim_agent.tools.session import SessionScopeResolver, SessionToolScope, ToolBundle

from .contracts import (
    AnswerRequest,
    AskUserArgs,
    CancelRequest,
    EnterPlanModeArgs,
    ExitPlanModeArgs,
    ModeChangeRequest,
    RequestPending,
)

if TYPE_CHECKING:
    from krim_agent.accounts.service import IdentityService
    from krim_agent.storage.sqlite import SQLiteStore
    from krim_agent.tools.core import Invocation, ToolSpec

T = TypeVar("T")
AnswerNotifier = Callable[[dict[str, Any]], Awaitable[None]]
TRUSTED_RESOURCE_NAMES = frozenset({
    "list_mcp_resources", "list_mcp_resource_templates", "read_mcp_resource"
})
PLAN_DOCUMENT_TOOLS = frozenset({"write", "edit", "write_file", "edit_file"})
PLAN_DOCUMENT_DIR = (".krim", "plans")


def _is_plan_document_write(spec: ToolSpec, invocation: Invocation | None) -> bool:
    """Allow plan-mode Markdown writes strictly inside ``.krim/plans/<file>.md``."""
    if spec.source is not None or spec.name not in PLAN_DOCUMENT_TOOLS or invocation is None:
        return False
    try:
        args = parse_json(invocation.arguments_json)
    except (ValueError, TypeError):
        return False
    if not isinstance(args, dict):
        return False
    raw_path = args.get("path")
    if not isinstance(raw_path, str):
        return False
    from krim_agent.sandbox.filesystem import _parts

    try:
        parts = _parts(raw_path)
    except ServiceError:
        return False
    return (
        len(parts) == 3
        and parts[0] == PLAN_DOCUMENT_DIR[0]
        and parts[1] == PLAN_DOCUMENT_DIR[1]
        and parts[2].lower().endswith(".md")
        and len(parts[2]) > 3
    )


def plan_allows(
    spec: ToolSpec,
    trusted_readonly_names: Collection[str] = (),
    *,
    invocation: Invocation | None = None,
) -> bool:
    """Allow host reads, internal planning, plan docs under .krim/plans/*.md, and trusted MCP reads.

    The host must bind the allowlist to its current authorized catalog. A
    remote server's read-only annotation alone must never populate this list.
    Existing source and binding policies still apply to any allowed tool.
    """
    if spec.source is not None and spec.source.kind == "mcp":
        return spec.risk == "read" and spec.name in trusted_readonly_names
    if spec.name in TRUSTED_RESOURCE_NAMES:
        return spec.risk == "read" and spec.name in trusted_readonly_names
    if _is_plan_document_write(spec, invocation):
        return True
    if spec.name == "plan_update" and spec.source is None and spec.capability == "plan":
        return True
    if spec.capability == "session_state":
        return spec.name in {
            "ask_user", "enter_plan_mode", "exit_plan_mode", "plan_update", "compact_context",
            "goal_update",
        }
    return spec.risk == "read"


class InteractionService:
    def __init__(
        self,
        store: SQLiteStore,
        identities: IdentityService | None = None,
        *,
        trusted_readonly_names: Collection[str] = (),
        on_answer: AnswerNotifier | None = None,
    ) -> None:
        self.store, self.identities = store, identities
        self.trusted_readonly_names = frozenset(trusted_readonly_names)
        self.on_answer = on_answer

    def actor(self, actor: PrincipalContext) -> PrincipalContext:
        return self.identities.validate(actor) if self.identities is not None else actor

    async def _session(
        self,
        conn: AsyncConnection,
        actor: PrincipalContext,
        workspace_id: str,
        session_id: str,
        *,
        write: bool = False,
        allow_closed: bool = False,
    ) -> Any:
        self.actor(actor).member(workspace_id, write=write)
        row = (
            await conn.execute(select(sessions).where(
                sessions.c.id == session_id, sessions.c.workspace_id == workspace_id
            ))
        ).mappings().first()
        # Questions belong to the user, including against workspace admins.
        if row is None or row["owner_id"] != actor.principal_id:
            raise ServiceError("not_found", 404)
        if write and not allow_closed and row["status"] != "open":
            raise ServiceError("session_closed", 409)
        if self.store.schema_version >= 19:
            from krim_agent.project_access.policy import resolve_project_access
            from krim_agent.storage.sandbox_models import sandbox_session_bindings

            project_id = await conn.scalar(select(sandbox_session_bindings.c.project_id).where(
                sandbox_session_bindings.c.session_id == session_id,
            ))
            if project_id is not None:
                access = await resolve_project_access(conn, self.actor(actor), project_id)
                access.require()
        self.actor(actor)
        return row

    async def _read(
        self,
        actor: PrincipalContext,
        workspace_id: str,
        session_id: str,
        operation: Callable[[AsyncConnection], Awaitable[T]],
        *,
        write: bool = False,
    ) -> T:
        self.actor(actor)

        async def read(conn: AsyncConnection) -> T:
            await self._session(conn, actor, workspace_id, session_id, write=write)
            result = await operation(conn)
            self.actor(actor)
            return result

        result = await self.store.work_read(read)
        self.actor(actor)
        return result

    async def _mutate(
        self,
        actor: PrincipalContext,
        workspace_id: str,
        session_id: str,
        request_key: str,
        action: str,
        body: dict[str, Any],
        operation: Callable[[AsyncConnection], Awaitable[dict[str, Any]]],
        check: Callable[[], None] = lambda: None,
        *,
        authorize: Callable[..., Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        if not request_key or len(request_key) > 128 or any(
            ord(char) < 33 or ord(char) > 126 for char in request_key
        ):
            raise ServiceError("invalid_input", 422)
        self.actor(actor)
        check()
        digest = fingerprint({"action": action, "body": body})

        async def known(conn: AsyncConnection) -> dict[str, Any] | None:
            # Authorization is checked even for idempotent retries.
            await self._session(
                conn, actor, workspace_id, session_id, write=True, allow_closed=True
            )
            check()
            row = (
                await conn.execute(select(interaction_mutations).where(
                    interaction_mutations.c.session_id == session_id,
                    interaction_mutations.c.request_key == request_key,
                ))
            ).mappings().first()
            if row is not None and row["request_hash"] != digest:
                raise ServiceError("key_conflict", 409)
            if authorize is not None:
                await authorize(conn, replay=row is not None)
                self.actor(actor)
                check()
            return None if row is None else dict(row["result"])

        async def write(conn: AsyncConnection) -> dict[str, Any]:
            previous = await known(conn)
            if previous is not None:
                return previous
            await self._session(conn, actor, workspace_id, session_id, write=True)
            result = await operation(conn)
            self.actor(actor)
            check()
            if authorize is not None:
                await authorize(conn, replay=False)
                self.actor(actor)
                check()
            await conn.execute(insert(interaction_mutations).values(
                session_id=session_id, request_key=request_key, request_hash=digest, result=result
            ))
            return result

        async def confirm() -> dict[str, Any] | None:
            return await self._read(actor, workspace_id, session_id, known)

        result = await self.store.work_write(write, confirm)
        self.actor(actor)
        check()
        return result

    @staticmethod
    async def _child_scope(
        conn: AsyncConnection, session_id: str, run_id: str, *, required: bool = False,
    ) -> bool:
        """Re-read the exact child instance before touching its interaction state."""
        from krim_agent.storage.models import runs
        from krim_agent.storage.subagent_models import (
            subagent_activations,
            subagent_child_runs,
            subagent_members,
            subagent_tasks,
            subagent_trees,
        )

        child = (await conn.execute(select(subagent_child_runs).where(
            subagent_child_runs.c.run_id == run_id,
        ))).mappings().first()
        if child is None:
            if required:
                raise ServiceError("not_found", 404)
            return False
        if child["owner_session_id"] != session_id:
            raise ServiceError("not_found", 404)
        valid = await conn.scalar(select(runs.c.id).select_from(
            runs.join(subagent_tasks, subagent_tasks.c.run_id == runs.c.id)
            .join(subagent_members, subagent_members.c.id == subagent_tasks.c.agent_id)
            .join(subagent_activations, subagent_activations.c.id == child["activation_id"])
            .join(subagent_trees, subagent_trees.c.id == subagent_members.c.tree_id)
        ).where(
            runs.c.id == run_id, runs.c.stop_requested.is_(False),
            runs.c.status.in_(("running", "awaiting")),
            subagent_tasks.c.id == child["task_id"],
            subagent_tasks.c.tree_id == child["tree_id"],
            subagent_tasks.c.status.in_(("running", "waiting_input", "awaiting_approval")),
            subagent_members.c.id == child["agent_id"],
            subagent_members.c.tree_id == child["tree_id"],
            subagent_members.c.current_task_id == child["task_id"],
            subagent_members.c.status == "active",
            subagent_activations.c.agent_id == child["agent_id"],
            subagent_activations.c.tree_id == child["tree_id"],
            subagent_activations.c.status.in_(("starting", "resident")),
            subagent_trees.c.id == child["tree_id"], subagent_trees.c.status == "open",
            subagent_trees.c.session_id == session_id,
        ))
        if valid is None:
            raise ServiceError("input_revision_conflict", 409)
        latest_activation = await conn.scalar(select(subagent_activations.c.id).where(
            subagent_activations.c.agent_id == child["agent_id"],
        ).order_by(subagent_activations.c.instance.desc()).limit(1))
        if latest_activation != child["activation_id"]:
            raise ServiceError("input_revision_conflict", 409)
        root_id = await conn.scalar(select(subagent_trees.c.root_run_id).where(
            subagent_trees.c.id == child["tree_id"],
        ))
        if root_id is not None:
            root_stopped = await conn.scalar(select(runs.c.stop_requested).where(
                runs.c.id == root_id,
            ))
            if root_stopped is not False:
                raise ServiceError("input_revision_conflict", 409)
        return True

    async def _state(
        self, conn: AsyncConnection, session_id: str, *, run_id: str | None = None,
    ) -> dict[str, Any]:
        current = await sql.mode(conn, session_id, run_id=run_id)
        return {
            "mode": current["mode"], "revision": current["revision"],
            "pending": await sql.pending(
                conn, session_id, run_id=run_id,
                partition_children=self.store.schema_version >= 20,
            ),
        }

    async def state(
        self, actor: PrincipalContext, workspace_id: str, session_id: str,
        *, run_id: str | None = None,
    ) -> dict[str, Any]:
        async def read(conn: AsyncConnection) -> dict[str, Any]:
            if run_id is not None:
                await self._child_scope(conn, session_id, run_id, required=True)
            result = await self._state(conn, session_id, run_id=run_id)
            if run_id is not None:
                await self._child_scope(conn, session_id, run_id, required=True)
            return result
        return await self._read(actor, workspace_id, session_id, read)

    async def _request_scope(
        self, conn: AsyncConnection, item: dict[str, Any], expected_run_id: str | None,
    ) -> None:
        if self.store.schema_version < 20:
            if expected_run_id is not None:
                raise ServiceError("not_found", 404)
            return
        child_run = await sql.child_mode_key(conn, item["session_id"], item["run_id"])
        if child_run is not None:
            if expected_run_id != child_run:
                raise ServiceError("not_found", 404)
            await InteractionService._child_scope(
                conn, item["session_id"], child_run, required=True,
            )
        elif expected_run_id is not None:
            raise ServiceError("not_found", 404)

    async def read_request(
        self, actor: PrincipalContext, workspace_id: str, session_id: str, request_id: str,
        *, expected_run_id: str | None = None,
    ) -> dict[str, Any]:
        async def read(conn: AsyncConnection) -> dict[str, Any]:
            item = await sql.request(conn, request_id, session_id)
            if item is None:
                raise ServiceError("not_found", 404)
            await self._request_scope(conn, item, expected_run_id)
            return item
        return await self._read(actor, workspace_id, session_id, read)

    async def _resume_fence(self, conn: AsyncConnection, item: dict[str, Any]) -> None:
        if item["kind"] != "plan_confirmation" or item["status"] != "answered":
            return
        confirmed = item["response"]["confirmed"]
        current = await sql.mode(
            conn, item["session_id"],
            run_id=item["run_id"] if self.store.schema_version >= 20 else None,
        )
        expected_mode = "execute" if confirmed else "plan"
        expected_revision = item["mode_revision"] + (1 if confirmed else 0)
        if current["mode"] != expected_mode or current["revision"] != expected_revision:
            raise ServiceError("input_revision_conflict", 409)

    async def resume(
        self, actor: PrincipalContext, workspace_id: str, session_id: str, request_id: str,
        *, expected_run_id: str | None = None,
    ) -> dict[str, Any]:
        async def read(conn: AsyncConnection) -> dict[str, Any]:
            item = await sql.request(conn, request_id, session_id)
            if item is None:
                raise ServiceError("not_found", 404)
            await self._request_scope(conn, item, expected_run_id)
            return item
        async def checked(conn: AsyncConnection) -> dict[str, Any]:
            item = await read(conn)
            await self._resume_fence(conn, item)
            return item
        result = await self._read(actor, workspace_id, session_id, checked, write=True)
        if result["status"] == "pending":
            raise RequestPending(result)
        return result

    async def _request(
        self,
        scope: SessionToolScope,
        payload: dict[str, Any],
        request_key: str,
        kind: str,
    ) -> dict[str, Any]:
        async def authorize(conn: AsyncConnection, *, replay: bool = False) -> None:
            await self._child_scope(conn, scope.session_id, scope.run_id)
            scope.check()

        async def create(conn: AsyncConnection) -> dict[str, Any]:
            current = await sql.mode(conn, scope.session_id, run_id=scope.run_id)
            if kind == "plan_confirmation" and current["mode"] != "plan":
                raise ServiceError("input_revision_conflict", 409)
            # Only replace a question in this producer's interaction partition.
            for old in await sql.pending(conn, scope.session_id, run_id=scope.run_id):
                await sql.settle(conn, old, "superseded", {"reason": "new_request"})
            now = time.time()
            result = {
                "id": str(uuid.uuid4()), "workspace_id": scope.workspace_id,
                "session_id": scope.session_id, "owner_id": scope.actor.principal_id,
                "turn_id": scope.turn_id, "run_id": scope.run_id, "request_key": request_key,
                "kind": kind, "status": "pending", "revision": 1,
                "mode_revision": current["revision"], "payload": payload, "response": None,
                "created_at": now, "updated_at": now,
            }
            await conn.execute(insert(interaction_requests).values(**result))
            return result

        result = await self._mutate(
            scope.actor, scope.workspace_id, scope.session_id, request_key, kind,
            {"payload": payload, "turn_id": scope.turn_id, "run_id": scope.run_id}, create,
            scope.check, authorize=authorize,
        )
        # Replay the current answer instead of the originally pending snapshot.
        async def read(conn: AsyncConnection) -> dict[str, Any]:
            await authorize(conn)
            item = await sql.request(conn, result["id"], scope.session_id)
            if item is None or item["run_id"] != scope.run_id:
                raise ServiceError("facts_corrupt")
            await self._resume_fence(conn, item)
            await authorize(conn)
            return item
        current = await self._read(
            scope.actor, scope.workspace_id, scope.session_id, read, write=True
        )
        scope.check()
        return current

    async def ask(
        self, scope: SessionToolScope, body: AskUserArgs, request_key: str
    ) -> dict[str, Any]:
        return await self._request(scope, body.model_dump(mode="json"), request_key, "user_input")

    async def enter_plan_mode(
        self, scope: SessionToolScope, body: EnterPlanModeArgs, request_key: str
    ) -> dict[str, Any]:
        async def authorize(conn: AsyncConnection, *, replay: bool = False) -> None:
            await self._child_scope(conn, scope.session_id, scope.run_id)
            scope.check()

        async def enter(conn: AsyncConnection) -> dict[str, Any]:
            # A child's revised proposal cannot invalidate another producer's.
            for old in await sql.pending(conn, scope.session_id, run_id=scope.run_id):
                if old["kind"] == "plan_confirmation":
                    await sql.settle(conn, old, "superseded", {"reason": "plan_revised"})
            await sql.set_mode(conn, scope.session_id, "plan", run_id=scope.run_id)
            return await self._state(conn, scope.session_id, run_id=scope.run_id)
        return await self._mutate(
            scope.actor, scope.workspace_id, scope.session_id, request_key, "enter_plan_mode",
            {"payload": body.model_dump(mode="json"), "turn_id": scope.turn_id,
             "run_id": scope.run_id}, enter, scope.check, authorize=authorize,
        )

    async def exit_plan_mode(
        self, scope: SessionToolScope, body: ExitPlanModeArgs, request_key: str
    ) -> dict[str, Any]:
        return await self._request(
            scope, body.model_dump(mode="json"), request_key, "plan_confirmation"
        )

    @staticmethod
    def _answers(item: dict[str, Any], body: AnswerRequest) -> dict[str, Any]:
        if item["kind"] == "plan_confirmation":
            if body.confirmed is None or body.answers:
                raise ServiceError("invalid_input", 422)
            feedback = body.feedback.strip() if isinstance(body.feedback, str) else ""
            if body.confirmed and feedback:
                raise ServiceError("invalid_input", 422)
            result: dict[str, Any] = {"confirmed": body.confirmed}
            if feedback:
                result["feedback"] = feedback
            return result
        if body.confirmed is not None or (body.feedback is not None and body.feedback.strip()):
            raise ServiceError("invalid_input", 422)
        questions = {q["id"]: q for q in item["payload"]["questions"]}
        if len(body.answers) != len(questions) or {
            answer.question_id for answer in body.answers
        } != set(questions):
            raise ServiceError("invalid_input", 422)
        for answer in body.answers:
            question = questions[answer.question_id]
            options = set(answer.option_ids)
            available = {option["id"] for option in question["options"]}
            text = bool(answer.text and answer.text.strip())
            if (
                not options <= available
                or (question["mode"] == "single" and len(options) > 1)
                or (question["mode"] == "text" and (options or not text))
                or (question["mode"] != "text" and text and not question["allow_text"])
                or (not options and not text)
            ):
                raise ServiceError("invalid_input", 422)
        return {"answers": [answer.model_dump(mode="json") for answer in body.answers]}

    async def _notify_answer(self, result: dict[str, Any]) -> None:
        if self.on_answer is None:
            return
        try:
            await self.on_answer(deepcopy(result))
        except Exception:
            # Persistence is authoritative; a transient wake-up failure is
            # recovered by the host's durable pending scan/checkpoint restore.
            return

    @staticmethod
    async def _answer_fence(conn: AsyncConnection, item: dict[str, Any]) -> None:
        from krim_agent.storage.models import turns

        if await sql.child_mode_key(conn, item["session_id"], item["run_id"]) is not None:
            # A live child can outlast its owner's root Turn. Its task and
            # activation fence is checked by _request_scope, not Turn ordering.
            return
        original = await conn.scalar(select(turns.c.ordinal).where(
            turns.c.id == item["turn_id"], turns.c.session_id == item["session_id"],
        ))
        if original is None:
            return
        later = await conn.scalar(select(turns.c.id).where(
            turns.c.session_id == item["session_id"], turns.c.ordinal > original,
        ).limit(1))
        if later is not None:
            raise ServiceError("input_revision_conflict", 409)

    async def answer(
        self, actor: PrincipalContext, workspace_id: str, session_id: str,
        request_id: str, body: AnswerRequest, *, expected_run_id: str | None = None,
        _guard: Callable[..., Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        async def authorize(conn: AsyncConnection, *, replay: bool = False) -> None:
            item = await sql.request(conn, request_id, session_id)
            if item is None:
                raise ServiceError("not_found", 404)
            if _guard is not None:
                await _guard(conn, replay=replay)
                child_run = await sql.child_mode_key(conn, session_id, item["run_id"])
                if child_run is None:
                    raise ServiceError("not_found", 404)
                if not replay:
                    await self._request_scope(conn, item, child_run)
            else:
                await self._request_scope(conn, item, expected_run_id)

        async def answer(conn: AsyncConnection) -> dict[str, Any]:
            item = await sql.request(conn, request_id, session_id)
            if item is None:
                raise ServiceError("not_found", 404)
            if item["revision"] != body.expected_revision or item["status"] != "pending":
                raise ServiceError("input_revision_conflict", 409)
            await self._answer_fence(conn, item)
            response = self._answers(item, body)
            if item["kind"] == "plan_confirmation":
                current = await sql.mode(conn, session_id, run_id=item["run_id"])
                if current["mode"] != "plan" or current["revision"] != item["mode_revision"]:
                    raise ServiceError("input_revision_conflict", 409)
                if body.confirmed:
                    await sql.set_mode(conn, session_id, "execute", run_id=item["run_id"])
            return await sql.settle(conn, item, "answered", response)
        result = await self._mutate(
            actor, workspace_id, session_id, body.request_key, "answer",
            {"request_id": request_id, **body.model_dump(mode="json")}, answer,
            authorize=authorize,
        )
        await self._notify_answer(result)
        return result

    async def answer_scoped(
        self, actor: PrincipalContext, workspace_id: str, session_id: str,
        request_id: str, body: AnswerRequest, *, guard: Callable[..., Awaitable[None]],
    ) -> dict[str, Any]:
        """Host child API: run its exact scope guard in the receipt transaction."""
        actor.member(workspace_id, approve=True)
        return await self.answer(
            actor, workspace_id, session_id, request_id, body, _guard=guard,
        )

    async def cancel(
        self, actor: PrincipalContext, workspace_id: str, session_id: str,
        request_id: str, body: CancelRequest, *, expected_run_id: str | None = None,
        _guard: Callable[..., Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        async def authorize(conn: AsyncConnection, *, replay: bool = False) -> None:
            item = await sql.request(conn, request_id, session_id)
            if item is None:
                raise ServiceError("not_found", 404)
            if _guard is not None:
                await _guard(conn, replay=replay)
                child_run = await sql.child_mode_key(conn, session_id, item["run_id"])
                if child_run is None:
                    raise ServiceError("not_found", 404)
                if not replay:
                    await self._request_scope(conn, item, child_run)
            else:
                await self._request_scope(conn, item, expected_run_id)

        async def cancel(conn: AsyncConnection) -> dict[str, Any]:
            item = await sql.request(conn, request_id, session_id)
            if item is None:
                raise ServiceError("not_found", 404)
            if item["revision"] != body.expected_revision or item["status"] != "pending":
                raise ServiceError("input_revision_conflict", 409)
            return await sql.settle(conn, item, "cancelled", {"reason": body.reason})
        result = await self._mutate(
            actor, workspace_id, session_id, body.request_key, "cancel",
            {"request_id": request_id, **body.model_dump(mode="json")}, cancel,
            authorize=authorize,
        )
        await self._notify_answer(result)
        return result

    async def cancel_scoped(
        self, actor: PrincipalContext, workspace_id: str, session_id: str,
        request_id: str, body: CancelRequest, *, guard: Callable[..., Awaitable[None]],
    ) -> dict[str, Any]:
        actor.member(workspace_id, approve=True)
        return await self.cancel(
            actor, workspace_id, session_id, request_id, body, _guard=guard,
        )

    async def supersede(
        self, actor: PrincipalContext, workspace_id: str, session_id: str, request_key: str,
        *, before_turn_id: str | None = None,
    ) -> dict[str, Any]:
        """Supersede only questions preceding a successfully admitted user turn."""
        async def supersede(conn: AsyncConnection) -> dict[str, Any]:
            cutoff: int | None = None
            if before_turn_id is not None:
                from krim_agent.storage.models import turns

                cutoff = await conn.scalar(select(turns.c.ordinal).where(
                    turns.c.id == before_turn_id, turns.c.session_id == session_id,
                ))
                if cutoff is None:
                    raise ServiceError("not_found", 404)
                # Replaying an older admitted message cannot invalidate a
                # newer turn's question or plan confirmation mode fence.
                later = await conn.scalar(select(turns.c.id).where(
                    turns.c.session_id == session_id, turns.c.ordinal > cutoff,
                ).limit(1))
                if later is not None:
                    return await self._state(conn, session_id)
            for old in await sql.pending(conn, session_id):
                if cutoff is not None:
                    ordinal = await conn.scalar(select(turns.c.ordinal).where(
                        turns.c.id == old["turn_id"], turns.c.session_id == session_id,
                    ))
                    if ordinal is None or ordinal >= cutoff:
                        continue
                await sql.settle(conn, old, "superseded", {"reason": "user_message"})
            # Also fence a confirmed proposal racing the new user message.
            current = await sql.mode(conn, session_id)
            if current["revision"] > 0:
                await sql.set_mode(conn, session_id, current["mode"])
            return await self._state(conn, session_id)
        return await self._mutate(
            actor, workspace_id, session_id, request_key, "supersede",
            {} if before_turn_id is None else {"before_turn_id": before_turn_id}, supersede,
        )

    async def set_mode(
        self,
        actor: PrincipalContext,
        workspace_id: str,
        session_id: str,
        body: ModeChangeRequest,
    ) -> dict[str, Any]:
        """Allow the session owner to toggle between execute and read-only plan mode."""
        settled_items: list[dict[str, Any]] = []

        async def change(conn: AsyncConnection) -> dict[str, Any]:
            current = await sql.mode(conn, session_id)
            if (
                body.expected_revision is not None
                and current["revision"] != body.expected_revision
            ):
                raise ServiceError("input_revision_conflict", 409)
            if body.mode == "execute":
                for old in await sql.pending(conn, session_id):
                    if old["kind"] == "plan_confirmation":
                        settled_items.append(
                            await sql.settle(conn, old, "superseded", {"reason": "mode_changed"})
                        )
            if current["mode"] != body.mode or current["revision"] == 0:
                await sql.set_mode(conn, session_id, body.mode)
            return await self._state(conn, session_id)

        result = await self._mutate(
            actor,
            workspace_id,
            session_id,
            body.request_key,
            "set_mode",
            body.model_dump(mode="json"),
            change,
        )
        for item in settled_items:
            await self._notify_answer(item)
        return result

    async def permits(
        self,
        scope: SessionToolScope,
        spec: ToolSpec,
        *,
        trusted_readonly_names: Collection[str] | None = None,
        invocation: Invocation | None = None,
    ) -> bool:
        scope.check()

        async def read(conn: AsyncConnection) -> dict[str, Any]:
            child = await self._child_scope(conn, scope.session_id, scope.run_id)
            parent = await sql.mode(conn, scope.session_id)
            current = await self._state(conn, scope.session_id, run_id=scope.run_id)
            if child:
                await self._child_scope(conn, scope.session_id, scope.run_id, required=True)
            # A child may add its own read-only plan but cannot escape a
            # read-only parent Session by confirming only its local proposal.
            return {"mode": "plan" if parent["mode"] == "plan" else current["mode"]}

        current = await self._read(scope.actor, scope.workspace_id, scope.session_id, read)
        scope.check()
        trusted = (
            self.trusted_readonly_names
            if trusted_readonly_names is None
            else frozenset(trusted_readonly_names)
        )
        return current["mode"] != "plan" or plan_allows(spec, trusted, invocation=invocation)

    def bundle(self, resolve: SessionScopeResolver) -> ToolBundle:
        from .tools import interaction_bundle
        return interaction_bundle(self, resolve)
