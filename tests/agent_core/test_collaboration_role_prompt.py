from __future__ import annotations

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncConnection

from krim_agent.config import Settings
from krim_agent.context.types import ContextPolicy, OrdinarySessionContext, SessionContext
from krim_agent.contracts import ServiceError
from krim_agent.security import LOCAL
from krim_agent.sessions.types import SessionCreate, TurnRequest
from krim_agent.storage import sessions as sql
from krim_agent.storage.models import runs, turns
from krim_agent.storage.sqlite import SQLiteStore


@pytest.mark.parametrize("compaction", [True, False])
async def test_role_is_frozen_in_turn_transaction_and_not_reapplied_on_replay(
    tmp_path, compaction: bool,
) -> None:
    store = await SQLiteStore.open(tmp_path / "role.sqlite")
    settings = Settings(history_compaction=compaction)
    target = {"fixture": True, "tools": []}
    try:
        session = await sql.create_session(
            store, "local", "local", SessionCreate(request_key="peer"),
            target, ContextPolicy(), settings, principal=LOCAL,
        )
        turn = await sql.submit(
            store, session.id,
            TurnRequest(request_key="delivery", text="Work", expected_revision=0),
            settings, actor=LOCAL,
        )
        called = []

        async def role(connection: AsyncConnection, turn_id: str) -> str:
            # The existing connection is usable; no nested store read is needed.
            assert await connection.scalar(select(turns.c.session_id).where(
                turns.c.id == turn_id,
            )) == session.id
            called.append(turn_id)
            return "ROLE_VERSION_ONE"

        store.turn_role_prompt = role
        request, _ = await store.turn_request(turn.id)
        run, created = await store.begin_turn_run(turn.id, request, target, settings)
        assert created
        snapshot = await store.snapshot(run.id)
        if compaction:
            assert isinstance(snapshot.session_context, OrdinarySessionContext)
            frozen_prompt = snapshot.session_context.frozen.system_prompt
        else:
            assert isinstance(snapshot.session_context, SessionContext)
            frozen_prompt = snapshot.session_context.context.messages[0].content
        assert frozen_prompt == settings.system_prompt + "\n\nROLE_VERSION_ONE"
        assert called == [turn.id]

        async def changed_role(connection: AsyncConnection, turn_id: str) -> str:
            raise AssertionError("an existing Run must retain its frozen role")

        store.turn_role_prompt = changed_role
        replay, created = await store.begin_turn_run(turn.id, request, target, settings)
        assert not created and replay.id == run.id
    finally:
        await store.close()


async def test_role_rejection_rolls_back_run_creation(tmp_path) -> None:
    store = await SQLiteStore.open(tmp_path / "reject.sqlite")
    settings = Settings()
    target = {"fixture": True, "tools": []}
    try:
        session = await sql.create_session(
            store, "local", "local", SessionCreate(request_key="peer"),
            target, ContextPolicy(), settings, principal=LOCAL,
        )
        turn = await sql.submit(
            store, session.id,
            TurnRequest(request_key="delivery", text="Work", expected_revision=0),
            settings, actor=LOCAL,
        )

        async def deny(connection: AsyncConnection, turn_id: str) -> str:
            raise ServiceError("permission_denied", 403)

        store.turn_role_prompt = deny
        request, _ = await store.turn_request(turn.id)
        with pytest.raises(ServiceError, match="permission_denied"):
            await store.begin_turn_run(turn.id, request, target, settings)
        assert await store.work_read(
            lambda connection: connection.scalar(select(func.count()).select_from(runs)),
        ) == 0
        row = await store.work_read(lambda connection: sql.turn_row(connection, turn.id))
        assert row["run_id"] is None and row["status"] == "queued"
    finally:
        await store.close()


async def test_unrelated_turn_keeps_host_prompt_and_legacy_wire_behavior(tmp_path, wire) -> None:
    async with wire.application(tmp_path / "ordinary.sqlite") as app:
        called = []

        async def no_role(connection: AsyncConnection, turn_id: str) -> None:
            called.append(turn_id)
            return None

        app.store.turn_role_prompt = no_role
        session = await app.sessions.create(LOCAL, "local", SessionCreate(request_key="ordinary"))
        turn = await app.sessions.submit(
            LOCAL, "local", session.id,
            TurnRequest(text="hello", request_key="first", expected_revision=session.revision),
        )
        finished = await app.sessions.wait(LOCAL, "local", session.id, turn.id)
        assert finished.status == "completed"
        assert called == [turn.id] and wire.requests
        assert wire.requests[0]["messages"][0]["content"].startswith(app.settings.system_prompt)
        assert "ROLE_VERSION_ONE" not in str(wire.requests)
