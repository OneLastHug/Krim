"""Small SQL operations; callers own transactions and authorization."""

from __future__ import annotations

import time
from typing import Any

from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from krim_agent.contracts import ServiceError

from .interaction_models import child_interaction_modes, interaction_modes, interaction_requests
from .subagent_models import subagent_child_runs


async def child_mode_key(
    conn: AsyncConnection, session_id: str, run_id: str | None,
) -> str | None:
    """Resolve the persisted child partition, never a caller-selected Session."""
    if run_id is None:
        return None
    owner = await conn.scalar(select(subagent_child_runs.c.owner_session_id).where(
        subagent_child_runs.c.run_id == run_id,
    ))
    if owner is not None and owner != session_id:
        raise ServiceError("permission_denied", 403)
    return run_id if owner is not None else None


async def mode(
    conn: AsyncConnection, session_id: str, *, run_id: str | None = None,
) -> dict[str, Any]:
    child_run = await child_mode_key(conn, session_id, run_id)
    table = child_interaction_modes if child_run is not None else interaction_modes
    key = table.c.run_id if child_run is not None else table.c.session_id
    row = (await conn.execute(select(table).where(key == (child_run or session_id)))) \
        .mappings().first()
    return (
        {str(name): value for name, value in row.items()} if row is not None
        else {"session_id": session_id, "mode": "execute", "revision": 0, "updated_at": None}
    )


async def set_mode(
    conn: AsyncConnection, session_id: str, value: str, *, run_id: str | None = None,
) -> dict[str, Any]:
    child_run = await child_mode_key(conn, session_id, run_id)
    previous = await mode(conn, session_id, run_id=run_id)
    table = child_interaction_modes if child_run is not None else interaction_modes
    key_name = "run_id" if child_run is not None else "session_id"
    identity = child_run or session_id
    values = {"mode": value, "revision": previous["revision"] + 1, "updated_at": time.time()}
    if previous["revision"] == 0:
        await conn.execute(insert(table).values(**{key_name: identity}, **values))
    else:
        await conn.execute(update(table).where(table.c[key_name] == identity).values(**values))
    return {"session_id": session_id, **values}


async def request(conn: AsyncConnection, request_id: str, session_id: str) -> dict[str, Any] | None:
    row = (
        await conn.execute(
            select(interaction_requests).where(
                interaction_requests.c.id == request_id,
                interaction_requests.c.session_id == session_id,
            )
        )
    ).mappings().first()
    return None if row is None else {str(key): value for key, value in row.items()}


async def pending(
    conn: AsyncConnection, session_id: str, *, run_id: str | None = None,
    partition_children: bool = True,
) -> list[dict[str, Any]]:
    child_run = await child_mode_key(conn, session_id, run_id) if partition_children else None
    partition = (
        interaction_requests.c.run_id == child_run if child_run is not None
        else ~interaction_requests.c.run_id.in_(select(subagent_child_runs.c.run_id))
        if partition_children else interaction_requests.c.session_id == session_id
    )
    rows = (
        await conn.execute(
            select(interaction_requests).where(
                interaction_requests.c.session_id == session_id,
                interaction_requests.c.status == "pending",
                partition,
            ).order_by(interaction_requests.c.created_at, interaction_requests.c.id)
        )
    ).mappings().all()
    return [{str(key): value for key, value in row.items()} for row in rows]


async def settle(
    conn: AsyncConnection,
    item: dict[str, Any],
    status: str,
    response: dict[str, Any],
) -> dict[str, Any]:
    values = {
        "status": status,
        "response": response,
        "revision": item["revision"] + 1,
        "updated_at": time.time(),
    }
    changed = await conn.execute(
        update(interaction_requests).where(
            interaction_requests.c.id == item["id"],
            interaction_requests.c.revision == item["revision"],
            interaction_requests.c.status == "pending",
        ).values(**values)
    )
    if changed.rowcount != 1:
        raise ServiceError("input_revision_conflict", 409)
    return {**item, **values}
