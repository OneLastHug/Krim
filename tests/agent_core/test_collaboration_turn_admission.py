"""New delivery-to-turn seam preserves the existing transaction/CAS behavior."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncConnection

from krim_agent.config import Settings
from krim_agent.context.types import ContextPolicy
from krim_agent.contracts import ServiceError
from krim_agent.security import LOCAL
from krim_agent.sessions.types import SessionCreate, TurnRequest, TurnView
from krim_agent.storage import sessions as sql
from krim_agent.storage.models import sessions, turns
from krim_agent.storage.sqlite import SQLiteStore


async def prepare(path: Path):
    store = await SQLiteStore.open(path)
    settings = Settings(history_compaction=False)
    session = await sql.create_session(
        store, "local", "local", SessionCreate(request_key="session"),
        {"fixture": True, "tools": []}, ContextPolicy(), settings, principal=LOCAL,
    )
    return store, settings, session


async def test_domain_binding_failure_rolls_back_turn_and_session_revision(tmp_path: Path) -> None:
    store, settings, session = await prepare(tmp_path / "turn.sqlite")
    body = TurnRequest(request_key="delivery-one", text="Work", expected_revision=0)
    try:
        async def failed_binding(connection: AsyncConnection) -> None:
            await sql.submit_in_transaction(store, connection, session.id, body, settings)
            assert await connection.scalar(select(func.count()).select_from(turns)) == 1
            # A domain Delivery binding can fail after turn insertion.
            raise ServiceError("revision_conflict")

        with pytest.raises(ServiceError, match="revision_conflict"):
            await asyncio.wait_for(
                store.work_write(failed_binding, lambda: asyncio.sleep(0)), 2,
            )

        async def facts(connection: AsyncConnection):
            return (
                await connection.scalar(select(func.count()).select_from(turns)),
                await connection.scalar(select(sessions.c.revision).where(
                    sessions.c.id == session.id,
                )),
            )

        assert await store.work_read(facts) == (0, 0)
        accepted = await sql.submit(store, session.id, body, settings)
        assert accepted.ordinal == 1
    finally:
        await store.close()


async def test_borrowed_and_ordinary_admission_share_replay_and_conflict_semantics(
    tmp_path: Path,
) -> None:
    store, settings, session = await prepare(tmp_path / "turn.sqlite")
    body = TurnRequest(request_key="delivery-one", text="Work", expected_revision=0)
    try:
        async def accept(connection: AsyncConnection) -> TurnView:
            return await sql.submit_in_transaction(
                store, connection, session.id, body, settings, actor=LOCAL,
            )

        async def confirm() -> TurnView | None:
            return await sql.turn_by_key(store, session.id, body.request_key)

        first = await store.work_write(accept, confirm)
        replay = await sql.submit(store, session.id, body, settings, actor=LOCAL)
        assert replay.id == first.id
        assert (await store.work_read(lambda c: sql.session_row(c, session.id)))["revision"] == 1
        changed = TurnRequest(request_key="delivery-one", text="Other work", expected_revision=0)
        with pytest.raises(ServiceError, match="key_conflict"):
            await sql.submit(store, session.id, changed, settings, actor=LOCAL)
        assert len(await sql.list_turns(store, session.id, 0, 10)) == 1
    finally:
        await store.close()


async def test_stale_revision_is_not_accepted_through_borrowed_transaction(tmp_path: Path) -> None:
    store, settings, session = await prepare(tmp_path / "turn.sqlite")
    try:
        await sql.submit(
            store, session.id,
            TurnRequest(request_key="first", text="First", expected_revision=0), settings,
        )

        async def stale(connection: AsyncConnection) -> TurnView:
            return await sql.submit_in_transaction(
                store, connection, session.id,
                TurnRequest(request_key="second", text="Second", expected_revision=0), settings,
            )

        with pytest.raises(ServiceError, match="revision_conflict"):
            await store.work_write(stale, lambda: asyncio.sleep(0))
        assert len(await sql.list_turns(store, session.id, 0, 10)) == 1
    finally:
        await store.close()
