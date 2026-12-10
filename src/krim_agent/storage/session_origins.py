from __future__ import annotations

from typing import Any

from sqlalchemy import JSON, Column, Float, ForeignKey, String, Table, insert, select
from sqlalchemy.ext.asyncio import AsyncConnection

from .models import metadata, sessions

session_origins = Table(
    "session_origins", metadata,
    Column("session_id", String(36), ForeignKey("sessions.id"), primary_key=True),
    Column("origin", String(32), nullable=False),
)
collab_project_changes = Table(
    "collab_project_changes", metadata,
    Column("conversation_id", String(128), ForeignKey("collab_conversations.id"), primary_key=True),
    Column("request_key", String(128), primary_key=True),
    Column("principal_id", String(128), nullable=False),
    Column("request_hash", String(64), nullable=False),
    Column("project_id", String(128), nullable=False),
    Column("result", JSON, nullable=False),
    Column("created_at", Float, nullable=False),
)
ORIGIN_TABLES = (session_origins, collab_project_changes)
ORIGIN_TABLE_NAMES = frozenset(table.name for table in ORIGIN_TABLES)


def code_sessions(schema_version: int) -> Any:
    if schema_version >= 29:
        return ~select(session_origins.c.session_id).where(
            session_origins.c.session_id == sessions.c.id,
        ).exists()
    if schema_version >= 25:
        from .collaboration_execution_models import execution_segments

        return ~select(execution_segments.c.session_id).where(
            execution_segments.c.session_id == sessions.c.id,
        ).exists()
    return True


async def migrate_origins(conn: AsyncConnection) -> None:
    from .collaboration_execution_models import execution_continuations, execution_segments
    from .peer_workspace_models import peer_workspace_actions

    await conn.run_sync(lambda sync: metadata.create_all(sync, tables=list(ORIGIN_TABLES)))
    linked = select(execution_segments.c.session_id).where(
        execution_segments.c.session_id.is_not(None),
    ).union(
        select(execution_continuations.c.next_session_id).where(
            execution_continuations.c.next_session_id.is_not(None),
        ),
        select(execution_continuations.c.consumer_session_id).where(
            execution_continuations.c.consumer_session_id.is_not(None),
        ),
        select(peer_workspace_actions.c.operation_session_id).where(
            peer_workspace_actions.c.operation_session_id.is_not(None),
        ),
    )
    known = set((await conn.execute(select(session_origins.c.session_id))).scalars())
    for session_id in (await conn.execute(linked)).scalars():
        if session_id not in known:
            await conn.execute(insert(session_origins).values(
                session_id=session_id, origin="collaboration",
            ))
            known.add(session_id)
