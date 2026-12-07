"""Live project ceiling and session confirmation, shared by all tool bundles."""

from __future__ import annotations

import shlex
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from sqlalchemy import select

from krim_agent.contracts import ServiceError
from krim_agent.project_access.policy import resolve_project_access
from krim_agent.storage.execution_policy import (
    allow_rule_satisfied,
    arguments_digest,
    read_mode_snapshot,
)
from krim_agent.storage.models import sessions
from krim_agent.storage.sandbox_models import sandbox_session_bindings
from krim_agent.tools.core import Decision, Invocation, ToolSpec
from krim_agent.tools.session import SessionToolScope

if TYPE_CHECKING:
    from krim_agent.storage.sqlite import SQLiteStore


def normal_project_command(arguments_json: str) -> bool:
    """Recognize fixed version probes; project scripts require operation review."""
    from krim_agent.contracts import parse_json

    arguments = parse_json(arguments_json)
    command = arguments.get("command") if isinstance(arguments, dict) else None
    if not isinstance(command, str) or any(c in command for c in ";&|<>\n\r$`\\"):
        return False
    try:
        words = shlex.split(command)
    except ValueError:
        return False
    if not words:
        return False
    program, *args = words
    return program in {
        "node", "npm", "pnpm", "yarn", "python", "python3", "pip", "pip3", "uv",
        "pytest", "ruff", "mypy", "git",
    } and args == ["--version"]


def is_readonly(spec: ToolSpec, trusted_readonly_names: frozenset[str]) -> bool:
    current: ToolSpec | None = spec
    seen: set[int] = set()
    while current is not None:
        if id(current) in seen:
            raise ServiceError("tool_binding_changed")
        seen.add(id(current))
        if current.risk != "read":
            return False
        if (current.source is not None and current.source.kind == "mcp"
                and current.name not in trusted_readonly_names):
            return False
        current = current.binding_target
    return True


async def session_decision(
    store: SQLiteStore, scope: SessionToolScope, spec: ToolSpec, invocation: Invocation,
    *, trusted_readonly_names: frozenset[str] = frozenset(),
    reviewer: Callable[[str], Awaitable[Decision]] | None = None,
    trusted_preparation: bool = False,
    report: Callable[[str, Decision, str], Awaitable[None]] | None = None,
) -> Decision:
    """Read the latest values every time; no project/global mode cache exists."""
    if store.schema_version < 19:
        return "allow"  # historical readonly stores keep their original policy
    scope.check()
    decision_source = "permission"
    decision_version = "unbound"

    def choose(value: Decision, source: str) -> Decision:
        nonlocal decision_source
        decision_source = source
        return value

    async def read(conn: object) -> Decision:
        nonlocal decision_version
        # AsyncConnection is kept inside the store's bounded read transaction.
        from typing import cast

        from sqlalchemy.ext.asyncio import AsyncConnection

        connection = cast(AsyncConnection, conn)
        row = (await connection.execute(select(sessions).where(
            sessions.c.id == scope.session_id,
        ))).mappings().first()
        if (row is None or row["owner_id"] != scope.actor.principal_id
                or row["workspace_id"] != scope.workspace_id):
            return choose("deny", "permission")
        binding = (await connection.execute(select(sandbox_session_bindings).where(
            sandbox_session_bindings.c.session_id == scope.session_id,
        ))).mappings().first()
        project_id = binding["project_id"] if binding is not None else None
        if project_id != scope.project_id:
            return choose("deny", "permission")
        mode_snapshot = await read_mode_snapshot(connection, scope.session_id)
        decision_version = f"{mode_snapshot.revision}:{binding['revision'] if binding else 0}"
        readonly = is_readonly(spec, trusted_readonly_names)
        session_state = spec.capability in {"session_read", "session_state"}
        if project_id is not None:
            access = await resolve_project_access(connection, scope.actor, project_id)
            decision_version += f":{access.revision}:{scope.actor.generation}"
            if access.access == "none":
                return choose("deny", "permission")
            if access.access == "read" and not readonly and not session_state:
                return choose("deny", "permission")
        if readonly or session_state:
            return choose("allow", "scope_rule")
        # Unbound historical sessions cannot acquire write capabilities through
        # a newly introduced mode, even if corrupt data contains 'bypass'.
        if project_id is None:
            return choose("ask", "manual_confirmation")
        mode = mode_snapshot.mode
        if mode == "bypass":
            return choose("allow", "bypass")
        if await allow_rule_satisfied(
            connection, scope.session_id, tool_hash=spec.fingerprint,
            arguments_hash=arguments_digest(invocation.arguments_json),
        ):
            return choose("allow", "human_session_rule")
        if mode == "auto" and spec.source is None:
            if trusted_preparation:
                return choose("allow", "workspace_preparation")
            if spec.name in {"write", "edit", "workspace_write", "sandbox_write", "sandbox_patch"}:
                return choose("allow", "project_rule")
            if spec.capability == "command" and normal_project_command(invocation.arguments_json):
                return choose("allow", "version_rule")
        return choose("ask", "manual_confirmation")

    result = await store.work_read(read)
    scope.check()
    if result == "ask" and reviewer is not None:
        async def policy_key(conn: object) -> str | None:
            from typing import cast

            from sqlalchemy.ext.asyncio import AsyncConnection

            from krim_agent.contracts import fingerprint

            connection = cast(AsyncConnection, conn)
            mode = await read_mode_snapshot(connection, scope.session_id)
            if mode.mode != "auto" or scope.project_id is None:
                return None
            binding = (await connection.execute(select(sandbox_session_bindings).where(
                sandbox_session_bindings.c.session_id == scope.session_id,
            ))).mappings().first()
            if binding is None or binding["project_id"] != scope.project_id:
                return None
            access = await resolve_project_access(connection, scope.actor, scope.project_id)
            if access.access == "none":
                return None
            return fingerprint({
                "policy_revision": mode.revision, "policy_at": mode.updated_at,
                "project_id": scope.project_id, "binding_revision": binding["revision"],
                "access": access.access, "access_revision": access.revision,
                "actor": scope.actor.principal_id, "generation": scope.actor.generation,
            })

        before = await store.work_read(policy_key)
        if before is not None:
            reviewed = await reviewer(before)
            scope.check()
            latest = await store.work_read(read)
            if latest != "ask":
                result = latest
            elif before == await store.work_read(policy_key):
                result = choose(reviewed, "model")
            else:
                result = choose("ask", "state_changed")
    if report is not None:
        await report(decision_source, result, decision_version)
    return result
