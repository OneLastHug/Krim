"""Exact immutable execution mappings for the two work-mode phases.

A delivery keeps its original planning mapping. Its optional continuation is an
additional mapping, never an in-place reinterpretation of the planner's Run.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import and_, case, literal, or_, select, union_all, update
from sqlalchemy.ext.asyncio import AsyncConnection

from krim_agent.contracts import ServiceError
from krim_agent.storage.collaboration_execution_models import (
    execution_continuations as continuations,
)
from krim_agent.storage.collaboration_execution_models import execution_deliveries as executions
from krim_agent.storage.models import turns


def _phase_zero() -> Any:
    joined = executions.join(turns, turns.c.id == executions.c.turn_id).outerjoin(
        continuations, continuations.c.delivery_id == executions.c.delivery_id,
    )
    return select(
        executions.c.delivery_id, literal(0).label("phase"),
        executions.c.segment_id, executions.c.turn_id, executions.c.run_id,
        executions.c.claim, executions.c.agent_grant,
        case((or_(continuations.c.next_turn_id.is_not(None),
                   continuations.c.consumer_turn_id.is_not(None)), case(
            (turns.c.status == "completed", "completed"),
            (turns.c.status == "cancelled", "cancelled"), else_="failed",
        )), else_=executions.c.status).label("status"),
        executions.c.status.label("aggregate_status"), executions.c.cancel_applied,
        executions.c.reply_message_id, executions.c.cutoff_seq, executions.c.projection_hash,
        executions.c.created_at,
        and_(continuations.c.next_turn_id.is_(None),
             continuations.c.consumer_turn_id.is_(None)).label("is_current"),
    ).select_from(joined)


def _phase_one() -> Any:
    return select(
        executions.c.delivery_id, literal(1).label("phase"),
        continuations.c.next_segment_id.label("segment_id"),
        continuations.c.next_turn_id.label("turn_id"),
        continuations.c.next_run_id.label("run_id"), executions.c.claim,
        continuations.c.next_agent_grant.label("agent_grant"),
        case((continuations.c.consumer_turn_id.is_not(None), case(
            (turns.c.status == "completed", "completed"),
            (turns.c.status == "cancelled", "cancelled"), else_="failed",
        )), else_=executions.c.status).label("status"),
        executions.c.status.label("aggregate_status"), executions.c.cancel_applied,
        executions.c.reply_message_id, executions.c.cutoff_seq,
        continuations.c.next_projection_hash.label("projection_hash"),
        continuations.c.updated_at.label("created_at"),
        continuations.c.consumer_turn_id.is_(None).label("is_current"),
    ).select_from(executions.join(
        continuations, continuations.c.delivery_id == executions.c.delivery_id,
    ).join(turns, turns.c.id == continuations.c.next_turn_id)).where(
        continuations.c.next_turn_id.is_not(None),
    )


def _phase_two() -> Any:
    return select(
        executions.c.delivery_id, literal(2).label("phase"),
        continuations.c.consumer_segment_id.label("segment_id"),
        continuations.c.consumer_turn_id.label("turn_id"),
        continuations.c.consumer_run_id.label("run_id"), executions.c.claim,
        continuations.c.consumer_agent_grant.label("agent_grant"), executions.c.status,
        executions.c.status.label("aggregate_status"), executions.c.cancel_applied,
        executions.c.reply_message_id, executions.c.cutoff_seq,
        continuations.c.consumer_projection_hash.label("projection_hash"),
        continuations.c.updated_at.label("created_at"), literal(True).label("is_current"),
    ).select_from(executions.join(
        continuations, continuations.c.delivery_id == executions.c.delivery_id,
    )).where(continuations.c.consumer_turn_id.is_not(None))


phase_history = union_all(_phase_zero(), _phase_one(), _phase_two()).subquery(
    "peer_execution_phases",
)
current_executions = select(phase_history).where(
    phase_history.c.is_current.is_(True),
).subquery("peer_current_executions")


async def _checked(conn: AsyncConnection, row: Any) -> dict[str, Any] | None:
    if row is None:
        return None
    result = {str(key): value for key, value in row.items()}
    actual = await conn.scalar(select(turns.c.run_id).where(turns.c.id == result["turn_id"]))
    if result["run_id"] is not None and actual != result["run_id"]:
        raise ServiceError("facts_corrupt")
    result["run_id"] = actual
    return result


async def by_turn(
    conn: AsyncConnection, turn_id: str, *, current: bool = False,
) -> dict[str, Any] | None:
    query = select(phase_history).where(phase_history.c.turn_id == turn_id)
    if current:
        query = query.where(phase_history.c.is_current.is_(True))
    rows = (await conn.execute(query)).mappings().all()
    if len(rows) > 1:
        raise ServiceError("facts_corrupt")
    return await _checked(conn, rows[0] if rows else None)


async def current(conn: AsyncConnection, delivery_id: str) -> dict[str, Any] | None:
    row = (await conn.execute(select(current_executions).where(
        current_executions.c.delivery_id == delivery_id,
    ))).mappings().one_or_none()
    return await _checked(conn, row)


async def history(conn: AsyncConnection, delivery_id: str) -> tuple[dict[str, Any], ...]:
    rows = (await conn.execute(select(phase_history).where(
        phase_history.c.delivery_id == delivery_id,
    ).order_by(phase_history.c.phase))).mappings().all()
    result = []
    for row in rows:
        checked = await _checked(conn, row)
        if checked is not None:
            result.append(checked)
    return tuple(result)


async def by_run(
    conn: AsyncConnection, run_id: str, *, current: bool = False,
) -> dict[str, Any] | None:
    turn_id = await conn.scalar(select(turns.c.id).where(turns.c.run_id == run_id))
    if turn_id is None:
        from krim_agent.storage.sessions import child_run_owner

        child = await child_run_owner(conn, run_id)
        turn_id = child["owner_turn_id"] if child is not None else None
    if turn_id is None:
        return None
    return await by_turn(conn, turn_id, current=current)


async def bind_run(
    conn: AsyncConnection, row: dict[str, Any] | Any, run_id: str,
) -> None:
    if await conn.scalar(select(turns.c.run_id).where(turns.c.id == row["turn_id"])) != run_id:
        raise ServiceError("facts_corrupt")
    if row.get("phase", 0) == 2:
        table, key = continuations, continuations.c.delivery_id
        column = continuations.c.consumer_run_id
    elif row.get("phase", 0) == 1:
        table, key, column = continuations, continuations.c.delivery_id, continuations.c.next_run_id
    else:
        table, key, column = executions, executions.c.delivery_id, executions.c.run_id
    changed = await conn.execute(update(table).where(
        key == row["delivery_id"], (column.is_(None) | (column == run_id)),
    ).values(**{column.name: run_id}))
    if changed.rowcount != 1:
        raise ServiceError("revision_conflict")


async def save_agent_grant(
    conn: AsyncConnection, row: dict[str, Any] | Any, grant: dict[str, Any],
) -> None:
    if row.get("phase", 0) == 2:
        table, column = continuations, continuations.c.consumer_agent_grant
    elif row.get("phase", 0) == 1:
        table, column = continuations, continuations.c.next_agent_grant
    else:
        table, column = executions, executions.c.agent_grant
    changed = await conn.execute(update(table).where(
        table.c.delivery_id == row["delivery_id"], column.is_(None),
    ).values(**{column.name: grant}))
    if changed.rowcount != 1:
        raise ServiceError("revision_conflict")
